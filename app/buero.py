"""Neues Büro (Bauportal aus deinen Freigaben) und Server vorbereiten (eigener Server oder Cloud mit Kostendeckel).

Büro: kein eigenes Repository – der Stack holt die fertige Compose-Datei aus dem Zweig deploy-prod (bzw. deploy-test) des
Bauportals; jede Freigabe erreicht so alle Büros. Einmalige Werte (erstes Admin-Konto, Büroname, Datensicherung) gehen nur für
den ersten Start in den Stack und werden danach wieder herausgenommen; sie liegen bis dahin verschlüsselt in den Einstellungen.
"""
import datetime as dt
import json
import math
import secrets
import threading
import time
import traceback

from . import azure_guthaben, cloud, db, proxmox, runner
from . import kosten as kostenrechnung
from . import melden
from .clients import ApiError, GitHub, Portainer, ProxyManager, interval_of
from .runner import Skip, Wait

QUELLE = "MatthiasKnauff/bauportal-neu"
IMAGES = ["", "-dateidienst", "-ifcdienst", "-druckdienst", "-kidienst", "-tunnel"]
EINMALIG = ("NOTFALL_ANMELDENAME", "NOTFALL_KENNWORT", "BUERO_NAME", "BUERO_KURZNAME",
            "SICHERUNG_FREIGABE", "SICHERUNG_BENUTZER", "SICHERUNG_KENNWORT")
EINRICHTEN_WARTEN = 900   # erster Start: Images laden, Datenbank anlegen
SERVER_WARTEN = 30 * 60   # neuer Server: Docker installieren, Portainer und Proxy Manager starten


def quelle():
    return (db.get_setting("buero_quelle") or QUELLE).strip()


def ueberall_umbenennbar(d):
    """Auch Repository und Stacks umbenennen? Nur bei Apps, die die Automatik selbst angelegt hat – nicht bei übernommenen Apps
    (eigene Compose-Datei), Büros und dem Bauportal, von dem die Büros ihre Versionen holen."""
    return not d.get("kind") and f"{d.get('owner')}/{d.get('slug')}".lower() != quelle().lower()


def geheim(pid):
    try:
        return json.loads(db.get_setting(f"geheim_{pid}") or "{}")
    except ValueError:
        return {}


def geheim_setzen(pid, werte):
    db.set_setting(f"geheim_{pid}", json.dumps(werte) if werte else "")


# ================================================================== Büro
LABEL = {"test": "Testserver", "prod": "Produktivserver"}


def buero_schritte(mit_test, mit_partner=False, mit_tunnel=False):
    s = [("b_pruefen", "Vorabprüfung (Server, Port, Domain, Images)")]
    for w, label in ([("test", "Testserver")] if mit_test else []) + [("prod", "Produktivserver")]:
        s += [(f"b_dns_{w}", f"{label}: DNS-Eintrag"),
              (f"b_stack_{w}", f"{label}: Bauportal-Stack anlegen"),
              (f"{w}_proxy", f"{label}: Proxy-Host mit SSL anlegen"),
              (f"b_einr_{w}", f"{label}: erster Start und Einrichtung")]
        if mit_tunnel:
            s.append((f"b_tunnel_{w}", f"{label}: VPN-Tunnel zum Dateiserver prüfen"))
    if mit_partner:
        s += [("b_dns_partner", "Partnerportal: DNS-Eintrag"),
              ("b_stack_partner", "Partnerportal: Stack anlegen"),
              ("partner_proxy", "Partnerportal: Proxy-Host mit SSL anlegen")]
    return s


# ------------------------------------------------------------ VPN-Tunnel
TUNNEL_WARTEN = 300   # so lange auf „verbunden“ und „Dateiserver erreichbar“ warten


def _fritz_hilfe(c):
    u = (c.p.get("fritz_url") or "").rstrip("/")
    wo = f"{u}/#/access/wireguard" if u else "FRITZ!Box → Internet → Freigaben → VPN (WireGuard)"
    return (f"In der FRITZ!Box ({wo}) prüfen: Gibt es die Verbindung für dieses Büro, ist ihr Haken gesetzt, und stammt die "
            "hochgeladene Datei genau von ihr (nicht von einem anderen Gerät)? Nach einem Neustart der FRITZ!Box „VPN-Tunnel prüfen“ "
            "erneut anklicken.")


