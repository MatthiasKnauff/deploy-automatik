"""Seiten für „Neues Büro“, „Server vorbereiten“, die Kostensperre und die Einstellungen Cloud & DNS."""
import base64
import re
import secrets
import time

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from . import azure, buero, cloud, db, runner
from .clients import ApiError, Portainer
from .main import _alle_ordner, _slugify, login_required

bp = Blueprint("buero", __name__)
PORT_AB = 8100


def _freier_port(srv):
    try:
        belegt = set(Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).used_ports(srv["endpoint_id"]))
    except Exception:  # noqa: BLE001
        belegt = set()
    for p in db.projects():
        for w in ("test", "prod"):
            e = p["data"].get(w) or {}
            if e.get("server_id") == srv["id"]:
                belegt.add(int(e.get("host_port") or 0))
    port = PORT_AB
    while port in belegt:
        port += 1
    return port


def testadresse(name, srv):
    """Testnutzung ohne eigene Domain: <name>.<öffentliche IP>.sslip.io zeigt von selbst auf den Server (mit SSL über
    Let's Encrypt). Ohne öffentliche IP: leer – dann nur http://<Server>:<Port> im eigenen Netz."""
    ip = (srv.get("public") or "").strip()
    return f"{name}.{ip.replace('.', '-')}.sslip.io" if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) else ""


def _ziel(srv, slug, port, domain, env):
    return {"server_id": srv["id"], "server_name": srv["name"], "host": srv["host"], "host_port": port, "domain": domain,
            "env": env, "poll": 5, "volume_name": "", "data_path": "", "stack_name": slug, "stack_type": "git"}


