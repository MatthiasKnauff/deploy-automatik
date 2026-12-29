"""Deploy-Automatik – Weboberfläche."""
import os
import re
import secrets
import threading
import time
from functools import wraps

from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import db, runner
from . import kosten as kostenrechnung
from .clients import ApiError, GitHub, Portainer, ProxyManager, next_version
from .generator import TEMPLATES, read_zip
from .version import APP_VERSION

db.init()
app = Flask(__name__)
app.secret_key = db.get_setting("flask_secret") or secrets.token_hex(32)
db.set_setting("flask_secret", app.secret_key)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)

STATUS_ICON = {"offen": "○", "läuft": "◐", "erledigt": "✓", "übersprungen": "–", "wartet": "…", "fehler": "✗"}


@app.context_processor
def inject():
    return {"STATUS_ICON": STATUS_ICON, "TEMPLATES": {**TEMPLATES, "self": "Deploy-Automatik selbst", "vorhanden": "Vorhandene App (übernommen)", "buero": "Bauportal-Büro", "server": "Server"},
            "APP_VERSION": APP_VERSION}


# ------------------------------------------------------------------ Anmeldung
def _password_hash():
    env = os.environ.get("ADMIN_PASSWORD", "")
    if env:
        return generate_password_hash(env, method="pbkdf2:sha256")
    return db.get_setting("admin_password_hash")


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("ok"):
            return redirect(url_for("login", next=request.path))
        return f(*a, **kw)
    return wrapper


@app.route("/anmelden", methods=["GET", "POST"])
def login():
    env_pw = os.environ.get("ADMIN_PASSWORD", "")
    stored = db.get_setting("admin_password_hash")
    first_run = not env_pw and not stored
    if request.method == "POST":
        pw = request.form.get("password", "")
        if first_run:
            if len(pw) < 8 or pw != request.form.get("password2"):
                flash("Passwort: mindestens 8 Zeichen, beide Eingaben gleich.", "fehler")
                return render_template("login.html", first_run=True)
            db.set_setting("admin_password_hash", generate_password_hash(pw))
            ok = True
        else:
            ok = (env_pw and secrets.compare_digest(pw, env_pw)) or (stored and check_password_hash(stored, pw))
        if ok:
            session.permanent = True
            session["ok"] = True
            nxt = request.args.get("next", "/")
            return redirect(nxt if nxt.startswith("/") else "/")
        flash("Passwort falsch.", "fehler")
    return render_template("login.html", first_run=first_run)


@app.get("/abmelden")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ Übersicht
@app.get("/")
@login_required
def index():
    items = []
    for p in db.projects():
        st = db.steps(p["id"])
        items.append({**p, "steps": st, "state": _state(p["id"], st)})
    ready = bool(db.get_setting("github_token")) and len(db.servers()) > 0
    if ready and items:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as ex:
            builds = list(ex.map(lambda p: _letzter_build(*_repo(p["data"])) if _repo(p["data"]) else None, items))
        for p, b in zip(items, builds):
            p["build"] = b
    bueros = sorted([p for p in items if p["data"].get("kind") == "buero"], key=lambda x: x["name"].lower())
    server_p = sorted([p for p in items if p["data"].get("kind") == "server"], key=lambda x: x["name"].lower())
    for p in server_p:
        p["kosten"] = kostenrechnung.bisher(p["data"])
    items = [p for p in items if p["data"].get("kind") not in ("buero", "server")]
    groups = {}
    for p in sorted(items, key=lambda x: x["name"].lower()):
        groups.setdefault((p["data"].get("ordner") or "").strip(), []).append(p)
    ordner = sorted([k for k in groups if k], key=str.lower)
    return render_template("index.html", alle_monate=kostenrechnung.je_monat_alle(server_p), projects=items, ready=ready, groups=groups, ordner=ordner,
                           alle_ordner=_alle_ordner(), bueros=bueros, server_p=server_p)


_RUNS, _RUNS_LOCK = {}, threading.Lock()


def _repo(d):
    """Repository, dessen Pipeline ein Projekt baut – bei einem Büro das Bauportal (kein eigenes), bei einem Server keins."""
    if d.get("kind") == "server":
        return None
    return d["owner"], d.get("quelle") or d["slug"]


def _letzter_build(owner, slug):
    """Letzter Lauf der Pipeline (60 s zwischengespeichert) – für Liste und Projektseite."""
    key = (owner, slug)
    with _RUNS_LOCK:
        hit = _RUNS.get(key)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
    info = None
    try:
        runs = GitHub(db.get_setting("github_token")).runs(owner, slug, per_page=10)
        # mehrere Pipelines (z. B. Build und Windows-App): die, die beim letzten Push lief
        haupt = next((x["name"] for x in runs if x.get("event") == "push"), None)
        runs = [x for x in runs if x["name"] == haupt] or runs
        if runs:
            r = runs[0]
            ok = r["status"] == "completed" and r["conclusion"] == "success"
            info = {"status": "läuft" if r["status"] != "completed" else ("grün" if ok else "rot"),
                    "url": r["html_url"], "wann": r.get("updated_at") or r.get("created_at"),
                    "art": "Freigabe" if r.get("event") == "release" else "Push",
                    "titel": (r.get("display_title") or "")[:80], "sha": (r.get("head_sha") or "")[:7]}
    except Exception:  # noqa: BLE001
        info = None
    with _RUNS_LOCK:
        _RUNS[key] = (time.time(), info)
    return info


def _alle_ordner():
    return sorted({(p["data"].get("ordner") or "").strip() for p in db.projects()} - {""}, key=str.lower)


@app.post("/projekt/<int:pid>/ordner")
@login_required
def project_folder(pid):
    if not db.project(pid):
        return jsonify(ok=False), 404
    name = (request.form.get("ordner") or (request.get_json(silent=True) or {}).get("ordner") or "").strip()[:60]
    db.update_project_data(pid, ordner=name)
    if request.is_json:
        return jsonify(ok=True)
    return redirect(request.referrer or url_for("project", pid=pid))


@app.post("/ordner/umbenennen")
@login_required
def folder_rename():
    alt, neu = request.form.get("alt", "").strip(), request.form.get("neu", "").strip()[:60]
    if alt:
        for p in db.projects():
            if (p["data"].get("ordner") or "").strip() == alt:
                db.update_project_data(p["id"], ordner=neu)
    return redirect("/")


