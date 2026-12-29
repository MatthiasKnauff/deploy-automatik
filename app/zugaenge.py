"""Seite „Zugänge“: alle Zugänge an einer Stelle (Entscheidung 08.12.2026, Mock „Zugänge verwalten“ Z1 B, Z2 A) –
Cloud-Anbieter und DNS, GitHub, Docker-Server (Portainer), Proxy Manager. Stand prüfen, Token ersetzen (erst geprüft, dann
gespeichert), entfernen mit Hinweis, wer den Zugang noch braucht; Links auf die Konfigurationsseiten der Anbieter.
Tokens liegen nur verschlüsselt in der Datenbank und gehen nie an den Browser."""
import json
import time

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import azure, azure_guthaben, cloud, db, gdrive, melden, runner
from .clients import ApiError, GitHub, Portainer, ProxyManager
from .main import login_required

bp = Blueprint("zugaenge", __name__)

# Konfigurationsseiten der Anbieter (Hetzner braucht für tiefere Links die Projekt-Nummer – die liefert die API nicht)
LINKS = {
    "hcloud_token": [("Console", "https://console.hetzner.com/projects"),
                     ("API-Tokens", "https://console.hetzner.com/projects"),
                     ("Rechnungen & Limits", "https://accounts.hetzner.com/invoice")],
    "do_token": [("Droplets", "https://cloud.digitalocean.com/droplets"), ("Firewalls", "https://cloud.digitalocean.com/networking/firewalls"),
                 ("API-Tokens", "https://cloud.digitalocean.com/account/api/tokens"), ("Rechnungen", "https://cloud.digitalocean.com/account/billing")],
    "cloudflare_token": [("Dashboard", "https://dash.cloudflare.com/"), ("API-Tokens", "https://dash.cloudflare.com/profile/api-tokens")],
    "github_token": [("Tokens", "https://github.com/settings/tokens"),
                     ("Neues Token", "https://github.com/settings/tokens/new?scopes=repo,workflow,write:packages,delete:packages,delete_repo&description=Deploy-Automatik")],
}
NEU = {"hcloud_token": ("Konto anlegen", "https://accounts.hetzner.com/signUp"), "do_token": ("Konto anlegen", "https://cloud.digitalocean.com/registrations/new"),
       "cloudflare_token": ("Konto anlegen", "https://dash.cloudflare.com/sign-up")}
CLOUD = [("hcloud_token", "Hetzner Cloud", "Server, Firewall, DNS"), ("do_token", "DigitalOcean", "Server"),
         ("cloudflare_token", "Cloudflare", "DNS")]


def server_links(d):
    """Links auf den Server eines Server-Projekts beim Anbieter."""
    if d.get("anbieter") == "do" and d.get("cloud_id"):
        return [("Beim Anbieter öffnen", f"https://cloud.digitalocean.com/droplets/{d['cloud_id']}"),
                ("Firewalls", "https://cloud.digitalocean.com/networking/firewalls")]
    if d.get("anbieter") == "azure" and d.get("cloud_id") and azure.angemeldet():
        return [("Im Azure-Portal öffnen", azure.Azure(azure.konto()).portal(d["cloud_id"]))]
    if d.get("anbieter") == "hetzner" and d.get("cloud_id"):
        return [("Hetzner Console (Projekt → Server)", "https://console.hetzner.com/projects")]
    return []


def azure_gh(d):
    """Guthaben-Stand für die Seite eines Azure-Servers (zuletzt geprüft, ohne neue Abfrage)."""
    if d.get("anbieter") != "azure":
        return None
    g = azure_guthaben.stand()
    return {**g, "text": azure_guthaben.text(g)} if g else None


def _stand():
    try:
        return json.loads(db.get_setting("zugang_stand") or "{}")
    except ValueError:
        return {}


def _merken(k, ok, text):
    s = _stand()
    s[k] = {"ok": ok, "text": text, "ts": time.time()}
    db.set_setting("zugang_stand", json.dumps(s))


def _pruefen_token(k, token):
    """Ein Token prüfen – Text für die Liste, ApiError bei Fehler."""
    if k in ("hcloud_token", "do_token"):
        art = "hetzner" if k == "hcloud_token" else "do"
        typen = cloud.ANBIETER[art][0](token).typen()
        t = f"{len({x['name'] for x in typen})} Servertypen in {len({x['ort'] for x in typen})} Standorten"
        if art == "hetzner":
            try:
                t += f" · {len(cloud.Hetzner(token).zonen())} DNS-Zonen"
            except ApiError:
                t += " · DNS-Zonen nicht lesbar"
        return t
    if k == "cloudflare_token":
        return f"{len(cloud.Cloudflare(token).zonen())} Zonen"
    if k == "github_token":
        login, scopes = GitHub(token).user()
        fehlt = [s for s in ("repo", "workflow", "write:packages") if scopes is not None and s not in scopes]
        if fehlt:
            raise ApiError(f"angemeldet als {login}, aber dem Token fehlen Rechte: {', '.join(fehlt)}")
        return f"angemeldet als {login}"
    raise ApiError("unbekannter Zugang")


