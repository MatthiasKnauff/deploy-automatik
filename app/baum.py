"""Menü links (10.12.2026, Mock „Menü links: Hardware → Server → Instanzen“, N1-A N2-B N3-A N4-A): Hardware je Standort
(Knauff, GK3 – Proxmox) und Cloud-Anbieter → Server → Instanzen (Test/Produktiv einer App), darunter „Apps & Büros“ (Projekte
mit beiden Instanzen) und „Konten“. Jede Ebene hat ihren Kasten „Zugänge“: Links immer, Kennwörter erst nach „anzeigen“ –
jedes Anzeigen steht im Protokoll. Das Menü liest nur die Datenbank (keine Abfrage nach außen beim Seitenaufruf)."""
import json
import time

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

import datetime as dt

from . import azure_guthaben, buero, cloud, db, kosten, proxmox, runner
from .clients import ApiError
from .main import login_required

bp = Blueprint("baum", __name__)
UMG = {"test": "Test", "prod": "Produktiv", "partner": "Partnerportal"}


# ------------------------------------------------------------------ Daten fürs Menü
def _fehler_pids():
    with db.connect() as c:
        return {r[0] for r in c.execute("SELECT DISTINCT project_id FROM steps WHERE status='fehler'")}


def instanzen():
    """Alle Instanzen: {server_id: [ {pid, w, name, port, domain, fehler} ]} – Test, Produktiv und Partnerportal der Projekte."""
    fehler, out = _fehler_pids(), {}
    for p in db.projects():
        d = p["data"]
        if d.get("kind") == "server":
            continue
        for w in UMG:
            e = d.get(w)
            if isinstance(e, dict) and e.get("server_id"):
                out.setdefault(e["server_id"], []).append({"pid": p["id"], "w": w, "name": p["name"], "umg": UMG[w],
                                                           "port": e.get("host_port"), "domain": e.get("domain") or "",
                                                           "fehler": p["id"] in fehler, "kommentar": e.get("kommentar") or "",
                                                           "app_kommentar": d.get("kommentar") or "", "sid": e["server_id"]})
    for lst in out.values():
        lst.sort(key=lambda i: (i["name"].lower(), i["w"]))
    return out


def _monat_bisher(d):
    """Kosten des Cloud-Servers im laufenden Monat (bisher, ohne Vorschau) – nur aus den gespeicherten Daten gerechnet."""
    heute = dt.date.today()
    return sum(x["betrag"] for x in kosten.verlauf(d) if not x["vorschau"] and (x["tag"].year, x["tag"].month) == (heute.year, heute.month))


def _tag(ts):
    return dt.datetime.fromtimestamp(float(ts)).strftime("%d.%m.%Y")


def _eur(x):
    return f"{x:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


MONATE = ["Jan.", "Feb.", "März", "Apr.", "Mai", "Juni", "Juli", "Aug.", "Sep.", "Okt.", "Nov.", "Dez."]


def _zeile(rid, eltern, ebene, name, href="", art="", ort="", dot="", typ="", **x):
    if ebene == 1 and "unter" not in x:
        x["unter"] = " · ".join(t for t in (art, ort) if t)
    return {"id": rid, "eltern": eltern, "ebene": ebene, "name": name, "href": href, "art": art, "ort": ort, "dot": dot,
            "typ": typ, **x}