def _state(pid, steps):
    if runner.is_running(pid) or any(s["status"] == "läuft" for s in steps):
        return ("läuft", "Wird eingerichtet …")
    for s in steps:
        if s["status"] == "fehler":
            return ("fehler", f"Fehler: {s['title']}")
        if s["status"] == "wartet":
            return ("wartet", s["title"])
        if s["status"] == "offen":
            return ("offen", "Angehalten")
    return ("fertig", "eingerichtet")


# ------------------------------------------------------------- Neues Projekt
def _slugify(s):
    s = s.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60]


def _parse_poll(f, which, current=1):
    """Automatisches Abfragen: Haken + Minuten -> Minuten (0 = aus)."""
    if f.get(f"{which}_poll_on") != "1":
        return 0
    try:
        n = int(f.get(f"{which}_poll_min") or current or 1)
    except ValueError:
        raise ValueError("Minuten für das automatische Abfragen ungültig")
    if not 1 <= n <= 1440:
        raise ValueError("Minuten für das automatische Abfragen: 1 bis 1440")
    return n


def _parse_env(text, reserved=True):
    """reserved=False bei übernommenen Apps: deren Stack-Umgebung wird 1:1 gepflegt."""
    env = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Zeile „{line}“: erwartet NAME=Wert")
        k, v = line.split("=", 1)
        k = k.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            raise ValueError(f"„{k}“ ist kein gültiger Variablenname")
        if reserved and k in ("HOST_PORT", "APP_ENV", "APP_VERSION", "TZ"):
            raise ValueError(f"„{k}“ setzt die App selbst")
        env[k] = v.strip()
    return env


@app.route("/neu", methods=["GET", "POST"])
@login_required
def new_project():
    servers = db.servers_waehlbar()
    owner = db.get_setting("github_owner")
    if not servers or not db.get_setting("github_token"):
        flash("Bitte zuerst GitHub und mindestens einen Docker-Server einrichten.", "fehler")
        return redirect(url_for("zugaenge.zugaenge"))
    f = request.form
    if request.method == "POST":
        errors = []
        name = f.get("name", "").strip()
        slug = _slugify(f.get("slug") or name)
        if not name or not slug:
            errors.append("Name fehlt.")
        try:
            cport = int(f.get("container_port") or 0)
            assert 1 <= cport <= 65535
        except (ValueError, AssertionError):
            errors.append("Container-Port ungültig.")
            cport = 0
        envs = {"test": None}
        ohne_test = f.get("ohne_test") == "1"   # nur ein Produktivserver (z. B. App, die ein Gerät nur einmal ansprechen darf)
        for which, label in (("test", "Test"), ("prod", "Produktiv")):
            if which == "test" and ohne_test:
                continue
            try:
                hport = int(f.get(f"{which}_port") or 0)
                assert 1 <= hport <= 65535
            except (ValueError, AssertionError):
                errors.append(f"{label}: Port ungültig.")
                hport = 0
            sid = int(f.get(f"{which}_server") or 0)
            srv = db.server(sid)
            if not srv:
                errors.append(f"{label}: Server wählen.")
            domain = f.get(f"{which}_domain", "").strip().lower()
            domain = re.sub(r"^https?://", "", domain).rstrip("/")
            if domain and not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
                errors.append(f"{label}: Domain „{domain}“ ungültig.")
            try:
                env = _parse_env(f.get(f"{which}_env"))
            except ValueError as e:
                errors.append(f"{label}: {e}")
                env = {}
            try:
                poll = _parse_poll(f, which)
            except ValueError as e:
                errors.append(f"{label}: {e}")
                poll = 1
            envs[which] = {"server_id": sid, "server_name": srv["name"] if srv else "",
                           "host": srv["host"] if srv else "", "host_port": hport, "poll": poll,
                           "std_user": f.get("std_user") == "1" and bool(runner.std_user()),
                           "domain": domain, "env": env, "volume_name": f"{slug}-{which}",
                           "data_path": _volume_location(srv, f"{slug}-{which}") if srv else ""}
        if not ohne_test and f.get("test_server") and f.get("test_server") == f.get("prod_server") \
                and f.get("test_port") == f.get("prod_port"):
            errors.append("Test und Produktiv brauchen auf demselben Server verschiedene Ports.")
        volume = f.get("volume_path", "").strip()
        if volume and not volume.startswith("/"):
            errors.append("Datenordner im Container muss mit / beginnen.")
        if not volume:
            for e in [x for x in envs.values() if x]:
                e.update(volume_name="", data_path="")
        upload_path = ""
        eigene_compose = False
        if f.get("template") == "zip":
            up = request.files.get("upload")
            if not up or not up.filename:
                errors.append("Bitte die ZIP mit dem Programm auswählen.")
            elif not errors:
                os.makedirs(os.path.join(db.DATA_DIR, "uploads"), exist_ok=True)
                upload_path = os.path.join(db.DATA_DIR, "uploads", f"{int(time.time())}-{slug}.zip")
                up.save(upload_path)
                try:
                    zip_dateien, notes = read_zip(upload_path)
                    eigene_compose = "deploy/compose.template.yml" in zip_dateien
                except ValueError as e:
                    errors.append(str(e))
                    os.remove(upload_path)
        if errors:
            for e in errors:
                flash(e, "fehler")
            return render_template("new.html", servers=servers, owner=owner, f=f, std=runner.std_user(), alle_ordner=_alle_ordner())
        data = {
            "name": name, "slug": slug, "owner": owner, "description": f.get("description", "").strip(),
            "private": f.get("visibility") == "private", "template": f.get("template", "python"),
            "container_port": cport, "volume_path": volume, "test": envs["test"], "prod": envs["prod"],
            "upload": upload_path, "ordner": f.get("ordner", "").strip()[:60], "eigene_compose": eigene_compose,
        }
        pid = db.create_project(name, slug, data, [s for s in runner.STEPS if not (ohne_test and s[0].startswith("test_"))])
        db.add_log(pid, f"Projekt angelegt: {owner}/{slug}" + (" – ohne Testserver" if ohne_test else ""))
        if upload_path:
            db.add_log(pid, "ZIP: " + ", ".join(notes))
        runner.start(pid)
        return redirect(url_for("project", pid=pid))
    return render_template("new.html", servers=servers, owner=owner, f=f, std=runner.std_user(), alle_ordner=_alle_ordner())


