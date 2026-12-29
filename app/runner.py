"""Arbeitet die Einrichtungsschritte eines Projekts der Reihe nach ab."""
import ipaddress
import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from . import cloud, db
from .clients import ApiError, GitHub, Portainer, ProxyManager, interval_of
from .generator import compose_template, eigene_vorlage, generate, generate_self, vorlage_ergaenzen

SELF_NAME = "deploy-automatik"
SOURCE_DIR = os.environ.get("SOURCE_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

STEPS = [
    ("check", "Vorabprüfung (Zugänge, Name, Ports, Domains)"),
    ("repo", "GitHub: Repository anlegen"),
    ("files", "GitHub: Startprogramm, Dockerfile und Pipeline hochladen"),
    ("actions", "GitHub: Schreibrechte für die Pipeline setzen"),
    ("build", "GitHub: ersten Build abwarten"),
    ("test_stack", "Testserver: Portainer-Stack anlegen"),
    ("test_proxy", "Testserver: Proxy-Host anlegen"),
    ("release", "Auf erste Freigabe (Release) warten"),
    ("prod_stack", "Produktivserver: Portainer-Stack anlegen"),
    ("prod_proxy", "Produktivserver: Proxy-Host anlegen"),
]

SELF_STEPS = [
    ("check", "Vorabprüfung (Zugänge, Server, Datenordner)"),
    ("repo", "GitHub: Repository anlegen"),
    ("files", "GitHub: eigenen Programmcode und Pipeline hochladen"),
    ("actions", "GitHub: Schreibrechte für die Pipeline setzen"),
    ("build", "GitHub: ersten Build abwarten"),
    ("self_release", "GitHub: laufende Version als erste Freigabe eintragen"),
    ("self_wait", "GitHub: Build der Freigabe abwarten"),
    ("self_switch", "Umstieg: Daten übernehmen und als Portainer-Stack neu starten"),
]

BUILD_TIMEOUT = 25 * 60


class Wait(Exception):
    """Schritt kann noch nicht abgeschlossen werden – später erneut versuchen."""


class Skip(Exception):
    pass


_running = set()
_running_lock = threading.Lock()


def is_running(pid):
    return pid in _running


def start(pid):
    with _running_lock:
        if pid in _running:
            return False
        _running.add(pid)
    threading.Thread(target=_run, args=(pid,), daemon=True).start()
    return True


def _run(pid):
    try:
        for st in db.steps(pid):
            if st["status"] in ("erledigt", "übersprungen"):
                continue
            db.set_step(pid, st["key"], "läuft")
            try:
                msg = STEP_FUNCS[st["key"]](Ctx(pid)) or ""
                db.set_step(pid, st["key"], "erledigt", msg)
                db.add_log(pid, f"✓ {st['title']}" + (f" – {msg}" if msg else ""))
            except Skip as e:
                db.set_step(pid, st["key"], "übersprungen", str(e))
                db.add_log(pid, f"– {st['title']}: {e}")
            except Wait as e:
                db.set_step(pid, st["key"], "wartet", str(e))
                return
            except ApiError as e:
                db.set_step(pid, st["key"], "fehler", str(e))
                db.add_log(pid, f"✗ {st['title']}: {e}")
                return
            except Exception as e:  # noqa: BLE001
                db.set_step(pid, st["key"], "fehler", f"{type(e).__name__}: {e}")
                db.add_log(pid, f"✗ {st['title']}: {traceback.format_exc(limit=3)}")
                return
    finally:
        with _running_lock:
            _running.discard(pid)


def poller(interval=60):
    """Projekte, die auf etwas warten (Build, Freigabe), regelmäßig weiterführen."""
    def loop():
        while True:
            time.sleep(interval)
            try:
                for p in db.projects():
                    if any(s["status"] == "wartet" for s in db.steps(p["id"])):
                        start(p["id"])
            except Exception:  # noqa: BLE001
                traceback.print_exc()
    threading.Thread(target=loop, daemon=True).start()


# ------------------------------------------------------------------ Kontext
class Ctx:
    def __init__(self, pid):
        self.pid = pid
        self.project = db.project(pid)
        self.p = self.project["data"]
        self.owner = self.p["owner"]
        self.slug = self.p["slug"]
        self._gh = None

    @property
    def gh(self):
        if self._gh is None:
            token = db.get_setting("github_token")
            if not token:
                raise ApiError("Kein GitHub-Token unter Zugänge hinterlegt.")
            self._gh = GitHub(token)
        return self._gh

    def log(self, text):
        db.add_log(self.pid, text)

    def save(self, **kw):
        self.p = db.update_project_data(self.pid, **kw)

    def env(self, which):
        return dict(self.p[which]), db.server(self.p[which]["server_id"])

    def portainer(self, server):
        if not server:
            raise ApiError("Der gewählte Docker-Server existiert nicht mehr unter Zugänge.")
        return Portainer(server["url"], server["api_key"], server["verify_tls"])

    def npm_cfg(self, srv=None, npm_id=None):
        px = db.proxy(npm_id) if npm_id else db.proxy_for_server(srv)
        if not px:
            raise ApiError("Kein Nginx Proxy Manager unter Zugänge hinterlegt.")
        return px

    def npm(self, srv=None, npm_id=None):
        px = self.npm_cfg(srv, npm_id)
        return ProxyManager(px["url"], px["email"], px["password"])

    def npm_of(self, which):
        """Proxy Manager, in dem der Proxy-Host dieses Ziels liegt (bei älteren Projekten: der des Servers)."""
        e, srv = self.env(which)
        return self.npm(srv, self.p.get(f"{which}_proxy_npm"))


# ------------------------------------------------------------------- Schritte
def _which(c):
    return [w for w in ("test", "prod", "partner") if c.p.get(w)]   # partner: Partnerportal eines Büros


def _stack_name(c, which):
    e = c.p.get(which) or {}
    return e.get("stack_name") or (SELF_NAME if c.p.get("kind") == "self" else f"{c.slug}-{which}")


def _ref(c, which):
    """Zweig, aus dem Portainer den Stack holt – bei übernommenen Apps der bisherige."""
    return (c.p.get(which) or {}).get("ref") or f"refs/heads/deploy-{which}"


def _auth(c):
    return (c.gh.user()[0], db.get_setting("github_token")) if c.p.get("private") else None


def _redeploy(c, which, env):
    """Stack mit dieser Umgebung neu ausrollen – Git-Stack oder Stack aus Compose-Datei."""
    e, srv = c.env(which)
    pt, stack_id = c.portainer(srv), c.p.get(f"{which}_stack_id")
    if e.get("stack_type") == "file":
        pt.update_file_stack(stack_id, srv["endpoint_id"], env)
    else:
        pt.redeploy_git_stack(stack_id, srv["endpoint_id"], _ref(c, which), env, _auth(c))


def step_check(c):
    from . import buero
    problems, weg, zs = [], set(), {}
    login, _ = c.gh.user()
    is_self = c.p.get("kind") == "self"
    if c.gh.repo(c.owner, c.slug):
        problems.append(f"Repository {c.owner}/{c.slug} gibt es schon.")
    for which in _which(c):
        label = "Testserver" if which == "test" else "Produktivserver"
        e, srv = c.env(which)
        sid = e["server_id"]   # zuerst den Stand des Servers, sonst käme nur der Zeitablauf von Portainer
        z = zs[sid] if sid in zs else zs.setdefault(sid, buero.zustand(sid) if srv else None)
        if z:
            weg.add(which)
            problems.append(f"{label}: {z}")
            continue
        try:
            pt = c.portainer(srv)
            ep = srv["endpoint_id"]
            if pt.find_stack(_stack_name(c, which), ep):
                problems.append(f"{label}: Stack {_stack_name(c, which)} gibt es schon.")
            used = pt.used_ports(ep)
            owner_of_port = used.get(int(e["host_port"]))
            if owner_of_port and not (is_self and owner_of_port == SELF_NAME):
                problems.append(f"{label} {srv['name']}: Port {e['host_port']} ist schon von „{owner_of_port}“ belegt.")
            if is_self and not pt.container(ep, SELF_NAME):
                problems.append(f"Auf {srv['name']} läuft kein Container „{SELF_NAME}“ – ist das der richtige Server?")
            if e.get("volume_name") and not is_self and pt.volume(ep, e["volume_name"]):
                problems.append(f"{label} {srv['name']}: Volume {e['volume_name']} gibt es schon – "
                                "es würden fremde Daten übernommen.")
        except ApiError as ex:
            problems.append(f"{label}: {ex}")
    if c.p.get("test") and c.p["test"]["server_id"] == c.p["prod"]["server_id"]:
        if int(c.p["test"]["host_port"]) == int(c.p["prod"]["host_port"]):
            problems.append("Test und Produktiv laufen auf demselben Server mit demselben Port.")
    for w in _which(c):
        e, srv = c.env(w)
        if not e.get("domain") or w in weg:
            continue
        try:
            if c.npm(srv).find_host(e["domain"]):
                problems.append(f"Domain {e['domain']} ist im Proxy Manager schon vergeben.")
        except ApiError as ex:
            problems.append(str(ex))
    if problems:
        raise ApiError(" · ".join(problems))
    return f"angemeldet bei GitHub als {login}"


def step_repo(c):
    if c.p.get("repo_created"):
        raise Skip("schon angelegt")
    org = c.gh.is_org(c.owner)
    r = c.gh.create_repo(c.owner, c.slug, c.p.get("description", ""), c.p["private"], org)
    c.save(repo_created=True, repo_url=r["html_url"], clone_url=r["clone_url"])
    return r["html_url"]


def step_files(c):
    if c.p.get("files_commit"):
        raise Skip("schon hochgeladen")
    if c.p.get("kind") == "self":
        files = generate_self(SOURCE_DIR)
        sha = c.gh.commit_files(c.owner, c.slug, files, "Deploy-Automatik: Programmcode und Pipeline")
    else:
        files = generate(c.p, c.owner, c.p.get("upload"))
        msg = "Programm übernommen, Pipeline eingerichtet" if c.p["template"] == "zip" \
            else "Start: App-Gerüst, Dockerfile und Pipeline"
        sha = c.gh.commit_files(c.owner, c.slug, files, msg)
    c.save(files_commit=sha)
    return f"{len(files)} Dateien, Commit {sha[:7]}"


def step_actions(c):
    try:
        c.gh.set_workflow_permissions(c.owner, c.slug)
    except ApiError as e:
        c.log(f"Hinweis: Workflow-Rechte nicht gesetzt ({e}). Die Pipeline fordert sie selbst an.")
        raise Skip("nicht nötig – die Pipeline fordert ihre Rechte selbst an")
    return "Pipeline darf Image und Server-Zweige schreiben"


def step_build(c):
    started = c.p.get("build_wait_since")
    if not started:
        started = time.time()
        c.save(build_wait_since=started)
    while True:
        # Fertig, sobald die Pipeline den Testzweig geschrieben hat (auch nach einem späteren, reparierten Build)
        if c.gh.branch_exists(c.owner, c.slug, "deploy-test"):
            runs = c.gh.runs(c.owner, c.slug, per_page=1)
            return f"Build grün: {runs[0]['html_url']}" if runs else "Build grün"
        runs = c.gh.runs(c.owner, c.slug, per_page=1)
        run = runs[0] if runs else None
        if run and run["status"] == "completed" and run["conclusion"] != "success":
            raise ApiError(f"Build fehlgeschlagen ({run['conclusion']}): {run['html_url']} – "
                           "nach dem Reparieren „Erneut versuchen“ klicken.")
        if time.time() - started > BUILD_TIMEOUT:
            raise ApiError("Der erste Build hat nicht innerhalb von 25 Minuten geendet. "
                           f"Bitte unter {c.p['repo_url']}/actions nachsehen.")
        time.sleep(10)


def _registry(c, pt, srv):
    token = db.get_setting("github_token")
    login, scopes = c.gh.user()
    try:
        _, new = pt.ensure_registry(login, token)
        if new:
            c.log(f"{srv['name']}: Registry ghcr.io hinterlegt")
        elif _darf_images(scopes):  # der Eintrag kann noch ein altes Token haben
            pt.registry_erneuern(login, token)
    except ApiError as ex:
        c.log(f"Hinweis {srv['name']}: Registry ghcr.io nicht angelegt ({ex})")
    return login, token


def _darf_images(scopes):
    """Kann das Token Images laden? Bei unbekannten Rechten (kein klassisches Token) lieber nichts überschreiben."""
    return "packages" in (scopes or "")


def registries_erneuern(login, scopes, token):
    """Ein neues GitHub-Token in alle Portainer übernehmen, die schon einen Eintrag für ghcr.io haben → (erneuert, Fehler)."""
    if not _darf_images(scopes):
        return [], ["Dem Token fehlt das Recht für Images – die Einträge in Portainer bleiben, wie sie sind"]

    def einer(srv):
        try:
            return srv["name"], Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).registry_erneuern(login, token), ""
        except Exception as ex:  # noqa: BLE001 – ein Server, der nicht antwortet, hält die anderen nicht auf
            return srv["name"], 0, str(ex)
    server = db.servers_waehlbar()
    if not server:
        return [], []
    with ThreadPoolExecutor(max_workers=len(server)) as pool:
        erg = list(pool.map(einer, server))
    return [n for n, zahl, _ in erg if zahl], [f"{n}: {f}" for n, _, f in erg if f]