def _pruefen(k):
    if k.startswith("server:"):
        s = db.server(int(k.split(":")[1]))
        if not s:
            return
        try:
            v = Portainer(s["url"], s["api_key"], s["verify_tls"]).version()
            _merken(k, True, f"Portainer erreichbar (Docker {v})")
        except Exception as ex:  # noqa: BLE001 – jede Störung ist ein Stand für die Liste
            _merken(k, False, str(ex))
        return
    if k.startswith("proxy:"):
        x = db.proxy(int(k.split(":")[1]))
        if not x:
            return
        try:
            _merken(k, True, f"angemeldet · {len(ProxyManager(x['url'], x['email'], x['password']).certificates())} Zertifikate")
        except Exception as ex:  # noqa: BLE001
            _merken(k, False, str(ex))
        return
    if k == "azure_konto":
        if azure.angemeldet():
            try:
                _merken(k, True, azure.Azure(azure.konto()).pruefen())
            except ApiError as ex:
                _merken(k, False, str(ex))
        return
    token = db.get_setting(k)
    if not token:
        return
    try:
        _merken(k, True, _pruefen_token(k, token))
    except ApiError as ex:
        _merken(k, False, str(ex))


def _brauchen(k):
    """Wer den Zugang noch braucht (für die Rückfrage beim Entfernen)."""
    art = {"hcloud_token": "hetzner", "do_token": "do"}.get(k)
    out = []
    for p in db.projects():
        d = p["data"]
        if art and d.get("kind") == "server" and d.get("anbieter") == art and d.get("cloud_id") and not d.get("geloescht"):
            out.append(f"Server „{p['name']}“ (Kostensperre und Löschen laufen nur mit diesem Token)")
        if k == "github_token" and d.get("kind") not in ("buero", "server"):
            out.append(f"Projekt „{p['name']}“")
    return out


@bp.get("/zugaenge")
@login_required
def zugaenge():
    st = _stand()
    cloud_z = [{"k": k, "name": n, "wozu": w, "da": bool(db.get_setting(k)), "stand": st.get(k), "links": LINKS[k], "neu": NEU[k]}
               for k, n, w in CLOUD]
    gh = {"k": "github_token", "da": bool(db.get_setting("github_token")), "stand": st.get("github_token"), "links": LINKS["github_token"],
          "owner": db.get_setting("github_owner")}
    pxs = {x["id"]: x for x in db.proxies()}
    servers = [{**s, "stand": st.get(f"server:{s['id']}")} for s in db.servers()]
    proxies = [{**x, "stand": st.get(f"proxy:{x['id']}")} for x in pxs.values()]
    google = {"eingerichtet": gdrive.eingerichtet(), "angemeldet": gdrive.angemeldet(), "email": gdrive.email(),
              "client_id": db.get_setting("gdrive_client_id"), "ordner": "", "fehler": ""}
    if google["angemeldet"]:
        try:
            google["ordner"] = gdrive.link_ordner()
            google["anzahl"] = len(gdrive.dateien(gdrive.ordner_wurzel()))
        except ApiError as ex:
            google["fehler"] = str(ex)
    k = azure.konto()
    az = {"angemeldet": azure.angemeldet(), "email": k.get("email", ""), "sub": k.get("sub", ""), "abo": k.get("abo_name", ""),
          "stand": st.get("azure_konto"), "abos": [], "fehler": "", "gh": azure_guthaben.stand(), "zuschuss": azure_guthaben.zuschuss(),
          "heute": time.strftime("%Y-%m-%d"), "mfa": azure.mfa_noetig(), "mit_mfa": k.get("mfa")}
    if az["gh"]:
        az["gh"]["text"] = azure_guthaben.text(az["gh"])
    if az["angemeldet"] and not az["sub"]:
        try:
            az["abos"] = azure.Azure(k).abos()
        except ApiError as ex:
            az["fehler"] = str(ex)
    mail = {k: db.get_setting(k) for k in melden.FELDER}
    mail.update(kennwort=bool(db.get_setting("smtp_kennwort")), stand=st.get("smtp"), prozent=melden.schwelle(),
                anlaesse=[(a, t.format(p=melden.schwelle()), melden.an(a)) for a, t in melden.ANLAESSE])
    return render_template("zugaenge.html", cloud_z=cloud_z, gh=gh, servers=servers, proxies=proxies, pxs=pxs, jetzt=time.time(), mail=mail, google=google, az=az)


