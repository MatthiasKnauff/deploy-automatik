"""Menü links (10.12.2026, Mock „Menü links: Hardware → Server → Instanzen“, N1-A N2-B N3-A N4-A): Hardware je Standort
(Knauff, GK3 – Proxmox) und Cloud-Anbieter → Server → Instanzen (Test/Produktiv einer App), darunter „Apps & Büros“ (Projekte
mit beiden Instanzen) und „Konten“. Jede Ebene hat ihren Kasten „Zugänge“: Links immer, Kennwörter erst nach „anzeigen“ –
jedes Anzeigen steht im Protokoll. Das Menü liest nur die Datenbank (keine Abfrage nach außen beim Seitenaufruf)."""
import json
import time

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from . import buero, cloud, db, proxmox, runner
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
                                                           "fehler": p["id"] in fehler})
    for lst in out.values():
        lst.sort(key=lambda i: (i["name"].lower(), i["w"]))
    return out


def menue():
    """Baum fürs Menü – nur aus der Datenbank."""
    inst = instanzen()
    servers = db.servers()
    cloud_p = [p for p in db.projects() if p["data"].get("kind") == "server" and not p["data"].get("geloescht")]
    cloud_sids = {p["data"].get("server_id") for p in cloud_p}
    hw = []
    for s in db.standorte():
        srv = [x for x in servers if x.get("standort_id") == s["id"] and x["id"] not in cloud_sids]
        hw.append({"art": "standort", "id": s["id"], "name": s["name"], "fehler": bool(s["fehler"]),
                   "server": [{"id": x["id"], "name": x["name"], "vmid": x.get("vmid"), "inst": inst.get(x["id"], [])} for x in srv]})
    anbieter = {}
    for p in cloud_p:
        d = p["data"]
        anbieter.setdefault(d.get("anbieter", "?"), []).append({"pid": p["id"], "name": p["name"], "id": d.get("server_id"),
                                                                 "angehalten": bool(d.get("angehalten") or d.get("pausiert")),
                                                                 "inst": inst.get(d.get("server_id"), [])})
    for k, lst in anbieter.items():
        hw.append({"art": "cloud", "id": k, "name": cloud.ANBIETER.get(k, (None, k))[1], "server": lst})
    ohne = [{"id": x["id"], "name": x["name"], "inst": inst.get(x["id"], [])} for x in servers
            if not x.get("standort_id") and x["id"] not in cloud_sids]   # auch ohne Proxmox-Zugang: per Drag & Drop auf den Standort
    # wo jede Instanz liegt: Standort bzw. Cloud-Anbieter › Server
    wo = {x["id"]: ((db.standort(x["standort_id"]) or {}).get("name") if x.get("standort_id") else None, x["name"]) for x in servers}
    for p in cloud_p:
        sid = p["data"].get("server_id")
        if sid in wo:
            wo[sid] = (cloud.ANBIETER.get(p["data"].get("anbieter"), (None, "Cloud"))[1], p["name"])
    gruppen = {}
    for p in db.projects():
        d = p["data"]
        if d.get("kind") == "server":
            continue
        g = "Büros mit dem Bauportal" if d.get("kind") == "buero" else ((d.get("ordner") or "").strip() or "Ohne Ordner")
        orte = []
        for w in UMG:
            e = d.get(w)
            if isinstance(e, dict) and e.get("server_id"):
                st, sv = wo.get(e["server_id"], (None, "?"))
                orte.append({"w": w, "umg": UMG[w], "standort": st or "ohne Standort", "server": sv, "port": e.get("host_port"),
                             "sid": e["server_id"]})
        gruppen.setdefault(g, []).append({"pid": p["id"], "name": p["name"], "orte": orte})
    reihe = sorted(gruppen, key=lambda g: (g != "Büros mit dem Bauportal", g == "Ohne Ordner", g.lower()))
    return {"hw": hw, "ohne": ohne, "apps": [(g, sorted(gruppen[g], key=lambda x: x["name"].lower())) for g in reihe]}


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
    return render_template("instanz.html", p=p, d=d, e=e, w=w, umg=UMG[w], srv=srv, px=px, andere=andere, UMG=UMG,
                           std=bool(e.get("std_user") and runner.std_user()), std_name=(runner.std_user() or ("", ""))[0],
                           start=bool(d.get("kind") == "buero" and buero.geheim(pid).get("start")), log=db.logs(pid, 30))