def git_anmeldungen_erneuern(login, scopes, token):
    """Ein neues GitHub-Token in die Stacks aller privaten Projekte übernehmen → (erneuert, Fehler). Mit dem alten holt Portainer
    keine neuen Versionen mehr, sobald es abläuft oder gelöscht ist."""
    aufgaben = [(p["name"], "Test" if w == "test" else "Produktiv", p["data"][f"{w}_stack_id"], db.server(p["data"][w]["server_id"]))
                for p in db.projects() if p["data"].get("private")
                for w in ("test", "prod") if p["data"].get(w) and p["data"].get(f"{w}_stack_id") and p["data"][w].get("stack_type") != "file"]
    aufgaben = [a for a in aufgaben if a[3]]
    if not aufgaben:
        return [], []
    if "repo" not in [s.strip() for s in (scopes or "").split(",")]:
        return [], ["Dem Token fehlt das Recht „repo“ – die Stacks privater Projekte behalten das bisherige"]

    def einer(a):
        name, label, stack_id, srv = a
        try:
            Portainer(srv["url"], srv["api_key"], srv["verify_tls"]).update_git_stack(stack_id, srv["endpoint_id"], (login, token))
            return f"{name} {label}", ""
        except Exception as ex:  # noqa: BLE001
            return f"{name} {label}", str(ex)
    with ThreadPoolExecutor(max_workers=min(8, len(aufgaben))) as pool:
        erg = list(pool.map(einer, aufgaben))
    return [n for n, f in erg if not f], [f"{n}: {f}" for n, f in erg if f]


# ------------------------------------------------------------ Adressen
def _oeffentlich(adresse):
    try:
        return ipaddress.ip_address((adresse or "").strip()).is_global
    except ValueError:
        return False


def _proxy_ziel(c, srv, px):
    """Adresse, an die der Proxy Manager die Domain weiterleitet. Läuft er auf demselben Cloud-Server wie die App, ist es die
    interne: von der öffentlichen aus sperrt die Firewall den Port der App (Umzug auf Azure, 29.12.2026: 502 bzw. keine Antwort).
    Kein Name wie host.docker.internal: der Proxy Manager löst Namen nur über DNS auf."""
    if not _oeffentlich(srv["host"]) or urlparse(px["url"]).hostname not in (srv["host"], (srv.get("public") or "").strip()):
        return srv["host"]
    try:
        return c.portainer(srv).bruecke(srv["endpoint_id"])
    except ApiError as ex:
        c.log(f"Hinweis {srv['name']}: interne Adresse nicht gefunden ({ex}) – Proxy-Host zeigt auf {srv['host']}")
        return srv["host"]


def dns_fehlt(domain, srv):
    """Zeigt die Domain noch nicht auf diesen Server? → (nötige Adresse, jetzige Adressen), sonst None.
    Ohne bekannte öffentliche Adresse lässt sich nichts prüfen (None)."""
    ziel = next((a.strip() for a in (srv.get("public"), srv["host"]) if _oeffentlich(a)), "")
    if not domain or not ziel:
        return None
    jetzt = cloud.zeigt_auf(domain)
    return None if jetzt == [ziel] else (ziel, jetzt)