def menue(pfad=""):
    """Baum fürs Menü als Zeilen einer Baumtabelle (wie die linke Seite im LV) – nur aus der Datenbank.
    Spalten: Name (eingerückt) · Art (Standort/LXC 103/VM/Cloud-Größe bzw. Umgebung) · Ort (Adresse bzw. Port) · Stand.
    Zwei Bäume: „Hardware & Cloud“ (Standort › Server › Instanz) und „Apps & Büros“ (Ordner › App › Instanz mit ihrer Kette)."""
    inst = instanzen()
    servers = db.servers()
    projekte = db.projects()
    # Zustand je Server: gelöscht = rot, pausiert/angehalten = gelb – mit Erklärung beim Darüberfahren (auch an den Instanzen)
    zust = {}
    for p in projekte:
        d = p["data"]
        if d.get("kind") != "server" or not d.get("server_id"):
            continue
        if d.get("geloescht"):
            zust[d["server_id"]] = ("weg", f"Cloud-Server {'beim Anbieter ' if d.get('geloescht_extern') else ''}gelöscht am "
                                           f"{_tag(d['geloescht'])} – was hier lief, ist nicht mehr erreichbar")
        elif d.get("pausiert"):
            zust[d["server_id"]] = ("halt", f"Pausiert seit {_tag(d['pausiert'])}: gesichert und beim Anbieter gelöscht – „Fortsetzen“ stellt ihn wieder her")
        elif d.get("angehalten"):
            zust[d["server_id"]] = ("halt", "Bei Azure angehalten – Festplatte und IP bleiben, die Apps laufen nicht; „Starten“ weckt ihn auf")
    vorhanden = {x["id"] for x in servers}
    # gelöschte Cloud-Server nur zeigen, solange noch eine Instanz auf sie zeigt
    cloud_p = [p for p in projekte if p["data"].get("kind") == "server"
               and (not p["data"].get("geloescht") or p["data"].get("server_id") in inst)]
    cloud_sids = {p["data"].get("server_id") for p in cloud_p}
    standorte = db.standorte()
    gast = {}
    for st in standorte:
        for g in st["gaeste"]:
            gast[(st["id"], g["vmid"])] = g
    hw, wo = [], {}

    def instanz_zeilen(eltern, sid, ebene):
        z, tip = zust.get(sid, ("", ""))
        for i in inst.get(sid, []):
            hw.append(_zeile(f"in:{i['pid']}:{i['w']}", eltern, ebene, i["name"], f"/instanz/{i['pid']}/{i['w']}", art=i["umg"],
                             ort=f":{i['port']}", dot="rot" if i["fehler"] or z == "weg" else ("gelb" if z else "gruen"), typ="instanz", umg=i["w"],
                             unter=i["kommentar"], z=z, tip=tip))

    for st in standorte:
        srv = [x for x in servers if x.get("standort_id") == st["id"] and x["id"] not in cloud_sids]
        hw.append(_zeile(f"st:{st['id']}", "", 0, st["name"], f"/standort/{st['id']}", art="Proxmox" if st["url"] else "Standort",
                         ort=f"{len(srv)} Server", dot="rot" if st["fehler"] else "", typ="standort", ablage=st["id"]))
        for x in srv:
            g = gast.get((st["id"], x.get("vmid")))
            hw.append(_zeile(f"sv:{x['id']}", f"st:{st['id']}", 1, x["name"], f"/host/{x['id']}",
                             art=f"{g['typ']} {g['vmid']}" if g else "Docker", ort=x["host"],
                             dot=("gruen" if not g or g["status"] == "running" else "grau"), typ="server", srv=x["id"],
                             kachel=("vm" if g and g["typ"] == "VM" else "lxc") if g else "docker"))
            instanz_zeilen(f"sv:{x['id']}", x["id"], 2)
            wo[x["id"]] = (st["name"], x["name"])
    anbieter = {}
    for p in cloud_p:
        anbieter.setdefault(p["data"].get("anbieter", "?"), []).append(p)
    mon = MONATE[dt.date.today().month - 1]
    for k, lst in anbieter.items():
        name = cloud.ANBIETER.get(k, (None, k))[1]
        je = {p["id"]: _monat_bisher(p["data"]) for p in lst}
        hw.append(_zeile(f"cl:{k}", "", 0, name, "", art="",
                         ort=f"{len(lst)} Server · {mon} bisher {_eur(sum(je.values()))}", typ="standort"))
        gh = azure_guthaben.stand() if k == "azure" else {}
        gh_txt = {"gedeckt": "Guthaben ok", "knapp": "Guthaben knapp", "aufgebraucht": "Guthaben aufgebraucht",
                  "keins": "kein Guthaben"}.get(gh.get("status"), "")
        for p in lst:
            d = p["data"]
            sid = d.get("server_id")
            unter = " · ".join(t for t in ((d.get("typ") or "").removeprefix("Standard_"), d.get("ip", ""), f"{mon} {_eur(je[p['id']])}", gh_txt) if t)
            z, tip = zust.get(sid, ("", ""))
            hw.append(_zeile(f"cs:{p['id']}", f"cl:{k}", 1, p["name"], f"/projekt/{p['id']}", art=d.get("typ", ""), ort=d.get("ip", ""), unter=unter,
                             dot={"weg": "rot", "halt": "gelb"}.get(z, "gruen"), typ="server", kachel="cloud", z=z, tip=tip))
            if sid:
                instanz_zeilen(f"cs:{p['id']}", sid, 2)
                wo[sid] = (name, p["name"])
    ohne = [x for x in servers if not x.get("standort_id") and x["id"] not in cloud_sids]
    if ohne:
        hw.append(_zeile("st:-", "", 0, "Ohne Standort", "", art="", ort=f"{len(ohne)} Server", typ="standort", ablage=""))
        for x in ohne:
            hw.append(_zeile(f"sv:{x['id']}", "st:-", 1, x["name"], f"/host/{x['id']}", art="Docker", ort=x["host"], dot="gruen",
                             typ="server", srv=x["id"], kachel="docker"))
            instanz_zeilen(f"sv:{x['id']}", x["id"], 2)
            wo[x["id"]] = ("", x["name"])

    gruppen = {}
    for p in projekte:
        d = p["data"]
        if d.get("kind") == "server":
            continue
        g = "Büros mit dem Bauportal" if d.get("kind") == "buero" else ((d.get("ordner") or "").strip() or "Ohne Ordner")
        gruppen.setdefault(g, []).append(p)
    apps = []
    fehler = _fehler_pids()
    for g in sorted(gruppen, key=lambda g: (g != "Büros mit dem Bauportal", g == "Ohne Ordner", g.lower())):
        n = len(gruppen[g])
        apps.append(_zeile(f"gr:{g}", "", 0, g, "", ort=f"{n} " + ("Büro" if g.startswith("Büros") else "App") + ("s" if n != 1 else ""), typ="gruppe"))
        for p in sorted(gruppen[g], key=lambda p: p["name"].lower()):
            d = p["data"]
            orte = [(w, d[w]) for w in UMG if isinstance(d.get(w), dict) and d[w].get("server_id")]
            apps.append(_zeile(f"ap:{p['id']}", f"gr:{g}", 1, p["name"], f"/projekt/{p['id']}",
                               art="Büro" if d.get("kind") == "buero" else "App", ort=f"{len(orte)} Instanz" + ("en" if len(orte) != 1 else ""),
                               dot="rot" if p["id"] in fehler else "gruen", typ="app", kachel="buero" if d.get("kind") == "buero" else "app",
                               unter=d.get("kommentar") or ("Büro" if d.get("kind") == "buero" else "App") + f" · {len(orte)} Instanz" + ("en" if len(orte) != 1 else "")))
            for w, e in orte:
                st, sv = wo.get(e["server_id"], ("?", "?"))
                z, tip = zust.get(e["server_id"]) or (("", "") if e["server_id"] in vorhanden else
                                                      ("weg", "Den Server dieser Instanz gibt es in der Automatik nicht mehr"))
                apps.append(_zeile(f"ai:{p['id']}:{w}", f"ap:{p['id']}", 2, f"{st} › {sv}" if st else sv, f"/instanz/{p['id']}/{w}", art=UMG[w], z=z, tip=tip,
                                   ort=f":{e.get('host_port')}", typ="instanz", umg=w, unter=e.get("kommentar") or ""))
    leer = [z for z in hw if z["typ"] == "server" and not any(y["eltern"] == z["id"] for y in hw)]
    if leer:
        apps.append(_zeile("gr:-leer", "", 0, "Server ohne App", "", ort=f"{len(leer)} Server", typ="gruppe"))
        for z in leer:
            ort = next((y["name"] for y in hw if y["id"] == z["eltern"]), "")
            apps.append({**z, "id": "l" + z["id"], "eltern": "gr:-leer", "srv": None, "unter": " · ".join(t for t in (ort, z.get("unter")) if t)})
    # offen: die Vorfahren der aktuellen Seite (der Rest wie zuletzt im Browser)
    alle = {z["id"]: z for z in hw + apps}
    hier = {z["id"] for z in hw + apps if z["href"] and z["href"] == pfad}
    offen = set()
    for h in hier:
        e = alle[h]["eltern"]
        while e:
            offen.add(e)
            e = alle[e]["eltern"] if e in alle else ""
    kinder = {z["eltern"] for z in hw + apps if z["eltern"]}
    for z in hw + apps:
        z["hier"], z["offen"], z["kinder"] = z["id"] in hier, z["id"] in offen, z["id"] in kinder
    return {"hw": hw, "apps": apps}


