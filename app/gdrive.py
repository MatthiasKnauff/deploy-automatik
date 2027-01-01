"""Google Drive für die Sicherungen (08.12.2026): Anmeldung mit dem Google-Konto über den Geräte-Code (google.com/device) –
kein Token zum Einfügen. Recht nur „drive.file“: die Automatik sieht ausschließlich, was sie selbst angelegt hat.
Einmalig nötig: ein OAuth-Client vom Typ „Fernseher und Geräte mit begrenzter Eingabe“ in der Google Cloud Console
(Client-ID und Geheimnis unter Zugänge). Token und Geheimnis liegen verschlüsselt in der Datenbank (db.SECRET_SETTINGS)."""
import base64
import json
import time

import requests

from . import db
from .clients import ApiError

SCOPE = "https://www.googleapis.com/auth/drive.file openid email"
ORDNER = "Deploy-Automatik Sicherungen"
API = "https://www.googleapis.com/drive/v3"
FOLDER = "application/vnd.google-apps.folder"


def eingerichtet():
    return bool(db.get_setting("gdrive_client_id") and db.get_setting("gdrive_client_secret"))


def angemeldet():
    return bool(db.get_setting("gdrive_token"))


def _token():
    try:
        return json.loads(db.get_setting("gdrive_token") or "{}")
    except ValueError:
        return {}


def _post(url, data):
    try:
        r = requests.post(url, data=data, timeout=30)
    except requests.RequestException as e:
        raise ApiError(f"Google nicht erreichbar: {e}")
    return r


def anmelden_start():
    """Geräte-Code holen → {user_code, verification_url, interval, expires_in}; der device_code bleibt auf dem Server."""
    if not eingerichtet():
        raise ApiError("Erst Client-ID und Geheimnis der Google-App eintragen.")
    r = _post("https://oauth2.googleapis.com/device/code", {"client_id": db.get_setting("gdrive_client_id"), "scope": SCOPE})
    if r.status_code != 200:
        raise ApiError(f"Google: {r.status_code} {r.text[:200]}")
    j = r.json()
    db.set_setting("gdrive_geraet", json.dumps({"code": j["device_code"], "bis": time.time() + int(j.get("expires_in", 900))}))
    return {"code": j["user_code"], "url": j.get("verification_url") or j.get("verification_uri"), "abstand": int(j.get("interval", 5))}