def tunnel_stand(text):
    """Letzter Stand aus dem Protokoll des Tunnel-Containers (ab dem letzten Start): aus, fehler, keine, verbunden, erreichbar, nicht_erreichbar."""
    zeilen = [z[z.index("Tunnel:"):] for z in text.splitlines() if "Tunnel:" in z]
    for i in range(len(zeilen) - 1, -1, -1):
        if zeilen[i].startswith(("Tunnel: aufgebaut", "Tunnel: aus", "Tunnel: DATEISERVER_IP fehlt")):
            zeilen = zeilen[i:]
            break
    st = {"zeilen": zeilen[-6:], "start": bool(zeilen) and zeilen[0].startswith("Tunnel: aufgebaut")}
    for z in zeilen:
        if z.startswith(("Tunnel: aus", "Tunnel: DATEISERVER_IP fehlt")):
            st["aus"] = z
        elif "Aufbau fehlgeschlagen" in z:
            st["fehler"] = z
        elif z.startswith("Tunnel: verbunden"):
            st["kontakt"] = True
        elif z.startswith("Tunnel: keine Antwort"):
            st["kontakt"] = False
        elif z.startswith("Tunnel: Dateiserver") and z.endswith("nicht erreichbar"):
            st["ds"] = False
        elif z.startswith("Tunnel: Dateiserver") and z.endswith("erreichbar"):
            st["ds"] = True
    return st


def tunnel_pruefen(c, w):
    e, srv = c.env(w)
    if c.p.get("dateiserver") != "tunnel":
        raise Skip("kein VPN-Tunnel – der Dateiserver ist im selben Netz")
    if not c.p.get(f"{w}_stack_id"):
        raise Skip("Stack noch nicht angelegt")
    pt, name = c.portainer(srv), f"{(e.get('env') or {}).get('INSTANZ') or e['stack_name']}-tunnel"
    ip = (e.get("env") or {}).get("DATEISERVER_IP", "")
    anfang, st = time.time(), {}
    while time.time() < anfang + TUNNEL_WARTEN:
        st = tunnel_stand(pt.logs(srv["endpoint_id"], name))
        if st.get("aus"):
            raise ApiError(f"Der Tunnel läuft nicht: {st['aus']}. WireGuard-Datei unter Einstellungen → „Dateiserver des Büros“ neu hochladen.")
        if st.get("kontakt") is False:
            raise ApiError(f"Die FRITZ!Box antwortet nicht. {_fritz_hilfe(c)}")
        if st.get("kontakt") and st.get("ds"):
            return f"verbunden, Dateiserver {ip} erreichbar"
        if st.get("start") and "ds" not in st and time.time() - anfang > 60:
            # die Meldung „Dateiserver … erreichbar“ kommt in den ersten Sekunden – fehlt sie, ist das Image älter
            raise Skip("nicht geprüft – das Bauportal meldet den Stand des Tunnels erst ab der nächsten Freigabe")
        time.sleep(10)
    if st.get("fehler"):
        raise ApiError(f"{st['fehler']} – Protokoll des Containers {name} in Portainer ansehen.")
    if st.get("kontakt") and st.get("ds") is False:
        raise ApiError(f"Der Tunnel steht, aber der Dateiserver {ip} antwortet nicht (Port 445). Stimmt die IP-Adresse, "
                       "und läuft der Dateiserver im Netz der FRITZ!Box?")
    raise ApiError(f"Nach {TUNNEL_WARTEN // 60} Minuten keine Meldung vom Tunnel ({name}). " + " · ".join(st.get("zeilen") or ["kein Protokoll"]))


def _neustart(c, w):
    e, srv = c.env(w)
    if not c.p.get(f"{w}_stack_id"):
        raise Skip("Stack noch nicht angelegt – die Werte gelten beim Anlegen")
    runner._redeploy(c, w, runner._stack_env(e))
    return "mit dem neuen Dateiserver neu gestartet"


def dateiserver_schritte(c_p, tunnel):
    s = []
    for w in ("test", "prod"):
        if c_p.get(w):
            s.append((f"b_neustart_{w}", f"{LABEL[w]}: Stack mit dem neuen Dateiserver neu starten"))
            if tunnel:
                s.append((f"b_tunnel_{w}", f"{LABEL[w]}: VPN-Tunnel zum Dateiserver prüfen"))
    return s