@bp.post("/zugaenge/pruefen")
@login_required
def pruefen():
    k = request.form.get("k", "")
    keys = [k] if k else [x for x, _, _ in CLOUD] + ["azure_konto", "github_token"] + [f"server:{s['id']}" for s in db.servers()] + [f"proxy:{x['id']}" for x in db.proxies()]
    for x in keys:
        _pruefen(x)
    st = _stand()
    schlecht = [x for x in keys if st.get(x) and not st[x]["ok"]]
    flash("Geprüft." + (f" {len(schlecht)} mit Störung." if schlecht else " Alles in Ordnung."), "fehler" if schlecht else "ok")
    return redirect(url_for("zugaenge.zugaenge"))


@bp.post("/zugaenge/token")
@login_required
def token():
    f = request.form
    k, t = f.get("k", ""), f.get("token", "").strip()
    if k not in LINKS:
        return redirect(url_for("zugaenge.zugaenge"))
    if k == "github_token" and "github_owner" in f:
        db.set_setting("github_owner", f.get("github_owner", "").strip())
    if t:
        try:
            text = _pruefen_token(k, t)   # erst prüfen, dann speichern – ein falsches Token ersetzt nie ein gutes
        except ApiError as ex:
            flash(f"Nicht gespeichert – das neue Token geht nicht: {ex}", "fehler")
            return redirect(url_for("zugaenge.zugaenge"))
        db.set_setting(k, t)
        _merken(k, True, text)
        if k == "github_token" and not db.get_setting("github_owner"):
            db.set_setting("github_owner", GitHub(t).user()[0])
        flash(f"Gespeichert und geprüft: {text}", "ok")
        if k == "github_token":
            wer = GitHub(t).user()
            erneuert, fehler = runner.registries_erneuern(*wer, t)
            stacks, fehler2 = runner.git_anmeldungen_erneuern(*wer, t)
            fehler += fehler2
            if erneuert:
                flash("Neues Token auch in Portainer übernommen: " + ", ".join(erneuert), "ok")
            if stacks:
                flash("Private Repositorys holt Portainer jetzt mit dem neuen Token: " + ", ".join(stacks), "ok")
            for x in fehler:
                flash(f"Token in Portainer nicht erneuert – {x}", "fehler")
    else:
        flash("Gespeichert.", "ok")
    return redirect(url_for("zugaenge.zugaenge"))


@bp.post("/zugaenge/entfernen")
@login_required
def entfernen():
    k = request.form.get("k", "")
    if k not in LINKS:
        return redirect(url_for("zugaenge.zugaenge"))
    wer = _brauchen(k)
    if wer and request.form.get("trotzdem") != "1":
        flash("Nicht entfernt – gebraucht von: " + "; ".join(wer[:6]) + (" …" if len(wer) > 6 else "")
              + ". Zum Entfernen „trotzdem“ anhaken.", "fehler")
        return redirect(url_for("zugaenge.zugaenge") + f"#{k}")
    db.set_setting(k, "")
    s = _stand()
    s.pop(k, None)
    db.set_setting("zugang_stand", json.dumps(s))
    flash("Zugang entfernt. Beim Anbieter gilt das Token weiter, bis du es dort löschst.", "ok")
    return redirect(url_for("zugaenge.zugaenge"))


@bp.post("/zugaenge/mail")
@login_required
def mail():
    f = request.form
    for k in melden.FELDER:
        db.set_setting(k, f.get(k, "").strip())
    if f.get("smtp_kennwort"):
        db.set_setting("smtp_kennwort", f["smtp_kennwort"])
    db.set_setting("meldung_aus", ",".join(a for a, _ in melden.ANLAESSE if f.get(f"an_{a}") != "1"))
    db.set_setting("meldung_prozent", f.get("prozent", "").strip() or "80")   # danach auf 10–99 begrenzt
    db.set_setting("meldung_prozent", str(melden.schwelle()))
    if f.get("test"):
        try:
            melden.senden("Testmail", "So kommen die Warnungen der Kostensperre an.")
            _merken("smtp", True, f"Testmail an {db.get_setting('smtp_an')} verschickt")
            flash(f"Gespeichert – Testmail an {db.get_setting('smtp_an')} verschickt.", "ok")
        except Exception as ex:  # noqa: BLE001 – jede Störung des Mailservers zeigen
            _merken("smtp", False, str(ex))
            flash(f"Gespeichert, aber die Testmail ging nicht: {ex}", "fehler")
    else:
        flash("Gespeichert.", "ok")
    return redirect(url_for("zugaenge.zugaenge") + "#mail")
