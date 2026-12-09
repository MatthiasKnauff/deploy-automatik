"""Azure-Guthaben (09.12.2026): deckt das Non-Profit-Guthaben (Azure-Grant, 2.000 USD im Jahr) den Verbrauch noch?
Neuere Grants laufen als „Azure Credits“ am Abrechnungsprofil (Microsoft-Kundenvereinbarung) – lesbar über die Billing- und
Consumption-API (Rolle „Leser“ am Abrechnungsprofil nötig). Ältere Sponsorships zeigen ihr Guthaben nur im Sponsorship-Portal;
dann prüft die Automatik nur den Verbrauch im laufenden Monat.

Prognose: Tagesverbrauch der laufenden Azure-Server (Preise der Automatik, netto) – bei anderer Währung als Euro der Verbrauch
dieses Monats laut Azure je Tag. Reicht das Guthaben nicht bis zu seinem Ablauf, warnt die Automatik (Anlass „guthaben“)."""
import datetime as dt
import json
import time

from . import azure, db, kosten, melden
from .clients import ApiError

KEY = "azure_guthaben"
PORTAL = "https://portal.azure.com/#view/Microsoft_Azure_GTM/ModernBillingMenuBlade/~/PaymentMethods"
SPONSOR = "https://www.microsoftazuresponsorships.com/balance"
ALLE = 6 * 3600   # so oft prüft der Wächter von selbst


def _betrag(x):
    x = x or {}
    return float(x.get("value") or 0), x.get("currency") or ""


def tagessatz_eur():
    """Netto-Euro je Tag aller Azure-Server der Automatik (angehaltene nur Platte und IP)."""
    zusatz = kosten.IPV4["azure"][0]
    s = 0.0
    for p in db.projects():
        d = p["data"]
        if d.get("kind") != "server" or d.get("anbieter") != "azure" or not d.get("cloud_id") or d.get("geloescht"):
            continue
        s += (0 if d.get("angehalten") else float(d.get("stunde") or 0)) + zusatz
    return round(s * 24 / azure.MWST, 2)


def pruefen():
    """Stand holen und merken → dict (status: gedeckt | knapp | aufgebraucht | unbekannt)."""
    api = azure.Azure(azure.konto())
    sub = api.sub
    abo = api._req("GET", f"/subscriptions/{sub}?api-version={azure.V['sub']}").json()
    quota = (abo.get("subscriptionPolicies") or {}).get("quotaId", "")
    r = {"ts": time.time(), "abo": abo.get("displayName", ""), "art": "sponsorship" if quota.startswith("Sponsored") else "",
         "monat": None, "waehrung": "", "guthaben": None, "ablauf": "", "posten": [], "hinweis": ""}
    # Verbrauch im laufenden Monat (Cost Management)
    try:
        j = api._req("POST", f"/subscriptions/{sub}/providers/Microsoft.CostManagement/query?api-version=2023-03-01", json={
            "type": "ActualCost", "timeframe": "MonthToDate",
            "dataset": {"granularity": "None", "aggregation": {"summe": {"name": "Cost", "function": "Sum"}}}}).json()
        zeilen = (j.get("properties") or {}).get("rows") or []
        spalten = [c["name"] for c in (j.get("properties") or {}).get("columns") or []]
        if zeilen:
            r["monat"] = round(float(zeilen[0][0]), 2)
            r["waehrung"] = zeilen[0][spalten.index("Currency")] if "Currency" in spalten else ""
        else:
            r["monat"] = 0.0
    except ApiError as ex:
        r["hinweis"] = f"Verbrauch nicht lesbar ({ex})"
    # Guthaben am Abrechnungsprofil (Microsoft-Kundenvereinbarung)
    if not r["art"]:
        try:
            bp = api._req("GET", f"/subscriptions/{sub}/providers/Microsoft.Billing/billingProperty/default?api-version=2020-05-01").json()
            profil = (bp.get("properties") or {}).get("billingProfileId")
            if not profil:
                raise ApiError("kein Abrechnungsprofil (keine Microsoft-Kundenvereinbarung)")
            r["art"] = "mca"
            lots = api._req("GET", f"{profil}/providers/Microsoft.Consumption/lots?api-version=2023-05-01").json().get("value", [])
            for x in lots:
                p = x.get("properties") or {}
                if p.get("status") not in ("Active", "Expiring"):
                    continue
                rest, w = _betrag(p.get("closedBalance"))
                r["posten"].append({"quelle": p.get("source", ""), "rest": rest, "start": _betrag(p.get("originalAmount"))[0], "waehrung": w,
                                    "ablauf": (p.get("expirationDate") or "")[:10]})
            if r["posten"]:
                # Stand nach der letzten Rechnung (wie das Portal) – der Verbrauch seitdem (dieser Monat) geht noch ab
                r["nach_rechnung"] = round(sum(x["rest"] for x in r["posten"]), 2)
                r["guthaben"] = round(max(0.0, r["nach_rechnung"] - (r["monat"] or 0)), 2)
                r["waehrung"] = r["waehrung"] or r["posten"][0]["waehrung"]
                r["ablauf"] = min(x["ablauf"] for x in r["posten"] if x["ablauf"]) if any(x["ablauf"] for x in r["posten"]) else ""
            else:
                r["guthaben"], r["keins"] = 0.0, True   # nichts Aktives: abgelaufen (z. B. Grant nicht verlängert) oder nie da
        except ApiError as ex:
            r["art"] = r["art"] or "unbekannt"
            r["hinweis"] = (r["hinweis"] + " · " if r["hinweis"] else "") + f"Guthaben nicht lesbar ({ex}) – im Portal nachsehen"
    z = zuschuss()
    if z and not (r["posten"] and not r.get("keins")):
        _zuschuss(api, r, z)
    _bewerten(r)
    db.set_setting(KEY, json.dumps(r))
    return r


