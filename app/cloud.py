"""Server vorbereiten, Cloud-Anbieter (Hetzner, DigitalOcean, Azure in azure.py) und DNS (Hetzner, Cloudflare).

Ein neuer Server bekommt über das Einrichtungsskript Docker (Daten unter /docker), Portainer und den Nginx Proxy Manager –
per SSH eingefügt oder als cloud-init beim Anbieter. Danach legt die Automatik selbst den API-Schlüssel in Portainer an
und meldet sich beim Proxy Manager an. Kennwörter entstehen hier zufällig und liegen nur verschlüsselt in der Datenbank.
"""
import base64
import secrets
import socket
import time

import requests

from .azure import Azure
from .clients import ApiError, TIMEOUT, _message

PORTAINER_IMAGE = "portainer/portainer-ce:lts"
NPM_IMAGE = "jc21/nginx-proxy-manager:latest"
NPM_STANDARD = ("admin@example.com", "changeme")   # ältere Proxy Manager ohne INITIAL_ADMIN_…


def kennwort(n=24):
    return secrets.token_urlsafe(n)[:n]


def skript(portainer_pw, npm_email, npm_pw, data_root="/docker"):
    """Einrichtungsskript für Debian/Ubuntu – per SSH als root ausführen oder als cloud-init („User data“) einfügen.
    Läuft auch ein zweites Mal ohne Schaden (vorhandene Container bleiben)."""
    pw64 = base64.b64encode(portainer_pw.encode()).decode()
    return f"""#!/bin/bash
# Deploy-Automatik: Server vorbereiten (Docker unter {data_root}, Portainer, Nginx Proxy Manager, WireGuard für den Tunnel zum Büro)
set -e
export DEBIAN_FRONTEND=noninteractive
if ! command -v docker >/dev/null; then
  apt-get update -q && apt-get install -yq curl ca-certificates
  curl -fsSL https://get.docker.com | sh
fi
mkdir -p /etc/docker {data_root}
if ! grep -q '"data-root"' /etc/docker/daemon.json 2>/dev/null; then
  echo '{{"data-root": "{data_root}", "log-driver": "json-file", "log-opts": {{"max-size": "20m", "max-file": "3"}}}}' > /etc/docker/daemon.json
  systemctl restart docker
fi
modprobe wireguard 2>/dev/null && echo wireguard > /etc/modules-load.d/wireguard.conf || true
mkdir -p /root/deploy-automatik
echo '{pw64}' | base64 -d > /root/deploy-automatik/portainer-kennwort
chmod 600 /root/deploy-automatik/portainer-kennwort
docker volume create portainer_data >/dev/null
docker ps -a --format '{{{{.Names}}}}' | grep -qx portainer || docker run -d --name portainer --restart=always \\
  -p 9443:9443 -v /var/run/docker.sock:/var/run/docker.sock -v portainer_data:/data \\
  -v /root/deploy-automatik/portainer-kennwort:/run/kennwort:ro \\
  {PORTAINER_IMAGE} -H unix:///var/run/docker.sock --admin-password-file /run/kennwort
docker ps -a --format '{{{{.Names}}}}' | grep -qx npm || docker run -d --name npm --restart=always \\
  -p 80:80 -p 443:443 -p 81:81 -v npm_data:/data -v npm_letsencrypt:/etc/letsencrypt \\
  --add-host host.docker.internal:host-gateway \\
  -e INITIAL_ADMIN_EMAIL='{npm_email}' -e INITIAL_ADMIN_PASSWORD='{npm_pw}' {NPM_IMAGE}
echo "Deploy-Automatik: Server ist vorbereitet"
"""


