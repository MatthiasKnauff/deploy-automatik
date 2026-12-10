"""Sicherung ganzer Server auf Google Drive (GO 08.12.2026, Mock „Sicherung auf Google Drive“ S1 A · S2 A · S3 A).

Gesichert werden alle Docker-Volumes eines Servers (Bauportal, Partnerportal, Portainer, Proxy Manager mit Zertifikaten) –
für jeden Server unter Zugänge, nicht nur die Cloud-Server. Die Arbeit macht ein Skript auf dem Server selbst (als Dienst
gestartet über einen kurzlebigen Hilfscontainer mit Rechten am Server), damit auch das Wiederherstellen Docker anhalten kann:
- sichern: Container anhalten (außer Portainer), alle Volumes packen, verschlüsselt (rclone crypt) hochladen, Container starten
- wiederherstellen: Sicherung holen, Docker anhalten, Volumes ersetzen (der vorige Stand bleibt bis zum Erfolg), Docker starten
- pausieren (nur Cloud): sichern, dann den Server beim Anbieter löschen – die IPv4 geht mit (S1 A)
- fortsetzen: neuen Server gleicher Art anlegen, letzte Sicherung zurück, Stacks neu ausrollen, IP/DNS/Proxy nachziehen
Nachts um 3:00 je Server, die letzten 7 nächtlichen bleiben (S2 A). Schlüssel und Google-Zugang liegen verschlüsselt hier."""
import base64
import datetime as dt
import json
import os
import re
import secrets
import threading
import time
import traceback

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import cloud, db, gdrive, melden, runner
from .clients import ApiError, Portainer

RCLONE = "rclone/rclone:1.68.2"
NAECHTE = 7          # so viele nächtliche Sicherungen bleiben
WARTEN = 4 * 3600    # länger darf eine Sicherung/Wiederherstellung nicht laufen
_laeuft = {}         # sid → Art („sichern“, „wiederherstellen“, „pausieren“, „fortsetzen“)
_sperre = threading.Lock()


# ------------------------------------------------------------------ Schlüssel und rclone
def schluessel():
    k = db.get_setting("sicherung_schluessel")
    if not k:
        k = secrets.token_urlsafe(32)
        db.set_setting("sicherung_schluessel", k)
    return k


def _obscure(text):
    """Wie „rclone obscure“: AES-256-CTR mit dem festen Schlüssel von rclone, IV vorn, base64url ohne Auffüllung."""
    key = bytes.fromhex("9c935b48730a554d6bfd7c63c886a92bd390198eb8128afbf4de162b8b95f638")
    iv = os.urandom(16)
    enc = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
    return base64.urlsafe_b64encode(iv + enc.update(text.encode()) + enc.finalize()).decode().rstrip("=")