# ------------------------------------------------------------------ Neues Büro
@bp.route("/buero/neu", methods=["GET", "POST"])
@login_required
def buero_neu():
    servers = db.servers_waehlbar()
    if not servers or not db.get_setting("github_token"):
        flash("Bitte zuerst GitHub und einen Server einrichten (oder „Server vorbereiten“).", "fehler")
        return redirect(url_for("buero.server_neu") if db.get_setting("github_token") else url_for("zugaenge.zugaenge"))
    f = request.form
    if request.method == "POST":
        fehler = []
        name, kurz = f.get("name", "").strip(), f.get("kurzname", "").strip()
        slug = _slugify(f.get("slug") or ("bp-" + name))[:40]
        dom = re.sub(r"^https?://", "", f.get("domain", "").strip().lower()).rstrip("/")
        srv = db.server(int(f.get("server") or 0))
        admin, kw = f.get("admin_name", "").strip().lower(), f.get("admin_pw", "")
        if not name or not slug:
            fehler.append("Name des Büros angeben.")
        if not srv:
            fehler.append("Server wählen.")
        if dom and not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", dom):
            fehler.append("Adresse (Domain) ungültig, z. B. bauportal.buero.de.")
        if not dom and srv:   # Testnutzung ohne eigene Domain
            dom = testadresse(slug, srv)
        if not admin or len(kw) < 10:
            fehler.append("Erstes Konto: Anmeldename und Kennwort (mindestens 10 Zeichen).")
        if any(p["slug"] == slug for p in db.projects()):
            fehler.append(f"Den Namen {slug} gibt es schon.")
        tunnel = f.get("dateiserver") == "tunnel"
        wg, dsip = "", f.get("dateiserver_ip", "").strip()
        if tunnel:
            datei = request.files.get("wg")
            text = datei.read().decode("utf-8", "replace") if datei and datei.filename else ""
            wg, f_wg = _wg_pruefen(text, dsip)
            fehler += f_wg
        try:
            port = int(f.get("port") or 0) or (_freier_port(srv) if srv else 0)
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            fehler.append("Port ungültig.")
        if fehler:
            for x in fehler:
                flash(x, "fehler")
            return render_template("buero_neu.html", servers=servers, f=f, pw=kw or cloud.kennwort(20), alle_ordner=_alle_ordner())
        env = {"INSTANZ": slug, "DB_PASSWORT": secrets.token_urlsafe(24),
               "BAUPORTAL_URL": f"https://{dom}" if dom else f"http://{srv['host']}:{port}", "OFFICE_HOST": dom}
        if tunnel:
            env.update(WG_KONFIG=wg, DATEISERVER_IP=dsip)
        einmal = {"NOTFALL_ANMELDENAME": admin, "NOTFALL_KENNWORT": kw, "NOTFALL_VORLAEUFIG": "1",
                  "BUERO_NAME": name, "BUERO_KURZNAME": kurz, "BUERO_MUSTERPROJEKT": "1" if f.get("muster") == "1" else ""}
        if f.get("sich_freigabe", "").strip():
            einmal.update(SICHERUNG_FREIGABE=f["sich_freigabe"].strip(), SICHERUNG_BENUTZER=f.get("sich_benutzer", "").strip(),
                          SICHERUNG_KENNWORT=f.get("sich_kennwort", ""))
        o, n = buero.quelle().split("/", 1)
        data = {"kind": "buero", "name": name, "slug": slug, "owner": o, "quelle": n, "template": "buero", "private": False,
                "ordner": f.get("ordner", "").strip()[:60], "admin": admin, "dateiserver": "tunnel" if tunnel else "netz",
                "fritz_url": _fritz_url(f) if tunnel else "",
                "prod": _ziel(srv, slug, port, dom, env), "test": None,
                "clone_url": f"https://github.com/{o}/{n}.git", "repo_url": f"https://github.com/{o}/{n}"}
        geheim = {"prod": einmal, "start": kw}
        if f.get("test") == "1":
            tsrv = db.server(int(f.get("test_server") or srv["id"])) or srv
            tdom = re.sub(r"^https?://", "", f.get("test_domain", "").strip().lower()).rstrip("/")
            tport = _freier_port(tsrv) if tsrv["id"] != srv["id"] else max(port, _freier_port(tsrv)) + 1
            tenv = {**env, "INSTANZ": slug + "-test", "DB_PASSWORT": secrets.token_urlsafe(24),
                    "BAUPORTAL_URL": f"https://{tdom}" if tdom else "", "OFFICE_HOST": tdom}
            data["test"] = _ziel(tsrv, slug + "-test", tport, tdom, tenv)
            geheim["test"] = {k: v for k, v in einmal.items() if not k.startswith("SICHERUNG_")}   # Testserver legt nichts ab
        pdom = re.sub(r"^https?://", "", f.get("partner_domain", "").strip().lower()).rstrip("/") or testadresse(slug + "-partner", srv)
        if f.get("partner") == "1":
            pport = max(port, data["test"]["host_port"] if data["test"] and data["test"]["server_id"] == srv["id"] else 0, _freier_port(srv)) + 1
            data["partner"] = {**_ziel(srv, slug + "-partner", pport, pdom,
                                       {"INSTANZ": slug + "-partner", "DB_PASSWORT": secrets.token_urlsafe(24),
                                        "ADRESSE": f"https://{pdom}" if pdom else f"http://{srv['host']}:{pport}"}),
                               "volume_name": slug + "-partner", "ref": "refs/heads/deploy-prod", "compose_file": "partnerportal.yml"}
        pid = db.create_project(name, slug, data, buero.buero_schritte(bool(data["test"]), bool(data.get("partner")), tunnel))
        buero.geheim_setzen(pid, geheim)
        db.add_log(pid, f"Büro angelegt: {slug} auf {srv['name']} (Port {port}, {dom})")
        runner.start(pid)
        return redirect(url_for("project", pid=pid))
    return render_template("buero_neu.html", servers=servers, f=f, pw=cloud.kennwort(20), alle_ordner=_alle_ordner(),
                           ports={s["id"]: None for s in servers})


@bp.get("/api/freier-port")
@login_required
def freier_port():
    srv = db.server(int(request.args.get("server") or 0))
    return jsonify(port=_freier_port(srv) if srv else None, public=(srv or {}).get("public", ""))


@bp.post("/projekt/<int:pid>/gesehen")
@login_required
def gesehen(pid):
    g = buero.geheim(pid)
    g.pop("start", None)
    buero.geheim_setzen(pid, g)
    db.add_log(pid, "Startkennwort ausgeblendet (gesehen)")
    return redirect(url_for("project", pid=pid))