# ------------------------------------------------------------ Portainer, NPM
def portainer_schluessel(url, kennwort_admin, verify=False):
    """Mit dem Admin-Kennwort anmelden, API-Schlüssel anlegen, Umgebung suchen → (schlüssel, endpoint_id, version)."""
    s = requests.Session()
    s.verify = verify
    try:
        r = s.post(url + "/api/auth", json={"username": "admin", "password": kennwort_admin}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise ApiError(f"Portainer {url} noch nicht erreichbar: {e}")
    if r.status_code != 200:
        raise ApiError(f"Portainer-Anmeldung: {r.status_code} {_message(r)}")
    s.headers["Authorization"] = "Bearer " + r.json()["jwt"]
    me = s.get(url + "/api/users/me", timeout=TIMEOUT).json()
    r = s.post(url + f"/api/users/{me['Id']}/tokens", json={"description": "Deploy-Automatik", "password": kennwort_admin},
               timeout=TIMEOUT)
    if r.status_code not in (200, 201):
        raise ApiError(f"Portainer API-Schlüssel: {r.status_code} {_message(r)}")
    key = r.json()["rawAPIKey"]
    eps = s.get(url + "/api/endpoints", timeout=TIMEOUT).json()
    if not eps:   # ältere Portainer legen die lokale Umgebung nicht selbst an
        r = s.post(url + "/api/endpoints", data={"Name": "local", "EndpointCreationType": 1}, timeout=TIMEOUT)
        eps = [r.json()] if r.status_code in (200, 201) else []
    if not eps:
        raise ApiError("Portainer hat keine Docker-Umgebung")
    return key, int(eps[0]["Id"])


def npm_anmelden(url, email, pw):
    """Anmeldung beim neuen Proxy Manager; kennt er die Werte nicht, die alten Standardwerte nehmen und ersetzen."""
    def token(e, p):
        r = requests.post(url + "/api/tokens", json={"identity": e, "secret": p}, timeout=TIMEOUT)
        return r.json().get("token") if r.status_code == 200 else None
    try:
        if token(email, pw):
            return
        t = token(*NPM_STANDARD)
    except requests.RequestException as e:
        raise ApiError(f"Proxy Manager {url} noch nicht erreichbar: {e}")
    if not t:
        raise ApiError("Anmeldung am Proxy Manager nicht möglich")
    h = {"Authorization": "Bearer " + t}
    requests.put(url + "/api/users/1", headers=h, json={"name": "Administrator", "nickname": "Admin", "email": email,
                                                       "roles": ["admin"], "is_disabled": False}, timeout=TIMEOUT)
    r = requests.put(url + "/api/users/1/auth", headers=h, json={"type": "password", "current": NPM_STANDARD[1], "secret": pw},
                     timeout=TIMEOUT)
    if r.status_code != 200:
        raise ApiError(f"Proxy Manager: Kennwort nicht gesetzt ({_message(r)})")


# ------------------------------------------------------------------ Hetzner
class _Api:
    def __init__(self, base, token):
        self.base = base
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _req(self, method, path, ok=(200, 201, 202, 204), **kw):
        try:
            r = self.s.request(method, self.base + path, timeout=TIMEOUT, **kw)
        except requests.RequestException as e:
            raise ApiError(f"{self.base} nicht erreichbar: {e}")
        if r.status_code not in ok:
            raise ApiError(f"{self.NAME} {method} {path}: {r.status_code} {_message(r)}")
        return r


class Hetzner(_Api):
    NAME = "Hetzner"

    def __init__(self, token):
        super().__init__("https://api.hetzner.cloud/v1", token)

    def typen(self):
        """Servertypen mit genug Speicher fürs Bauportal (ab 8 GB), je Standort mit Monats- und Stundenpreis (brutto)."""
        out = []
        for t in self._req("GET", "/server_types", params={"per_page": 50}).json()["server_types"]:
            if t.get("deprecated") or t["memory"] < 8 or t.get("architecture", "x86") != "x86":
                continue
            for p in t["prices"]:
                out.append({"name": t["name"], "cpu": t["cores"], "ram": t["memory"], "disk": t["disk"], "ort": p["location"],
                            "monat": float(p["price_monthly"]["gross"]), "stunde": float(p["price_hourly"]["gross"])})
        return sorted(out, key=lambda x: (x["monat"], x["ort"]))

    @staticmethod
    def _regeln(ips):
        """Nur 80/443 (Proxy Manager) und SSH offen; Portainer (9443) und Proxy-Manager-Verwaltung (81) nur von den freigeschalteten
        Adressen (die Automatik und wer sie freischaltet). Die Ports der Apps bleiben zu – der Proxy Manager erreicht sie auf demselben Server."""
        alle = ["0.0.0.0/0", "::/0"]
        frei = [f"{ip}/32" if ":" not in ip else f"{ip}/128" for ip in ips if ip] or alle
        regel = lambda port, quellen: {"direction": "in", "protocol": "tcp", "port": port, "source_ips": quellen}
        return [regel("22", alle), regel("80", alle), regel("443", alle), regel("9443", frei), regel("81", frei)]

    def firewall(self, name, ips, ort=None):
        return self._req("POST", "/firewalls", json={"name": name, "rules": self._regeln(ips)}).json()["firewall"]["id"]

    def firewall_setzen(self, firewall_id, ips):
        """ips leer = 9443 und 81 für alle offen (nur „auf Zeit öffnen“ ruft das so)."""
        self._req("POST", f"/firewalls/{firewall_id}/actions/set_rules", json={"rules": self._regeln(ips)})

    def anlegen(self, name, typ, ort, user_data, firewall_id=None):
        j = self._req("POST", "/servers", json={"name": name, "server_type": typ, "location": ort, "image": "debian-12",
                                                "user_data": user_data, "start_after_create": True,
                                                "firewalls": [{"firewall": firewall_id}] if firewall_id else [],
                                                "public_net": {"enable_ipv4": True, "enable_ipv6": True}}).json()
        return {"id": j["server"]["id"], "ip": j["server"]["public_net"]["ipv4"]["ip"]}

    def server(self, sid, firewall_id=None):
        r = self._req("GET", f"/servers/{sid}", ok=(200, 404))
        return r.json()["server"] if r.status_code == 200 else None

    def loeschen(self, sid, firewall_id=None):
        if sid:
            self._req("DELETE", f"/servers/{sid}", ok=(200, 204, 404))
        if firewall_id:   # erst frei, wenn der Server weg ist
            for _ in range(12):
                if self._req("DELETE", f"/firewalls/{firewall_id}", ok=(200, 204, 404, 409, 422)).status_code != 422:
                    break
                time.sleep(5)

    def umbenennen(self, sid, name):
        """Name des Servers bei Hetzner (gültiger Hostname, eindeutig im Projekt)."""
        self._req("PUT", f"/servers/{sid}", json={"name": name})
        return True

    # DNS (Hetzner Console, seit 11/2025 in der Cloud-API)
    def zonen(self):
        return [z["name"] for z in self._req("GET", "/zones", params={"per_page": 100}).json().get("zones", [])]

    def a_eintrag(self, zone, name, ip):
        self._req("DELETE", f"/zones/{zone}/rrsets/{name}/A", ok=(200, 201, 204, 404))
        self._req("POST", f"/zones/{zone}/rrsets", json={"name": name, "type": "A", "ttl": 300, "records": [{"value": ip}]})


class DigitalOcean(_Api):
    NAME = "DigitalOcean"

    def __init__(self, token):
        super().__init__("https://api.digitalocean.com/v2", token)

    def typen(self):
        out = []
        for t in self._req("GET", "/sizes", params={"per_page": 200}).json()["sizes"]:
            if not t.get("available") or t["memory"] < 8192 or not t["slug"].startswith("s-"):
                continue
            for ort in t["regions"]:
                out.append({"name": t["slug"], "cpu": t["vcpus"], "ram": t["memory"] // 1024, "disk": t["disk"], "ort": ort,
                            "monat": float(t["price_monthly"]), "stunde": float(t["price_hourly"])})
        return sorted(out, key=lambda x: (x["monat"], x["ort"]))

    def firewall(self, name, ips, ort=None):
        return None   # DigitalOcean: Cloud-Firewall von Hand (Ports 22, 80, 443 offen; 9443 und 81 nur für die Automatik)

    def anlegen(self, name, typ, ort, user_data, firewall_id=None):
        j = self._req("POST", "/droplets", json={"name": name, "size": typ, "region": ort, "image": "debian-12-x64",
                                                 "user_data": user_data, "ipv6": True}).json()
        return {"id": j["droplet"]["id"], "ip": ""}

    def server(self, sid, firewall_id=None):
        r = self._req("GET", f"/droplets/{sid}", ok=(200, 404))
        if r.status_code != 200:
            return None
        d = r.json()["droplet"]
        ip = next((n["ip_address"] for n in d["networks"].get("v4", []) if n["type"] == "public"), "")
        return {"status": d["status"], "public_net": {"ipv4": {"ip": ip}}}

    def loeschen(self, sid, firewall_id=None):
        self._req("DELETE", f"/droplets/{sid}", ok=(200, 204, 404))

    def umbenennen(self, sid, name):
        self._req("POST", f"/droplets/{sid}/actions", json={"type": "rename", "name": name})
        return True


ANBIETER = {"hetzner": (Hetzner, "Hetzner Cloud", "hcloud_token"), "do": (DigitalOcean, "DigitalOcean", "do_token"),
            "azure": (Azure, "Microsoft Azure", "azure_konto")}


class Cloudflare(_Api):
    NAME = "Cloudflare"

    def __init__(self, token):
        super().__init__("https://api.cloudflare.com/client/v4", token)

    def zonen(self):
        return [z["name"] for z in self._req("GET", "/zones", params={"per_page": 50}).json().get("result", [])]

    def a_eintrag(self, zone, name, ip):
        zid = self._req("GET", "/zones", params={"name": zone}).json()["result"][0]["id"]
        fqdn = zone if name == "@" else f"{name}.{zone}"
        alt = self._req("GET", f"/zones/{zid}/dns_records", params={"type": "A", "name": fqdn}).json()["result"]
        body = {"type": "A", "name": fqdn, "content": ip, "ttl": 300, "proxied": False}
        if alt:
            self._req("PUT", f"/zones/{zid}/dns_records/{alt[0]['id']}", json=body)
        else:
            self._req("POST", f"/zones/{zid}/dns_records", json=body)


def dns_setzen(get_setting, domain, ip):
    """A-Eintrag domain → ip bei dem DNS-Anbieter, der die Zone verwaltet. Gibt einen Text zurück; None = kein Anbieter zuständig."""
    for cls, key in ((Hetzner, "hcloud_token"), (Cloudflare, "cloudflare_token")):
        token = get_setting(key)
        if not token:
            continue
        api = cls(token)
        try:
            zonen = api.zonen()
        except ApiError:
            continue
        zone = next((z for z in sorted(zonen, key=len, reverse=True) if domain == z or domain.endswith("." + z)), None)
        if zone:
            name = "@" if domain == zone else domain[: -len(zone) - 1]
            api.a_eintrag(zone, name, ip)
            return f"{cls.NAME}: {domain} → {ip}"
    return None


def zeigt_auf(domain):
    """IPv4-Adressen, auf die eine Domain gerade zeigt (leer: noch nicht eingetragen)."""
    try:
        return sorted({a[4][0] for a in socket.getaddrinfo(domain, None, socket.AF_INET)})
    except OSError:
        return []


def warten_bis(fn, sekunden, pause=10):
    ende = time.time() + sekunden
    letzter = None
    while time.time() < ende:
        try:
            return fn()
        except ApiError as e:
            letzter = e
        time.sleep(pause)
    raise letzter or ApiError("Zeit abgelaufen")


def eigene_ip():
    """Öffentliche Adresse, unter der die Deploy-Automatik ins Internet geht (für die Firewall des neuen Servers)."""
    try:
        return requests.get("https://api.ipify.org", timeout=10).text.strip()
    except requests.RequestException:
        return ""