# ------------------------------------------------------------------ Kennwörter anzeigen (protokolliert)
def _anzeige_log(text):
    try:
        alt = json.loads(db.get_setting("anzeige_log") or "[]")
    except ValueError:
        alt = []
    db.set_setting("anzeige_log", json.dumps(([[time.time(), text]] + alt)[:300]))


@bp.post("/anzeigen")
@login_required
def anzeigen():
    """Ein Kennwort auf Klick – was: npm:<id> | srv:<pid>:portainer|npm | start:<pid> | std. Jedes Anzeigen wird protokolliert."""
    was = (request.get_json(silent=True) or {}).get("was", "")
    teile, wert, wo, pid = was.split(":"), "", "", None
    if teile[0] == "npm" and len(teile) == 2:
        px = db.proxy(int(teile[1]))
        wert, wo = (px or {}).get("password", ""), f"Proxy Manager {(px or {}).get('name', '')}"
    elif teile[0] == "srv" and len(teile) == 3:
        pid, g = int(teile[1]), buero.geheim(int(teile[1]))
        wert = g.get("portainer_pw" if teile[2] == "portainer" else "npm_pw", "")
        wo = "Portainer (admin)" if teile[2] == "portainer" else "Proxy Manager"
    elif teile[0] == "start" and len(teile) == 2:
        pid = int(teile[1])
        wert, wo = buero.geheim(pid).get("start", ""), "Startkennwort admin"
    elif teile[0] == "std":
        su = runner.std_user()
        wert, wo = (su[1] if su else ""), "Standard-Benutzer"
    if not wert:
        return jsonify(ok=False, text="Kein Kennwort hinterlegt.")
    text = f"🔑 Kennwort angezeigt: {wo} ({request.remote_addr})"
    _anzeige_log(text)
    if pid:
        db.add_log(pid, text)
    return jsonify(ok=True, wert=wert)