def step_pruefen(c):
    probleme, zs = [], {}
    for w in runner._which(c):
        label = "Test" if w == "test" else "Produktiv"
        e, srv = c.env(w)
        sid = e["server_id"]   # zuerst den Stand des Servers, sonst käme nur der Zeitablauf von Portainer
        z = zs[sid] if sid in zs else zs.setdefault(sid, zustand(sid) if srv else None)
        if z:
            probleme.append(f"{label}: {z}")
            continue
        try:
            pt, ep = c.portainer(srv), srv["endpoint_id"]
            if pt.find_stack(e["stack_name"], ep) and not c.p.get(f"{w}_stack_id"):
                probleme.append(f"{label}: Stack {e['stack_name']} gibt es auf {srv['name']} schon.")
            besitzer = pt.used_ports(ep).get(int(e["host_port"]))
            if besitzer and not c.p.get(f"{w}_stack_id"):
                probleme.append(f"{label}: Port {e['host_port']} auf {srv['name']} ist von „{besitzer}“ belegt.")
            if pt.volume(ep, e["stack_name"]) and not c.p.get(f"{w}_stack_id"):
                probleme.append(f"{label}: Volume {e['stack_name']} gibt es auf {srv['name']} schon – fremde Daten.")
        except ApiError as ex:
            probleme.append(f"{label}: {ex}")
        if e.get("domain"):
            try:
                if c.npm(srv).find_host(e["domain"]) and not c.p.get(f"{w}_proxy_id"):
                    probleme.append(f"{label}: {e['domain']} ist im Proxy Manager schon vergeben.")
            except ApiError as ex:
                probleme.append(f"{label}: {ex}")
    owner, name = quelle().split("/", 1)
    gh = c.gh
    for zweig in sorted({runner._ref(c, w).rsplit("/", 1)[-1] for w in runner._which(c)}):
        if not gh.branch_exists(owner, name, zweig):
            probleme.append(f"{owner}/{name} hat noch keinen Zweig {zweig} (erst einmal bauen bzw. freigeben).")
    for teil in IMAGES:
        r = gh._req("GET", f"/users/{owner}/packages/container/{name}{teil}", ok=(200, 404))
        if r.status_code == 200 and r.json().get("visibility") != "public":
            probleme.append(f"Image ghcr.io/{owner.lower()}/{name}{teil} ist privat – in GitHub unter Packages → "
                            f"{name}{teil} → Package settings auf „Public“ stellen (Büro-Server bekommen keinen Zugang zu deinem Konto).")
    if probleme:
        raise ApiError(" · ".join(probleme))
    return f"Quelle {owner}/{name}, Images öffentlich"


def _dns(c, w):
    e, srv = c.env(w)
    dom = e.get("domain")
    if not dom:
        raise Skip("keine Domain")
    ip = (srv.get("public") or "").strip()
    if ip and cloud.zeigt_auf(dom) == [ip]:
        return f"{dom} zeigt auf {ip}"
    if ip and not c.p.get(f"{w}_dns_gesetzt"):
        text = cloud.dns_setzen(db.get_setting, dom, ip)
        if text:
            c.save(**{f"{w}_dns_gesetzt": True})
            c.log(f"DNS: {text}")
    jetzt = cloud.zeigt_auf(dom)
    if jetzt and (not ip or ip in jetzt):
        return f"{dom} zeigt auf {', '.join(jetzt)}"
    ziel = ip or "die öffentliche IP-Adresse des Servers (bzw. deines Anschlusses, wenn der Server im Büro steht)"
    raise Wait(f"Beim DNS-Anbieter der Domain einen A-Eintrag „{dom}“ → {ziel} anlegen (TTL 300). "
               f"Die Automatik prüft jede Minute und macht dann weiter." + (f" Zeigt jetzt auf {', '.join(jetzt)}." if jetzt else ""))


def _stack(c, w):
    key = f"{w}_stack_id"
    if c.p.get(key):
        raise Skip("schon angelegt")
    e, srv = c.env(w)
    pt = c.portainer(srv)
    env = {**runner._stack_env(e), **geheim(c.pid).get(w, {})}
    st = pt.create_git_stack(srv["endpoint_id"], e["stack_name"], c.p["clone_url"], runner._ref(c, w), env, None,
                             interval_of(e), e.get("compose_file") or "docker-compose.yml")
    c.save(**{key: st.get("Id"), f"{w}_einr_seit": int(time.time()) - 5})
    return f"Stack {e['stack_name']} auf {srv['name']} (Port {e['host_port']}, {runner._poll_text(e)})"