# ------------------------------------------------------------------ eingetragener Zuschuss (ältere Sponsorships)
ZKEY = "azure_zuschuss"
USD_JE_EUR = 1.10   # nur für die Prognose, wenn der Zuschuss in USD läuft und Azure noch kaum Verbrauch kennt (ungefähr)


def zuschuss():
    try:
        z = json.loads(db.get_setting(ZKEY) or "{}")
    except ValueError:
        return {}
    return z if z.get("betrag") else {}


def zuschuss_setzen(betrag, waehrung, von, bis):
    """Leerer Betrag = Eintrag weg. Datumsangaben JJJJ-MM-TT."""
    if not betrag:
        db.set_setting(ZKEY, "")
        return
    dt.date.fromisoformat(von), dt.date.fromisoformat(bis)   # ValueError bei falschem Datum
    db.set_setting(ZKEY, json.dumps({"betrag": float(betrag), "waehrung": waehrung if waehrung in ("USD", "EUR") else "USD",
                                     "von": von, "bis": bis}))


def _kosten(api, sub, von, bis, feld):
    j = api._req("POST", f"/subscriptions/{sub}/providers/Microsoft.CostManagement/query?api-version=2023-03-01", json={
        "type": "ActualCost", "timeframe": "Custom", "timePeriod": {"from": f"{von}T00:00:00Z", "to": f"{bis}T23:59:59Z"},
        "dataset": {"granularity": "None", "aggregation": {"summe": {"name": feld, "function": "Sum"}}}}).json()
    pr = j.get("properties") or {}
    spalten = [c["name"] for c in pr.get("columns") or []]
    zeilen = pr.get("rows") or []
    if not zeilen:
        return 0.0, ""
    return float(zeilen[0][0]), (zeilen[0][spalten.index("Currency")] if "Currency" in spalten else ("USD" if feld == "CostUSD" else ""))


def _zuschuss(api, r, z):
    """Stand = eingetragener Betrag − Verbrauch seit Beginn in allen Sponsorship-Abonnements (sonst im gewählten)."""
    heute = dt.date.today()
    bis = min(heute, dt.date.fromisoformat(z["bis"]))
    abos = []
    for a in api.abos():
        q = (api._req("GET", f"/subscriptions/{a['id']}?api-version={azure.V['sub']}").json().get("subscriptionPolicies") or {}).get("quotaId", "")
        if q.startswith("Sponsored"):
            abos.append(a["id"])
    abos = abos or [api.sub]
    verbraucht = 0.0
    try:
        for sub in abos:
            betrag, w = _kosten(api, sub, z["von"], bis, "Cost")
            if betrag and w and w != z["waehrung"] and z["waehrung"] == "USD":
                betrag, w = _kosten(api, sub, z["von"], bis, "CostUSD")
            if betrag and w and w != z["waehrung"]:
                raise ApiError(f"Azure rechnet in {w}, der Zuschuss läuft in {z['waehrung']}")
            verbraucht += betrag
    except ApiError as ex:
        r["hinweis"] = (r["hinweis"] + " · " if r["hinweis"] else "") + f"Verbrauch seit Beginn des Zuschusses nicht lesbar ({ex})"
        return
    rest = round(max(0.0, z["betrag"] - verbraucht), 2)
    tage = max(1, (heute - dt.date.fromisoformat(z["von"])).days)
    eigen = tagessatz_eur() * (USD_JE_EUR if z["waehrung"] == "USD" else 1)
    r.update(art="zuschuss", guthaben=rest, ablauf=z["bis"], waehrung=z["waehrung"], keins=False, abos=len(abos),
             verbraucht=round(verbraucht, 2), satz=round(max(verbraucht / tage, eigen) if tage >= 7 else eigen, 2),   # erste Woche: zu wenig Verlauf, Preise der Automatik
             posten=[{"quelle": "Zuschuss (eingetragen)", "rest": rest, "start": z["betrag"], "waehrung": z["waehrung"], "ablauf": z["bis"]}])
    if heute > dt.date.fromisoformat(z["bis"]):
        r.update(keins=True, guthaben=0.0)