# ------------------------------------------------------------------ Standort (Proxmox)
@bp.route("/standort/neu", methods=["GET", "POST"])
@bp.route("/standort/<int:sid>", methods=["GET", "POST"])
@login_required
def standort(sid=None):
    s = db.standort(sid) if sid else None
    if sid and not s:
        return redirect("/")
    if request.method == "POST":
        f = request.form
        name = f.get("name", "").strip()
        url = f.get("url", "").strip().rstrip("/")
        if url and not url.startswith("http"):
            url = "https://" + url
        if not name:
            flash("Bitte einen Namen (z. B. Knauff, GK3).", "fehler")
            return render_template("standort.html", s=s or {}, f=f, server=[], frei=[])
        sid = db.save_standort(sid, name, url, f.get("token_id", "").strip(), f.get("token_secret", "").strip(), bool(f.get("verify_tls")))
        if url and f.get("token_id"):
            try:
                n = proxmox.einlesen(sid)
                flash(f"Gespeichert und eingelesen – {n} Docker-Server zugeordnet.", "ok")
            except ApiError as ex:
                flash(f"Gespeichert, aber Proxmox nicht gelesen: {ex}", "fehler")
        else:
            flash("Gespeichert.", "ok")
        return redirect(url_for("baum.standort", sid=sid))
    alle = db.servers()
    server = [x for x in alle if s and x.get("standort_id") == s["id"]]
    frei = [x for x in alle if not x.get("standort_id")]
    return render_template("standort.html", s=s or {}, f={}, server=server, frei=frei, inst=instanzen())