def _einrichtung(c, w):
    """Erster Start: auf die Meldungen der App warten, dann ohne die einmaligen Werte neu starten."""
    e, srv = c.env(w)
    pt = c.portainer(srv)
    seit = c.p.get(f"{w}_einr_seit") or int(time.time()) - 60
    einmal = geheim(c.pid).get(w, {})
    if not einmal:
        raise Skip("nichts einzurichten")
    ende, zeilen = time.time() + EINRICHTEN_WARTEN, []
    while time.time() < ende:
        zeilen = [z.strip() for z in pt.project_logs(srv["endpoint_id"], e["stack_name"], since=seit).splitlines()
                  if "Notfallzugang" in z or "Einrichtung:" in z or "läuft auf Port" in z]
        if any("läuft auf Port" in z for z in zeilen):
            break
        time.sleep(10)
    runner._redeploy(c, w, runner._stack_env(e))   # immer ohne die einmaligen Werte weiter – auch wenn etwas fehlt
    rest = geheim(c.pid)
    rest.pop(w, None)
    geheim_setzen(c.pid, rest)
    for z in zeilen:
        for k in ("Notfallzugang", "Einrichtung:"):
            if k in z:
                c.log(z[z.index(k):])
    if not any("läuft auf Port" in z for z in zeilen):
        raise ApiError(f"Das Bauportal hat sich nach {EINRICHTEN_WARTEN // 60} Minuten nicht gemeldet – Protokoll des Stacks "
                       f"{e['stack_name']} in Portainer ansehen. Die einmaligen Werte sind wieder heraus; das Admin-Konto "
                       "lässt sich mit „Zugang setzen …“ nachholen.")
    if not any("Notfallzugang" in z and "gesetzt" in z for z in zeilen):
        raise ApiError("Das Bauportal läuft, hat das Admin-Konto aber nicht gemeldet – mit „Zugang setzen …“ nachholen.")
    return f"läuft, Admin-Konto „{einmal.get('NOTFALL_ANMELDENAME', '')}“ eingerichtet – einmalige Werte wieder aus dem Stack"


# ============================================================= Server
SERVER_SCHRITTE = [
    ("sv_anlegen", "Server anlegen (Cloud) bzw. Einrichtungsskript ausführen"),
    ("sv_bereit", "Warten, bis Docker, Portainer und Proxy Manager laufen"),
    ("sv_eintragen", "Portainer-Schlüssel anlegen, Proxy Manager anmelden, Server eintragen"),
]


def api_fuer(d):
    """API des Anbieters eines Server-Projekts (Daten d) mit dem Zugang unter Zugänge."""
    cls, name, key = cloud.ANBIETER[d["anbieter"]]
    token = db.get_setting(key)
    if not token:
        raise ApiError(f"Kein Zugang für {name} unter Zugänge.")
    return cls(token)


def _anbieter(c):
    return api_fuer(c.p)


def step_sv_anlegen(c):
    g = geheim(c.pid)
    if c.p["anbieter"] == "eigen":
        return f"Skript auf {c.p['ip']} ausführen (steht oben) – die Automatik wartet darauf"
    if c.p.get("cloud_id"):
        raise Skip("schon angelegt")
    api = _anbieter(c)
    ips = [x for x in [cloud.eigene_ip()] if x]
    fw = api.firewall(f"{c.p['slug']}-firewall", ips, c.p["ort"])
    c.save(frei_ips=ips)
    try:
        s = api.anlegen(c.p["slug"], c.p["typ"], c.p["ort"], cloud.skript(g["portainer_pw"], g["npm_email"], g["npm_pw"]), fw)
    except ApiError:
        if fw:   # sonst bliebe eine Firewall ohne Server beim Anbieter liegen
            api.loeschen(None, fw)
        raise
    c.save(cloud_id=s["id"], firewall_id=fw, ip=s["ip"], seit=time.time())
    return f"{cloud.ANBIETER[c.p['anbieter']][1]}: {c.p['typ']} in {c.p['ort']} angelegt" + (f", IP {s['ip']}" if s["ip"] else "") + \
        (" · Firewall: nur 80/443 offen, Portainer und Proxy-Manager-Verwaltung nur für die Automatik" if fw else "")


def step_sv_bereit(c):
    if not c.p.get("ip"):
        s = _anbieter(c).server(c.p["cloud_id"])
        ip = ((s or {}).get("public_net") or {}).get("ipv4", {}).get("ip")
        if not ip:
            raise Wait("Der Anbieter vergibt gerade die IP-Adresse …")
        c.save(ip=ip)
    seit = c.p.setdefault("bereit_seit", time.time())
    c.save(bereit_seit=seit)
    g = geheim(c.pid)
    try:
        key, ep = cloud.portainer_schluessel(f"https://{c.p['ip']}:9443", g["portainer_pw"])
    except ApiError as ex:
        if time.time() - seit > SERVER_WARTEN:
            raise ApiError(f"Portainer auf {c.p['ip']} meldet sich nach 30 Minuten nicht ({ex}).")
        raise Wait(f"Server richtet sich ein (Docker, Portainer, Proxy Manager) – {ex}")
    g.update(api_key=key, endpoint=ep)
    geheim_setzen(c.pid, g)
    return f"Portainer läuft auf https://{c.p['ip']}:9443"


