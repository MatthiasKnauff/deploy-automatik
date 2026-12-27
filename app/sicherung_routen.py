"""Oberfläche der Sicherung (GO 08.12.2026): Google Drive unter Zugänge, Seite „Sicherung“ je Server, Pausieren/Fortsetzen."""
from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

import re

from . import azure, azure_guthaben, buero, db, gdrive, runner, sicherung
from .clients import ApiError
from .main import _slugify, login_required

bp = Blueprint("sicherung", __name__)


# ------------------------------------------------------------------ Google Drive (Zugänge)
@bp.post("/zugaenge/google")
@login_required
def google_app():
    f = request.form
    db.set_setting("gdrive_client_id", f.get("client_id", "").strip())
    if f.get("client_secret", "").strip():
        db.set_setting("gdrive_client_secret", f["client_secret"].strip())
    flash("Google-App gespeichert – jetzt „Mit Google anmelden“.", "ok")
    return redirect(url_for("zugaenge.zugaenge") + "#gdrive")


@bp.post("/zugaenge/google/anmelden")
@login_required
def google_anmelden():
    try:
        return jsonify(ok=True, **gdrive.anmelden_start())
    except ApiError as ex:
        return jsonify(ok=False, text=str(ex))


@bp.post("/zugaenge/google/warten")
@login_required
def google_warten():
    try:
        return jsonify(ok=True, stand=gdrive.anmelden_warten())
    except ApiError as ex:
        return jsonify(ok=False, text=str(ex))


@bp.post("/zugaenge/google/abmelden")
@login_required
def google_abmelden():
    gdrive.abmelden()
    flash("Bei Google abgemeldet. Die Sicherungen in Drive bleiben.", "ok")
    return redirect(url_for("zugaenge.zugaenge") + "#gdrive")


@bp.post("/zugaenge/google/schluessel")
@login_required
def schluessel():
    return jsonify(schluessel=sicherung.schluessel())


# ------------------------------------------------------------------ Seite „Sicherung“ je Server
@bp.get("/sicherung/<int:sid>")
@login_required
def seite(sid):
    srv = db.server(sid)
    if not srv:
        return redirect(url_for("zugaenge.zugaenge"))
    dateien, fehler = [], ""
    if gdrive.angemeldet():
        try:
            dateien = sicherung.liste(sid)
        except ApiError as ex:
            fehler = str(ex)
    sp = next((p for p in db.projects() if p["data"].get("kind") == "server" and p["data"].get("server_id") == sid), None)
    return render_template("sicherung.html", srv=srv, dateien=dateien, fehler=fehler, lauf=sicherung.lauf(sid),
                           laeuft=sicherung.laeuft(sid), nachts=sicherung.nachts_an(sid), google=gdrive.angemeldet(), sp=sp)