def dns_vor_umzug(d, which, dst):
    """Wie dns_fehlt, aber nur wenn der Umzug die Domain betrifft (anderer Proxy Manager)."""
    if not d.get(f"{which}_proxy_id"):
        return None
    alt = d.get(f"{which}_proxy_npm") or (db.proxy_for_server(db.server(d[which]["server_id"])) or {}).get("id")
    neu = (db.proxy_for_server(dst) or {}).get("id")
    return dns_fehlt(d[which].get("domain"), dst) if alt != neu else None


def dns_text(domain, ziel, jetzt):
    return (f"Beim DNS-Anbieter der Domain einen A-Eintrag „{domain}“ → {ziel} anlegen (TTL 300) und CNAME- oder AAAA-Einträge "
            f"für genau diesen Namen entfernen. " + (f"Zeigt jetzt auf {', '.join(jetzt)}." if jetzt else "Bisher gibt es keinen."))


def std_user():
    """Standard-Benutzer aus den Einstellungen (Anmeldename, Kennwort) – oder None."""
    name, pw = db.get_setting("std_user_name"), db.get_setting("std_user_password")
    return (name, pw) if name and pw else None


def _std_env(e):
    su = std_user() if e.get("std_user") else None
    # Die Apps mit dem Kern des neuen Bauportals legen das Konto bei jedem Start an bzw. setzen sein Kennwort
    return {"NOTFALL_ANMELDENAME": su[0], "NOTFALL_KENNWORT": su[1]} if su else {}


def _stack_env(e):
    if e.get("adopted"):  # übernommene App: Umgebung genau so, wie sie im Stack steht
        return {**dict(e.get("env") or {}), **_std_env(e)}
    env = {"HOST_PORT": e["host_port"], **e.get("env", {}), **_std_env(e)}
    if e.get("volume_name"):
        env["VOLUME_NAME"] = e["volume_name"]
    return env


def _stack(c, which):
    key = f"{which}_stack_id"
    if c.p.get(key):
        raise Skip("schon angelegt")
    e, srv = c.env(which)
    pt = c.portainer(srv)
    name = _stack_name(c, which)
    existing = pt.find_stack(name, srv["endpoint_id"])
    if existing:
        c.save(**{key: existing["Id"]})
        return f"Stack {name} war schon vorhanden (Id {existing['Id']})"
    login, token = _registry(c, pt, srv)
    auth = (login, token) if c.p["private"] else None
    st = pt.create_git_stack(srv["endpoint_id"], name, c.p["clone_url"], f"refs/heads/deploy-{which}",
                             _stack_env(e), auth, interval_of(e))
    c.save(**{key: st.get("Id")})
    url = f"http://{srv['host']}:{e['host_port']}"
    data = f", Daten im Volume {e['volume_name']}" if e.get("volume_name") else ""
    return f"Stack {name} auf {srv['name']} läuft – {url}{data} ({_poll_text(e)})"


def stack_zuordnen(pid, which):
    """Stack in Portainer über seinen Namen suchen und seine Nummer merken – nötig, wenn er dort gelöscht und neu angelegt wurde.
    Liest in Portainer nur, ändert dort nichts. Gibt [(Art, Text)] für die Meldungen zurück."""
    label = "Test" if which == "test" else "Produktiv"
    with _running_lock:
        if pid in _running:
            return [("fehler", "Die Deploy-Automatik arbeitet gerade an diesem Projekt – bitte kurz warten.")]
        _running.add(pid)
    try:
        c = Ctx(pid)
        e, srv = c.env(which)
        if not srv:
            return [("fehler", f"{label}: Der Server steht nicht mehr unter Zugänge.")]
        key, name = f"{which}_stack_id", _stack_name(c, which)
        st, alt = c.portainer(srv).find_stack(name, srv["endpoint_id"]), c.p.get(key)
        if not st:
            return [("fehler", f"{label}: Portainer auf {srv['name']} verwaltet keinen Stack „{name}“. Laufen seine Container trotzdem, "
                               "wurde er außerhalb von Portainer angelegt oder heißt anders. Es wurde nichts geändert.")]
        if st["Id"] == alt:
            out = [("ok", f"{label}: Stack {name} ist schon richtig zugeordnet (Nummer {alt}).")]
        else:
            c.save(**{key: st["Id"]})
            c.log(f"{label}: Stack {name} neu zugeordnet (Nummer {alt or 'keine'} → {st['Id']})")
            out = [("ok", f"{label}: Stack {name} neu zugeordnet (Nummer {alt or 'keine'} → {st['Id']}).")]
        if e.get("stack_type") != "file":   # holt der Stack neue Versionen noch von selbst?
            git, ref = st.get("GitConfig") or {}, _ref(c, which)
            if not git.get("URL"):
                out.append(("fehler", f"{label}: Der Stack hängt nicht am Repository – neue Versionen kommen dort nicht an."))
            elif git.get("ReferenceName") != ref:
                out.append(("fehler", f"{label}: Der Stack holt „{git.get('ReferenceName') or 'den Hauptzweig'}“ statt „{ref}“."))
            elif interval_of(e) and not (st.get("AutoUpdate") or {}).get("Interval"):
                out.append(("fehler", f"{label}: Automatisches Abfragen ist in Portainer aus – neue Versionen nur von Hand (GitOps updates)."))
        return out
    except ApiError as ex:
        return [("fehler", f"{label}: {ex}")]
    finally:
        with _running_lock:
            _running.discard(pid)


def _poll_text(e):
    n = int(e.get("poll", 1) or 0)
    return "automatisches Abfragen aus – Updates in Portainer von Hand" if n == 0 else \
        "Portainer prüft jede Minute auf Neues" if n == 1 else f"Portainer prüft alle {n} Minuten auf Neues"


def _proxy(c, which):
    """Proxy-Host anlegen – auch nachträglich: neue Domain wird angelegt, die bisherige (von der App angelegte) entfernt."""
    e, srv = c.env(which)
    key_id, key_dom = f"{which}_proxy_id", f"{which}_proxy_domain"
    old_id, old_dom = c.p.get(key_id), c.p.get(key_dom)
    if old_id and old_dom == e.get("domain"):
        raise Skip("schon angelegt")
    if not e.get("domain") and not old_id:
        raise Skip("keine Domain angegeben")
    px = c.npm_cfg(srv)
    if e.get("domain") and c.p.get(f"{which}_dns_warten") and px["certificate"] == "new":
        fehlt = dns_fehlt(e["domain"], srv)  # sonst lehnt Let's Encrypt ab, und nach mehreren Versuchen sperrt es zeitweise
        if fehlt:
            raise Wait(dns_text(e["domain"], *fehlt) + " Die Automatik prüft jede Minute und legt dann Proxy-Host und Zertifikat an.")
    npm = c.npm(npm_id=px["id"])
    result = "Domain entfernt"
    if e.get("domain"):
        existing, ziel = npm.find_host(e["domain"]), _proxy_ziel(c, srv, px)
        if existing:
            if existing.get("forward_host") not in (ziel, srv["host"]) or int(existing.get("forward_port", 0)) != int(e["host_port"]):
                raise ApiError(f"{e['domain']} zeigt im Proxy Manager schon auf "
                               f"{existing.get('forward_host')}:{existing.get('forward_port')}.")
            new_id, result = existing["id"], f"{e['domain']} war schon richtig eingetragen"
            if existing.get("forward_host") != ziel:
                npm.update_forward(new_id, ziel, e["host_port"])
                result = f"{e['domain']} zeigt jetzt auf {ziel}:{e['host_port']}"
        else:
            host, note = npm.create_host(e["domain"], ziel, e["host_port"], px["certificate"], px["le_email"])
            new_id, result = host.get("id"), f"{e['domain']} → {ziel}:{e['host_port']}"
            if note:
                c.log(note)
                result += " (ohne SSL, siehe Protokoll)"
    else:
        new_id = None
    old_npm = c.p.get(f"{which}_proxy_npm") or px["id"]
    if old_id and (old_id != new_id or old_npm != px["id"]):
        c.npm(npm_id=old_npm).delete_host(old_id)
        c.log(f"Bisherigen Proxy-Host {old_dom or old_id} entfernt")
    c.save(**{key_id: new_id, key_dom: e.get("domain") or None, f"{which}_proxy_npm": px["id"] if new_id else None,
              f"{which}_dns_warten": None})
    return result