@bp.get("/projekt/<int:pid>/uebergabe")
@login_required
def uebergabe(pid):
    p = db.project(pid)
    if not p or p["data"].get("kind") != "buero":
        abort(404)
    return render_template("uebergabe.html", p=p, d=p["data"])


# ------------------------------------------------------------ Server vorbereiten
@bp.route("/server-vorbereiten", methods=["GET", "POST"])
@login_required
def server_neu():
    f = request.form
    tokens = {k: bool(db.get_setting(v[2])) for k, v in cloud.ANBIETER.items()}
    tokens["azure"] = bool(azure.konto().get("sub"))
    if request.method == "POST":
        art = f.get("anbieter", "eigen")
        name = _slugify(f.get("name", ""))[:40]
        fehler = []
        if not name:
            fehler.append("Namen für den Server angeben.")
        if art != "eigen" and not tokens.get(art):
            fehler.append("Für diesen Anbieter fehlt das Token (Zugänge).")
        ip = f.get("ip", "").strip()
        if art == "eigen" and not ip:
            fehler.append("IP-Adresse des Servers angeben.")
        try:
            deckel = float((f.get("deckel") or "0").replace(",", ".") or 0)
        except ValueError:
            deckel = -1
            fehler.append("Kostendeckel ungültig.")
        typ = None
        if art != "eigen" and tokens.get(art):
            try:
                typ = next((t for t in cloud.ANBIETER[art][0](db.get_setting(cloud.ANBIETER[art][2])).typen()
                            if f"{t['name']}|{t['ort']}" == f.get("typ")), None)
            except ApiError as ex:
                fehler.append(str(ex))
            if not typ:
                fehler.append("Größe und Standort wählen.")
        ablauf, x = _ablauf(f.get("ablauf")) if art != "eigen" else ("", "")
        if x:
            fehler.append(x)
        if fehler:
            for x in fehler:
                flash(x, "fehler")
            return render_template("server_neu.html", f=f, tokens=tokens)
        data = {"kind": "server", "name": f.get("name", "").strip() or name, "slug": "server-" + name, "owner": "",
                "anbieter": art, "ip": ip if art == "eigen" else "", "public": f.get("public", "").strip() or ip,
                "le_email": f.get("le_email", "").strip(), "deckel": deckel if art != "eigen" else 0,
                "ablauf": ablauf,
                "typ": typ["name"] if typ else "", "ort": typ["ort"] if typ else "", "stunde": typ["stunde"] if typ else 0,
                "monat": typ["monat"] if typ else 0, "template": "server", "ordner": "Server",
                "link": secrets.token_urlsafe(18) if art == "eigen" else "", "link_bis": time.time() + 86400}
        pid = db.create_project(data["name"], data["slug"], data, buero.SERVER_SCHRITTE)
        mail = data["le_email"] or "admin@bauportal.invalid"
        buero.geheim_setzen(pid, {"portainer_pw": cloud.kennwort(), "npm_email": mail, "npm_pw": cloud.kennwort()})
        db.add_log(pid, f"Server „{data['name']}“ wird vorbereitet ({cloud.ANBIETER[art][1] if art != 'eigen' else 'eigener Server'})")
        runner.start(pid)
        return redirect(url_for("project", pid=pid))
    return render_template("server_neu.html", f=f, tokens=tokens)


@bp.get("/api/cloud/typen")
@login_required
def cloud_typen():
    art = request.args.get("anbieter", "")
    if art not in cloud.ANBIETER or not db.get_setting(cloud.ANBIETER[art][2]):
        return jsonify(ok=False, error="Kein Zugang für diesen Anbieter (Zugänge)")
    try:
        return jsonify(ok=True, typen=cloud.ANBIETER[art][0](db.get_setting(cloud.ANBIETER[art][2])).typen())
    except ApiError as ex:
        return jsonify(ok=False, error=str(ex))


@bp.post("/api/azure/kontingent")
@login_required
def azure_kontingent():
    j = request.get_json(force=True)
    try:
        text = azure.Azure(azure.konto()).kontingent_anfragen(j["ort"], j["familie"], int(j["cpu"]))
        return jsonify(ok=True, text=text + " – Azure prüft meist in wenigen Minuten; danach „neu laden“.")
    except (ApiError, KeyError, ValueError) as ex:
        return jsonify(ok=False, text=str(ex))