def step_sv_eintragen(c):
    g = geheim(c.pid)
    ip = c.p["ip"]
    cloud.warten_bis(lambda: cloud.npm_anmelden(f"http://{ip}:81", g["npm_email"], g["npm_pw"]), 300)
    xid = c.p.get("proxy_id") or db.save_proxy(0, f"Proxy {c.p['name']}", f"http://{ip}:81", g["npm_email"], g["npm_pw"],
                                               "new", c.p.get("le_email") or g["npm_email"])
    sid = c.p.get("server_id") or db.save_server(0, c.p["name"], f"https://{ip}:9443", g["api_key"], g["endpoint"], ip, False,
                                                 xid, public=c.p.get("public") or ip)
    c.save(proxy_id=xid, server_id=sid)
    # Portainer- und NPM-Kennwort bleiben (für spätere Anmeldung von Hand) verschlüsselt gespeichert; der API-Schlüssel steht beim Server
    g.pop("api_key", None)
    geheim_setzen(c.pid, g)
    return f"Server „{c.p['name']}“ und Proxy Manager eingetragen – jetzt kann ein Büro darauf ausgerollt werden"


# ======================================================= Kostendeckel
_loescht = set()   # Projekte, deren Server die Automatik gerade selbst löscht – die Prüfung auf „von außen gelöscht“ wartet


def server_loeschen(pid, grund, hand=False):
    """Vor dem Löschen sichern (GO 08.12.2026) – geht die Sicherung nicht, wird NICHT gelöscht (Mail; von Hand: Fehler).
    Ohne Google Drive wie bisher. Gelöscht heißt erst gelöscht, wenn der Anbieter den Server nicht mehr kennt."""
    from . import gdrive, sicherung
    c = runner.Ctx(pid)
    if c.p.get("geloescht") or not c.p.get("cloud_id"):
        return
    if gdrive.angemeldet() and c.p.get("server_id") and db.server(c.p["server_id"]):
        if not hand and time.time() - (c.p.get("sicherung_fehler") or 0) < 3600:
            return   # nach einer gescheiterten Sicherung erst in einer Stunde wieder versuchen (jeder Versuch hält die Container an)
        try:
            if c.p.get("angehalten"):   # angehaltene Azure-VM: erst starten, sonst ist nichts zu sichern
                sicherung.starten(pid)
                c = runner.Ctx(pid)
                srv = db.server(c.p["server_id"])
                cloud.warten_bis(lambda: Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).version(), 900)
            selbst = sicherung.laeuft(c.p["server_id"]) != "löschen"   # von Hand: der Server ist schon fürs Löschen belegt
            if selbst:
                sicherung._belegen(c.p["server_id"], "sichern")
            try:
                g = sicherung.sichern(c.p["server_id"], "vor-dem-loeschen")
            finally:
                if selbst:
                    sicherung._laeuft.pop(c.p["server_id"], None)
            c.log(f"✓ Vor dem Löschen gesichert ({g / 1e9:.2f} GB auf Google Drive)")
        except ApiError as ex:
            c.log(f"✗ Sicherung vor dem Löschen fehlgeschlagen – Server bleibt: {ex}")
            if not c.p.get("sicherung_fehler"):
                melden.melden("zugang", f"Server „{c.p['name']}“ NICHT gelöscht", f"Die Kostensperre wollte löschen ({grund}), "
                              f"aber die Sicherung ging nicht: {ex}\nDer Server läuft weiter und kostet weiter.")
            c.save(sicherung_fehler=time.time())
            if hand:
                raise ApiError(f"Nicht gelöscht – die Sicherung vorher ging nicht: {ex}")
            return
    else:
        c.log("Ohne Sicherung gelöscht – Google Drive ist unter Zugänge nicht angemeldet")
    api = _anbieter(c)
    _loescht.add(pid)
    try:
        api.loeschen(c.p["cloud_id"], c.p.get("firewall_id"))
        ende = time.time() + 300
        while api.server(c.p["cloud_id"], c.p.get("firewall_id")) is not None:   # Hetzner und DigitalOcean löschen im Hintergrund
            if time.time() > ende:
                c.log("✗ Löschen beauftragt, aber der Server ist beim Anbieter nach 5 Minuten noch da – nicht als gelöscht eingetragen")
                raise ApiError("Der Anbieter hat das Löschen angenommen, der Server ist aber nach 5 Minuten noch da. "
                               "Bitte beim Anbieter nachsehen; die Automatik prüft stündlich erneut.")
            time.sleep(10)
        c.save(geloescht=time.time())
    finally:
        _loescht.discard(pid)
    c.log(f"✓ Cloud-Server gelöscht ({grund}) – Kosten bis dahin etwa {kostenrechnung.bisher(c.p):.2f} € brutto")
    melden.melden("geloescht", f"Server „{c.p['name']}“ gelöscht",
                  f"Der Cloud-Server „{c.p['name']}“ ({c.p.get('typ')}, {c.p.get('ip')}) wurde gelöscht: {grund}.\n"
                  f"Kosten bis dahin etwa {kostenrechnung.bisher(c.p):.2f} € brutto.")
    eintraege_weg(c)
    for p in db.projects():
        d = p["data"]
        if d.get("kind") == "buero" and c.p.get("server_id") and any((d.get(w) or {}).get("server_id") == c.p.get("server_id") for w in ("test", "prod", "partner")):
            db.add_log(p["id"], f"⚠ Der Cloud-Server „{c.p['name']}“ wurde gelöscht ({grund}) – dieses Büro läuft nicht mehr")


