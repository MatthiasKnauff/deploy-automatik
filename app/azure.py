"""Microsoft Azure als Cloud-Anbieter (09.12.2026): Anmeldung mit dem Microsoft-Konto über den Geräte-Code
(microsoft.com/devicelogin) – kein Schlüssel zum Abschreiben. Benutzt wird der öffentliche Client der Azure CLI; die Automatik
bekommt damit genau die Rechte der angemeldeten Person im gewählten Abonnement. Das Refresh-Token liegt verschlüsselt in der
Datenbank (db.SECRET_SETTINGS „azure_konto“) und verlängert sich bei jeder Nutzung (die stündliche Prüfung hält es frisch).

Jeder Server bekommt eine eigene Ressourcengruppe „da-<name>“ mit Netzwerk-Sicherheitsgruppe (Firewall), Netz, fester
öffentlicher IPv4, Netzwerkkarte, Festplatte und VM (Debian 12). Löschen = Ressourcengruppe löschen – nichts bleibt liegen.
Anhalten (deallocate) stoppt die Kosten der VM; Festplatte und feste IP kosten weiter (kosten.ZUSATZ), die IP bleibt gleich."""
import base64
import json
import re
import time

import requests

from . import db
from .clients import ApiError, TIMEOUT, _message

CLIENT = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"   # öffentlicher Client der Azure CLI (Geräte-Code, kein Geheimnis)
SCOPE = "https://management.azure.com/.default offline_access openid profile"
LOGIN = "https://login.microsoftonline.com"
MGMT = "https://management.azure.com"
PREISE = "https://prices.azure.com/api/retail/prices"
KEY = "azure_konto"
ORTE = {"germanywestcentral": "Frankfurt", "westeurope": "Amsterdam", "northeurope": "Dublin"}   # Frankfurt zuerst (Vorgabe)
GROESSEN = re.compile(r"^Standard_(B\d+(a|l)?s_v2|D\d+(a)?s_v5|E\d+(a)?s_v5)$")   # Bs v2, Dsv5/Dasv5, Esv5/Easv5
MWST = 1.19            # Azure nennt netto – die Automatik rechnet überall brutto
DISK_GB = 128          # Standard SSD (E10) für System und /docker
V = {"res": "2021-04-01", "net": "2023-09-01", "vm": "2023-09-01", "sub": "2022-12-01"}
_preis_cache = {}


# ------------------------------------------------------------------ Anmeldung
def konto():
    try:
        return json.loads(db.get_setting(KEY) or "{}")
    except ValueError:
        return {}


def angemeldet():
    return bool(konto().get("refresh_token"))


def _post(url, data):
    try:
        return requests.post(url, data=data, timeout=30)
    except requests.RequestException as e:
        raise ApiError(f"Microsoft nicht erreichbar: {e}")


MFA_CLAIMS = '{"access_token":{"amr":{"values":["mfa"]}}}'


def mfa_noetig():
    """Hat Azure eine Änderung abgelehnt, weil die Anmeldung ohne zweiten Faktor war? (seit 2025 Pflicht für Schreibzugriffe)"""
    return bool(db.get_setting("azure_claims"))


def anmelden_start():
    """Mit gemerkter MFA-Forderung fragt Microsoft beim Anmelden nach dem zweiten Faktor (bzw. lässt ihn erst einrichten)."""
    daten = {"client_id": CLIENT, "scope": SCOPE}
    if db.get_setting("azure_claims"):
        daten["claims"] = db.get_setting("azure_claims")
    r = _post(f"{LOGIN}/organizations/oauth2/v2.0/devicecode", daten)
    if r.status_code != 200:
        raise ApiError(f"Microsoft: {r.status_code} {_message(r)}")
    j = r.json()
    db.set_setting("azure_geraet", json.dumps({"code": j["device_code"], "bis": time.time() + int(j.get("expires_in", 900))}))
    return {"code": j["user_code"], "url": j.get("verification_uri") or "https://microsoft.com/devicelogin", "abstand": int(j.get("interval", 5))}