def step_release(c):
    if c.gh.branch_exists(c.owner, c.slug, "deploy-prod"):
        tag = c.gh.latest_version(c.owner, c.slug)
        return f"freigegeben: {tag}" if tag else "freigegeben"
    raise Wait("Sobald du in GitHub ein Release freigibst, richtet die App den Produktivserver ein "
               "(sie schaut jede Minute nach).")


# ------------------------------------------------------------- App selbst
SWITCH_SCRIPT = r"""
set -u
log() { echo "$(date '+%H:%M:%S') $*"; }
sleep 3
log "alte Instanz anhalten"
docker stop -t 20 deploy-automatik || { log "Anhalten fehlgeschlagen"; exit 1; }
mkdir -p "$ZIEL"
KOPIERT=0
if [ -z "$(ls -A "$ZIEL")" ]; then
  log "Daten ins neue Volume kopieren"
  KOPIERT=1
  cp -a /data/. "$ZIEL"/ || { log "Kopieren fehlgeschlagen"; find "$ZIEL" -mindepth 1 -delete; docker start deploy-automatik; exit 1; }
else
  log "neues Volume ist nicht leer – vorhandene Daten werden verwendet"
fi
docker rename deploy-automatik deploy-automatik-alt
printf '%s' "$BODY" > /tmp/body.json
for U in "$URL1" "$URL2"; do
  log "Portainer-Stack anlegen"
  if wget -q -O /tmp/antwort -T 900 $TLS --header "X-API-Key: $KEY" --header "Content-Type: application/json" \
       --post-file /tmp/body.json "$U"; then
    log "fertig – alte Instanz bleibt angehalten als deploy-automatik-alt"
    exit 0
  fi
done
log "Stack konnte nicht angelegt werden – alte Instanz wird wieder gestartet"
[ "$KOPIERT" = 1 ] && find "$ZIEL" -mindepth 1 -delete
docker rm -f deploy-automatik >/dev/null 2>&1
docker rename deploy-automatik-alt deploy-automatik
docker start deploy-automatik
exit 1
"""
HELPER_SWITCH = "deploy-automatik-umstieg"


def step_self_release(c):
    from .version import APP_VERSION
    rel = c.gh.latest_release(c.owner, c.slug)
    if rel:
        raise Skip(f"schon freigegeben: {rel['tag_name']}")
    tag = f"v{APP_VERSION}"
    c.gh.create_release(c.owner, c.slug, tag, "Stand, mit dem die Deploy-Automatik von Hand gestartet wurde.")
    return f"{tag} freigegeben (entspricht der laufenden Version)"


def step_self_wait(c):
    started = time.time()
    while True:
        if c.gh.branch_exists(c.owner, c.slug, "deploy-prod"):
            return "Produktiv-Image ist gebaut"
        runs = c.gh.runs(c.owner, c.slug, per_page=1)
        if runs and runs[0]["status"] == "completed" and runs[0]["conclusion"] != "success":
            raise ApiError(f"Build fehlgeschlagen ({runs[0]['conclusion']}): {runs[0]['html_url']}")
        if time.time() - started > BUILD_TIMEOUT:
            raise ApiError(f"Build der Freigabe dauert zu lange – {c.p['repo_url']}/actions ansehen.")
        time.sleep(10)


def step_self_switch(c):
    e, srv = c.env("prod")
    pt = c.portainer(srv)
    ep = srv["endpoint_id"]
    st = pt.find_stack(SELF_NAME, ep)
    if st:
        c.save(prod_stack_id=st["Id"])
        return "läuft als Portainer-Stack"
    if not pt.container(ep, SELF_NAME):
        raise ApiError(f"Container „{SELF_NAME}“ auf {srv['name']} nicht gefunden.")
    login, token = _registry(c, pt, srv)
    auth = (login, token) if c.p["private"] else None
    body = Portainer.stack_body(SELF_NAME, c.p["clone_url"], "refs/heads/deploy-prod", _stack_env(e), auth, interval_of(e))
    url1, url2 = pt.stack_urls(ep)
    db.set_step(c.pid, "self_switch", "läuft",
                "Umstieg läuft – die Oberfläche ist gleich etwa eine Minute weg und kommt dann von selbst wieder.")
    c.log(f"Umstieg gestartet: Daten ins Volume {e['volume_name']}, danach Neustart als Portainer-Stack")
    pt.run_helper(ep, HELPER_SWITCH, SWITCH_SCRIPT,
                  binds=["/var/run/docker.sock:/var/run/docker.sock", f"{e['volume_name']}:/neu"],
                  env={"KEY": srv["api_key"], "URL1": url1, "URL2": url2, "BODY": json.dumps(body),
                       "ZIEL": "/neu", "TLS": "" if srv["verify_tls"] else "--no-check-certificate"},
                  volumes_from=[SELF_NAME], wait=False)
    time.sleep(300)  # normalerweise wird dieser Container vorher angehalten
    raise ApiError(f"Umstieg hat nicht stattgefunden – Protokoll des Containers {HELPER_SWITCH} in Portainer ansehen.")


def _verify_switch(pid):
    """Nach dem Neustart: hat der Umstieg geklappt? Protokoll übernehmen, Hilfscontainer entfernen."""
    c = Ctx(pid)
    e, srv = c.env("prod")
    pt = c.portainer(srv)
    ep = srv["endpoint_id"]
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            helper = pt.container(ep, HELPER_SWITCH)
            running = helper and helper.get("State", {}).get("Running")
            stack = pt.find_stack(SELF_NAME, ep)
            if not running and (stack or helper):
                logs = pt.logs(ep, HELPER_SWITCH) if helper else ""
                for line in logs.strip().splitlines():
                    c.log(f"Umstieg: {line}")
                if helper:
                    pt.remove(ep, HELPER_SWITCH)
                if stack:
                    c.save(prod_stack_id=stack["Id"])
                    db.set_step(pid, "self_switch", "erledigt",
                                "läuft als Portainer-Stack – Updates kommen ab jetzt über Freigaben. "
                                "Der alte Container „deploy-automatik-alt“ ist angehalten und kann gelöscht werden.")
                else:
                    db.set_step(pid, "self_switch", "fehler",
                                "Umstieg nicht gelungen, die alte Instanz läuft weiter – Details im Protokoll.")
                return
        except ApiError:
            pass
        time.sleep(10)
    db.set_step(pid, "self_switch", "fehler", "Umstieg nicht bestätigt – bitte in Portainer nachsehen.")