@bp.get("/s/<token>/einrichten.sh")
def skript_link(token):
    """Einmal-Link für das Einrichtungsskript eines eigenen Servers (24 Stunden, einmal abrufbar, ohne Anmeldung)."""
    for p in db.projects():
        d = p["data"]
        if d.get("kind") == "server" and d.get("link") and secrets.compare_digest(d["link"], token):
            if time.time() > d.get("link_bis", 0):
                abort(410)
            db.update_project_data(p["id"], link="")
            db.add_log(p["id"], f"Einrichtungsskript abgerufen von {request.remote_addr}")
            g = buero.geheim(p["id"])
            return cloud.skript(g["portainer_pw"], g["npm_email"], g["npm_pw"]), 200, {"Content-Type": "text/x-shellscript"}
    abort(404)


@bp.post("/projekt/<int:pid>/neuer-link")
@login_required
def neuer_link(pid):
    db.update_project_data(pid, link=secrets.token_urlsafe(18), link_bis=time.time() + 86400)
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/server-loeschen")
@login_required
def cloud_loeschen(pid):
    p = db.project(pid)
    if not p or request.form.get("bestaetigung", "").strip() != p["data"].get("name"):
        flash("Zum Löschen den Namen des Servers eintippen.", "fehler")
        return redirect(url_for("project", pid=pid))
    sid = p["data"].get("server_id")
    if sid and db.server(sid):   # sichern und beim Anbieter löschen dauert Minuten – Stand auf der Seite, Fehler per Mail
        from . import sicherung
        if sicherung.laeuft(sid):
            flash("Auf diesem Server läuft gerade schon etwas – bitte warten.", "fehler")
        else:
            db.add_log(pid, "Löschen von Hand gestartet – erst sichern, dann beim Anbieter löschen")
            sicherung.im_hintergrund(sid, "löschen", buero.server_loeschen, pid, "von Hand", True)
            flash("Löschen läuft: erst sichern, dann beim Anbieter löschen (bei Azure bis zu 20 Minuten). "
                  "Der Stand steht im Protokoll unten; ein Fehler kommt zusätzlich per Mail.", "ok")
        return redirect(url_for("project", pid=pid))
    try:
        buero.server_loeschen(pid, "von Hand", True)
        flash("Cloud-Server gelöscht – es fallen keine Kosten mehr an.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/vorhanden")
@login_required
def cloud_vorhanden(pid):
    """Sofort beim Anbieter nachsehen, ob es den Cloud-Server noch gibt (sonst stündlich)."""
    d = (db.project(pid) or {}).get("data") or {}
    if d.get("cloud_id") and not d.get("geloescht"):
        ok, text = buero.vorhanden(pid)
        flash(f"Server {text}.", "ok" if ok else "fehler")
    return redirect(url_for("project", pid=pid))


def _ablauf(text):
    """„Spätestens löschen am“ → (Datum, Fehler). Ein Datum in der Vergangenheit hieße: sofort löschen – das ist nie gemeint
    (22.12.2026: 2025 statt 2027 getippt, der neue Server war nach Sekunden weg)."""
    text = (text or "").strip()
    if not text:
        return "", ""
    try:
        tag = time.strptime(text, "%Y-%m-%d")
    except ValueError:
        return "", "„Spätestens löschen am“ ist kein gültiges Datum."
    if time.strftime("%Y-%m-%d", tag) < time.strftime("%Y-%m-%d"):
        return "", f"„Spätestens löschen am“ ({time.strftime('%d.%m.%Y', tag)}) liegt in der Vergangenheit – dann würde der Server sofort gelöscht."
    return text, ""


