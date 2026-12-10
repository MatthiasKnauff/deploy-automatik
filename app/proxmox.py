"""Proxmox VE eines Standorts (10.12.2026, Menü Hardware → Server → Instanzen, Entscheidung N2-B): mit einem API-Token liest die
Automatik die Gäste (LXC und VMs) mit Name, Status und Adressen – nur lesen (Rolle PVEAuditor reicht). Die Docker-Server
unter „Konten“ werden über ihre Adresse dem Gast zugeordnet. Gelesen wird beim Einlesen und stündlich im Wächter, das Menü
liest nur den gemerkten Stand (keine Abfrage beim Seitenaufruf)."""
import re
import time

import requests
import urllib3

from . import db
from .clients import ApiError, _message

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class Proxmox:
    def __init__(self, url, token_id, secret, verify_tls=False):
        self.url = url.rstrip("/")
        self.h = {"Authorization": f"PVEAPIToken={token_id}={secret}"}
        self.verify = verify_tls

    def _get(self, pfad):
        try:
            r = requests.get(f"{self.url}/api2/json{pfad}", headers=self.h, verify=self.verify, timeout=15)
        except requests.RequestException as e:
            raise ApiError(f"Proxmox {self.url} nicht erreichbar: {e}")
        if r.status_code != 200:
            raise ApiError(f"Proxmox {pfad}: {r.status_code} {_message(r)}")
        return r.json().get("data")

    def version(self):
        return (self._get("/version") or {}).get("version", "?")

    def gaeste(self):
        out = []
        for n in self._get("/nodes") or []:
            node = n["node"]
            for typ in ("lxc", "qemu"):
                for g in self._get(f"/nodes/{node}/{typ}") or []:
                    vmid = str(g["vmid"])
                    out.append({"node": node, "vmid": vmid, "typ": "LXC" if typ == "lxc" else "VM", "name": g.get("name", vmid),
                                "status": g.get("status", ""), "ips": self._ips(node, typ, vmid),
                                "cpus": g.get("cpus") or g.get("maxcpu"), "ram": round((g.get("maxmem") or 0) / 2**30, 1)})
        return sorted(out, key=lambda g: int(g["vmid"]))

    def _ips(self, node, typ, vmid):
        """Adressen: LXC über /interfaces (laufend), sonst aus der Konfiguration (ip=…/24); VM über den Gast-Agenten, wenn er läuft."""
        ips = []
        try:
            if typ == "lxc":
                for i in self._get(f"/nodes/{node}/lxc/{vmid}/interfaces") or []:
                    ips += [a.split("/")[0] for a in [i.get("inet")] if a and not a.startswith("127.")]
            else:
                erg = self._get(f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces") or {}
                for i in erg.get("result") or []:
                    ips += [a["ip-address"] for a in i.get("ip-addresses") or []
                            if a.get("ip-address-type") == "ipv4" and not a["ip-address"].startswith("127.")]
        except ApiError:
            pass
        if not ips:
            try:
                conf = self._get(f"/nodes/{node}/{typ}/{vmid}/config") or {}
                ips = [m for k, v in conf.items() if re.match(r"(net|ipconfig)\d+$", k) for m in re.findall(r"ip=(\d+\.\d+\.\d+\.\d+)", str(v))]
            except ApiError:
                pass
        return ips


def einlesen(sid):
    """Gäste eines Standorts lesen, merken und Docker-Server über ihre Adresse zuordnen → Zahl der zugeordneten Server."""
    s = db.standort(sid)
    if not s or not s["url"] or not s["token_id"]:
        raise ApiError("Für diesen Standort ist noch kein Proxmox-Zugang eingetragen.")
    try:
        gaeste = Proxmox(s["url"], s["token_id"], s["token_secret"], s["verify_tls"]).gaeste()
    except ApiError as ex:
        db.standort_gaeste(sid, None, str(ex))
        raise
    db.standort_gaeste(sid, gaeste)
    n = 0
    for srv in db.servers():
        g = next((g for g in gaeste if srv["host"] in g["ips"]), None)
        if g:
            db.server_standort(srv["id"], sid, g["vmid"])
            n += 1
    return n


def alle_einlesen():
    """Stündlich vom Wächter: alle Standorte mit Zugang; Fehler bleiben am Standort stehen."""
    for s in db.standorte():
        if s["url"] and s["token_id"] and time.time() - (s["stand"] or 0) > 3000:
            try:
                einlesen(s["id"])
            except ApiError:
                pass