# ------------------------------------------------------------------ Projekt
@app.get("/projekt/<int:pid>")
@login_required
def project(pid):
    p = db.project(pid)
    if not p:
        return redirect("/")
    steps = db.steps(pid)
    if p["data"].get("kind") == "server":
        return render_template("server_projekt.html", p=p, d=p["data"], steps=steps, log=db.logs(pid), anbieter_links=_zg_links(p["data"]), azure_gh=_zg_gh(p["data"]),
                               state=_state(pid, steps), kosten=kostenrechnung.bisher(p["data"]), kd=kostenrechnung.diagramm(p["data"]), kd_svg=kostenrechnung.svg(kostenrechnung.diagramm(p["data"])), geheim=buero.geheim(pid), now=time.time(),
                               ich_ip=_buero_client_ip())
    links = _links(p)
    return render_template("project.html", p=p, d=p["data"], steps=steps, log=db.logs(pid), alle_ordner=_alle_ordner(),
                           waehlbar=db.servers_waehlbar(), ueberall=buero.ueberall_umbenennbar(p["data"]),
                           build=_letzter_build(*_repo(p["data"])),
                           state=_state(pid, steps), links=links,
                           start=buero.geheim(pid).get("start") if p["data"].get("kind") == "buero" else None)


def _links(p):
    d = p["data"]
    repo = "https://github.com/%s/%s" % _repo(d)
    links = {"repo": repo, "actions": f"{repo}/actions"}
    for w in ("test", "prod", "partner"):
        e = d.get(w)
        if e:
            links[w] = f"https://{e['domain']}" if e.get("domain") else f"http://{e['host']}:{e['host_port']}"
            srv = db.server(e["server_id"])
            sid = d.get(f"{w}_stack_id")
            if srv and sid:
                name = e.get("stack_name") or ("deploy-automatik" if d.get("kind") == "self" else f"{d['slug']}-{w}")
                links[f"{w}_stack"] = (f"{srv['url'].rstrip('/')}/#!/{srv['endpoint_id']}/docker/stacks/{name}"
                                       f"?id={sid}&type=2&regular=true")
            px = db.proxy(d.get(f"{w}_proxy_npm")) if d.get(f"{w}_proxy_npm") else db.proxy_for_server(srv)
            if px and d.get(f"{w}_proxy_id"):
                links[f"{w}_proxy"] = f"{px['url'].rstrip('/')}/nginx/proxy"
                links[f"{w}_proxy_name"] = px["name"]
    if d.get("repo_url") or d.get("files_commit") or d.get("kind") == "buero":   # jedes Projekt mit eigenem Repository
        try:
            tag = GitHub(db.get_setting("github_token")).latest_version(*_repo(d))
        except Exception:  # noqa: BLE001
            tag = None
        links["current"] = tag
        links["next"] = next_version(tag)
        links["release"] = f"{repo}/releases/new?tag={links['next']}&target=main&title={links['next']}"
    return links


@app.post("/projekt/<int:pid>/weiter")
@login_required
def project_retry(pid):
    for s in db.steps(pid):
        if s["status"] in ("fehler", "wartet"):
            db.set_step(pid, s["key"], "offen", "")
            if s["key"] == "build":
                db.update_project_data(pid, build_wait_since=None)
    db.add_log(pid, "Fortsetzen angestoßen")
    runner.start(pid)
    return redirect(url_for("project", pid=pid))