@bp.post("/standort/<int:sid>/einlesen")
@login_required
def standort_einlesen(sid):
    try:
        n = proxmox.einlesen(sid)
        flash(f"Eingelesen – {n} Docker-Server zugeordnet.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("baum.standort", sid=sid))


@bp.post("/standort/<int:sid>/zuordnen")
@login_required
def standort_zuordnen(sid):
    """Docker-Server von Hand zuordnen (oder lösen) – z. B. wenn die Adresse nicht passt."""
    srv = request.form.get("server", type=int)
    if srv:
        db.server_standort(srv, sid if request.form.get("weg") != "1" else None, request.form.get("vmid", ""))
    return redirect(url_for("baum.standort", sid=sid))


def _laut_proxmox(srv):
    """Standort, an dem Proxmox diesen Server (über seine Adresse) kennt – oder None."""
    for s in db.standorte():
        g = next((g for g in s["gaeste"] if srv["host"] in g["ips"]), None)
        if g:
            return s, g
    return None, None


@bp.post("/menue/zuordnen")
@login_required
def menue_zuordnen():
    """Drag & Drop im Menü: Server auf einen Standort (oder auf „Weitere Server“ = lösen). Widerspricht das dem, was Proxmox
    über die Adresse des Servers meldet, wird es nicht gemacht (Entscheidung 10.12.2026) – Proxmox ist die Quelle."""
    j = request.get_json(silent=True) or {}
    srv = db.server(int(j.get("server") or 0))
    ziel = int(j["standort"]) if j.get("standort") else None
    if not srv:
        return jsonify(ok=False, text="Server nicht gefunden.")
    if any(p["data"].get("kind") == "server" and p["data"].get("server_id") == srv["id"] for p in db.projects()):
        return jsonify(ok=False, text=f"{srv['name']} ist ein Cloud-Server – er steht immer bei seinem Anbieter.")
    laut, gast = _laut_proxmox(srv)
    if laut and laut["id"] != ziel:
        return jsonify(ok=False, text=f"Laut Proxmox läuft {srv['name']} ({srv['host']}) auf „{laut['name']}“ ({gast['typ']} {gast['vmid']}) – "
                                      "nicht verschoben. Stimmt die Adresse des Servers nicht, sie unter Konten → Docker-Server berichtigen.")
    db.server_standort(srv["id"], ziel, gast["vmid"] if gast else "")
    wohin = (db.standort(ziel) or {}).get("name") if ziel else "Weitere Server"
    return jsonify(ok=True, text=f"{srv['name']} steht jetzt unter {wohin}.")


@bp.post("/standort/<int:sid>/loeschen")
@login_required
def standort_loeschen(sid):
    if request.form.get("bestaetigung", "").strip() != (db.standort(sid) or {}).get("name"):
        flash("Zum Entfernen den Namen eintippen.", "fehler")
        return redirect(url_for("baum.standort", sid=sid))
    db.delete_standort(sid)
    flash("Standort entfernt – Server und Apps bleiben, sie stehen jetzt unter „Weitere Server“.", "ok")
    return redirect("/")


# ------------------------------------------------------------------ Kommentare (App und Instanz getrennt)
@bp.post("/kommentar")
@login_required
def kommentar():
    """{ziel, text}: app:<pid> · inst:<pid>:<umgebung> · srv:<id> · npm:<id> · st:<id> – gibt den alten Text fürs Rückgängig zurück."""
    j = request.get_json(force=True)
    ziel = str(j.get("ziel") or "").split(":")
    text = " ".join(str(j.get("text") or "").split())[:300]
    alt = None
    if ziel[0] in ("app", "inst") and len(ziel) >= 2 and ziel[1].isdigit():
        p = db.project(int(ziel[1]))
        w = ziel[2] if ziel[0] == "inst" and len(ziel) == 3 else ""
        if p and (not w or (w in UMG and isinstance(p["data"].get(w), dict))):
            d = p["data"]
            if w:
                alt = d[w].get("kommentar") or ""
                e = {**d[w], "kommentar": text}
                db.update_project_data(p["id"], **{w: e})
            else:
                alt = d.get("kommentar") or ""
                db.update_project_data(p["id"], kommentar=text)
    elif ziel[0] in ("srv", "npm", "st") and len(ziel) == 2 and ziel[1].isdigit():
        alt = db.kommentar_setzen({"srv": "servers", "npm": "proxies", "st": "standorte"}[ziel[0]], int(ziel[1]), text)
    if alt is None:
        return jsonify(ok=False, text="Nicht gefunden."), 404
    return jsonify(ok=True, alt=alt, text=text)


def orte():
    """Wo jeder Docker-Server steht: {server_id: „Knauff · LXC 103“ | „Microsoft Azure“ | „ohne Standort“} – nur aus der Datenbank."""
    st = {x["id"]: x for x in db.standorte()}
    cloud_sid = {p["data"].get("server_id"): cloud.ANBIETER.get(p["data"].get("anbieter"), (None, p["data"].get("anbieter")))[1]
                 for p in db.projects() if p["data"].get("kind") == "server" and not p["data"].get("geloescht")}
    out = {}
    for x in db.servers():
        if x["id"] in cloud_sid:
            out[x["id"]] = cloud_sid[x["id"]]
        elif x.get("standort_id") in st:
            s = st[x["standort_id"]]
            g = next((g for g in s["gaeste"] if g["vmid"] == x.get("vmid")), None)
            out[x["id"]] = s["name"] + (f" · {g['typ']} {g['vmid']}" if g else "")
        else:
            out[x["id"]] = "ohne Standort"
    return out


# ------------------------------------------------------------------ Server (Docker)
@bp.get("/host/<int:sid>")
@login_required
def host(sid):
    srv = db.server(sid)
    if not srv:
        return redirect("/")
    s = db.standort(srv["standort_id"]) if srv.get("standort_id") else None
    gast = next((g for g in (s or {}).get("gaeste", []) if g["vmid"] == srv.get("vmid")), None) if s else None
    cp = next((p for p in db.projects() if p["data"].get("kind") == "server" and p["data"].get("server_id") == sid), None)
    return render_template("host.html", srv=srv, s=s, gast=gast, cp=cp, px=db.proxy_for_server(srv), inst=instanzen().get(sid, []),
                           geheim=buero.geheim(cp["id"]) if cp else {})


# ------------------------------------------------------------------ Instanz
@bp.get("/instanz/<int:pid>/<w>")
@login_required
def instanz(pid, w):
    p = db.project(pid)
    if not p or w not in UMG or not isinstance(p["data"].get(w), dict):
        return redirect("/")
    d = p["data"]
    e = d[w]
    srv = db.server(e.get("server_id")) if e.get("server_id") else None
    px = db.proxy(d.get(f"{w}_proxy_npm")) if d.get(f"{w}_proxy_npm") else db.proxy_for_server(srv)
    andere = [x for x in UMG if x != w and isinstance(d.get(x), dict)]
    from .main import _letzter_build, _links, _repo   # dieselbe Freigabe und derselbe Build wie auf der Projektseite
    return render_template("instanz.html", p=p, d=d, e=e, w=w, umg=UMG[w], srv=srv, px=px, andere=andere, UMG=UMG,
                           links=_links(p), build=_letzter_build(*_repo(d)),
                           std=bool(e.get("std_user") and runner.std_user()), std_name=(runner.std_user() or ("", ""))[0],
                           start=bool(d.get("kind") == "buero" and buero.geheim(pid).get("start")), log=db.logs(pid, 30))