@bp.post("/projekt/<int:pid>/kostensperre")
@login_required
def kostensperre(pid):
    f = request.form
    try:
        deckel = float((f.get("deckel") or "0").replace(",", ".") or 0)
    except ValueError:
        flash("Kostendeckel ungültig.", "fehler")
        return redirect(url_for("project", pid=pid))
    ablauf, fehler = _ablauf(f.get("ablauf"))
    if fehler:
        flash(fehler + " Nichts geändert.", "fehler")
        return redirect(url_for("project", pid=pid))
    db.update_project_data(pid, deckel=deckel, ablauf=ablauf, gewarnt=None)
    db.add_log(pid, f"Kostensperre: {deckel:.2f} €" + (f", spätestens {ablauf}" if ablauf else "") if deckel else "Kostensperre aus")
    return redirect(url_for("project", pid=pid))


# ------------------------------------------------------------------ Einstellungen
@bp.post("/einstellungen/cloud")
@login_required
def einstellungen_cloud():
    """Quelle der Büros (Repository des Bauportals) – die Zugänge selbst stehen auf der Seite „Zugänge“."""
    db.set_setting("buero_quelle", request.form.get("buero_quelle", "").strip() or buero.QUELLE)
    flash("Gespeichert.", "ok")
    return redirect(url_for("settings"))


# ------------------------------------------------------------- Assistent Cloud & DNS
@bp.get("/assistent/cloud")
@login_required
def assistent_cloud():
    da = {k: bool(db.get_setting(k)) for k in ("hcloud_token", "do_token", "cloudflare_token")}
    return render_template("assistent_cloud.html", da=da, quelle=buero.quelle())


@bp.post("/api/assistent/pruefen")
@login_required
def assistent_pruefen():
    """Token prüfen und – nur wenn es geht – verschlüsselt speichern. Leeres Token: das gespeicherte prüfen."""
    j = request.get_json(force=True)
    art, token = j.get("art"), (j.get("token") or "").strip()
    key = {"hetzner": "hcloud_token", "do": "do_token", "cloudflare": "cloudflare_token"}.get(art)
    if not key:
        return jsonify(ok=False, text="unbekannt")
    token = token or db.get_setting(key)
    if not token:
        return jsonify(ok=False, text="Bitte das Token einfügen.")
    try:
        teile = []
        if art in ("hetzner", "do"):
            typen = cloud.ANBIETER[art][0](token).typen()
            teile.append(f"{len({t['name'] for t in typen})} passende Servertypen in {len({t['ort'] for t in typen})} Standorten")
        if art in ("hetzner", "cloudflare"):
            api = cloud.Hetzner(token) if art == "hetzner" else cloud.Cloudflare(token)
            try:
                z = api.zonen()
                teile.append("DNS-Zonen: " + (", ".join(z[:6]) + (" …" if len(z) > 6 else "") if z else "keine"))
            except ApiError as ex:
                if art == "cloudflare":
                    raise
                teile.append(f"DNS-Zonen nicht lesbar ({ex})")
    except ApiError as ex:
        return jsonify(ok=False, text=str(ex))
    db.set_setting(key, token)
    return jsonify(ok=True, text="Verbunden · " + " · ".join(teile))


@bp.get("/api/assistent/images")
@login_required
def assistent_images():
    owner, name = buero.quelle().split("/", 1)
    from .clients import GitHub
    gh = GitHub(db.get_setting("github_token"))
    out = []
    for teil in buero.IMAGES:
        n = name + teil
        try:
            r = gh._req("GET", f"/users/{owner}/packages/container/{n}", ok=(200, 404))
            st = r.json().get("visibility") if r.status_code == 200 else "fehlt"
        except ApiError as ex:
            st = f"nicht lesbar ({ex})"
        out.append({"name": n, "stand": st, "link": f"https://github.com/users/{owner}/packages/container/{n}/settings"})
    return jsonify(images=out)


# ------------------------------------------------- Zugang zu Portainer / Proxy Manager (Firewall)
def client_ip():
    """Öffentliche Adresse des Browsers – hinter dem Proxy Manager aus X-Forwarded-For, sonst die Verbindung selbst."""
    import ipaddress
    for roh in [*(request.headers.get("X-Forwarded-For", "").split(",")), request.headers.get("X-Real-IP", ""), request.remote_addr or ""]:
        roh = roh.strip()
        try:
            if roh and ipaddress.ip_address(roh).is_global:
                return roh
        except ValueError:
            continue
    return ""