def apply_settings(pid, changes, keys_changed, private=None):
    """Geänderte Einstellungen übernehmen: Sichtbarkeit, Compose-Vorlage (neue Variablen), Stack-Umgebung,
    Proxy-Ziel, Domains."""
    with _running_lock:
        if pid in _running:
            return False
        _running.add(pid)

    def go():
        c = Ctx(pid)
        try:
            if private is not None:
                _set_visibility(c, private)
            if keys_changed and c.p.get("eigene_compose"):
                c.log("Eigene Compose-Vorlage aus der ZIP – sie bleibt unverändert. Neue Variablen gehen an den Stack; "
                      "in deploy/compose.template.yml müssen sie als ${NAME} vorkommen.")
            elif keys_changed and c.p.get("files_commit") and c.p.get("kind") not in ("self", "adopted"):
                alt = c.gh.file_text(c.owner, c.slug, "deploy/compose.template.yml")
                if eigene_vorlage(alt):
                    # eigene Vorlage (mehrere Dienste, z. B. Datenbank): nur fehlende Variablen beim Dienst „app“ ergänzen – nie ersetzen
                    keys = set().union(*[set((c.p[w].get("env") or {})) for w in _which(c)])
                    neu = vorlage_ergaenzen(alt, keys)
                    if neu != alt:
                        sha = c.gh.commit_files(c.owner, c.slug, {"deploy/compose.template.yml": neu}, "Umgebungsvariablen ergänzt (eigene Compose-Vorlage)")
                        c.log(f"Eigene Compose-Vorlage: neue Variablen beim Dienst „app“ ergänzt ({sha[:7]}) – der Rest bleibt unverändert")
                    else:
                        c.log("Eigene Compose-Vorlage bleibt unverändert – die Variablen stehen schon darin")
                else:
                    sha = c.gh.commit_files(c.owner, c.slug, {"deploy/compose.template.yml": compose_template(c.p)},
                                            "Umgebungsvariablen geändert (Compose-Vorlage)")
                    c.log(f"Compose-Vorlage mit neuen Variablen ins Repository geschrieben ({sha[:7]}) – "
                          "Testserver bekommt sie mit diesem Build, Produktiv mit der nächsten Freigabe")
            for which, ch in changes.items():
                label = "Test" if which == "test" else "Produktiv"
                e, srv = c.env(which)
                stack_id = c.p.get(f"{which}_stack_id")
                git = e.get("stack_type") != "file"
                neu = ch["port"] or ch["env"] or ch.get("user")
                if ch.get("poll") and stack_id and git and not neu:
                    c.portainer(srv).update_git_stack(stack_id, srv["endpoint_id"], _auth(c) or "behalten", interval_of(e))
                    c.log(f"{label}: {_poll_text(e)}")
                if neu and stack_id:
                    _redeploy(c, which, _stack_env(e))
                    c.log(f"{label}: Stack mit den neuen Einstellungen neu gestartet")
                    if ch.get("user") and e.get("std_user"):
                        _check_std_user(c, which)
                    if ch.get("poll") and git:
                        c.portainer(srv).update_git_stack(stack_id, srv["endpoint_id"], _auth(c) or "behalten", interval_of(e))
                        c.log(f"{label}: {_poll_text(e)}")
                if ch["port"] and not ch["domain"] and c.p.get(f"{which}_proxy_id"):
                    ziel = _proxy_ziel(c, srv, c.npm_cfg(srv, c.p.get(f"{which}_proxy_npm")))
                    c.npm_of(which).update_forward(c.p[f"{which}_proxy_id"], ziel, e["host_port"])
                    c.log(f"{label}: Proxy-Host zeigt jetzt auf {ziel}:{e['host_port']}")
                if ch["domain"]:
                    db.set_step(pid, f"{which}_proxy", "offen", "")
        except Exception as ex:  # noqa: BLE001
            c.log(f"✗ Änderung nicht vollständig übernommen: {ex}")
            with _running_lock:
                _running.discard(pid)
            return
        _run(pid)  # offene Proxy-Schritte (neue Domains) abarbeiten; gibt das Projekt am Ende frei

    threading.Thread(target=go, daemon=True).start()
    return True


NOTFALL_WARTEN = 240   # Sekunden, bis die App mit dem Notfallzugang gestartet sein muss


def set_access(pid, which_list, anmeldename, kennwort):
    """Zugang setzen (vergessenes Kennwort): die App startet einmal mit NOTFALL_ANMELDENAME/NOTFALL_KENNWORT – sie setzt das
    Kennwort, macht das Konto zur Administrator:in und hebt eine Sperre auf (gibt es den Namen nicht, legt sie das Konto an).
    Danach startet der Stack wieder ohne die beiden Werte. Das Kennwort wird nirgends gespeichert und nicht protokolliert."""
    with _running_lock:
        if pid in _running:
            return False
        _running.add(pid)

    def go():
        c = Ctx(pid)
        try:
            for which in which_list:
                label = "Test" if which == "test" else "Produktiv"
                e, srv = c.env(which)
                stack_id = c.p.get(f"{which}_stack_id")
                if not stack_id:
                    c.log(f"{label}: noch kein Stack – übersprungen")
                    continue
                pt = c.portainer(srv)
                if c.p.get("kind") in ("adopted", "buero"):
                    compose = pt.stack_file(stack_id)
                else:
                    compose = c.gh.file_text(c.owner, c.slug, "docker-compose.yml", f"deploy-{which}") or ""
                if "NOTFALL_KENNWORT" not in compose:
                    c.log(f"✗ {label}: Die App bekommt den Notfallzugang nicht – in ihrer Compose-Datei fehlt beim Dienst „app“ "
                          "NOTFALL_ANMELDENAME: ${NOTFALL_ANMELDENAME:-} und NOTFALL_KENNWORT: ${NOTFALL_KENNWORT:-} "
                          "(nach dem nächsten Build bzw. der nächsten Freigabe geht es dann)")
                    continue
                normal = _stack_env(e)
                name = _stack_name(c, which)
                seit = int(time.time()) - 5   # nur Zeilen ab diesem Neustart – ältere Notfallzugang-Meldungen zählen nicht
                try:
                    _redeploy(c, which, {**normal, "NOTFALL_ANMELDENAME": anmeldename, "NOTFALL_KENNWORT": kennwort})
                    c.log(f"{label}: App startet mit dem Notfallzugang für „{anmeldename or 'die Administrator:in'}“ …")
                    meldung, bis = "", time.time() + NOTFALL_WARTEN
                    while time.time() < bis and not meldung:
                        time.sleep(5)
                        zeilen = [z for z in pt.project_logs(srv["endpoint_id"], name, since=seit).splitlines() if "Notfallzugang" in z]
                        meldung = zeilen[-1].strip() if zeilen else ""
                finally:
                    # immer wieder ohne die beiden Werte starten – auch wenn etwas schiefging
                    _redeploy(c, which, normal)
                if "gesetzt" in meldung:
                    c.log(f"✓ {label}: Kennwort für „{anmeldename or 'die Administrator:in'}“ gesetzt – die App läuft wieder ohne Notfallzugang")
                elif meldung:
                    c.log(f"✗ {label}: {meldung.split('Notfallzugang:', 1)[-1].strip()} – die App läuft wieder ohne Notfallzugang")
                else:
                    c.log(f"✗ {label}: Keine Rückmeldung der App im Protokoll von „{name}“ – Kennwort vermutlich nicht gesetzt "
                          "(läuft dort eine App mit dem Kern des neuen Bauportals?)")
        except Exception as ex:  # noqa: BLE001
            c.log(f"✗ Zugang nicht gesetzt: {ex}")
        finally:
            with _running_lock:
                _running.discard(pid)

    threading.Thread(target=go, daemon=True).start()
    return True