def eintraege_weg(c):
    """Server und Proxy Manager, die die Automatik für diesen Server eingetragen hat, wieder austragen (keine verwaisten Einträge).
    Ein Büro, das noch darauf zeigt, bleibt in der Liste und meldet, dass sein Server fehlt."""
    if c.p.get("server_id") and db.server(c.p["server_id"]):
        db.delete_server(c.p["server_id"])
        c.log("Server aus den Einstellungen ausgetragen")
    if c.p.get("proxy_id") and db.proxy(c.p["proxy_id"]):
        db.delete_proxy(c.p["proxy_id"])
        c.log("Proxy Manager aus den Einstellungen ausgetragen")
    c.save(server_id=None, proxy_id=None)


def _vorwarnen(p, d, k, deckel):
    """Warnungen vor dem Löschen: bei x % des Deckels und einen Tag vorher – je einmal, ins Protokoll und per Mail."""
    pz = melden.schwelle()
    if deckel and k >= pz / 100 * deckel and not d.get("gewarnt"):
        db.update_project_data(p["id"], gewarnt=time.time())
        t = f"{pz} % des Kostendeckels erreicht ({k:.2f} von {deckel:.2f} €) – bei 100 % löscht die Automatik den Server samt Daten"
        db.add_log(p["id"], "⚠ " + t)
        melden.melden("deckel80", f"Server „{p['name']}“: {pz} % des Kostendeckels", f"Cloud-Server „{p['name']}“: {t}.")
    _, sperre, grund = kostenrechnung.vorschau(d)
    morgen = (dt.date.today() + dt.timedelta(days=1))
    if sperre and sperre <= morgen and d.get("vortag_gewarnt") != str(sperre):
        db.update_project_data(p["id"], vortag_gewarnt=str(sperre))
        t = f"Morgen ({sperre.strftime('%d.%m.%Y')}) greift die Kostensperre ({grund}) – dann löscht die Automatik den Server samt Daten"
        db.add_log(p["id"], "⚠ " + t)
        melden.melden("vortag", f"Server „{p['name']}“ wird morgen gelöscht", f"Cloud-Server „{p['name']}“: {t}.\n"
                      "Verschieben: in der Deploy-Automatik beim Server Kostendeckel oder Löschdatum ändern.")


def _zugaenge_pruefen():
    """Stündlich: gehen die Tokens der Anbieter, bei denen Server laufen? Sonst kann die Kostensperre nicht löschen – einmal melden."""
    arten = {p["data"].get("anbieter") for p in db.projects()
             if p["data"].get("kind") == "server" and p["data"].get("cloud_id") and not p["data"].get("geloescht")}
    for art in arten & set(cloud.ANBIETER):
        cls, name, key = cloud.ANBIETER[art]
        try:
            api = cls(db.get_setting(key))
            getattr(api, "pruefen", api.typen)()
            fehler = ""
        except ApiError as ex:
            fehler = str(ex)
        alt = db.get_setting(f"zugang_gestoert_{art}")
        if fehler and not alt:
            melden.melden("zugang", f"Zugang zu {name} gestört", f"Das Token für {name} funktioniert nicht mehr: {fehler}\n"
                          "Solange kann die Kostensperre die Server dort nicht löschen. In der Deploy-Automatik unter Zugänge ersetzen.")
        db.set_setting(f"zugang_gestoert_{art}", fehler)