def anmelden_warten():
    """Einmal nachfragen: 'ok' (angemeldet), 'warten', oder ApiError (abgelehnt/abgelaufen)."""
    try:
        g = json.loads(db.get_setting("gdrive_geraet") or "{}")
    except ValueError:
        g = {}
    if not g or time.time() > g.get("bis", 0):
        raise ApiError("Der Code ist abgelaufen – bitte neu anmelden.")
    r = _post("https://oauth2.googleapis.com/token", {"client_id": db.get_setting("gdrive_client_id"),
                                                      "client_secret": db.get_setting("gdrive_client_secret"),
                                                      "device_code": g["code"], "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code == 200:
        _speichern(j)
        db.set_setting("gdrive_geraet", "")
        ordner_wurzel()
        return "ok"
    if j.get("error") in ("authorization_pending", "slow_down"):
        return "warten"
    db.set_setting("gdrive_geraet", "")
    raise ApiError({"access_denied": "Bei Google abgelehnt.", "expired_token": "Der Code ist abgelaufen – bitte neu anmelden."}
                   .get(j.get("error"), f"Google: {j.get('error_description') or j.get('error') or r.status_code}"))


def _speichern(j, alt=None):
    t = dict(alt or {})
    t.update(access_token=j["access_token"], ablauf=time.time() + int(j.get("expires_in", 3600)) - 60)
    if j.get("refresh_token"):
        t["refresh_token"] = j["refresh_token"]
    if j.get("id_token"):
        try:
            teil = j["id_token"].split(".")[1]
            t["email"] = json.loads(base64.urlsafe_b64decode(teil + "=" * (-len(teil) % 4))).get("email", "")
        except (ValueError, IndexError):
            pass
    db.set_setting("gdrive_token", json.dumps(t))
    return t


def abmelden():
    t = _token()
    if t.get("refresh_token"):
        try:
            requests.post("https://oauth2.googleapis.com/revoke", data={"token": t["refresh_token"]}, timeout=15)
        except requests.RequestException:
            pass   # beim Abmelden zählt, dass die Automatik das Token nicht mehr hat
    db.set_setting("gdrive_token", "")


def email():
    return _token().get("email", "")


def token():
    """Gültiger Zugang (mit refresh_token) – erneuert, wenn abgelaufen."""
    t = _token()
    if not t.get("refresh_token"):
        raise ApiError("Google Drive ist nicht angemeldet (Zugänge → Google Drive).")
    if time.time() < t.get("ablauf", 0):
        return t
    r = _post("https://oauth2.googleapis.com/token", {"client_id": db.get_setting("gdrive_client_id"),
                                                      "client_secret": db.get_setting("gdrive_client_secret"),
                                                      "refresh_token": t["refresh_token"], "grant_type": "refresh_token"})
    if r.status_code != 200:
        raise ApiError(f"Google-Anmeldung abgelaufen oder widerrufen ({r.status_code}) – unter Zugänge neu anmelden.")
    return _speichern(r.json(), t)


def _req(method, path, **kw):
    try:
        r = requests.request(method, API + path, headers={"Authorization": "Bearer " + token()["access_token"]}, timeout=60, **kw)
    except requests.RequestException as e:
        raise ApiError(f"Google Drive nicht erreichbar: {e}")
    if r.status_code >= 300:
        raise ApiError(f"Google Drive: {r.status_code} {r.text[:200]}")
    return r


def _q(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


def ordner(name, oben):
    """Ordner suchen bzw. anlegen (nur eigene sind sichtbar) → id."""
    q = f"name = '{_q(name)}' and mimeType = '{FOLDER}' and trashed = false" + (f" and '{oben}' in parents" if oben else "")
    f = _req("GET", "/files", params={"q": q, "fields": "files(id)", "pageSize": 1}).json().get("files") or []
    if f:
        return f[0]["id"]
    body = {"name": name, "mimeType": FOLDER, **({"parents": [oben]} if oben else {})}
    return _req("POST", "/files", json=body, params={"fields": "id"}).json()["id"]


def ordner_wurzel():
    return ordner(ORDNER, None)


def ordner_server(sid, name):
    """Sicherungsordner eines Servers → id. Maßgeblich ist die Nummer „(#7)“, nicht der Name: nach dem Umbenennen des Servers
    wird der vorhandene Ordner mit umbenannt. Gibt es schon mehrere Ordner zur Nummer, kommen alle Sicherungen in einen
    (der leere alte Ordner bleibt liegen – darin könnten eigene Dateien sein, die die Automatik nicht sieht)."""
    wurzel, soll, ende = ordner_wurzel(), f"{name} (#{sid})", f"(#{sid})"
    j = _req("GET", "/files", params={"q": f"mimeType = '{FOLDER}' and trashed = false and '{wurzel}' in parents",
                                      "orderBy": "createdTime", "fields": "files(id,name)", "pageSize": 1000}).json()
    da = [f for f in j.get("files") or [] if f["name"].endswith(ende)]
    if not da:
        return ordner(soll, wurzel)
    ziel = next((f for f in da if f["name"] == soll), da[0])
    if ziel["name"] != soll:
        _req("PATCH", f"/files/{ziel['id']}", json={"name": soll})
    for alt in da:
        if alt["id"] != ziel["id"]:
            for f in dateien(alt["id"]):
                _req("PATCH", f"/files/{f['id']}", json={}, params={"addParents": ziel["id"], "removeParents": alt["id"]})
    return ziel["id"]


def dateien(ordner_id):
    j = _req("GET", "/files", params={"q": f"'{ordner_id}' in parents and trashed = false", "orderBy": "name desc",
                                      "fields": "files(id,name,size,createdTime)", "pageSize": 200}).json()
    return [{"id": f["id"], "name": f["name"], "groesse": int(f.get("size") or 0), "zeit": f.get("createdTime", "")} for f in j.get("files") or []]


def loeschen(datei_id):
    _req("DELETE", f"/files/{datei_id}")


def link_ordner():
    try:
        return f"https://drive.google.com/drive/folders/{ordner_wurzel()}"
    except ApiError:
        return "https://drive.google.com/"