def purge(pid, was):
    """Alles entfernen, was die App für ein Projekt angelegt hat. was: Menge aus
    stacks, volumes, images, proxy, repo, packages. Gibt (alles_ok, Zeilen) zurück."""
    from . import buero
    c = Ctx(pid)
    lines, ok = [], True

    def schritt(text, fn):
        nonlocal ok
        try:
            fn()
            lines.append(("ok", text))
        except Exception as ex:  # noqa: BLE001
            ok = False
            lines.append(("fehler", f"{text}: {ex}"))

    image_base = f"ghcr.io/{c.owner}/{c.slug}".lower()
    # Images aus der Zeit vor einem Umbenennen – außer, der alte Name gehört inzwischen einem anderen Projekt
    vergeben = {p["slug"].lower() for p in db.projects() if p["id"] != pid}
    alte = [n for n in c.p.get("alte_namen") or [] if n.lower() not in vergeben and n != c.slug]
    alte_images = [f"ghcr.io/{c.owner}/{n}".lower() for n in alte]
    if c.p.get("kind") == "buero":   # Images und Repository gehören dem Bauportal, nicht dem Büro
        was = set(was) - {"images", "packages", "repo"}
    for which in _which(c):
        label = "Test" if which == "test" else "Produktiv"
        e, srv = c.env(which)
        if not srv:   # aus Zugänge ausgetragen: dort kann die Automatik nichts mehr löschen – kein Grund, das Projekt zu behalten
            lines.append(("hinweis", f"{label}: Der Server steht nicht mehr unter Zugänge – falls es ihn noch gibt, Reste dort von Hand löschen"))
            continue
        weg = buero.server_weg(srv["id"])
        if weg:   # Cloud-Server beim Anbieter gelöscht: Stack, Volumes, Images und sein Proxy Manager sind mit ihm weg
            lines.append(("ok", f"{label}: {srv['name']} gibt es nicht mehr – Stack, Volumes und Images sind mit dem Server gelöscht"))
            if "proxy" in was and c.p.get(f"{which}_proxy_id") and (c.p.get(f"{which}_proxy_npm") or srv.get("npm_id")) in (weg.get("proxy_id"), None):
                lines.append(("ok", f"{label}: Proxy-Host {c.p.get(f'{which}_proxy_domain') or e.get('domain')} lag im Proxy Manager dieses Servers – mit ihm weg"))
                continue
            was_hier = was & {"proxy"}
        else:
            was_hier = was
        pt, ep, name = c.portainer(srv), srv["endpoint_id"], _stack_name(c, which)
        containers, vols, erreichbar = [], set(), not weg
        if erreichbar:
            try:
                containers, vols = pt.stack_leftovers(ep, name)
            except Exception as ex:  # noqa: BLE001 – nicht erreichbar: nichts weiter auf diesem Server versuchen
                erreichbar, ok = False, False
                lines.append(("fehler", f"{label}: {srv['name']} nicht erreichbar – Stack, Volumes und Images dort nicht gelöscht ({ex})"))
        if not erreichbar:
            was_hier = was_hier & {"proxy"}
        if e.get("volume_name"):
            vols.add(e["volume_name"])
        vols |= set(e.get("alte_volumes") or [])   # vor einem Umbenennen benutzt, seitdem nur noch Kopie
        if "stacks" in was_hier:
            st_id = c.p.get(f"{which}_stack_id") or (pt.find_stack(name, ep) or {}).get("Id")
            if st_id:
                schritt(f"{label}: Stack {name} auf {srv['name']} gelöscht", lambda: pt.delete_stack(st_id, ep))
            if containers:
                schritt(f"{label}: {len(containers)} Container entfernt",
                        lambda: [pt.delete_container(ep, x) for x in containers])
        if "volumes" in was_hier and vols:
            schritt(f"{label}: Volumes {', '.join(sorted(vols))} gelöscht", lambda: [pt.delete_volume(ep, v) for v in vols])
        if "images" in was_hier:
            def images():
                ids = set().union(*[pt.images_of_repo(ep, b) for b in [image_base, *alte_images]])
                for i in ids:
                    pt.delete_image(ep, i)
                return ids
            schritt(f"{label}: Images {image_base}… auf {srv['name']} gelöscht", images)
        if "proxy" in was_hier and c.p.get(f"{which}_proxy_id"):
            def proxy():
                npm = c.npm_of(which)
                host = npm.host(c.p[f"{which}_proxy_id"])
                if not host:
                    return
                npm.delete_host(host["id"])
                cert_id = host.get("certificate_id")
                # nur ein Zertifikat genau für diese Domain löschen – Wildcard- und gemeinsam genutzte bleiben
                cert = npm.certificate(cert_id) if isinstance(cert_id, int) and cert_id > 0 else None
                if cert and sorted(cert.get("domain_names", [])) == sorted(host.get("domain_names", [])) \
                        and not npm.cert_in_use(cert_id):
                    npm.delete_certificate(cert_id)
            schritt(f"{label}: Proxy-Host {c.p.get(f'{which}_proxy_domain') or e.get('domain')} samt eigenem Zertifikat gelöscht", proxy)
    org = None
    if "packages" in was:
        def packages():
            nonlocal org
            org = c.gh.is_org(c.owner)
            for name in sorted({x for n in [c.slug, *alte] for x in c.gh.packages_of_repo(c.owner, n, org)}):
                c.gh.delete_package(c.owner, name, org)
        schritt(f"GitHub: Images (ghcr.io/{c.owner}/{c.slug}…) gelöscht", packages)
    if "repo" in was and c.p.get("repo_created"):
        schritt(f"GitHub: Repository {c.owner}/{c.slug} gelöscht", lambda: c.gh.delete_repo(c.owner, c.slug))
    if c.p.get("upload"):
        try:
            os.remove(c.p["upload"])
        except OSError:
            pass
    for st, text in lines:
        c.log(("✓ " if st == "ok" else "✗ ") + text)
    return ok, lines


# ------------------------------------------------------------------ Umzug
def _volume_kopieren(pid, ps, es, quelle, pd, ed, ziel):
    """Inhalt eines Volumes in ein anderes, schon angelegtes übertragen (gleicher oder anderer Server) → Größe in Bytes."""
    tmpdir = os.path.join(db.DATA_DIR, "umzug")
    os.makedirs(tmpdir, exist_ok=True)
    tmp = os.path.join(tmpdir, f"{pid}-{quelle}.tar")
    a = b = None
    try:
        a = ps.volume_container(es, f"deploy-automatik-lesen-{quelle}"[:60], quelle, readonly=True)
        b = pd.volume_container(ed, f"deploy-automatik-schreiben-{ziel}"[:60], ziel)
        with open(tmp, "wb") as fh:
            ps.export_volume(es, a, fh)
        size = os.path.getsize(tmp)
        with open(tmp, "rb") as fh:
            pd.import_volume(ed, b, fh)
        return size
    finally:
        if a:
            ps.remove(es, a)
        if b:
            pd.remove(ed, b)
        if os.path.exists(tmp):
            os.remove(tmp)


def move(pid, which, target_sid, port, remove_old, dns_warten=True):
    """Ein Ziel (Test oder Produktiv) eines Projekts komplett auf einen anderen Docker-Server umziehen:
    alten Stack anhalten, alle Volumes mit Daten übertragen, Stack auf dem neuen Server anlegen, Proxy-Host umstellen,
    danach den alten Server aufräumen. Geht etwas vor dem neuen Start schief, läuft die App am alten Ort weiter."""
    with _running_lock:
        if pid in _running:
            return False
        _running.add(pid)
    threading.Thread(target=_move, args=(pid, which, target_sid, port, remove_old, dns_warten), daemon=True).start()
    return True


