"""Datenhaltung (SQLite im Volume /data) und Verschlüsselung der Zugangsdaten."""
import base64
import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

from cryptography.fernet import Fernet, InvalidToken

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "deploy-automatik.db")
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    api_key TEXT NOT NULL,
    endpoint_id INTEGER NOT NULL,
    host TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS proxies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    certificate TEXT NOT NULL DEFAULT 'new',
    le_email TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    data TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    project_id INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    key TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'offen',
    message TEXT NOT NULL DEFAULT '',
    updated REAL,
    PRIMARY KEY (project_id, key)
);
CREATE TABLE IF NOT EXISTS standorte (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    token_id TEXT NOT NULL DEFAULT '',
    token_secret TEXT NOT NULL DEFAULT '',
    verify_tls INTEGER NOT NULL DEFAULT 0,
    gaeste TEXT NOT NULL DEFAULT '[]',
    stand REAL,
    fehler TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    text TEXT NOT NULL
);
"""


@contextmanager
def connect():
    with _lock:
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    with connect() as c:
        c.executescript(SCHEMA)
        # ab 1.7: jeder Docker-Server hat seinen Proxy Manager
        if "npm_id" not in [r["name"] for r in c.execute("PRAGMA table_info(servers)")]:
            c.execute("ALTER TABLE servers ADD COLUMN npm_id INTEGER")
        # ab 1.14: öffentliche Adresse des Servers (Ziel der DNS-Einträge)
        if "public" not in [r["name"] for r in c.execute("PRAGMA table_info(servers)")]:
            c.execute("ALTER TABLE servers ADD COLUMN public TEXT NOT NULL DEFAULT ''")
        # ab 1.24: Standort (Proxmox) und Gast-Nummer je Docker-Server – Menü Hardware → Server → Instanzen
        spalten = [r["name"] for r in c.execute("PRAGMA table_info(servers)")]
        if "standort_id" not in spalten:
            c.execute("ALTER TABLE servers ADD COLUMN standort_id INTEGER")
        if "vmid" not in spalten:
            c.execute("ALTER TABLE servers ADD COLUMN vmid TEXT NOT NULL DEFAULT ''")
        # ab 1.24.5: Kommentar je Docker-Server, Proxy Manager und Standort (Stift in den Listen)
        for t in ("servers", "proxies", "standorte"):
            if "kommentar" not in [r["name"] for r in c.execute(f"PRAGMA table_info({t})")]:
                c.execute(f"ALTER TABLE {t} ADD COLUMN kommentar TEXT NOT NULL DEFAULT ''")
        # bisherigen einzelnen Proxy Manager (Einstellungen) als ersten Eintrag übernehmen
        if not c.execute("SELECT 1 FROM proxies LIMIT 1").fetchone():
            old = {r["key"]: r["value"] for r in c.execute(
                "SELECT key, value FROM settings WHERE key IN ('npm_url','npm_email','npm_password','npm_certificate','npm_le_email')")}
            if old.get("npm_url"):
                c.execute("INSERT INTO proxies(name,url,email,password,certificate,le_email) VALUES(?,?,?,?,?,?)",
                          ("Proxy Manager", old["npm_url"], old.get("npm_email", ""), old.get("npm_password", ""),
                           old.get("npm_certificate") or "new", old.get("npm_le_email", "")))


# ---------------------------------------------------------------- Schlüssel
def _fernet():
    secret = os.environ.get("SECRET_KEY", "").strip()
    if not secret:
        path = os.path.join(DATA_DIR, "secret.key")
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write(base64.urlsafe_b64encode(os.urandom(32)).decode())
            os.chmod(path, 0o600)
        with open(path) as f:
            secret = f.read().strip()
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key)


def encrypt(value):
    if not value:
        return ""
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value):
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


# ------------------------------------------------------------ Einstellungen
SECRET_SETTINGS = {"github_token", "npm_password", "std_user_password", "hcloud_token", "do_token", "cloudflare_token", "smtp_kennwort", "gdrive_client_secret", "gdrive_token", "sicherung_schluessel", "azure_konto"}


def _geheim(key):
    return key in SECRET_SETTINGS or key.startswith("geheim_")


def get_setting(key, default=""):
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return decrypt(row["value"]) if _geheim(key) else row["value"]


def set_setting(key, value):
    stored = encrypt(value) if _geheim(key) else value
    with connect() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, stored))


# ----------------------------------------------------------------- Server
def servers():
    with connect() as c:
        rows = c.execute("SELECT * FROM servers ORDER BY name").fetchall()
    return [_server(r) for r in rows]


def servers_waehlbar():
    """Docker-Server, auf die sich etwas ausrollen lässt: ohne Cloud-Server, die gelöscht oder pausiert sind."""
    weg = {p["data"].get("server_id") for p in projects()
           if p["data"].get("kind") == "server" and (p["data"].get("geloescht") or p["data"].get("pausiert"))}
    return [s for s in servers() if s["id"] not in weg]


def server(sid):
    with connect() as c:
        r = c.execute("SELECT * FROM servers WHERE id=?", (sid,)).fetchone()
    return _server(r) if r else None


def _server(r):
    d = dict(r)
    d["api_key"] = decrypt(d["api_key"])
    d["verify_tls"] = bool(d["verify_tls"])
    return d


def save_server(sid, name, url, api_key, endpoint_id, host, verify_tls, npm_id=None, public=""):
    with connect() as c:
        if sid:
            if api_key:
                c.execute("UPDATE servers SET name=?,url=?,api_key=?,endpoint_id=?,host=?,verify_tls=?,npm_id=?,public=? WHERE id=?",
                          (name, url, encrypt(api_key), endpoint_id, host, int(verify_tls), npm_id, public, sid))
            else:
                c.execute("UPDATE servers SET name=?,url=?,endpoint_id=?,host=?,verify_tls=?,npm_id=?,public=? WHERE id=?",
                          (name, url, endpoint_id, host, int(verify_tls), npm_id, public, sid))
            return sid
        cur = c.execute("INSERT INTO servers(name,url,api_key,endpoint_id,host,verify_tls,npm_id,public) VALUES(?,?,?,?,?,?,?,?)",
                        (name, url, encrypt(api_key), endpoint_id, host, int(verify_tls), npm_id, public))
        return cur.lastrowid


# ---------------------------------------------------------- Proxy Manager
def proxies():
    with connect() as c:
        return [_proxy(r) for r in c.execute("SELECT * FROM proxies ORDER BY id")]


def proxy(pid):
    with connect() as c:
        r = c.execute("SELECT * FROM proxies WHERE id=?", (pid,)).fetchone()
    return _proxy(r) if r else None


def _proxy(r):
    d = dict(r)
    d["password"] = decrypt(d["password"])
    return d


def proxy_for_server(srv):
    """Proxy Manager eines Docker-Servers – ohne Zuordnung der erste eingetragene."""
    if srv and srv.get("npm_id"):
        px = proxy(srv["npm_id"])
        if px:
            return px
    lst = proxies()
    return lst[0] if lst else None


def save_proxy(pid, name, url, email, password, certificate, le_email):
    with connect() as c:
        if pid:
            if password:
                c.execute("UPDATE proxies SET name=?,url=?,email=?,password=?,certificate=?,le_email=? WHERE id=?",
                          (name, url, email, encrypt(password), certificate, le_email, pid))
            else:
                c.execute("UPDATE proxies SET name=?,url=?,email=?,certificate=?,le_email=? WHERE id=?",
                          (name, url, email, certificate, le_email, pid))
            return pid
        return c.execute("INSERT INTO proxies(name,url,email,password,certificate,le_email) VALUES(?,?,?,?,?,?)",
                         (name, url, email, encrypt(password), certificate, le_email)).lastrowid


def delete_proxy(pid):
    with connect() as c:
        c.execute("DELETE FROM proxies WHERE id=?", (pid,))
        c.execute("UPDATE servers SET npm_id=NULL WHERE npm_id=?", (pid,))


def umbenennen(pid, name):
    """Projekt (Cloud-Server) umbenennen – mit seinem Docker-Server, seinem Proxy Manager („Proxy <Name>“) und den
    Servernamen, die Instanzen anderer Projekte sich gemerkt haben."""
    with connect() as c:
        r = c.execute("SELECT name, data FROM projects WHERE id=?", (pid,)).fetchone()
        alt, d = r["name"], json.loads(r["data"])
        c.execute("UPDATE projects SET name=? WHERE id=?", (name, pid))
        sid = d.get("server_id")
        if sid:
            c.execute("UPDATE servers SET name=? WHERE id=?", (name, sid))
            for q in c.execute("SELECT id, data FROM projects").fetchall():
                dq, neu = json.loads(q["data"]), False
                for w in ("test", "prod", "partner"):
                    e = dq.get(w)
                    if isinstance(e, dict) and e.get("server_id") == sid and e.get("server_name") != name:
                        e["server_name"], neu = name, True
                if neu:
                    c.execute("UPDATE projects SET data=? WHERE id=?", (json.dumps(dq), q["id"]))
        if d.get("proxy_id"):
            c.execute("UPDATE proxies SET name=? WHERE id=? AND name=?", (f"Proxy {name}", d["proxy_id"], f"Proxy {alt}"))
    return alt


def set_slug(pid, slug):
    with connect() as c:
        c.execute("UPDATE projects SET slug=? WHERE id=?", (slug, pid))


def kommentar_setzen(tabelle, rid, text):
    """Kommentar an einem Server, Proxy Manager oder Standort → alter Text."""
    assert tabelle in ("servers", "proxies", "standorte")
    with connect() as c:
        r = c.execute(f"SELECT kommentar FROM {tabelle} WHERE id=?", (rid,)).fetchone()
        if not r:
            return None
        c.execute(f"UPDATE {tabelle} SET kommentar=? WHERE id=?", (text, rid))
    return r["kommentar"]


def server_standort(sid, standort_id, vmid=""):
    with connect() as c:
        c.execute("UPDATE servers SET standort_id=?, vmid=? WHERE id=?", (standort_id, vmid or "", sid))


# --------------------------------------------------------- Standorte (Proxmox)
def standorte():
    with connect() as c:
        return [_standort(r) for r in c.execute("SELECT * FROM standorte ORDER BY name")]


def standort(sid):
    with connect() as c:
        r = c.execute("SELECT * FROM standorte WHERE id=?", (sid,)).fetchone()
    return _standort(r) if r else None


def _standort(r):
    d = dict(r)
    d["token_secret"] = decrypt(d["token_secret"])
    d["verify_tls"] = bool(d["verify_tls"])
    d["gaeste"] = json.loads(d["gaeste"] or "[]")
    return d


def save_standort(sid, name, url, token_id, token_secret, verify_tls):
    """Leeres Geheimnis beim Ändern = bisheriges behalten."""
    with connect() as c:
        if sid:
            c.execute("UPDATE standorte SET name=?,url=?,token_id=?,verify_tls=? WHERE id=?", (name, url, token_id, int(verify_tls), sid))
            if token_secret:
                c.execute("UPDATE standorte SET token_secret=? WHERE id=?", (encrypt(token_secret), sid))
            return sid
        return c.execute("INSERT INTO standorte(name,url,token_id,token_secret,verify_tls) VALUES(?,?,?,?,?)",
                         (name, url, token_id, encrypt(token_secret), int(verify_tls))).lastrowid


def standort_gaeste(sid, gaeste, fehler=""):
    with connect() as c:
        if fehler:
            c.execute("UPDATE standorte SET fehler=? WHERE id=?", (fehler, sid))
        else:
            c.execute("UPDATE standorte SET gaeste=?, stand=?, fehler='' WHERE id=?", (json.dumps(gaeste), time.time(), sid))


def delete_standort(sid):
    with connect() as c:
        c.execute("DELETE FROM standorte WHERE id=?", (sid,))
        c.execute("UPDATE servers SET standort_id=NULL, vmid='' WHERE standort_id=?", (sid,))


def delete_server(sid):
    with connect() as c:
        c.execute("DELETE FROM servers WHERE id=?", (sid,))


# ---------------------------------------------------------------- Projekte
def create_project(name, slug, data, steps):
    with connect() as c:
        cur = c.execute("INSERT INTO projects(name,slug,data,created) VALUES(?,?,?,?)",
                        (name, slug, json.dumps(data), time.time()))
        pid = cur.lastrowid
        for i, (key, title) in enumerate(steps):
            c.execute("INSERT INTO steps(project_id,idx,key,title,status,updated) VALUES(?,?,?,?, 'offen', ?)",
                      (pid, i, key, title, time.time()))
    return pid


def projects():
    with connect() as c:
        rows = c.execute("SELECT * FROM projects ORDER BY created DESC").fetchall()
    return [_project(r) for r in rows]


def project(pid):
    with connect() as c:
        r = c.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    return _project(r) if r else None


def _project(r):
    d = dict(r)
    d["data"] = json.loads(d["data"])
    return d


def update_project_data(pid, **changes):
    with connect() as c:
        r = c.execute("SELECT data FROM projects WHERE id=?", (pid,)).fetchone()
        data = json.loads(r["data"])
        data.update(changes)
        c.execute("UPDATE projects SET data=? WHERE id=?", (json.dumps(data), pid))
    return data


def delete_project(pid):
    with connect() as c:
        for t in ("projects", "steps", "log"):
            c.execute(f"DELETE FROM {t} WHERE {'id' if t == 'projects' else 'project_id'}=?", (pid,))


def steps(pid):
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM steps WHERE project_id=? ORDER BY idx", (pid,))]


def set_step(pid, key, status, message=""):
    with connect() as c:
        c.execute("UPDATE steps SET status=?, message=?, updated=? WHERE project_id=? AND key=?",
                  (status, message, time.time(), pid, key))


def steps_neu(pid, liste):
    """Schritte (key, title) in dieser Reihenfolge ans Ende stellen und auf „offen“ setzen (vorhandene wandern mit) –
    z. B. Dateiserver eines Büros nachträglich ändern."""
    with connect() as c:
        idx = c.execute("SELECT COALESCE(MAX(idx), -1) FROM steps WHERE project_id=?", (pid,)).fetchone()[0]
        for key, title in liste:
            idx += 1
            c.execute("DELETE FROM steps WHERE project_id=? AND key=?", (pid, key))
            c.execute("INSERT INTO steps(project_id,idx,key,title,status,updated) VALUES(?,?,?,?, 'offen', ?)",
                      (pid, idx, key, title, time.time()))


def add_log(pid, text):
    with connect() as c:
        c.execute("INSERT INTO log(project_id,ts,text) VALUES(?,?,?)", (pid, time.time(), text))


def logs(pid, limit=300):
    with connect() as c:
        rows = c.execute("SELECT * FROM log WHERE project_id=? ORDER BY id DESC LIMIT ?", (pid, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]