@app.route("/projekt/<int:pid>/bearbeiten", methods=["GET", "POST"])
@login_required
def project_edit(pid):
    p = db.project(pid)
    if not p:
        return redirect("/")
    d = p["data"]
    is_self = d.get("kind") == "self"
    envs = [w for w in ("test", "prod") if d.get(w)]
    if request.method == "POST":
        f = request.form
        hosts = _proxy_hosts()[0] if any(d[w].get("adopted") for w in envs) else []
        if runner.is_running(pid):
            flash("Die Einrichtung läuft gerade – bitte kurz warten.", "fehler")
            return render_template("edit.html", p=p, d=d, envs=envs, is_self=is_self, f=f, std=runner.std_user(), hosts=hosts)
        errors, changes, new = [], {}, {}
        link = {}
        keys_before = set().union(*[set(d[w].get("env") or {}) for w in envs])
        for w in envs:
            label = "Test" if w == "test" else "Produktiv"
            e = dict(d[w])
            dom = re.sub(r"^https?://", "", f.get(f"{w}_domain", "").strip().lower()).rstrip("/")
            if dom and not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", dom):
                errors.append(f"{label}: Domain „{dom}“ ungültig.")
            port, env = e["host_port"], e.get("env") or {}
            if not is_self:
                try:
                    port = e["host_port"] if e.get("adopted") else int(f.get(f"{w}_port") or 0)
                    assert 1 <= port <= 65535
                except (ValueError, AssertionError):
                    errors.append(f"{label}: Port ungültig.")
                    port = e["host_port"]
                try:
                    env = _parse_env(f.get(f"{w}_env"), reserved=not e.get("adopted"))
                except ValueError as ex:
                    errors.append(f"{label}: {ex}")
            old_poll = int(e.get("poll", 1) or 0)
            try:
                poll = _parse_poll(f, w, old_poll or 1)
            except ValueError as ex:
                errors.append(f"{label}: {ex}")
                poll = old_poll
            if e.get("adopted") and not is_self:
                dom = e.get("domain") or ""   # übernommene App: Proxy-Host nur zuordnen, nie anlegen oder löschen
                wahl, bisher = f.get(f"{w}_proxy", ""), (f"{d.get(f'{w}_proxy_npm')}:{d.get(f'{w}_proxy_id')}" if d.get(f"{w}_proxy_id") else "")
                if wahl != bisher:
                    h = next((x for x in hosts if x["key"] == wahl), None) if wahl else None
                    if wahl and not h:
                        errors.append(f"{label}: Proxy-Host nicht gefunden.")
                    else:
                        link[w] = h
            su = f.get("std_user") == "1"
            ch = {"domain": dom != (e.get("domain") or ""), "port": port != int(e["host_port"]),
                  "env": env != (e.get("env") or {}), "poll": poll != old_poll, "user": su != bool(e.get("std_user"))}
            if ch["port"]:
                srv = db.server(e["server_id"])
                try:
                    used = Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).used_ports(srv["endpoint_id"])
                    owner = used.get(port)
                    if owner and owner not in {f"{n}-{w}" for n in [d["slug"], *(d.get("alte_namen") or [])]}:
                        errors.append(f"{label}: Port {port} auf {srv['name']} ist schon von „{owner}“ belegt.")
                except Exception as ex:  # noqa: BLE001
                    errors.append(f"{label}: Server nicht erreichbar ({ex}).")
            e.update(domain=dom, host_port=port, env=env, poll=poll, std_user=su)
            new[w] = e
            if any(ch.values()):
                changes[w] = ch
        if len(envs) == 2 and new["test"]["server_id"] == new["prod"]["server_id"] \
                and new["test"]["host_port"] == new["prod"]["host_port"]:
            errors.append("Test und Produktiv brauchen auf demselben Server verschiedene Ports.")
        if errors:
            for e in errors:
                flash(e, "fehler")
            return render_template("edit.html", p=p, d=d, envs=envs, is_self=is_self, f=f, std=runner.std_user(), hosts=hosts)
        private = (f.get("visibility") == "private") if f.get("visibility") else bool(d.get("private"))
        # privat und sonst nichts geändert: Zugangsdaten in Portainer noch einmal eintragen (falls es beim ersten Mal nicht ging)
        vis_changed = private != bool(d.get("private")) or (private and bool(f.get("visibility")) and not changes and not link)
        for w, h in link.items():
            label = "Test" if w == "test" else "Produktiv"
            new[w]["domain"] = h["domain"] if h else ""
            if h and h["ziel_port"]:
                new[w]["host_port"] = h["ziel_port"]
            db.update_project_data(pid, **{w: new[w], f"{w}_proxy_id": h["id"] if h else None,
                                          f"{w}_proxy_domain": h["domain"] if h else None, f"{w}_proxy_npm": h["npm_id"] if h else None})
            db.add_log(pid, f"{label}: Proxy-Host " + (f"{h['domain']} ({h['npm_name']}, → {h['ziel_host']}:{h['ziel_port']}) zugeordnet" if h else "nicht mehr zugeordnet (im Proxy Manager bleibt er)"))
        if link and not changes and not vis_changed:
            flash("Proxy-Host zugeordnet.", "ok")
            return redirect(url_for("project", pid=pid))
        if not changes and not vis_changed:
            flash("Nichts geändert.", "ok")
            return redirect(url_for("project", pid=pid))
        if vis_changed:
            db.add_log(pid, "Zugangsdaten für das private Repository werden neu eingetragen" if private and d.get("private")
                       else f"Repository wird {'privat' if private else 'öffentlich'} gestellt")
        keys_after = set().union(*[set(new[w].get("env") or {}) for w in envs])
        db.update_project_data(pid, **new)
        for w, ch in changes.items():
            label = "Test" if w == "test" else "Produktiv"
            was = [n for n, k in (("Domain", "domain"), ("Port", "port"), ("Umgebungsvariablen", "env"),
                                  ("automatisches Abfragen", "poll"), ("Standard-Benutzer", "user")) if ch[k]]
            db.add_log(pid, f"{label}: geändert – {', '.join(was)}")
        runner.apply_settings(pid, changes, keys_after != keys_before, private if vis_changed else None)
        return redirect(url_for("project", pid=pid))
    hosts, hfehler = _proxy_hosts() if any(d[w].get("adopted") for w in envs) else ([], [])
    for x in hfehler:
        flash(f"Proxy Manager {x}", "fehler")
    return render_template("edit.html", p=p, d=d, envs=envs, is_self=is_self, f={}, std=runner.std_user(), hosts=hosts)


@app.route("/projekt/<int:pid>/zugang", methods=["GET", "POST"])
@login_required
def project_access(pid):
    """Benutzer und Kennwort in der App setzen (vergessenes Kennwort) – über den Notfallzugang der App."""
    p = db.project(pid)
    if not p:
        return redirect("/")
    d = p["data"]
    envs = [w for w in ("test", "prod") if d.get(w) and d.get(f"{w}_stack_id")]
    if request.method == "POST":
        f = request.form
        wo = [w for w in envs if f.get(w)]
        name, kw = f.get("anmeldename", "").strip().lower(), f.get("kennwort", "")
        fehler = []
        if not wo:
            fehler.append("Bitte Test oder Produktiv wählen.")
        if len(kw) < 10:
            fehler.append("Das Kennwort braucht mindestens 10 Zeichen.")
        if kw != f.get("kennwort2", ""):
            fehler.append("Die beiden Kennwörter sind nicht gleich.")
        if name and not re.fullmatch(r"[a-z0-9._@-]{2,60}", name):
            fehler.append("Anmeldename: nur Buchstaben, Ziffern und . _ @ -")
        if not fehler and runner.is_running(pid):
            fehler.append("Die Deploy-Automatik arbeitet gerade an diesem Projekt – bitte kurz warten.")
        if fehler:
            for x in fehler:
                flash(x, "fehler")
            return render_template("access.html", p=p, d=d, envs=envs, name=name, wo=wo)
        runner.set_access(pid, wo, name, kw)
        flash("Läuft – die App startet kurz neu (etwa eine Minute). Das Ergebnis steht unten im Protokoll.", "ok")
        return redirect(url_for("project", pid=pid))
    return render_template("access.html", p=p, d=d, envs=envs, name="", wo=envs[:1])


def _env_text(env):
    return "\n".join(f"{k}={v}" for k, v in (env or {}).items())


app.jinja_env.filters["envtext"] = _env_text