def _bewerten(r):
    heute = dt.date.today()
    if "satz" in r:
        satz = r["satz"]   # eingetragener Zuschuss rechnet seinen Satz selbst
    elif r["waehrung"] in ("", "EUR"):
        satz = tagessatz_eur()
    else:   # andere Währung: Verbrauch dieses Monats je Tag (Azure rechnet in der Währung des Guthabens)
        satz = round((r["monat"] or 0) / max(1, heute.day), 2)
    r["satz"] = satz
    if r["guthaben"] is None:
        r["status"] = "unbekannt"
        return
    if r.get("keins"):
        r["status"], r["reicht_bis"] = "keins", ""
        return
    if r["guthaben"] <= 0:
        r["status"], r["reicht_bis"] = "aufgebraucht", ""
        return
    reicht = heute + dt.timedelta(days=int(r["guthaben"] / satz)) if satz > 0 else None
    r["reicht_bis"] = str(reicht) if reicht else ""
    ablauf = dt.date.fromisoformat(r["ablauf"]) if r["ablauf"] else None
    r["status"] = "knapp" if reicht and ablauf and reicht < ablauf else "gedeckt"


def stand():
    try:
        return json.loads(db.get_setting(KEY) or "{}")
    except ValueError:
        return {}


def text(r):
    w = r.get("waehrung") or "€"
    if r.get("status") == "keins":
        return ("Kein aktives Guthaben – Azure rechnet nach Verbrauch ab (ein Non-Profit-Grant läuft ein Jahr und muss jedes Jahr "
                "verlängert werden; Stand und Ablauf im Sponsorship-Portal)")
    if r.get("status") == "aufgebraucht":
        return "Guthaben aufgebraucht – Azure rechnet jetzt nach Verbrauch ab"
    if r.get("status") == "knapp":
        return f"Guthaben {r['guthaben']:.2f} {w} reicht nur bis {_de(r['reicht_bis'])}, läuft aber bis {_de(r['ablauf'])} – danach nach Verbrauch"
    if r.get("status") == "gedeckt":
        return f"gedeckt: noch {r['guthaben']:.2f} {w}" + (f" bis {_de(r['ablauf'])}" if r.get("ablauf") else "") + \
            (f", reicht beim jetzigen Verbrauch bis {_de(r['reicht_bis'])}" if r.get("reicht_bis") else "")
    return "Guthaben über die Schnittstelle nicht lesbar"


def _de(iso):
    try:
        return dt.date.fromisoformat(iso).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return iso or "?"


def waechter_schritt():
    """Vom Wächter stündlich gerufen: alle 6 Stunden prüfen; kippt der Stand auf knapp/aufgebraucht, einmal melden."""
    if not azure.konto().get("sub") or time.time() - stand().get("ts", 0) < ALLE:
        return
    alt = stand().get("status")
    try:
        r = pruefen()
    except ApiError:
        return   # gestörter Zugang meldet _zugaenge_pruefen
    if r["status"] in ("knapp", "aufgebraucht", "keins") and r["status"] != alt and (r["status"] != "keins" or r["satz"] > 0):
        melden.melden("guthaben", f"Azure-Guthaben: {dict(aufgebraucht='aufgebraucht', keins='kein aktives Guthaben').get(r['status'], 'reicht nicht bis zum Ablauf')}",
                      text(r) + f".\nTagesverbrauch der Azure-Server etwa {r['satz']:.2f} {r['waehrung'] or '€'}."
                      "\nIn der Deploy-Automatik: Server anhalten oder verkleinern. Guthaben im Portal: " + PORTAL)