def vorhanden(pid):
    """Gibt es den Cloud-Server beim Anbieter noch? → (True | False | None, Text). Merkt das Ergebnis am Server (geprueft).
    Nur eine klare Antwort „nicht vorhanden“ zählt als weg – dann als gelöscht eintragen, austragen und einmal melden.
    Ist der Anbieter nicht erreichbar oder der Zugang gestört, bleibt alles, wie es ist (None mit dem Grund)."""
    c = runner.Ctx(pid)
    d, name = c.p, cloud.ANBIETER[c.p["anbieter"]][1]
    try:
        da = api_fuer(d).server(d["cloud_id"], d.get("firewall_id"))
    except ApiError as ex:
        c.save(geprueft={"ts": time.time(), "ok": None, "text": f"Prüfung bei {name} ging nicht: {ex}"})
        return None, f"bei {name} nicht prüfbar: {ex}"
    if da is not None:
        st = da.get("status") or ""
        text = f"bei {name} vorhanden" + (f" ({st})" if st else "")
        c.save(geprueft={"ts": time.time(), "ok": True, "text": text})
        return True, text
    c.save(geloescht=time.time(), geloescht_extern=True, geprueft={"ts": time.time(), "ok": False, "text": f"bei {name} nicht mehr vorhanden"})
    c.log(f"✗ Server bei {name} nicht mehr vorhanden – von außen gelöscht, hier als gelöscht eingetragen")
    melden.melden("geloescht", f"Server „{c.project['name']}“ gibt es nicht mehr",
                  f"Cloud-Server „{c.project['name']}“ ist bei {name} nicht mehr vorhanden (außerhalb der Deploy-Automatik gelöscht). "
                  "Die Automatik führt ihn jetzt als gelöscht; Apps darauf sind nicht mehr erreichbar.")
    eintraege_weg(c)
    return False, f"gibt es bei {name} nicht mehr – jetzt als gelöscht eingetragen"


def _vorhanden_pruefen():
    """Stündlich: gibt es die Cloud-Server beim Anbieter noch?"""
    from . import sicherung
    for p in db.projects():
        d = p["data"]
        if d.get("kind") != "server" or not d.get("cloud_id") or d.get("geloescht") or d.get("anbieter") not in cloud.ANBIETER:
            continue
        if p["id"] in _loescht or (d.get("server_id") and sicherung.laeuft(d["server_id"])):   # gerade gewollt weg
            continue
        vorhanden(p["id"])


def server_weg(server_id):
    """Ist der Docker-Server ein Cloud-Server, den es beim Anbieter nicht mehr gibt? → seine Projektdaten, sonst None.
    Was darauf lag (Stacks, Volumes, Images, sein Proxy Manager), ist dann mit ihm weg."""
    p = next((p for p in db.projects() if p["data"].get("kind") == "server" and p["data"].get("server_id") == server_id), None)
    if not p or p["data"].get("anbieter") not in cloud.ANBIETER or p["data"].get("pausiert"):
        return None
    if not p["data"].get("geloescht") and vorhanden(p["id"])[0] is not False:
        return None
    return p["data"]


def zustand(server_id):
    """Für Prüfungen vor dem Ausrollen: Text, warum der Docker-Server gerade nicht dienen kann (Cloud-Server gelöscht,
    pausiert, angehalten oder beim Anbieter verschwunden) – None, wenn nichts dagegen spricht oder es kein Cloud-Server ist."""
    p = next((p for p in db.projects() if p["data"].get("kind") == "server" and p["data"].get("server_id") == server_id), None)
    if not p or p["data"].get("anbieter") not in cloud.ANBIETER:
        return None
    d, n = p["data"], f"Cloud-Server „{p['name']}“"
    if d.get("geloescht"):
        return f"{n} ist gelöscht – bitte einen anderen Server wählen"
    if d.get("pausiert"):
        return f"{n} ist pausiert – erst fortsetzen oder einen anderen Server wählen"
    if d.get("angehalten"):
        return f"{n} ist bei Azure angehalten – erst starten oder einen anderen Server wählen"
    ok, text = vorhanden(p["id"])
    if ok is False:
        return f"{n} {text} – bitte einen anderen Server wählen"
    return None