def _move(pid, which, target_sid, port, remove_old, dns_warten=True):
    c = Ctx(pid)
    label = "Test" if which == "test" else "Produktiv"
    e, src = c.env(which)
    dst = db.server(target_sid)
    name = _stack_name(c, which)
    created, stopped, src_stack = [], False, None
    try:
        if not src or not dst:
            raise ApiError("Server nicht gefunden.")
        ps, pd = c.portainer(src), c.portainer(dst)
        es, ed = src["endpoint_id"], dst["endpoint_id"]
        c.log(f"Umzug {label}: {src['name']} → {dst['name']} gestartet")
        # --- prüfen
        if pd.find_stack(name, ed):
            raise ApiError(f"Auf {dst['name']} gibt es den Stack {name} schon.")
        owner = pd.used_ports(ed).get(int(port))
        if owner:
            raise ApiError(f"Port {port} auf {dst['name']} ist schon von „{owner}“ belegt.")
        src_stack = c.p.get(f"{which}_stack_id") or (ps.find_stack(name, es) or {}).get("Id")
        if not src_stack:
            raise ApiError(f"Stack {name} auf {src['name']} nicht gefunden.")
        _, own_vols = ps.stack_leftovers(es, name)
        if e.get("volume_name"):
            own_vols.add(e["volume_name"])
        # kopiert werden auch Volumes, die die App als „external“ oder unter anderem Namen nutzt (anonyme nicht);
        # beim Aufräumen danach aber nur die eigenen – mitbenutzte bleiben am alten Ort unangetastet
        vols = own_vols | {v for v in ps.stack_mounts(es, name) if not re.fullmatch(r"[0-9a-f]{64}", v)}
        infos = {v: ps.volume(es, v) for v in sorted(vols)}
        infos = {v: i for v, i in infos.items() if i}
        for v in infos:
            if pd.volume(ed, v):
                raise ApiError(f"Volume {v} gibt es auf {dst['name']} schon – bitte dort erst entfernen.")
        login, token = _registry(c, pd, dst)
        ps.pull_helper(es)
        pd.pull_helper(ed)
        # --- alten Stack anhalten, Daten übertragen
        ps.stop_stack(src_stack, es)
        stopped = True
        c.log(f"Umzug {label}: Stack auf {src['name']} angehalten")
        for v, info in infos.items():
            opts = info.get("Options") or {}
            if opts.get("device") and "bind" in (opts.get("o") or ""):
                pd.ensure_dir(ed, opts["device"])
            pd.create_volume(ed, v, info.get("Labels") or {}, info.get("Driver") or "local", opts)
            created.append(v)
            size = _volume_kopieren(pid, ps, es, v, pd, ed, v)
            c.log(f"Umzug {label}: Volume {v} übertragen ({size / 1048576:.1f} MB)")
        # --- neuen Stack anlegen
        new_e = {**e, "server_id": dst["id"], "server_name": dst["name"], "host": dst["host"], "host_port": int(port)}
        if e.get("stack_type") == "file":
            st = pd.create_file_stack(ed, name, ps.stack_file(src_stack), _stack_env(new_e))
        else:
            st = pd.create_git_stack(ed, name, e.get("repo_url") or c.p["clone_url"], _ref(c, which), _stack_env(new_e),
                                     (login, token) if c.p["private"] else None, interval_of(new_e),
                                     e.get("compose_file") or "docker-compose.yml")
    except Exception as ex:  # noqa: BLE001
        c.log(f"✗ Umzug {label} abgebrochen: {ex}")
        try:
            for v in created:
                pd.delete_volume(ed, v)
            if stopped:
                ps.start_stack(src_stack, es)
                c.log(f"Umzug {label}: App läuft wieder auf {src['name']}")
        except Exception as ex2:  # noqa: BLE001
            c.log(f"✗ Zurückstellen nicht vollständig: {ex2} – bitte in Portainer nachsehen")
        with _running_lock:
            _running.discard(pid)
        return
    # --- ab hier läuft die App am neuen Ort; die restlichen Schritte laufen unabhängig voneinander
    try:
        c.save(**{which: new_e, f"{which}_stack_id": st.get("Id")})
        c.log(f"✓ Umzug {label}: läuft jetzt auf {dst['name']} – http://{dst['host']}:{port}")
        pid_ = c.p.get(f"{which}_proxy_id")
        if pid_:
            try:
                old_npm = c.p.get(f"{which}_proxy_npm") or (db.proxy_for_server(src) or {}).get("id")
                new_px = db.proxy_for_server(dst)
                if new_px and old_npm == new_px["id"]:
                    ziel = _proxy_ziel(c, dst, new_px)
                    c.npm(npm_id=new_px["id"]).update_forward(pid_, ziel, port)
                    c.log(f"Umzug {label}: Proxy-Host {e.get('domain')} zeigt jetzt auf {ziel}:{port}")
                elif new_px:
                    # anderer Proxy Manager: alten Eintrag (samt eigenem Zertifikat) entfernen, dann neu anlegen
                    old = c.npm(npm_id=old_npm)
                    host = old.host(pid_)
                    if host:
                        old.delete_host(pid_)
                        cert_id = host.get("certificate_id")
                        cert = old.certificate(cert_id) if isinstance(cert_id, int) and cert_id > 0 else None
                        if cert and sorted(cert.get("domain_names", [])) == sorted(host.get("domain_names", [])) \
                                and not old.cert_in_use(cert_id):
                            old.delete_certificate(cert_id)
                        c.log(f"Umzug {label}: Proxy-Host im bisherigen Proxy Manager entfernt")
                    c.save(**{f"{which}_proxy_id": None, f"{which}_proxy_domain": None, f"{which}_proxy_npm": None,
                              f"{which}_dns_warten": dns_warten or None})
                    c.log(f"Umzug {label}: " + _proxy(c, which))
            except Wait as ex:
                key = f"{which}_proxy"
                if key not in [s["key"] for s in db.steps(pid)]:  # übernommene Apps haben den Schritt nicht
                    db.steps_neu(pid, [(key, dict(STEPS)[key])])
                db.set_step(pid, key, "wartet", str(ex))
                c.log(f"Umzug {label}: wartet auf den DNS-Eintrag. {ex}")
            except Exception as ex:  # noqa: BLE001
                db.set_step(pid, f"{which}_proxy", "fehler", f"nach dem Umzug: {ex}")
                c.log(f"✗ Umzug {label}: Proxy-Host nicht umgestellt: {ex} – auf der Projektseite „Erneut versuchen“")
        if remove_old:
            try:
                ps.delete_stack(src_stack, es)
                for v in infos:
                    if v in own_vols:
                        ps.delete_volume(es, v)
                other = [w for w in _which(c) if w != which and c.p[w]["server_id"] == src["id"]]
                if not other:  # läuft das andere Ziel noch dort, braucht es die Images weiter
                    for i in ps.images_of_repo(es, f"ghcr.io/{c.owner}/{c.slug}".lower()):
                        try:
                            ps.delete_image(es, i)
                        except ApiError:
                            pass
                c.log(f"Umzug {label}: auf {src['name']} aufgeräumt (Stack, Volumes{'' if other else ', Images'})")
            except Exception as ex:  # noqa: BLE001
                c.log(f"✗ Umzug {label}: Aufräumen auf {src['name']} unvollständig: {ex}")
        else:
            c.log(f"Umzug {label}: alter Stack {name} auf {src['name']} ist angehalten und kann gelöscht werden")
    finally:
        with _running_lock:
            _running.discard(pid)


# ------------------------------------------------------------------ Umbenennen
def rename(pid, neu):
    """App überall umbenennen: Repository, Compose-Vorlage und die Stacks auf den Servern (neu = Kurzname).
    Portainer kann Stacks nicht umbenennen – sie werden unter dem neuen Namen neu angelegt, mit denselben Daten."""
    with _running_lock:
        if pid in _running:
            return False
        _running.add(pid)
    threading.Thread(target=_rename, args=(pid, neu), daemon=True).start()
    return True


def _rename(pid, neu):
    c = Ctx(pid)
    alt = c.slug
    try:
        c.save(umbenennen_fehler="")
        c.log(f"Umbenennen {alt} → {neu} gestartet")
        # --- erst alles prüfen, bevor sich etwas ändert
        ziele = []
        for w in _which(c):
            e, srv = c.env(w)
            if not c.p.get(f"{w}_stack_id"):
                continue
            if _stack_name(c, w) != f"{neu}-{w}":
                if c.portainer(srv).find_stack(f"{neu}-{w}", srv["endpoint_id"]):
                    raise ApiError(f"Auf {srv['name']} gibt es den Stack {neu}-{w} schon.")
                ziele.append(w)
        if neu != alt and c.p.get("repo_created"):
            r = c.gh.repo(c.owner, neu)   # eine Weiterleitung von einem früheren Namen zählt nicht als vergeben
            if r and r["full_name"].lower() == f"{c.owner}/{neu}".lower():
                raise ApiError(f"Repository {c.owner}/{neu} gibt es schon.")
        # --- bisherige Stack-Namen festhalten: bricht es unterwegs ab, stimmt der Stand trotzdem
        for w in _which(c):
            if c.p.get(f"{w}_stack_id"):
                c.save(**{w: {**c.p[w], "stack_name": _stack_name(c, w)}})
            else:   # dort läuft noch nichts: gleich mit den neuen Namen anlegen
                e, v = dict(c.p[w]), f"{neu}-{w}"
                if e.get("volume_name") == f"{alt}-{w}":
                    e.update(volume_name=v, data_path=(e.get("data_path") or "").replace(f"{alt}-{w}", v))
                c.save(**{w: e})
        if neu != alt:
            if c.p.get("repo_created"):
                r = c.gh.rename_repo(c.owner, alt, neu)
                c.save(repo_url=r["html_url"], clone_url=r["clone_url"])
                c.log(f"✓ Repository heißt jetzt {c.owner}/{neu} – GitHub leitet die alte Adresse weiter")
            c.save(slug=neu, alte_namen=[n for n in c.p.get("alte_namen") or [] if n not in (alt, neu)] + [alt])
            db.set_slug(pid, neu)
            c.slug = neu
        for w in ziele:
            _rename_stack(c, w, f"{neu}-{w}")
        if c.p.get("files_commit"):
            _rename_vorlage(c)
        c.log(f"✓ Umbenennen fertig: {neu}")
    except Exception as ex:  # noqa: BLE001
        c.save(umbenennen_fehler=str(ex), umbenennen_ziel=neu)
        c.log(f"✗ Umbenennen nicht vollständig: {ex}")
    finally:
        with _running_lock:
            _running.discard(pid)


def _rename_vorlage(c):
    """Container-Name in der Compose-Vorlage – nur in der eigenen der Automatik; von Hand gemachte bleiben unverändert."""
    pfad = "deploy/compose.template.yml"
    text = c.gh.file_text(c.owner, c.slug, pfad)
    if not text or eigene_vorlage(text):
        c.log("Eigene Compose-Vorlage bleibt unverändert – die Container heißen, wie es dort steht")
        return
    neu = re.sub(r"(?m)^(    container_name: ).*-__APP_ENV__$", lambda m: f"{m[1]}{c.slug}-__APP_ENV__", text)
    if neu != text:
        sha = c.gh.commit_files(c.owner, c.slug, {pfad: neu}, f"Umbenannt in {c.slug} (Compose-Vorlage)")
        c.log(f"Container-Name in der Compose-Vorlage geändert ({sha[:7]}) – Test bekommt ihn mit diesem Build, "
              "Produktiv mit der nächsten Freigabe")