@bp.post("/projekt/<int:pid>/freischalten")
@login_required
def freischalten(pid):
    """Eine Adresse für Portainer (9443) und die Proxy-Manager-Verwaltung (81) in der Firewall des Cloud-Servers freischalten
    bzw. wieder entfernen (weg=…). Die Adresse der Automatik bleibt immer drin."""
    import ipaddress
    p = db.project(pid)
    d = p["data"] if p else {}
    if not d.get("firewall_id") or d.get("anbieter") not in ("hetzner", "azure"):
        flash("Für diesen Server gibt es keine Firewall der Automatik.", "fehler")
        return redirect(url_for("project", pid=pid))
    ips = list(dict.fromkeys(d.get("frei_ips") or []))
    eigene = cloud.eigene_ip()
    if eigene and eigene not in ips:
        ips.insert(0, eigene)
    weg, neu = request.form.get("weg", "").strip(), (request.form.get("ip") or "").strip()
    try:
        if neu:
            if not ipaddress.ip_address(neu).is_global:
                raise ValueError
            if neu not in ips:
                ips.append(neu)
    except ValueError:
        flash(f"„{neu}“ ist keine öffentliche IP-Adresse.", "fehler")
        return redirect(url_for("project", pid=pid))
    if weg and weg != eigene:
        ips = [x for x in ips if x != weg]
    try:
        buero.api_fuer(d).firewall_setzen(d["firewall_id"], ips)
    except ApiError as ex:
        flash(str(ex), "fehler")
        return redirect(url_for("project", pid=pid))
    db.update_project_data(pid, frei_ips=ips)
    db.add_log(pid, "Firewall: Portainer und Proxy-Manager-Verwaltung erreichbar von " + ", ".join(ips))
    flash(("Freigeschaltet: " + neu) if neu else ("Entfernt: " + weg), "ok")
    return redirect(url_for("project", pid=pid))


OFFEN_SEKUNDEN = 3600


@bp.post("/projekt/<int:pid>/offen")
@login_required
def offen_auf_zeit(pid):
    """Portainer und Proxy-Manager-Verwaltung für eine Stunde für alle öffnen (aktion=auf) bzw. sofort wieder schließen (aktion=zu)."""
    p = db.project(pid)
    d = p["data"] if p else {}
    if not d.get("firewall_id"):
        return redirect(url_for("project", pid=pid))
    auf = request.form.get("aktion") == "auf"
    try:
        buero.api_fuer(d).firewall_setzen(d["firewall_id"], [] if auf else (d.get("frei_ips") or []))
    except ApiError as ex:
        flash(str(ex), "fehler")
        return redirect(url_for("project", pid=pid))
    db.update_project_data(pid, offen_bis=time.time() + OFFEN_SEKUNDEN if auf else None)
    db.add_log(pid, "Firewall: Portainer und Proxy-Manager-Verwaltung für alle offen – für 1 Stunde" if auf
               else "Firewall: wieder nur für die freigeschalteten Adressen")
    return redirect(url_for("project", pid=pid))


def _fritz_url(f):
    """Adresse der FRITZ!Box, wie sie im Browser steht (z. B. https://xyz.myfritz.net:455/) – nur für Links in Anleitung und Meldungen."""
    u = f.get("fritz_url", "").strip()
    if u and not re.match(r"https?://", u):
        u = "https://" + u
    return u.split("#")[0].rstrip("/")


def _wg_pruefen(text, dsip):
    """WireGuard-Datei des Routers und IP des Dateiservers prüfen – (Datei als base64, Fehler)."""
    fehler = []
    if "[Interface]" not in text or "[Peer]" not in text or "Endpoint" not in text:
        fehler.append("WireGuard-Datei des Routers fehlt oder ist unvollständig (bei der FRITZ!Box: „Einzelnes Gerät verbinden“).")
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", dsip):
        fehler.append("IP-Adresse des Dateiservers im Büro angeben.")
    return base64.b64encode(text.encode()).decode(), fehler