def firewall_nachziehen():
    """Ändert sich die öffentliche Adresse der Automatik (z. B. Zwangstrennung am Anschluss), sperren die Cloud-Firewalls sie aus
    Portainer (9443) und Proxy-Manager-Verwaltung (81) aus. Daher: eigene Adresse prüfen und frei_ips[0] (die der Automatik)
    bei allen Cloud-Servern mit Firewall nachziehen. Von Hand freigeschaltete Adressen bleiben."""
    ip = cloud.eigene_ip()
    if not ip:
        return
    for p in db.projects():
        d = p["data"]
        if d.get("kind") != "server" or not d.get("firewall_id") or not d.get("cloud_id") or d.get("geloescht") or d.get("pausiert"):
            continue
        ips = d.get("frei_ips") or []
        if ips and ips[0] == ip:
            continue
        neu = [ip] + [x for x in ips[1:] if x != ip]
        try:
            if not (d.get("offen_bis") and time.time() < d["offen_bis"]):   # gerade für alle offen: beim Schließen gilt die neue Liste
                api_fuer(d).firewall_setzen(d["firewall_id"], neu)
        except ApiError as ex:
            db.add_log(p["id"], f"✗ Firewall: neue Adresse der Automatik {ip} nicht eingetragen – {ex}")
            continue
        db.update_project_data(p["id"], frei_ips=neu)
        db.add_log(p["id"], f"Firewall: Adresse der Automatik hat sich geändert ({ips[0] if ips else '–'} → {ip}) – nachgezogen")


def waechter(intervall=60):
    """Kostendeckel und Ablaufdatum der Cloud-Server: Warnung bei 80 %, bei 100 % bzw. Ablauf löschen (nur das stoppt die Kosten)."""
    def loop():
        n = 0
        while True:
            try:
                if n % max(1, 3600 // intervall) == 0:
                    _zugaenge_pruefen()
                    _vorhanden_pruefen()
                    azure_guthaben.waechter_schritt()
                    proxmox.alle_einlesen()
                if n % max(1, 300 // intervall) == 0:
                    firewall_nachziehen()
                n += 1
                for p in db.projects():
                    d = p["data"]
                    if d.get("kind") != "server" or not d.get("cloud_id") or d.get("geloescht"):
                        continue
                    if d.get("offen_bis") and time.time() > d["offen_bis"]:   # „für alle öffnen“ ist abgelaufen
                        api_fuer(d).firewall_setzen(d["firewall_id"], d.get("frei_ips") or [])
                        db.update_project_data(p["id"], offen_bis=None)
                        db.add_log(p["id"], "Firewall: Stunde abgelaufen – wieder nur für die freigeschalteten Adressen")
                    k, deckel = kostenrechnung.bisher(d), float(d.get("deckel") or 0)
                    abgelaufen = d.get("ablauf") and time.strftime("%Y-%m-%d") > d["ablauf"]
                    if (deckel and k >= deckel) or abgelaufen:
                        server_loeschen(p["id"], "Ablaufdatum erreicht" if abgelaufen else f"Kostendeckel {deckel:.2f} € erreicht")
                    else:
                        _vorwarnen(p, d, k, deckel)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            time.sleep(intervall)
    threading.Thread(target=loop, daemon=True).start()


runner.STEP_FUNCS.update({
    "b_pruefen": step_pruefen,
    "b_dns_test": lambda c: _dns(c, "test"), "b_dns_prod": lambda c: _dns(c, "prod"), "b_dns_partner": lambda c: _dns(c, "partner"),
    "b_stack_test": lambda c: _stack(c, "test"), "b_stack_prod": lambda c: _stack(c, "prod"),
    "b_stack_partner": lambda c: _stack(c, "partner"), "partner_proxy": lambda c: runner._proxy(c, "partner"),
    "b_einr_test": lambda c: _einrichtung(c, "test"), "b_einr_prod": lambda c: _einrichtung(c, "prod"),
    "b_tunnel_test": lambda c: tunnel_pruefen(c, "test"), "b_tunnel_prod": lambda c: tunnel_pruefen(c, "prod"),
    "b_neustart_test": lambda c: _neustart(c, "test"), "b_neustart_prod": lambda c: _neustart(c, "prod"),
    "sv_anlegen": step_sv_anlegen, "sv_bereit": step_sv_bereit, "sv_eintragen": step_sv_eintragen,
})