@app.get("/api/stacks")
@login_required
def api_stacks():
    srv = db.server(int(request.args.get("server") or 0))
    if not srv:
        return jsonify(ok=False, error="Server fehlt")
    try:
        pt = Portainer(srv["url"], srv["api_key"], srv["verify_tls"])
        known = {(p["data"][w].get("server_id"), p["data"].get(f"{w}_stack_id")) for p in db.projects()
                 for w in ("test", "prod") if p["data"].get(w)}
        out = [{"id": st["Id"], "name": st["Name"], "git": (st.get("GitConfig") or {}).get("URL", ""),
                "schon": (srv["id"], st["Id"]) in known} for st in pt.stacks(srv["endpoint_id"])]
        return jsonify(ok=True, stacks=sorted(out, key=lambda x: x["name"]))
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=str(e))


def _hostnamen(srv):
    return {(srv.get("host") or "").lower(), (srv.get("name") or "").lower()} - {""}


def _proxy_hosts(warten=10):
    """Alle Proxy-Hosts aller eingetragenen Proxy Manager – zum Zuordnen bei übernommenen Apps. Alle gleichzeitig und höchstens
    `warten` Sekunden: ein Proxy Manager, der nicht antwortet (z. B. Cloud-Server mit Firewall), hielt die Seite
    „Einstellungen bearbeiten“ sonst je Server eine halbe Minute und länger auf (10.12.2026)."""
    from concurrent.futures import ThreadPoolExecutor, wait

    def holen(px):
        return [{"key": f"{px['id']}:{h['id']}", "npm_id": px["id"], "npm_name": px["name"], "id": h["id"],
                 "domain": h["domain_names"][0], "ziel_host": str(h.get("forward_host") or ""),
                 "ziel_port": int(h.get("forward_port") or 0)}
                for h in ProxyManager(px["url"], px["email"], px["password"])._req("GET", "/api/nginx/proxy-hosts").json()
                if h.get("domain_names")]
    pxs = db.proxies()
    out, fehler = [], []
    if not pxs:
        return out, fehler
    pool = ThreadPoolExecutor(max_workers=len(pxs))
    auftraege = {pool.submit(holen, px): px for px in pxs}
    fertig, offen = wait(auftraege, timeout=warten)
    pool.shutdown(wait=False, cancel_futures=True)
    for a in fertig:
        try:
            out += a.result()
        except Exception as ex:  # noqa: BLE001
            fehler.append(f"{auftraege[a]['name']}: {ex}")
    for a in offen:
        fehler.append(f"{auftraege[a]['name']}: antwortet nicht ({warten} s) – seine Proxy-Hosts fehlen in der Auswahl")
    return sorted(out, key=lambda h: h["domain"]), fehler


def _adopt_env(srv, stack_id):
    """Liest einen vorhandenen Portainer-Stack aus: Art, Zweig, Compose-Datei, Umgebung, Port, Abfrage, Proxy-Host."""
    pt = Portainer(srv["url"], srv["api_key"], srv["verify_tls"])
    st = pt.stack(stack_id)
    git = st.get("GitConfig") or {}
    ports = pt.stack_ports(srv["endpoint_id"], st["Name"])
    interval = ((st.get("AutoUpdate") or {}).get("Interval") or "")
    poll = int(interval[:-1]) if interval.endswith("m") and interval[:-1].isdigit() else \
        (int(interval[:-1]) * 60 if interval.endswith("h") and interval[:-1].isdigit() else 0)
    e = {"server_id": srv["id"], "server_name": srv["name"], "host": srv["host"],
         "host_port": ports[0] if ports else 0, "ports": ports, "domain": "", "poll": poll,
         "env": {x["name"]: x.get("value", "") for x in (st.get("Env") or [])},
         "volume_name": "", "data_path": "", "adopted": True, "stack_name": st["Name"],
         "stack_type": "git" if git.get("URL") else "file",
         "ref": git.get("ReferenceName", ""), "compose_file": git.get("ConfigFilePath") or st.get("EntryPoint") or "",
         "repo_url": git.get("URL", "")}
    proxy_id = proxy_npm = None
    if ports:
        for h in _proxy_hosts()[0]:
            if h["ziel_host"].lower() in _hostnamen(srv) and h["ziel_port"] in ports:
                e["domain"], proxy_id, proxy_npm = h["domain"], h["id"], h["npm_id"]
                e["host_port"] = h["ziel_port"]
                break
    return e, st["Id"], proxy_id, proxy_npm


@app.route("/uebernehmen", methods=["GET", "POST"])
@login_required
def adopt():
    servers = db.servers_waehlbar()
    owner = db.get_setting("github_owner")
    f = request.form
    if request.method == "POST":
        errors, data = [], {}
        name = f.get("name", "").strip()
        repo = f.get("repo", "").strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
        if "/" not in repo:
            repo = f"{owner}/{repo}" if repo else ""
        if not name or not repo:
            errors.append("Name und Repository angeben.")
        envs = [w for w in ("test", "prod") if f.get(f"{w}_stack")]
        if "prod" not in envs:
            errors.append("Bitte den Stack wählen, der produktiv läuft (Test ist freiwillig).")
        gh_repo = None
        if not errors:
            try:
                gh_repo = GitHub(db.get_setting("github_token")).repo(*repo.split("/", 1))
                if not gh_repo:
                    errors.append(f"Repository {repo} nicht gefunden.")
            except Exception as e:  # noqa: BLE001
                errors.append(f"GitHub: {e}")
        for w in envs:
            srv = db.server(int(f.get(f"{w}_server") or 0))
            if not srv:
                errors.append("Server wählen.")
                continue
            try:
                e, sid, proxy_id, proxy_npm = _adopt_env(srv, int(f.get(f"{w}_stack")))
                data[w] = e
                data[f"{w}_stack_id"] = sid
                if proxy_id:
                    data.update({f"{w}_proxy_id": proxy_id, f"{w}_proxy_domain": e["domain"], f"{w}_proxy_npm": proxy_npm})
            except Exception as ex:  # noqa: BLE001
                errors.append(f"{'Test' if w == 'test' else 'Produktiv'}: Stack nicht lesbar ({ex})")
        if errors:
            for e in errors:
                flash(e, "fehler")
            return render_template("adopt.html", servers=servers, owner=owner, f=f, alle_ordner=_alle_ordner())
        o, slug = gh_repo["full_name"].split("/", 1)
        data.update({"ordner": f.get("ordner", "").strip()[:60], "kind": "adopted", "name": name, "slug": slug, "owner": o, "description": gh_repo.get("description") or "",
                     "private": bool(gh_repo.get("private")), "template": "vorhanden", "container_port": None,
                     "volume_path": "", "test": data.get("test"), "prod": data.get("prod"), "repo_created": True,
                     "repo_url": gh_repo["html_url"], "clone_url": gh_repo["clone_url"], "files_commit": "vorhanden"})
        teile = [f"{'Test' if w == 'test' else 'Produktiv'}: {data[w]['stack_name']} auf {data[w]['server_name']}"
                 + (f" · {data[w]['domain']}" if data[w].get("domain") else "") for w in ("test", "prod") if data.get(w)]
        pid = db.create_project(name, slug, data, [("adopt", "Vorhandene App übernommen")])
        db.set_step(pid, "adopt", "erledigt", " · ".join(teile))
        db.add_log(pid, f"Vorhandene App übernommen: {o}/{slug} – " + " · ".join(teile))
        for w in ("test", "prod"):
            if data.get(w) and not data[w]["host_port"]:
                db.add_log(pid, f"Hinweis: für {data[w]['stack_name']} wurde kein veröffentlichter Port gefunden")
        return redirect(url_for("project", pid=pid))
    return render_template("adopt.html", servers=servers, owner=owner, f=f, alle_ordner=_alle_ordner())