@bp.post("/projekt/<int:pid>/dateiserver")
@login_required
def dateiserver(pid):
    """VPN-Tunnel eines bestehenden Büros einrichten, tauschen oder entfernen – setzt WG_KONFIG/DATEISERVER_IP und startet die Stacks neu."""
    p = db.project(pid)
    if not p or p["data"].get("kind") != "buero":
        return redirect("/")
    d, f = p["data"], request.form
    if runner.is_running(pid):
        flash("Die Einrichtung läuft gerade – bitte kurz warten.", "fehler")
        return redirect(url_for("project_edit", pid=pid))
    tunnel = f.get("dateiserver") == "tunnel"
    dsip = f.get("dateiserver_ip", "").strip()
    datei = request.files.get("wg")
    text = datei.read().decode("utf-8", "replace") if datei and datei.filename else ""
    wg = None
    if tunnel:
        if text or d.get("dateiserver") != "tunnel":
            wg, fehler = _wg_pruefen(text, dsip)
        else:   # bisherige Datei behalten, nur die IP prüfen
            fehler = [] if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", dsip) else ["IP-Adresse des Dateiservers im Büro angeben."]
        if fehler:
            for x in fehler:
                flash(x, "fehler")
            return redirect(url_for("project_edit", pid=pid))
    neu = {}
    for w in ("test", "prod"):
        if not d.get(w):
            continue
        e = dict(d[w])
        env = dict(e.get("env") or {})
        if tunnel:
            env.update(DATEISERVER_IP=dsip, **({"WG_KONFIG": wg} if wg else {}))
        else:
            env.pop("WG_KONFIG", None)
            env.pop("DATEISERVER_IP", None)
        e["env"] = env
        neu[w] = e
    db.update_project_data(pid, dateiserver="tunnel" if tunnel else "netz", fritz_url=_fritz_url(f) if tunnel else "", **neu)
    db.add_log(pid, f"Dateiserver: {'VPN-Tunnel zu ' + dsip if tunnel else 'im selben Netz (VPN-Tunnel entfernt)'}"
                    + (" – neue WireGuard-Datei" if wg else ""))
    if not tunnel:
        for st in db.steps(pid):
            if st["key"].startswith("b_tunnel_"):
                db.set_step(pid, st["key"], "übersprungen", "kein VPN-Tunnel mehr")
    db.steps_neu(pid, buero.dateiserver_schritte(db.project(pid)["data"], tunnel))
    runner.start(pid)
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/tunnel-pruefen")
@login_required
def tunnel_pruefen(pid):
    p = db.project(pid)
    if not p or p["data"].get("dateiserver") != "tunnel" or runner.is_running(pid):
        return redirect(url_for("project", pid=pid))
    db.steps_neu(pid, [(f"b_tunnel_{w}", f"{buero.LABEL[w]}: VPN-Tunnel zum Dateiserver prüfen") for w in ("test", "prod") if p["data"].get(w)])
    runner.start(pid)
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/entfernen")
@login_required
def server_entfernen(pid):
    """Server-Eintrag aus der Liste nehmen – nur, wenn beim Anbieter nichts mehr läuft (gelöscht, nie angelegt oder eigener Server).
    Räumt eine liegengebliebene Firewall und die von der Automatik eingetragenen Server/Proxy-Einträge mit weg."""
    p = db.project(pid)
    if not p or p["data"].get("kind") != "server":
        return redirect("/")
    d = p["data"]
    if d.get("cloud_id") and not d.get("geloescht"):
        flash("Der Cloud-Server läuft noch – erst „Server jetzt löschen“.", "fehler")
        return redirect(url_for("project", pid=pid))
    c = runner.Ctx(pid)
    if d.get("firewall_id") and not d.get("cloud_id") and d.get("anbieter") in ("hetzner", "azure"):
        try:
            buero.api_fuer(d).loeschen(None, d["firewall_id"])
        except ApiError as ex:
            flash(f"Firewall beim Anbieter nicht gelöscht: {ex}", "fehler")
            return redirect(url_for("project", pid=pid))
    buero.eintraege_weg(c)
    buero.geheim_setzen(pid, {})
    db.delete_project(pid)
    flash(f"„{p['name']}“ aus der Liste entfernt.", "ok")
    return redirect("/")
