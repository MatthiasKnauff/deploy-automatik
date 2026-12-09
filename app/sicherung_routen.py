"""Oberfläche der Sicherung (GO 08.12.2026): Google Drive unter Zugänge, Seite „Sicherung“ je Server, Pausieren/Fortsetzen."""
from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from . import azure, azure_guthaben, db, gdrive, sicherung
from .clients import ApiError
from .main import login_required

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