def _rename_stack(c, which, name):
    """Stack unter neuem Namen neu anlegen. Das Daten-Volume (VOLUME_NAME) bleibt, wie es ist; nur Volumes, deren Name
    aus dem Stack-Namen entsteht (<stack>_…), werden kopiert. Geht etwas schief, startet der alte Stack wieder."""
    label = "Test" if which == "test" else "Produktiv"
    e, srv = c.env(which)
    pt, ep = c.portainer(srv), srv["endpoint_id"]
    alt, alt_id = _stack_name(c, which), c.p[f"{which}_stack_id"]
    _, eigene = pt.stack_leftovers(ep, alt)
    vols = {v: name + v[len(alt):] for v in sorted(eigene | pt.stack_mounts(ep, alt)) if v.startswith(f"{alt}_")}
    infos = {v: pt.volume(ep, v) for v in vols}
    for v in vols.values():
        if pt.volume(ep, v):
            raise ApiError(f"{label}: Volume {v} gibt es auf {srv['name']} schon.")
    login, token = _registry(c, pt, srv)
    if vols:
        pt.pull_helper(ep)
    created = []
    try:
        pt.stop_stack(alt_id, ep)
        for v, ziel in vols.items():
            info = infos[v] or {}
            opts = info.get("Options") or {}
            labels = {**(info.get("Labels") or {}), "com.docker.compose.project": name}
            pt.create_volume(ep, ziel, labels, info.get("Driver") or "local", opts)
            created.append(ziel)
            if not opts.get("device"):   # fester Ordner oder Netzlaufwerk: beide Namen zeigen auf dieselben Daten
                size = _volume_kopieren(c.pid, pt, ep, v, pt, ep, ziel)
                c.log(f"{label}: Volume {v} nach {ziel} kopiert ({size / 1048576:.1f} MB)")
        for cid in pt.stack_leftovers(ep, alt)[0]:   # angehaltene Container gäben ihren Namen sonst nicht frei
            pt.delete_container(ep, cid)
        st = pt.create_git_stack(ep, name, c.p["clone_url"], _ref(c, which), _stack_env(e),
                                 (login, token) if c.p["private"] else None, interval_of(e))
    except Exception as ex:  # noqa: BLE001
        try:
            rest = pt.find_stack(name, ep)
            if rest:
                pt.delete_stack(rest["Id"], ep)
            for cid in pt.stack_leftovers(ep, name)[0]:
                pt.delete_container(ep, cid)
            for v in created:
                pt.delete_volume(ep, v)
        except Exception as ex2:  # noqa: BLE001
            c.log(f"✗ {label}: Reste des neuen Stacks nicht ganz entfernt: {ex2}")
        try:
            pt.start_stack(alt_id, ep)
            stand = f"die App läuft wieder als {alt}"
        except Exception as ex3:  # noqa: BLE001
            stand = f"die App ließ sich nicht wieder starten ({ex3}) – bitte den Stack {alt} in Portainer starten"
        raise ApiError(f"{label}: {ex} – {stand}")
    c.save(**{which: {**e, "stack_name": name, "alte_volumes": (e.get("alte_volumes") or []) + list(vols)},
              f"{which}_stack_id": st.get("Id")})
    c.log(f"✓ {label}: läuft jetzt als {name} auf {srv['name']}" + (f", Daten weiter im Volume {e['volume_name']}" if e.get("volume_name") else ""))
    if vols:
        c.log(f"{label}: Die bisherigen Volumes {', '.join(vols)} bleiben als Kopie liegen (werden mit der App gelöscht)")
    try:
        pt.delete_stack(alt_id, ep)
    except ApiError as ex:
        c.log(f"✗ {label}: alter, angehaltener Stack {alt} nicht gelöscht: {ex} – bitte in Portainer löschen")


def _check_std_user(c, which):
    """Nach dem Neustart im Protokoll der App nachsehen, ob der Standard-Benutzer angelegt wurde."""
    label = "Test" if which == "test" else "Produktiv"
    e, srv = c.env(which)
    pt, name = c.portainer(srv), _stack_name(c, which)
    stack_id = c.p.get(f"{which}_stack_id")
    compose = pt.stack_file(stack_id) if stack_id else ""
    if compose and "NOTFALL_KENNWORT" not in compose:
        c.log(f"✗ {label}: Die App kann den Standard-Benutzer nicht anlegen – in ihrer Compose-Datei fehlen "
              "NOTFALL_ANMELDENAME: ${NOTFALL_ANMELDENAME:-} und NOTFALL_KENNWORT: ${NOTFALL_KENNWORT:-} beim Dienst „app“")
        return
    seit, bis, meldung = time.time() - 5, time.time() + NOTFALL_WARTEN, ""
    while time.time() < bis and not meldung:
        time.sleep(5)
        try:
            zeilen = [z for z in pt.project_logs(srv["endpoint_id"], name, since=int(seit)).splitlines()
                      if "Notfallzugang" in z]
        except ApiError:
            zeilen = []
        meldung = zeilen[-1].strip() if zeilen else ""
    su = std_user()
    if "gesetzt" in meldung:
        c.log(f"✓ {label}: Standard-Benutzer „{su[0] if su else ''}“ ist angelegt bzw. hat das Kennwort aus den Einstellungen")
    elif meldung:
        c.log(f"✗ {label}: {meldung.split('Notfallzugang:', 1)[-1].strip()}")
    else:
        c.log(f"✗ {label}: Keine Rückmeldung der App – sie kennt den Standard-Benutzer vermutlich nicht "
              "(nur Apps mit dem Kern des neuen Bauportals, z. B. Casalo, Vereinssoftware)")


def _set_visibility(c, private):
    """Repository öffentlich/privat stellen. Portainer holt den Stack aus Git – bei einem privaten Repository
    braucht es dafür die Zugangsdaten, also werden sie bei allen Git-Stacks mit umgestellt."""
    c.gh.set_private(c.owner, c.slug, private)
    c.save(private=private)
    c.log(f"✓ Repository {c.owner}/{c.slug} ist jetzt {'privat' if private else 'öffentlich'}")
    for which in _which(c):
        e, srv = c.env(which)
        stack_id = c.p.get(f"{which}_stack_id")
        if not stack_id or not srv or e.get("stack_type") == "file":
            continue
        label = "Test" if which == "test" else "Produktiv"
        try:
            pt = c.portainer(srv)
            if private:
                _registry(c, pt, srv)  # falls die Images mit privat werden, kann Portainer sie trotzdem holen
            pt.update_git_stack(stack_id, srv["endpoint_id"], _auth(c))
            c.log(f"{label}: Portainer-Stack holt das Repository jetzt {'mit' if private else 'ohne'} Zugangsdaten")
        except ApiError as ex:  # das andere Ziel trotzdem umstellen
            c.log(f"✗ {label}: Zugangsdaten für das Repository in Portainer nicht {'eingetragen' if private else 'entfernt'} – {ex}. "
                  "Noch einmal: „Einstellungen bearbeiten“ öffnen und speichern")


def resume():
    """Beim Start: Schritte, die beim letzten Beenden mitten im Lauf waren, fortsetzen.
    Läuft vor dem ersten Aufruf der Oberfläche, damit nichts mit neu gestarteten Läufen kollidiert."""
    for p in db.projects():
        for st in db.steps(p["id"]):
            if st["status"] != "läuft":
                continue
            if st["key"] == "self_switch":
                threading.Thread(target=_verify_switch, args=(p["id"],), daemon=True).start()
            else:
                db.set_step(p["id"], st["key"], "offen", "")
                db.add_log(p["id"], "Nach Neustart fortgesetzt")
                start(p["id"])
            break


STEP_FUNCS = {
    "check": step_check,
    "repo": step_repo,
    "files": step_files,
    "actions": step_actions,
    "build": step_build,
    "test_stack": lambda c: _stack(c, "test"),
    "test_proxy": lambda c: _proxy(c, "test"),
    "release": step_release,
    "prod_stack": lambda c: _stack(c, "prod"),
    "prod_proxy": lambda c: _proxy(c, "prod"),
    "self_release": step_self_release,
    "self_wait": step_self_wait,
    "self_switch": step_self_switch,
}