def anmelden_warten():
    """Einmal nachfragen: 'ok' (angemeldet), 'warten', oder ApiError (abgelehnt/abgelaufen)."""
    try:
        g = json.loads(db.get_setting("azure_geraet") or "{}")
    except ValueError:
        g = {}
    if not g or time.time() > g.get("bis", 0):
        raise ApiError("Der Code ist abgelaufen – bitte neu anmelden.")
    r = _post(f"{LOGIN}/organizations/oauth2/v2.0/token", {"client_id": CLIENT, "device_code": g["code"],
                                                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code == 200:
        db.set_setting("azure_geraet", "")
        db.set_setting("azure_claims", "")
        alt = konto()
        k = _speichern(j, {})
        abos = Azure(k).abos()
        if alt.get("sub") in {a["id"] for a in abos}:   # neu angemeldet (z. B. mit MFA): gewähltes Abonnement bleibt
            k.update(sub=alt["sub"], abo_name=alt.get("abo_name", ""))
            db.set_setting(KEY, json.dumps(k))
        elif len(abos) == 1:
            abo_setzen(abos[0]["id"])
        return "ok"
    if j.get("error") in ("authorization_pending", "slow_down"):
        return "warten"
    db.set_setting("azure_geraet", "")
    raise ApiError({"authorization_declined": "Bei Microsoft abgebrochen – bei „Microsoft Azure CLI“ mit „Weiter“ bestätigen und neu anmelden.", "expired_token": "Der Code ist abgelaufen – bitte neu anmelden."}
                   .get(j.get("error"), f"Microsoft: {j.get('error_description') or j.get('error') or r.status_code}"))


def _speichern(j, alt):
    k = dict(alt)
    k.update(access_token=j["access_token"], ablauf=time.time() + int(j.get("expires_in", 3600)) - 120)
    if j.get("refresh_token"):
        k["refresh_token"] = j["refresh_token"]
    try:   # mit zweitem Faktor angemeldet? (amr im Zugriffstoken) – Azure verlangt das für Änderungen
        teil = j["access_token"].split(".")[1]
        k["mfa"] = "mfa" in (json.loads(base64.urlsafe_b64decode(teil + "=" * (-len(teil) % 4))).get("amr") or [])
    except (ValueError, IndexError):
        pass
    if j.get("id_token"):
        try:
            teil = j["id_token"].split(".")[1]
            c = json.loads(base64.urlsafe_b64decode(teil + "=" * (-len(teil) % 4)))
            k.update(tenant=c.get("tid", k.get("tenant", "")), email=c.get("preferred_username") or c.get("email") or k.get("email", ""))
        except (ValueError, IndexError):
            pass
    db.set_setting(KEY, json.dumps(k))
    return k


def abo_setzen(sub):
    """Abonnement wählen und die nötigen Ressourcenanbieter registrieren (neue Abonnements kennen Compute/Network noch nicht)."""
    k = konto()
    api = Azure(k)
    abo = next((a for a in api.abos() if a["id"] == sub), None)
    if not abo:
        raise ApiError("Dieses Abonnement sieht das angemeldete Konto nicht.")
    k.update(sub=sub, abo_name=abo["name"])
    db.set_setting(KEY, json.dumps(k))
    for ns in ("Microsoft.Compute", "Microsoft.Network"):
        api._req("POST", f"/subscriptions/{sub}/providers/{ns}/register?api-version={V['res']}", ok=(200, 202))


def abmelden():
    db.set_setting(KEY, "")


# ------------------------------------------------------------------ API
class Azure:
    NAME = "Azure"

    def __init__(self, k):
        self.k = json.loads(k) if isinstance(k, str) else dict(k)

    def _token(self):
        if self.k.get("access_token") and time.time() < self.k.get("ablauf", 0):
            return self.k["access_token"]
        if not self.k.get("refresh_token"):
            raise ApiError("Azure: nicht angemeldet (Zugänge → Mit Microsoft anmelden).")
        r = _post(f"{LOGIN}/{self.k.get('tenant') or 'organizations'}/oauth2/v2.0/token",
                  {"client_id": CLIENT, "grant_type": "refresh_token", "refresh_token": self.k["refresh_token"], "scope": SCOPE})
        if r.status_code != 200:
            raise ApiError(f"Azure-Anmeldung abgelaufen – unter Zugänge neu anmelden ({_message(r)})")
        alt = konto()
        self.k = _speichern(r.json(), {**self.k, **{x: alt[x] for x in ("sub", "abo_name") if x in alt}})
        return self.k["access_token"]

    def _req(self, method, path, ok=(200, 201, 202, 204), **kw):
        try:
            r = requests.request(method, MGMT + path, headers={"Authorization": "Bearer " + self._token()}, timeout=TIMEOUT, **kw)
        except requests.RequestException as e:
            raise ApiError(f"Azure nicht erreichbar: {e}")
        if r.status_code == 401 and ("MFA" in r.text or "claims=" in r.headers.get("WWW-Authenticate", "")):
            db.set_setting("azure_claims", _claims(r.headers.get("WWW-Authenticate", "")) or MFA_CLAIMS)
            raise ApiError("Azure verlangt für Änderungen die Anmeldung mit zweitem Faktor (MFA). Unter Zugänge → Microsoft Azure "
                           "„Neu anmelden“ – Microsoft fragt dann nach dem zweiten Faktor (bzw. lässt ihn einmal einrichten). "
                           "Danach diesen Schritt wiederholen.")
        if r.status_code not in ok:
            raise ApiError(f"Azure {method} {path.split('?')[0].split('/providers/')[-1]}: {r.status_code} {_message(r)}")
        return r

    @property
    def sub(self):
        if not self.k.get("sub"):
            raise ApiError("Azure: unter Zugänge erst ein Abonnement wählen.")
        return self.k["sub"]

    def abos(self):
        j = self._req("GET", f"/subscriptions?api-version={V['sub']}").json()
        return [{"id": a["subscriptionId"], "name": a["displayName"]} for a in j.get("value", []) if a.get("state") == "Enabled"]

    def pruefen(self):
        """Stündliche Prüfung: Anmeldung und Abonnement gehen (billig – ohne Preisliste)."""
        a = self._req("GET", f"/subscriptions/{self.sub}?api-version={V['sub']}").json()
        return f"{self.k.get('email', '')} · Abonnement „{a.get('displayName', '')}“"

    # Größen und Preise
    def typen(self):
        """Größen je Standort mit Preis – und ob das Kontingent (vCPU je Größenfamilie und Region) im Abonnement reicht.
        Neue Abonnements haben für viele Familien 0 vCPU; solche Größen stehen hinten mit „Kontingent fehlt“."""
        out = []
        for ort in ORTE:
            preise = _preise(ort)
            skus = self._req("GET", f"/subscriptions/{self.sub}/providers/Microsoft.Compute/skus?api-version=2021-07-01"
                                    f"&$filter=location eq '{ort}'").json().get("value", [])
            frei = {}
            for u in self._req("GET", f"/subscriptions/{self.sub}/providers/Microsoft.Compute/locations/{ort}/usages"
                                      f"?api-version={V['vm']}").json().get("value", []):
                frei[u["name"]["value"].lower()] = int(u.get("limit", 0)) - int(u.get("currentValue", 0))
            for g in skus:
                if g.get("resourceType") != "virtualMachines" or not GROESSEN.match(g.get("name", "")) or g["name"] not in preise:
                    continue
                if any(r.get("type") == "Location" for r in g.get("restrictions") or []):
                    continue   # für dieses Abonnement am Standort nicht angeboten
                cap = {c["name"]: c["value"] for c in g.get("capabilities") or []}
                cpu, ram = int(float(cap.get("vCPUs", 0))), int(float(cap.get("MemoryGB", 0)))
                if not 8 <= ram <= 64:
                    continue
                familie = (g.get("family") or "").lower()
                reicht = min(frei.get(familie, 0), frei.get("cores", 0)) >= cpu
                st = preise[g["name"]] * MWST
                out.append({"name": g["name"], "cpu": cpu, "ram": ram, "disk": DISK_GB, "ort": ort, "ort_name": ORTE[ort],
                            "stunde": round(st, 5), "monat": round(st * 730, 2), "kontingent": reicht,
                            "familie": g.get("family", ""), "kontingent_url": self.kontingent_url(ort, g.get("family", ""), cpu)})
        reihe = list(ORTE)
        return sorted(out, key=lambda x: (not x["kontingent"], reihe.index(x["ort"]), x["monat"]))

    def kontingent_url(self, ort, familie, cpu):
        """Kontingente im Portal (der vorausgefüllte Antrag des Portals öffnet bei Sponsorships nicht – 09.12.2026)."""
        return "https://portal.azure.com/#view/Microsoft_Azure_Capacity/QuotaMenuBlade/~/myQuotas"

    def kontingent_anfragen(self, ort, familie, cpu):
        """Mehr vCPU über die Quota-API beantragen: Größenfamilie und – wenn nötig – die vCPU der Region insgesamt,
        jeweils auf „belegt + cpu“. Kleine Anträge genehmigt Azure meist selbst in Minuten. → Text für die Seite."""
        self._req("POST", f"/subscriptions/{self.sub}/providers/Microsoft.Quota/register?api-version={V['res']}", ok=(200, 202))
        basis = f"/subscriptions/{self.sub}/providers/Microsoft.Compute/locations/{ort}"
        stand = {u["name"]["value"].lower(): u for u in self._req("GET", f"{basis}/usages?api-version={V['vm']}").json().get("value", [])}
        out = []
        for name in (familie, "cores"):
            u = stand.get(name.lower()) or {"limit": 0, "currentValue": 0}
            neu = int(u.get("currentValue", 0)) + cpu
            if int(u.get("limit", 0)) >= neu:
                continue
            r = self._req("PUT", f"{basis}/providers/Microsoft.Quota/quotas/{name}?api-version=2023-02-01", ok=(200, 201, 202), json={
                "properties": {"limit": {"limitObjectType": "LimitValue", "value": neu}, "name": {"value": name}}})
            zustand = ((r.json() if r.text else {}).get("properties") or {}).get("provisioningState") or "beantragt"
            out.append(f"{'vCPU der Region' if name == 'cores' else name}: {neu} ({zustand})")
        return " · ".join(out) or "Kontingent reicht schon"

    # Firewall (Netzwerk-Sicherheitsgruppe) – liegt in der Ressourcengruppe des Servers
    @staticmethod
    def _gruppe(name):
        return "da-" + re.sub(r"-firewall$", "", name)

    def _rg(self, rg):
        return f"/subscriptions/{self.sub}/resourceGroups/{rg}"

    @staticmethod
    def _regeln(ips):
        frei = [ip for ip in ips if ip] or ["*"]
        def regel(n, prio, port, quellen):
            p = {"protocol": "Tcp", "access": "Allow", "direction": "Inbound", "priority": prio, "sourcePortRange": "*",
                 "destinationAddressPrefix": "*", "destinationPortRange": port}
            p.update({"sourceAddressPrefix": quellen[0]} if len(quellen) == 1 else {"sourceAddressPrefixes": quellen})
            return {"name": n, "properties": p}
        return [regel("ssh", 100, "22", ["*"]), regel("http", 110, "80", ["*"]), regel("https", 120, "443", ["*"]),
                regel("portainer", 130, "9443", frei), regel("proxy-verwaltung", 140, "81", frei)]

    def _warten(self, pfad, sekunden=300):
        ende = time.time() + sekunden
        while time.time() < ende:
            j = self._req("GET", pfad).json()
            st = (j.get("properties") or {}).get("provisioningState")
            if st == "Succeeded":
                return j
            if st in ("Failed", "Canceled"):
                raise ApiError(f"Azure: {pfad.split('/providers/')[-1].split('?')[0]} – {st}")
            time.sleep(4)
        raise ApiError("Azure antwortet nicht rechtzeitig")

    def _put(self, pfad, body, warten=True):
        self._req("PUT", pfad, json=body)
        return self._warten(pfad) if warten else None

    def _gruppe_anlegen(self, rg, ort):
        """Ressourcengruppe anlegen. Wird eine gleichnamige gerade gelöscht (Server unter demselben Namen neu), erst
        warten, bis sie weg ist – solange lehnt Azure jede Änderung darin ab („deprovisioning state“)."""
        pfad = f"{self._rg(rg)}?api-version={V['res']}"
        ende = time.time() + 1800
        while True:
            r = self._req("GET", pfad, ok=(200, 404))
            if r.status_code == 404 or (r.json().get("properties") or {}).get("provisioningState") != "Deleting":
                break
            if time.time() > ende:
                raise ApiError(f"Azure: die alte Ressourcengruppe {rg} wird seit 30 Minuten gelöscht – später erneut versuchen")
            time.sleep(15)
        self._put(pfad, {"location": ort, "tags": {"deploy-automatik": "1"}})

    def firewall(self, name, ips, ort=None):
        rg, ort = self._gruppe(name), ort or next(iter(ORTE))
        self._gruppe_anlegen(rg, ort)
        pfad = f"{self._rg(rg)}/providers/Microsoft.Network/networkSecurityGroups/{name}?api-version={V['net']}"
        return self._put(pfad, {"location": ort, "properties": {"securityRules": self._regeln(ips)}})["id"]

    def firewall_setzen(self, fw, ips):
        """ips leer = 9443 und 81 für alle offen (nur „auf Zeit öffnen“ ruft das so)."""
        ort = self._req("GET", f"{fw}?api-version={V['net']}").json()["location"]
        self._put(f"{fw}?api-version={V['net']}", {"location": ort, "properties": {"securityRules": self._regeln(ips)}})

    def anlegen(self, name, typ, ort, user_data, firewall_id=None):
        """Netz, feste IPv4, Netzwerkkarte und VM in der Gruppe „da-<name>“ (Firewall legt die Gruppe an; ohne Firewall hier)."""
        rg = "da-" + name
        if not firewall_id:
            self._gruppe_anlegen(rg, ort)
        net = f"{self._rg(rg)}/providers/Microsoft.Network"
        ip = self._put(f"{net}/publicIPAddresses/{name}-ip?api-version={V['net']}",
                       {"location": ort, "sku": {"name": "Standard"}, "properties": {"publicIPAllocationMethod": "Static"}})
        subnet = {"name": "standard", "properties": {"addressPrefix": "10.80.0.0/24"}}
        if firewall_id:
            subnet["properties"]["networkSecurityGroup"] = {"id": firewall_id}
        vnet = self._put(f"{net}/virtualNetworks/{name}-netz?api-version={V['net']}",
                         {"location": ort, "properties": {"addressSpace": {"addressPrefixes": ["10.80.0.0/16"]}, "subnets": [subnet]}})
        nic = self._put(f"{net}/networkInterfaces/{name}-nic?api-version={V['net']}", {"location": ort, "properties": {"ipConfigurations": [
            {"name": "ip", "properties": {"subnet": {"id": vnet["properties"]["subnets"][0]["id"]}, "publicIPAddress": {"id": ip["id"]}}}]}})
        self._put(f"{self._rg(rg)}/providers/Microsoft.Compute/virtualMachines/{name}?api-version={V['vm']}", {
            "location": ort, "properties": {
                "hardwareProfile": {"vmSize": typ},
                "storageProfile": {"imageReference": {"publisher": "Debian", "offer": "debian-12", "sku": "12-gen2", "version": "latest"},
                                   "osDisk": {"createOption": "FromImage", "diskSizeGB": DISK_GB, "deleteOption": "Delete",
                                              "managedDisk": {"storageAccountType": "StandardSSD_LRS"}}},
                "osProfile": {"computerName": name[:60], "adminUsername": "deploy", "customData": base64.b64encode(user_data.encode()).decode(),
                              "linuxConfiguration": {"disablePasswordAuthentication": True,
                                                     "ssh": {"publicKeys": [{"path": "/home/deploy/.ssh/authorized_keys", "keyData": _ssh_schluessel()}]}}},
                "networkProfile": {"networkInterfaces": [{"id": nic["id"]}]}}}, warten=False)
        return {"id": rg, "ip": ip["properties"].get("ipAddress", "")}

    def server(self, rg, firewall_id=None):
        """VM mit fester IP – None, wenn die VM (oder ihre Ressourcengruppe) bei Azure nicht mehr existiert.
        Abonnement aus der Firewall-Kennung des Servers: es muss nicht das sein, das gerade unter Zugänge gewählt ist."""
        basis = (f"/subscriptions/{firewall_id.split('/')[2]}/resourceGroups/{rg}"
                 if firewall_id and firewall_id.startswith("/subscriptions/") else self._rg(rg))
        vm = self._req("GET", f"{basis}/providers/Microsoft.Compute/virtualMachines/{rg[3:]}?$expand=instanceView&api-version={V['vm']}",
                       ok=(200, 404))
        if vm.status_code != 200:
            return None
        zust = next((x["code"].split("/")[1] for x in vm.json().get("properties", {}).get("instanceView", {}).get("statuses", [])
                     if x.get("code", "").startswith("PowerState/")), "")
        r = self._req("GET", f"{basis}/providers/Microsoft.Network/publicIPAddresses/{rg[3:]}-ip?api-version={V['net']}", ok=(200, 404))
        ip = r.json()["properties"].get("ipAddress", "") if r.status_code == 200 else ""
        return {"status": zust, "public_net": {"ipv4": {"ip": ip}}}

    def loeschen(self, rg, firewall_id=None):
        """Die ganze Ressourcengruppe – VM, Platte, IP, Netz und Firewall gehen zusammen. Im Abonnement des Servers (aus der
        Firewall-Kennung), nicht im gerade gewählten – sonst antwortete Azure „nicht gefunden“ und nichts wäre gelöscht.
        Azure löscht im Hintergrund: erst fertig, wenn die Gruppe wirklich weg ist."""
        if not rg and firewall_id:
            rg = firewall_id.split("/resourceGroups/")[1].split("/")[0]
        if not rg:
            return
        pfad = (f"/subscriptions/{firewall_id.split('/')[2]}/resourceGroups/{rg}"
                if firewall_id and firewall_id.startswith("/subscriptions/") else self._rg(rg)) + f"?api-version={V['res']}"
        self._req("DELETE", pfad, ok=(200, 202, 204, 404))
        ende = time.time() + 1200
        while time.time() < ende:
            if self._req("GET", pfad, ok=(200, 404)).status_code == 404:
                return
            time.sleep(10)
        raise ApiError(f"Azure: Ressourcengruppe {rg} ist nach 20 Minuten noch nicht gelöscht – im Azure-Portal nachsehen")

    # Anhalten / Starten (Pausieren „bei Azure“)
    def _vm(self, rg):
        return f"{self._rg(rg)}/providers/Microsoft.Compute/virtualMachines/{rg[3:]}"

    def umbenennen(self, cloud_id, name):
        """Azure kann VMs und Ressourcengruppen nicht umbenennen – der neue Name steht nur in der Automatik."""
        return False

    def anhalten(self, rg):
        self._req("POST", f"{self._vm(rg)}/deallocate?api-version={V['vm']}", ok=(200, 202))

    def starten(self, rg):
        self._req("POST", f"{self._vm(rg)}/start?api-version={V['vm']}", ok=(200, 202))

    def portal(self, rg):
        return f"https://portal.azure.com/#@{self.k.get('tenant', '')}/resource{self._rg(rg)}/overview"


def _claims(kopf):
    """claims="<base64>" aus der Rückfrage von Azure (WWW-Authenticate) → JSON-Text, sonst leer."""
    m = re.search(r'claims="([^"]+)"', kopf or "")
    if not m:
        return ""
    try:
        return base64.b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4)).decode()
    except ValueError:
        return ""