def _rclone_env(ordner_id):
    t = gdrive.token()
    tok = {"access_token": t["access_token"], "token_type": "Bearer", "refresh_token": t["refresh_token"],
           "expiry": dt.datetime.fromtimestamp(t["ablauf"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"RCLONE_CONFIG_GD_TYPE": "drive", "RCLONE_CONFIG_GD_CLIENT_ID": db.get_setting("gdrive_client_id"),
            "RCLONE_CONFIG_GD_CLIENT_SECRET": db.get_setting("gdrive_client_secret"), "RCLONE_CONFIG_GD_SCOPE": "drive.file",
            "RCLONE_CONFIG_GD_TOKEN": json.dumps(tok), "RCLONE_CONFIG_GD_ROOT_FOLDER_ID": ordner_id,
            "RCLONE_CONFIG_GC_TYPE": "crypt", "RCLONE_CONFIG_GC_REMOTE": "gd:", "RCLONE_CONFIG_GC_FILENAME_ENCRYPTION": "off",
            "RCLONE_CONFIG_GC_DIRECTORY_NAME_ENCRYPTION": "false", "RCLONE_CONFIG_GC_PASSWORD": _obscure(schluessel())}


# ------------------------------------------------------------------ Skripte auf dem Server
_KOPF = """#!/bin/bash
# Deploy-Automatik: {was} – läuft als Dienst auf dem Server, Stand in {name}.status
set -u
D=/root/deploy-automatik; ST=$D/{name}.status; LOG=$D/{name}.log; ENV=$D/{name}.env
exec >>"$LOG" 2>&1
echo laeuft > "$ST"
umask 077
cat > "$ENV" <<'DA_ENV'
{env}
DA_ENV
aufraeumen() {{ rm -f "$ENV" "$D/{name}.sh" "$D/{name}.tar.gz"; }}
ROOT=$(docker info -f '{{{{.DockerRootDir}}}}')
"""

_SICHERN = """IDS=$(docker ps --format '{{{{.ID}}}} {{{{.Names}}}}' | awk '$2 != "portainer" && $2 !~ /^deploy-automatik/ {{print $1}}')
[ -n "$IDS" ] && docker stop -t 60 $IDS >/dev/null
tar -C "$ROOT" --warning=no-file-changed -cf - volumes | gzip -1 | docker run --rm -i --env-file "$ENV" {img} rcat "gc:{datei}"
CODES=("${{PIPESTATUS[@]}}")
[ -n "$IDS" ] && docker start $IDS >/dev/null
if [ "${{CODES[0]}}" -le 1 ] && [ "${{CODES[2]}}" -eq 0 ]; then
  G=$(docker run --rm --env-file "$ENV" {img} size --json "gc:{datei}" | sed -n 's/.*"bytes":\\([0-9]*\\).*/\\1/p')
  echo "ok ${{G:-0}}" > "$ST"
else
  echo "fehler Packen/Hochladen (tar ${{CODES[0]}}, rclone ${{CODES[2]}}) – Protokoll $LOG" > "$ST"
fi
aufraeumen
"""

_ZURUECK = """if ! docker run --rm --env-file "$ENV" -v "$D:/z" {img} copyto "gc:{datei}" "/z/{name}.tar.gz"; then
  echo "fehler Herunterladen – Protokoll $LOG" > "$ST"; aufraeumen; exit 1
fi
systemctl stop docker.socket docker
rm -rf "$ROOT/volumes.vorher"; mv "$ROOT/volumes" "$ROOT/volumes.vorher"; mkdir -p "$ROOT/volumes"
if tar -C "$ROOT" -xzpf "$D/{name}.tar.gz"; then
  rm -rf "$ROOT/volumes.vorher"; ERG="ok"
else
  rm -rf "$ROOT/volumes"; mv "$ROOT/volumes.vorher" "$ROOT/volumes"; ERG="fehler Entpacken – der vorige Stand ist wieder da"
fi
systemctl start docker
echo "$ERG" > "$ST"
aufraeumen
"""

_STARTER = """set -e
mkdir -p /host/root/deploy-automatik
echo "$SKRIPT" | base64 -d > /host/root/deploy-automatik/$NAME.sh
chmod 700 /host/root/deploy-automatik/$NAME.sh
rm -f /host/root/deploy-automatik/$NAME.status /host/root/deploy-automatik/$NAME.log
command -v nsenter >/dev/null || apk add --no-cache util-linux >/dev/null
nsenter -t 1 -m -u -n -i -p -- systemd-run --unit="da-$NAME" --collect /bin/bash /root/deploy-automatik/$NAME.sh
"""


def _skript(was, name, env, rumpf):
    env_text = "\n".join(f"{k}={v}" for k, v in env.items())
    return _KOPF.format(was=was, name=name, env=env_text) + rumpf


def _starten(pt, ep, name, skript):
    pt.run_helper(ep, f"deploy-automatik-{name}", _STARTER, ["/:/host"], env={"SKRIPT": base64.b64encode(skript.encode()).decode(),
                                                                              "NAME": name}, host=True)


def _stand(pt, ep, name):
    _, out = pt.run_helper(ep, "deploy-automatik-stand", f'cat /d/{name}.status 2>/dev/null; echo ---; tail -n 15 /d/{name}.log 2>/dev/null',
                           ["/root/deploy-automatik:/d"])
    st, _, log = out.partition("---")
    return st.strip(), log.strip()


def _warten(pts, ep, name, melde):
    """Bis das Skript „ok …“ oder „fehler …“ meldet. pts: Portainer-Zugänge, die nacheinander versucht werden (beim
    Wiederherstellen ist Docker zwischendurch aus, danach gilt vielleicht der Schlüssel aus der Sicherung)."""
    ende = time.time() + WARTEN
    while time.time() < ende:
        time.sleep(15)
        for pt in pts:
            try:
                st, log = _stand(pt, ep, name)
            except ApiError:
                continue
            if st.startswith("ok"):
                return st, pt
            if st.startswith("fehler"):
                raise ApiError(st[7:] + (f"\n{log[-600:]}" if log else ""))
            melde(log.splitlines()[-1] if log else "läuft …")
            break
    raise ApiError(f"Keine Rückmeldung nach {WARTEN // 3600} Stunden")


# ------------------------------------------------------------------ Stand je Server
def lauf(sid):
    try:
        return json.loads(db.get_setting(f"sicherung_lauf_{sid}") or "{}")
    except ValueError:
        return {}


def _lauf(sid, **kw):
    d = lauf(sid)
    d.update(kw, zeit=time.time())
    db.set_setting(f"sicherung_lauf_{sid}", json.dumps(d))


def laeuft(sid):
    return _laeuft.get(sid)


def _belegen(sid, art):
    with _sperre:
        if _laeuft.get(sid):
            raise ApiError(f"Auf diesem Server läuft schon: {_laeuft[sid]}")
        _laeuft[sid] = art


def _pt(srv):
    return Portainer(srv["url"], srv["api_key"], srv["verify_tls"])


def liste(sid):
    srv = db.server(sid)
    return gdrive.dateien(gdrive.ordner_server(sid, srv["name"])) if srv else []


# ------------------------------------------------------------------ sichern / wiederherstellen
def sichern(sid, anlass, pt=None):
    """Blockiert bis fertig → Größe in Bytes. ApiError, wenn es nicht geklappt hat (dann wird auch nichts gelöscht)."""
    srv = db.server(sid)
    pt = pt or _pt(srv)
    fid = gdrive.ordner_server(sid, srv["name"])
    name = f"sichern-{int(time.time())}"
    datei = f"{time.strftime('%Y-%m-%d_%H%M')}_{anlass}.tar.gz"
    _lauf(sid, art="sichern", text="Container anhalten, Volumes packen, hochladen …", fehler="")
    _starten(pt, srv["endpoint_id"], name, _skript("Sicherung", name, _rclone_env(fid), _SICHERN.format(img=RCLONE, datei=datei)))
    st, _ = _warten([pt], srv["endpoint_id"], name, lambda t: _lauf(sid, text=t))
    groesse = int((st.split() + ["0", "0"])[1] or 0)
    if groesse <= 0:
        raise ApiError("Die Sicherung ist leer angekommen – nichts gelöscht.")
    _lauf(sid, art="", text=f"Gesichert: {datei} ({groesse / 1e9:.2f} GB)", letzte=time.time())
    if anlass == "nachts":
        alt = [f for f in gdrive.dateien(fid) if "_nachts" in f["name"]][NAECHTE:]
        for f in alt:
            gdrive.loeschen(f["id"])
    return groesse


def wiederherstellen(sid, datei, pts=None, ep=None):
    """Die Sicherung „datei“ (Name in Drive, mit .bin) auf den Server sid zurückspielen. Blockiert bis fertig."""
    srv = db.server(sid)
    pts = pts or [_pt(srv)]
    ep = ep or srv["endpoint_id"]
    fid = gdrive.ordner_server(sid, srv["name"])
    name = f"zurueck-{int(time.time())}"
    _lauf(sid, art="wiederherstellen", text=f"{datei}: herunterladen, Docker anhalten, Volumes ersetzen …", fehler="")
    _starten(pts[0], ep, name, _skript("Wiederherstellung", name, _rclone_env(fid),
                                       _ZURUECK.format(img=RCLONE, datei=re.sub(r"\.bin$", "", datei), name=name)))
    _, pt = _warten(pts + [_pt(srv)], ep, name, lambda t: _lauf(sid, text=t))
    _lauf(sid, art="", text=f"Wiederhergestellt: {datei}")
    return pt


def im_hintergrund(sid, art, fn, *args):
    """sichern/wiederherstellen auf Knopfdruck: im Hintergrund, Stand auf der Seite, Fehler per Mail."""
    _belegen(sid, art)

    def go():
        try:
            fn(*args)
        except Exception as ex:  # noqa: BLE001 – jeder Fehler gehört auf die Seite und in die Mail
            traceback.print_exc()
            _lauf(sid, art="", fehler=str(ex), text="")
            melden.melden("zugang", f"{art.capitalize()} fehlgeschlagen", f"Server #{sid}: {ex}")
        finally:
            _laeuft.pop(sid, None)
    threading.Thread(target=go, daemon=True).start()


# ------------------------------------------------------------------ Cloud-Server pausieren / fortsetzen
def _ctx(pid):
    return runner.Ctx(pid)


def pausieren(pid):
    """Sichern, prüfen, dann beim Anbieter löschen (IPv4 geht mit). Der Eintrag unter Zugänge bleibt für das Fortsetzen."""
    from . import buero
    c = _ctx(pid)
    sid = c.p["server_id"]
    sichern(sid, "pause")
    buero._anbieter(c).loeschen(c.p["cloud_id"], c.p.get("firewall_id"))
    ab = (c.p.get("abschnitte") or []) + [[c.p["seit"], time.time()]]
    c.save(abschnitte=ab, seit=None, cloud_id=None, firewall_id=None, pausiert=time.time(), ip_vorher=c.p.get("ip"), ip=None)
    c.log("⏸ Pausiert: gesichert und beim Anbieter gelöscht – keine Serverkosten mehr")
    melden.melden("geloescht", f"Server „{c.p['name']}“ pausiert", "Gesichert auf Google Drive und beim Anbieter gelöscht. Fortsetzen in der Deploy-Automatik.")


def fortsetzen(pid):
    """Neuen Server gleicher Art anlegen, letzte Sicherung zurück, Stacks ausrollen, IP/DNS/Proxy nachziehen."""
    from . import buero
    c = _ctx(pid)
    sid, g = c.p["server_id"], buero.geheim(pid)
    srv = db.server(sid)
    datei = (liste(sid) or [None])[0]
    if not datei:
        raise ApiError("Keine Sicherung in Google Drive gefunden.")
    api = buero._anbieter(c)
    ips = [x for x in [cloud.eigene_ip()] if x]
    fw = api.firewall(f"{c.p['slug']}-firewall", ips, c.p["ort"])
    try:
        s = api.anlegen(c.p["slug"], c.p["typ"], c.p["ort"], cloud.skript(g["portainer_pw"], g["npm_email"], g["npm_pw"]), fw)
    except ApiError:
        if fw:
            api.loeschen(None, fw)
        raise
    c.save(cloud_id=s["id"], firewall_id=fw, seit=time.time(), frei_ips=ips)
    c.log(f"▶ Fortsetzen: neuer Server angelegt, Sicherung {datei['name']} wird zurückgespielt")
    def _ip():
        x = ((api.server(s["id"]) or {}).get("public_net") or {}).get("ipv4", {}).get("ip")
        if not x:
            raise ApiError("Der Anbieter vergibt noch keine IP-Adresse")
        return x
    ip = s["ip"] or cloud.warten_bis(_ip, 600)
    c.save(ip=ip)
    _lauf(sid, art="fortsetzen", text=f"Server {ip} richtet sich ein …", fehler="")
    neu_key, ep = cloud.warten_bis(lambda: cloud.portainer_schluessel(f"https://{ip}:9443", g["portainer_pw"]), 1800)
    url = f"https://{ip}:9443"
    alt_ip = c.p.get("ip_vorher") or srv["host"]
    db.save_server(sid, srv["name"], url, "", srv["endpoint_id"], ip, False, srv.get("npm_id"), public=ip)   # Schlüssel bleibt (leer = behalten)
    pt_neu, pt_alt = Portainer(url, neu_key, False), Portainer(url, db.server(sid)["api_key"], False)
    wiederherstellen(sid, datei["name"], [pt_neu, pt_alt], ep)
    if c.p.get("proxy_id") and db.proxy(c.p["proxy_id"]):
        x = db.proxy(c.p["proxy_id"])
        db.save_proxy(x["id"], x["name"], f"http://{ip}:81", x["email"], "", x["certificate"], x["le_email"])
    c.save(pausiert=None, ip_vorher=None)
    _nachziehen(sid, alt_ip, ip, c)
    c.log(f"▶ Fortgesetzt auf {ip}")


def neu_anlegen(pid, name, slug):
    """Azure kann VMs nicht umbenennen: sichern, alles beim Anbieter löschen (Ressourcengruppe mit VM, Platte, IP, Netz, Firewall),
    unter neuem Namen neu anlegen und die Sicherung zurückspielen – IP, DNS und Proxy zieht fortsetzen() nach."""
    c = _ctx(pid)
    if c.p.get("angehalten"):
        raise ApiError("Der Server ist bei Azure angehalten – erst starten, dann neu anlegen (gesichert wird der laufende Server).")
    if not c.p.get("pausiert"):
        pausieren(pid)
    alt = db.umbenennen(pid, name)
    db.update_project_data(pid, slug=slug)
    db.set_slug(pid, slug)
    c.log(f"Neu anlegen unter neuem Namen: „{alt}“ → „{name}“")
    fortsetzen(pid)


def anhalten(pid):
    """Azure: die VM anhalten (deallocate) – keine VM-Kosten mehr, Festplatte und feste IP bleiben (und kosten weiter)."""
    from . import buero
    c = _ctx(pid)
    buero._anbieter(c).anhalten(c.p["cloud_id"])
    c.save(angehalten=time.time(), halt=(c.p.get("halt") or []) + [[time.time(), None]])
    c.log("⏸ Bei Azure angehalten – die VM kostet nichts mehr, Festplatte und IP laufen weiter (ca. 15 € im Monat)")


def starten(pid):
    """Angehaltene Azure-VM wieder starten – gleiche Platte, gleiche IP; Docker startet die Container von selbst."""
    from . import buero
    c = _ctx(pid)
    buero._anbieter(c).starten(c.p["cloud_id"])
    halt = c.p.get("halt") or []
    if halt and not halt[-1][1]:
        halt[-1][1] = time.time()
    c.save(angehalten=None, halt=halt)
    c.log("▶ Bei Azure gestartet – gleiche IP, die Container starten von selbst")


def _nachziehen(sid, alt_ip, ip, c):
    """Nach dem Fortsetzen: Stacks der Projekte neu ausrollen, sslip-Adressen auf die neue IP, echte Domains im DNS."""
    alt_s, neu_s = alt_ip.replace(".", "-"), ip.replace(".", "-")
    for p in db.projects():
        d = p["data"]
        changes, neu = {}, {}
        for w in ("test", "prod", "partner"):
            e = d.get(w)
            if not e or e.get("server_id") != sid:
                continue
            e = dict(e)
            dom = e.get("domain") or ""
            if alt_s in dom:
                e["domain"] = dom.replace(alt_s, neu_s)
                e["env"] = {k: str(v).replace(alt_s, neu_s) for k, v in (e.get("env") or {}).items()}
            elif dom:
                text = cloud.dns_setzen(db.get_setting, dom, ip)
                db.add_log(p["id"], f"DNS {dom} → {ip}: {text or 'Zone bei keinem eingetragenen Anbieter – bitte selbst ändern'}")
            neu[w] = e
            changes[w] = {"domain": e.get("domain") != (d[w].get("domain")), "port": False, "env": True, "poll": False, "user": False}
        if changes:
            db.update_project_data(p["id"], **neu)
            db.add_log(p["id"], f"Server „{c.p['name']}“ fortgesetzt auf {ip} – Stack wird neu ausgerollt")
            runner.apply_settings(p["id"], changes, False)


# ------------------------------------------------------------------ nachts
def nachts_an(sid):
    return db.get_setting(f"sicherung_nachts_{sid}") != "aus"


def plan(intervall=60):
    def loop():
        while True:
            try:
                jetzt = dt.datetime.now()
                if jetzt.hour == 3 and gdrive.angemeldet():
                    heute = jetzt.strftime("%Y-%m-%d")
                    pausiert = {p["data"].get("server_id") for p in db.projects() if p["data"].get("pausiert") or p["data"].get("angehalten")}
                    for srv in db.servers():
                        if not nachts_an(srv["id"]) or srv["id"] in pausiert or db.get_setting(f"sicherung_tag_{srv['id']}") == heute:
                            continue
                        db.set_setting(f"sicherung_tag_{srv['id']}", heute)
                        try:
                            _belegen(srv["id"], "sichern")
                            sichern(srv["id"], "nachts")
                        except ApiError as ex:
                            _lauf(srv["id"], art="", fehler=str(ex), text="")
                            melden.melden("zugang", f"Nächtliche Sicherung von „{srv['name']}“ fehlgeschlagen", str(ex))
                        finally:
                            _laeuft.pop(srv["id"], None)
            except Exception:  # noqa: BLE001 – der Plan läuft weiter, der Fehler steht im Protokoll des Containers
                traceback.print_exc()
            time.sleep(intervall)
    threading.Thread(target=loop, daemon=True).start()