@bp.post("/sicherung/<int:sid>/jetzt")
@login_required
def jetzt(sid):
    try:
        sicherung.im_hintergrund(sid, "sichern", sicherung.sichern, sid, "knopf")
        flash("Sicherung läuft – die Container sind dafür kurz angehalten.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("sicherung.seite", sid=sid))


@bp.post("/sicherung/<int:sid>/nachts")
@login_required
def nachts(sid):
    db.set_setting(f"sicherung_nachts_{sid}", "" if request.form.get("an") == "1" else "aus")
    return redirect(url_for("sicherung.seite", sid=sid))


@bp.post("/sicherung/<int:sid>/zurueck")
@login_required
def zurueck(sid):
    srv = db.server(sid)
    if request.form.get("bestaetigung", "").strip() != srv["name"]:
        flash(f"Zum Wiederherstellen „{srv['name']}“ eintippen.", "fehler")
        return redirect(url_for("sicherung.seite", sid=sid))
    try:
        sicherung.im_hintergrund(sid, "wiederherstellen", sicherung.wiederherstellen, sid, request.form["datei"])
        flash("Wiederherstellung läuft – Docker ist dafür einige Minuten aus.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("sicherung.seite", sid=sid))


@bp.post("/projekt/<int:pid>/pausieren")
@login_required
def pausieren(pid):
    p = db.project(pid)
    d = p["data"]
    if request.form.get("bestaetigung", "").strip() != p["name"]:
        flash(f"Zum Pausieren „{p['name']}“ eintippen.", "fehler")
    elif not gdrive.angemeldet():
        flash("Erst Google Drive unter Zugänge anmelden – ohne Sicherung kein Pausieren.", "fehler")
    else:
        try:
            sicherung.im_hintergrund(d["server_id"], "pausieren", sicherung.pausieren, pid)
            flash("Wird gesichert und danach beim Anbieter gelöscht …", "ok")
        except ApiError as ex:
            flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/fortsetzen")
@login_required
def fortsetzen(pid):
    d = db.project(pid)["data"]
    try:
        sicherung.im_hintergrund(d["server_id"], "fortsetzen", sicherung.fortsetzen, pid)
        flash("Neuer Server wird angelegt, danach kommt die letzte Sicherung zurück (dauert einige Minuten).", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/anhalten")
@login_required
def anhalten(pid):
    p = db.project(pid)
    if request.form.get("bestaetigung", "").strip() != p["name"]:
        flash(f"Zum Anhalten „{p['name']}“ eintippen.", "fehler")
        return redirect(url_for("project", pid=pid))
    try:
        sicherung.anhalten(pid)
        flash("Bei Azure angehalten – die VM kostet nichts mehr. „Starten“ holt sie mit gleicher IP zurück.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


def _hostname(name):
    """Name → gültiger Hostname (Kleinbuchstaben, Ziffern, Bindestrich)."""
    t = name.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", t)).strip("-")[:40]


@bp.post("/projekt/<int:pid>/umbenennen")
@login_required
def umbenennen(pid):
    """Cloud-Server umbenennen: in der Automatik (Projekt, Docker-Server, Proxy Manager) und – wo es geht – beim Anbieter
    (Hetzner, DigitalOcean: als gültiger Hostname; Azure kann VMs nicht umbenennen)."""
    p = db.project(pid)
    name = " ".join(request.form.get("name", "").split())[:60]
    if p and name and p["data"].get("kind") != "server":
        return _app_umbenennen(p, name)
    if not p or not name:
        flash("Bitte einen Namen eintragen.", "fehler")
        return redirect(url_for("project", pid=pid))
    if any(x["name"] == name and x["id"] != pid for x in db.projects()):
        flash(f"„{name}“ gibt es schon.", "fehler")
        return redirect(url_for("project", pid=pid))
    d = p["data"]
    host = _hostname(name)
    beim = ""
    if d.get("cloud_id") and not d.get("geloescht"):
        try:
            beim = f" – bei {buero.cloud.ANBIETER[d['anbieter']][1]} heißt er jetzt „{host}“" \
                if buero.api_fuer(d).umbenennen(d["cloud_id"], host) else " – bei Azure bleibt der alte Name (Azure kann VMs nicht umbenennen)"
        except ApiError as ex:
            flash(f"Beim Anbieter nicht umbenannt: {ex} – in der Automatik heißt er trotzdem „{name}“.", "fehler")
    alt = db.umbenennen(pid, name)
    db.add_log(pid, f"Umbenannt: „{alt}“ → „{name}“{beim}")
    flash(f"Umbenannt in „{name}“{beim}.", "ok")
    return redirect(url_for("project", pid=pid))


def _app_umbenennen(p, name):
    """App umbenennen: der Name in der Automatik sofort; auf Wunsch auch Repository und Stacks (Kurzname) im Hintergrund."""
    pid, d = p["id"], p["data"]
    zurueck = redirect(url_for("project", pid=pid))
    ueberall, neu = request.form.get("ueberall") == "1", _slugify(request.form.get("kurz", "") or name)
    andere = [x for x in db.projects() if x["id"] != pid]
    fehler = ""
    if d.get("kind") == "self":
        fehler = "Die Deploy-Automatik kann sich nicht selbst umbenennen."
    elif name != p["name"] and any(x["name"] == name for x in andere):
        fehler = f"„{name}“ gibt es schon."
    elif ueberall and not buero.ueberall_umbenennbar(d):
        fehler = "Diese App lässt sich nur in der Automatik umbenennen."
    elif ueberall and not neu:
        fehler = "Bitte einen Kurznamen eintragen."
    elif ueberall and any(x["slug"] == neu for x in andere):
        fehler = f"Den Kurznamen „{neu}“ gibt es schon."
    elif runner.is_running(pid):
        fehler = "Für dieses Projekt läuft gerade etwas – bitte kurz warten."
    if fehler:
        flash(fehler, "fehler")
        return zurueck
    if name != p["name"]:
        db.umbenennen(pid, name)
        db.update_project_data(pid, name=name)
        db.add_log(pid, f"Umbenannt: „{p['name']}“ → „{name}“")
    if ueberall:
        if not runner.rename(pid, neu):
            flash("Für dieses Projekt läuft gerade etwas – bitte kurz warten.", "fehler")
    else:
        db.update_project_data(pid, umbenennen_fehler="")
        flash(f"Umbenannt in „{name}“." if name != p["name"] else "Nichts geändert.", "ok")
    return zurueck


@bp.post("/projekt/<int:pid>/neu-anlegen")
@login_required
def neu_anlegen(pid):
    """Azure: unter neuem Namen neu anlegen (sichern → alles löschen → neu anlegen → zurückspielen)."""
    p = db.project(pid)
    d = p["data"]
    name = " ".join(request.form.get("name", "").split())[:60]
    slug = _hostname(name)
    if request.form.get("bestaetigung", "").strip() != p["name"]:
        flash(f"Zum Neu-Anlegen „{p['name']}“ eintippen.", "fehler")
    elif not slug or name == p["name"]:
        flash("Bitte einen neuen Namen eintragen.", "fehler")
    elif any(x["id"] != pid and (x["name"] == name or x["slug"] == slug) for x in db.projects()):
        flash(f"„{name}“ gibt es schon.", "fehler")
    elif not gdrive.angemeldet():
        flash("Erst Google Drive unter Zugänge anmelden – ohne Sicherung wird nichts gelöscht.", "fehler")
    else:
        try:
            sicherung.im_hintergrund(d["server_id"], "neu anlegen", sicherung.neu_anlegen, pid, name, slug)
            flash(f"Wird gesichert, bei Azure gelöscht und als „{name}“ neu angelegt – das dauert eine Weile, der Stand steht hier.", "ok")
        except ApiError as ex:
            flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


@bp.post("/projekt/<int:pid>/starten")
@login_required
def starten(pid):
    try:
        sicherung.starten(pid)
        flash("Wird gestartet – Portainer und die Container sind in ein, zwei Minuten wieder da.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("project", pid=pid))


# ------------------------------------------------------------------ Microsoft Azure (Zugänge)
@bp.post("/zugaenge/azure/anmelden")
@login_required
def azure_anmelden():
    try:
        return jsonify(ok=True, **azure.anmelden_start())
    except ApiError as ex:
        return jsonify(ok=False, text=str(ex))


@bp.post("/zugaenge/azure/warten")
@login_required
def azure_warten():
    try:
        return jsonify(ok=True, stand=azure.anmelden_warten())
    except ApiError as ex:
        return jsonify(ok=False, text=str(ex))


@bp.post("/zugaenge/azure/abo")
@login_required
def azure_abo():
    try:
        azure.abo_setzen(request.form.get("sub", ""))
        flash("Abonnement gewählt – Compute und Network sind dafür registriert.", "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(url_for("zugaenge.zugaenge") + "#azure")


@bp.post("/zugaenge/azure/abmelden")
@login_required
def azure_abmelden():
    laufen = [p["name"] for p in db.projects() if p["data"].get("anbieter") == "azure" and p["data"].get("cloud_id")
              and not p["data"].get("geloescht")]
    if laufen and request.form.get("trotzdem") != "1":
        flash("Nicht abgemeldet – die Kostensperre braucht den Zugang für: " + ", ".join(laufen) + ". Zum Abmelden „trotzdem“ anhaken.", "fehler")
    else:
        azure.abmelden()
        flash("Bei Azure abgemeldet. Unter portal.azure.com laufen deine Server weiter, bis du sie dort löschst.", "ok")
    return redirect(url_for("zugaenge.zugaenge") + "#azure")


@bp.post("/zugaenge/azure/guthaben")
@login_required
def azure_guthaben_pruefen():
    try:
        r = azure_guthaben.pruefen()
        flash("Azure-Guthaben: " + azure_guthaben.text(r), "fehler" if r["status"] in ("knapp", "aufgebraucht", "keins") else "ok")
    except ApiError as ex:
        flash(str(ex), "fehler")
    return redirect(request.form.get("zurueck") or url_for("zugaenge.zugaenge") + "#azure")


@bp.post("/zugaenge/azure/zuschuss")
@login_required
def azure_zuschuss():
    f = request.form
    try:
        betrag = (f.get("betrag") or "").replace(".", "").replace(",", ".").strip() if "," in (f.get("betrag") or "") else (f.get("betrag") or "").strip()
        azure_guthaben.zuschuss_setzen(float(betrag) if betrag else 0, f.get("waehrung", "USD"), f.get("von", ""), f.get("bis", ""))
        if betrag:
            r = azure_guthaben.pruefen()
            flash("Zuschuss eingetragen – " + azure_guthaben.text(r), "ok")
        else:
            flash("Zuschuss-Eintrag entfernt.", "ok")
    except ValueError:
        flash("Betrag oder Datum ungültig.", "fehler")
    except ApiError as ex:
        flash(f"Eingetragen, aber nicht geprüft: {ex}", "fehler")
    return redirect(url_for("zugaenge.zugaenge") + "#azure")