@app.route("/projekt/<int:pid>/umziehen", methods=["GET", "POST"])
@login_required
def project_move(pid):
    p = db.project(pid)
    if not p:
        return redirect("/")
    d = p["data"]
    if d.get("kind") == "self":
        flash("Die Deploy-Automatik kann sich nicht selbst umziehen.", "fehler")
        return redirect(url_for("project", pid=pid))
    envs = [w for w in ("test", "prod") if d.get(w) and d.get(f"{w}_stack_id")]
    if request.method == "POST":
        f = request.form
        w = f.get("ziel")
        try:
            target, port = int(f.get("server") or 0), int(f.get("port") or 0)
            if w in envs and d[w].get("adopted"):
                port = int(d[w]["host_port"])  # steht in der Compose-Datei der App
            assert 1 <= port <= 65535
        except (ValueError, AssertionError):
            target, port = 0, 0
        errors = []
        if w not in envs:
            errors.append("Bitte Test oder Produktiv wählen.")
        elif not db.server(target) or target == d[w]["server_id"]:
            errors.append("Bitte einen anderen Server wählen.")
        if not port:
            errors.append("Port ungültig.")
        other = "prod" if w == "test" else "test"
        if not errors and d.get(other) and d[other]["server_id"] == target and int(d[other]["host_port"]) == port:
            errors.append("Auf diesem Server nutzt das andere Ziel schon diesen Port.")
        if errors:
            for e in errors:
                flash(e, "fehler")
            return render_template("move.html", p=p, d=d, envs=envs, servers=db.servers_waehlbar(), f=f)
        fehlt = runner.dns_vor_umzug(d, w, db.server(target))
        if fehlt and f.get("dns_ok") != f"{w}>{target}":  # vorher sagen, was am DNS zu ändern ist – und erst dann umziehen
            dns = {"domain": d[w]["domain"], "ziel": fehlt[0], "jetzt": fehlt[1], "ok": f"{w}>{target}"}
            return render_template("move.html", p=p, d=d, envs=envs, servers=db.servers_waehlbar(), f=f, dns=dns)
        if not runner.move(pid, w, target, port, f.get("aufraeumen") == "1", f.get("ohne_warten") != "1"):
            flash("Für dieses Projekt läuft gerade etwas – bitte kurz warten.", "fehler")
        return redirect(url_for("project", pid=pid))
    return render_template("move.html", p=p, d=d, envs=envs, servers=db.servers_waehlbar(), f={})


@app.post("/projekt/<int:pid>/stack-zuordnen")
@login_required
def project_stack_zuordnen(pid):
    """Portainer-Stack neu zuordnen, nachdem er in Portainer neu angelegt wurde (neue Nummer, der Link ging ins Leere)."""
    p, w = db.project(pid), request.form.get("ziel")
    if not p or w not in ("test", "prod") or not p["data"].get(w):
        return redirect("/")
    for art, text in runner.stack_zuordnen(pid, w):
        flash(text, art)
    return redirect(url_for("project", pid=pid))


@app.post("/projekt/<int:pid>/ziel-server")
@login_required
def project_ziel_server(pid):
    """Server eines Ziels wechseln, solange dort noch nichts angelegt ist (z. B. der gewählte Server ist inzwischen weg).
    Ist schon ein Stack da, geht das nur über „Umziehen“."""
    p = db.project(pid)
    f = request.form
    w = f.get("ziel")
    if not p or w not in ("test", "prod") or not p["data"].get(w):
        return redirect("/")
    d = p["data"]
    if d.get(f"{w}_stack_id"):
        flash("Dort läuft die App schon – bitte „Umziehen“ nehmen.", "fehler")
        return redirect(url_for("project", pid=pid))
    srv = next((s for s in db.servers_waehlbar() if s["id"] == int(f.get("server") or 0)), None)
    try:
        port = int(f.get("port") or d[w]["host_port"])
        assert 1 <= port <= 65535
    except (ValueError, AssertionError):
        port = 0
    other = "prod" if w == "test" else "test"
    if not srv or not port:
        flash("Bitte einen Server und einen gültigen Port wählen.", "fehler")
    elif d.get(other) and d[other]["server_id"] == srv["id"] and int(d[other]["host_port"]) == port:
        flash("Auf diesem Server nutzt das andere Ziel schon diesen Port.", "fehler")
    else:
        e = dict(d[w], server_id=srv["id"], server_name=srv["name"], host=srv["host"], host_port=port,
                 data_path=_volume_location(srv, d[w].get("volume_name") or f"{p['slug']}-{w}"))
        db.update_project_data(pid, **{w: e})
        db.add_log(pid, f"{'Test' if w == 'test' else 'Produktiv'}: Server gewechselt – {d[w].get('server_name') or '?'} → {srv['name']}, Port {port}")
        flash(f"Server gewechselt auf {srv['name']} – jetzt „Erneut versuchen“.", "ok")
    return redirect(url_for("project", pid=pid))