def _preise(ort):
    """{Größe: €/Stunde netto} für Linux-VMs (ohne Spot/Low Priority) – 6 Stunden gemerkt, die Preisliste ist groß."""
    c = _preis_cache.get(ort)
    if c and time.time() - c[0] < 6 * 3600:
        return c[1]
    out, url = {}, PREISE
    params = {"currencyCode": "'EUR'", "meterRegion": "'primary'",
              "$filter": f"serviceName eq 'Virtual Machines' and armRegionName eq '{ort}' and priceType eq 'Consumption' "
                         "and contains(armSkuName, 's_v')"}
    while url:
        try:
            r = requests.get(url, params=params, timeout=60)
        except requests.RequestException as e:
            raise ApiError(f"Azure-Preisliste nicht erreichbar: {e}")
        if r.status_code != 200:
            raise ApiError(f"Azure-Preisliste: {r.status_code} {_message(r)}")
        j = r.json()
        for x in j.get("Items", []):
            if x.get("productName", "").endswith("Windows") or any(w in x.get("skuName", "") for w in ("Spot", "Low Priority")):
                continue
            if x.get("unitOfMeasure") == "1 Hour":
                out[x["armSkuName"]] = x["retailPrice"]
        url, params = j.get("NextPageLink"), None
    _preis_cache[ort] = (time.time(), out)
    return out


def _ssh_schluessel():
    """Azure verlangt für Linux einen SSH-Schlüssel. Die Automatik braucht SSH nicht – der private Teil wird nicht aufbewahrt;
    zum Hineinschauen im Azure-Portal „Kennwort zurücksetzen“ bzw. „SSH-Schlüssel zurücksetzen“."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    k = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    return k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode() + " deploy-automatik"