PURGE_PARTS = [
    ("stacks", "Portainer-Stacks und Container (Test und Produktiv)"),
    ("volumes", "Volumes mit den Daten der App"),
    ("images", "Images auf den Docker-Servern"),
    ("proxy", "Proxy-Hosts im Proxy Manager, samt eigenem Zertifikat"),
    ("packages", "Images auf GitHub (ghcr.io)"),
    ("repo", "GitHub-Repository mit dem Programmcode"),
]


@app.route("/projekt/<int:pid>/loeschen", methods=["GET", "POST"])
@login_required
def project_delete(pid):
    p = db.project(pid)
    if not p:
        return redirect("/")
    is_self = p["data"].get("kind") == "self"
    if request.method == "POST":
        if runner.is_running(pid):
            flash("Die Einrichtung läuft gerade – bitte kurz warten.", "fehler")
            return redirect(url_for("project_delete", pid=pid))
        nur_liste = is_self or request.form.get("aktion") == "liste"
        was = set() if nur_liste else {k for k, _ in PURGE_PARTS if request.form.get(k)}
        if was and request.form.get("bestaetigung", "").strip() != p["slug"]:
            flash(f"Zum Löschen bitte „{p['slug']}“ eintippen.", "fehler")
            return redirect(url_for("project_delete", pid=pid))
        if was:
            ok, lines = runner.purge(pid, was)
            if not ok:
                for st, text in lines:
                    flash(text, st)
                flash("Nicht alles ließ sich löschen – das Projekt bleibt in der Liste, damit du es erneut versuchen kannst.",
                      "fehler")
                return redirect(url_for("project_delete", pid=pid))
            for st, text in lines:
                flash(text, st)
        db.delete_project(pid)
        flash(f"„{p['name']}“ ist vollständig entfernt." if was else f"„{p['name']}“ aus der Liste entfernt.", "ok")
        return redirect("/")
    return render_template("delete.html", p=p, d=p["data"], parts=PURGE_PARTS, is_self=is_self)


@app.get("/api/projekt/<int:pid>")
@login_required
def project_api(pid):
    steps = db.steps(pid)
    return jsonify(state=_state(pid, steps)[0], steps=steps, log=db.logs(pid, 50))


# ------------------------------------------------------------- Einstellungen
@app.route("/einstellungen", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        section = request.form.get("section")
        f = request.form
        if section == "stduser":
            name, pw, pw2 = f.get("std_user_name", "").strip(), f.get("std_user_password", ""), f.get("std_user_password2", "")
            if pw and (len(pw) < 10 or pw != pw2):
                flash("Kennwort: mindestens 10 Zeichen, beide Eingaben gleich.", "fehler")
                return redirect(url_for("settings"))
            changed = name != db.get_setting("std_user_name") or bool(pw)
            db.set_setting("std_user_name", name)
            if pw:
                db.set_setting("std_user_password", pw)
            if not name:
                db.set_setting("std_user_password", "")
            n = 0
            if changed:
                for p in db.projects():
                    ws = [w for w in ("test", "prod") if p["data"].get(w) and p["data"][w].get("std_user")]
                    if ws:
                        db.add_log(p["id"], "Standard-Benutzer in den Einstellungen geändert – wird übernommen")
                        runner.apply_settings(p["id"], {w: {"domain": False, "port": False, "env": False, "poll": False,
                                                            "user": True} for w in ws}, False)
                        n += 1
            flash("Standard-Benutzer gespeichert." + (f" Wird in {n} Projekt(en) übernommen (Neustart der Apps)." if n else ""), "ok")
            return redirect(url_for("settings"))
        return redirect(url_for("settings"))
    s = {"std_user_name": db.get_setting("std_user_name")}
    s["std_user_name"] = db.get_setting("std_user_name")
    s["has_std_pw"] = bool(db.get_setting("std_user_password"))
    s["buero_quelle"] = db.get_setting("buero_quelle") or buero.QUELLE
    return render_template("settings.html", s=s)


@app.route("/proxy/<int:xid>", methods=["GET", "POST"])
@app.route("/proxy/neu", methods=["GET", "POST"], defaults={"xid": 0})
@login_required
def proxy_edit(xid):
    px = db.proxy(xid) if xid else None
    if request.method == "POST":
        f = request.form
        name, url = f.get("name", "").strip(), f.get("url", "").strip().rstrip("/")
        if not (name and url and f.get("email", "").strip() and (f.get("password") or px)):
            flash("Bitte Name, Adresse, E-Mail und Passwort eintragen.", "fehler")
            return render_template("proxy.html", px=px, f=f, certs=[])
        xid = db.save_proxy(xid, name, url, f.get("email", "").strip(), f.get("password", ""),
                            f.get("certificate", "new"), f.get("le_email", "").strip())
        px = db.proxy(xid)
        try:
            n = len(ProxyManager(px["url"], px["email"], px["password"]).certificates())
            flash(f"„{name}“ gespeichert und verbunden ({n} Zertifikate vorhanden).", "ok")
        except Exception as e:  # noqa: BLE001
            flash(f"„{name}“ gespeichert, aber: {e}", "fehler")
        return redirect(url_for("zugaenge.zugaenge"))
    certs, cert_error = [], ""
    if px:
        try:
            certs = ProxyManager(px["url"], px["email"], px["password"]).certificates()
        except Exception as e:  # noqa: BLE001
            cert_error = str(e)
    return render_template("proxy.html", px=px, f={}, certs=certs, cert_error=cert_error)


@app.post("/proxy/<int:xid>/loeschen")
@login_required
def proxy_delete(xid):
    db.delete_proxy(xid)
    flash("Proxy Manager entfernt – betroffene Server nutzen jetzt den ersten eingetragenen.", "ok")
    return redirect(url_for("zugaenge.zugaenge"))


@app.route("/server/<int:sid>", methods=["GET", "POST"])
@app.route("/server/neu", methods=["GET", "POST"], defaults={"sid": 0})
@login_required
def server_edit(sid):
    srv = db.server(sid) if sid else None
    if request.method == "POST":
        f = request.form
        try:
            endpoint = int(f.get("endpoint_id") or 0)
        except ValueError:
            endpoint = 0
        name, url, host = f.get("name", "").strip(), f.get("url", "").strip().rstrip("/"), f.get("host", "").strip()
        key = f.get("api_key", "").strip()
        if not (name and url and host and endpoint and (key or srv)):
            flash("Bitte alle Felder ausfüllen und eine Umgebung wählen.", "fehler")
            return render_template("server.html", srv=srv, f=f, proxies=db.proxies())
        sid = db.save_server(sid, name, url, key, endpoint, host, f.get("verify_tls") == "1",
                             int(f.get("npm_id") or 0) or None, f.get("public", "").strip())
        flash(f"Server „{name}“ gespeichert.", "ok")
        return redirect(url_for("zugaenge.zugaenge"))
    return render_template("server.html", srv=srv, f={}, proxies=db.proxies())


@app.post("/server/<int:sid>/loeschen")
@login_required
def server_delete(sid):
    db.delete_server(sid)
    flash("Server entfernt.", "ok")
    return redirect(url_for("zugaenge.zugaenge"))


@app.post("/api/portainer/umgebungen")
@login_required
def portainer_endpoints():
    j = request.get_json(force=True)
    key = j.get("api_key") or ""
    verify = bool(j.get("verify_tls", True))
    if not key and j.get("id"):
        srv = db.server(int(j["id"]))
        key = srv["api_key"] if srv else ""
    try:
        pt = Portainer(j.get("url", ""), key, verify)
        return jsonify(ok=True, version=pt.version(), endpoints=pt.endpoints())
    except (ApiError, Exception) as e:  # noqa: BLE001
        return jsonify(ok=False, error=str(e))


def _volume_location(srv, name):
    """Wo das Named Volume auf dem Server landet (Docker-Datenordner/volumes/<name>/_data)."""
    try:
        root = Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).docker_root(srv["endpoint_id"])
    except Exception:  # noqa: BLE001
        return ""
    return f"{root.rstrip('/')}/volumes/{name}/_data" if root else ""


@app.get("/api/volume-ort")
@login_required
def volume_location():
    srv = db.server(int(request.args.get("server") or 0))
    name = request.args.get("name", "").strip()
    if not srv or not name:
        return jsonify(ok=False)
    loc = _volume_location(srv, name)
    if not loc:
        return jsonify(ok=True, hint=f"Volume „{name}“ – Docker-Datenordner von {srv['name']} nicht abfragbar.")
    warn = "" if loc.startswith("/docker/") else " – Achtung: Docker-Datenordner ist hier nicht /docker"
    return jsonify(ok=True, hint=f"Volume „{name}“ → {loc}{warn}")


# ---------------------------------------------------------- App selbst
@app.route("/selbst", methods=["GET", "POST"])
@login_required
def self_setup():
    existing = next((p for p in db.projects() if p["data"].get("kind") == "self"), None)
    if existing:
        return redirect(url_for("project", pid=existing["id"]))
    servers = db.servers_waehlbar()
    owner = db.get_setting("github_owner")
    if not servers or not db.get_setting("github_token"):
        flash("Bitte zuerst GitHub und den Docker-Server eintragen, auf dem diese App läuft.", "fehler")
        return redirect(url_for("zugaenge.zugaenge"))
    f = request.form
    if request.method == "POST":
        errors = []
        srv = db.server(int(f.get("server") or 0))
        slug = re.sub(r"[^a-z0-9-]+", "-", f.get("slug", runner.SELF_NAME).lower()).strip("-") or runner.SELF_NAME
        try:
            port = int(f.get("port") or 0)
            assert 1 <= port <= 65535
        except (ValueError, AssertionError):
            errors.append("Port ungültig.")
            port = 0
        if not srv:
            errors.append("Server wählen.")
        if errors:
            for e in errors:
                flash(e, "fehler")
            return render_template("self.html", servers=servers, owner=owner, f=f)
        data = {"kind": "self", "name": "Deploy-Automatik", "slug": slug, "owner": owner,
                "description": "Legt Apps mit GitHub-Pipeline, Test- und Produktivserver an",
                "private": f.get("visibility") == "private", "template": "self", "container_port": 8000,
                "volume_path": "/data", "test": None,
                "prod": {"server_id": srv["id"], "server_name": srv["name"], "host": srv["host"], "host_port": port,
                         "domain": "", "env": {}, "poll": 1, "volume_name": runner.SELF_NAME,
                         "data_path": _volume_location(srv, runner.SELF_NAME)}}
        pid = db.create_project("Deploy-Automatik", slug, data, runner.SELF_STEPS)
        db.add_log(pid, f"Umstieg auf GitHub/Portainer angelegt: {owner}/{slug}")
        runner.start(pid)
        return redirect(url_for("project", pid=pid))
    return render_template("self.html", servers=servers, owner=owner, f=f)


@app.get("/gesund")
def health():
    return {"status": "ok", "version": APP_VERSION}


from . import buero  # noqa: E402  (Schritte für Büro und Server melden sich beim Runner an)
from .buero_routen import bp as _buero_bp, client_ip as _buero_client_ip  # noqa: E402

app.register_blueprint(_buero_bp)
from .zugaenge import azure_gh as _zg_gh, bp as _zugaenge_bp, server_links as _zg_links  # noqa: E402
app.register_blueprint(_zugaenge_bp)
from . import sicherung as _sicherung  # noqa: E402
from .sicherung_routen import bp as _sicherung_bp  # noqa: E402
app.register_blueprint(_sicherung_bp)
from . import baum as _baum  # noqa: E402
app.register_blueprint(_baum.bp)


@app.context_processor
def _menue():
    """Menü links: Hardware → Server → Instanzen, Apps & Büros, Konten – nur aus der Datenbank."""
    return {"MENUE": _baum.menue(request.path) if session.get("ok") else None,
            "SERVER": {x["id"]: (x["name"], x["host"]) for x in db.servers()} if session.get("ok") else {},
            "ORTE": _baum.orte() if session.get("ok") else {}}
@app.template_filter("datum")
def _datum(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts)) if ts else ""


runner.resume()
runner.poller()
buero.waechter()
_sicherung.plan()
