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


def _abos(api):
    """Alle Abonnements des Kontos mit Angebot (quotaId) und Abrechnungsprofil (nur Microsoft-Kundenvereinbarung, sonst "")."""
    out = []
    for a in api.abos():
        j = api._req("GET", f"/subscriptions/{a['id']}?api-version={azure.V['sub']}").json()
        q = (j.get("subscriptionPolicies") or {}).get("quotaId", "")
        try:
            bp = api._req("GET", f"/subscriptions/{a['id']}/providers/Microsoft.Billing/billingProperty/default?api-version=2020-05-01").json()
            profil = (bp.get("properties") or {}).get("billingProfileId") or ""
        except ApiError:
            profil = ""   # ältere Angebote (Sponsorship, Pay-As-You-Go) hängen an keinem Abrechnungsprofil
        out.append({**a, "quota": q, "profil": profil.lower(), "sponsored": q.startswith("Sponsored")})
    return out


def _profile(api, abos):
    """Abrechnungsprofile, die das Konto sieht: die der Abonnements und die aller Abrechnungskonten (Kundenvereinbarung) –
    dort liegt das Guthaben neuer Non-Profit-Grants (Nonprofit Hub), auch wenn noch kein Abonnement daran hängt."""
    profile = {a["profil"]: a["profil"] for a in abos if a["profil"]}
    try:
        konten = api._req("GET", "/providers/Microsoft.Billing/billingAccounts?api-version=2020-05-01&$expand=billingProfiles").json().get("value", [])
    except ApiError:
        konten = []
    for k in konten:
        for bp in ((k.get("properties") or {}).get("billingProfiles") or {}).get("value", []) or []:
            pid = (bp.get("id") or "").lower()
            if pid:
                profile[pid] = (bp.get("properties") or {}).get("displayName") or pid
    return profile


def _lots(api, profile):
    posten = []
    for pid, name in profile.items():
        lots = api._req("GET", f"{pid}/providers/Microsoft.Consumption/lots?api-version=2023-05-01").json().get("value", [])
        for x in lots:
            p = x.get("properties") or {}
            if p.get("status") not in ("Active", "Expiring"):
                continue
            rest, w = _betrag(p.get("closedBalance"))
            posten.append({"quelle": p.get("source", ""), "rest": rest, "start": _betrag(p.get("originalAmount"))[0], "waehrung": w,
                           "ablauf": (p.get("expirationDate") or "")[:10], "profil": pid, "profil_name": name if name != pid else ""})
    return posten


def _verbrauch(api, sub, von, bis):
    """Eine Abfrage je Abonnement: Kosten je Tag von … bis (Cost Management erlaubt nur wenige Abfragen je Minute)."""
    j = api._req("POST", f"/subscriptions/{sub}/providers/Microsoft.CostManagement/query?api-version=2023-03-01", json={
        "type": "ActualCost", "timeframe": "Custom", "timePeriod": {"from": f"{von}T00:00:00Z", "to": f"{bis}T23:59:59Z"},
        "dataset": {"granularity": "Daily", "aggregation": {"summe": {"name": "Cost", "function": "Sum"},
                                                           "usd": {"name": "CostUSD", "function": "Sum"}}}}).json()
    pr = j.get("properties") or {}
    sp = [c["name"] for c in pr.get("columns") or []]
    i_k, i_u, i_t = sp.index("summe"), sp.index("usd"), sp.index("UsageDate")
    i_w = sp.index("Currency") if "Currency" in sp else None
    tage, w = {}, ""
    for z in pr.get("rows") or []:
        t = str(z[i_t])
        k = f"{t[:4]}-{t[4:6]}-{t[6:8]}"
        e = tage.setdefault(k, [0.0, 0.0])
        e[0] += float(z[i_k])
        e[1] += float(z[i_u])
        w = z[i_w] if i_w is not None else w
    return tage, w


def _server_abos():
    """Abonnement je laufendem Azure-Server der Automatik (aus der Ressourcen-Kennung)."""
    out = {}
    for p in db.projects():
        d = p["data"]
        cid = d.get("cloud_id") or ""
        if d.get("kind") == "server" and d.get("anbieter") == "azure" and cid.startswith("/subscriptions/") and not d.get("geloescht"):
            out.setdefault(cid.split("/")[2].lower(), []).append(p["name"])
    return out


def pruefen():
    """Stand holen und merken → dict (status: gedeckt | knapp | aufgebraucht | keins | unbekannt).
    Reihenfolge: Guthaben am Abrechnungsprofil (neue Grants, live) – sonst eingetragener Zuschuss minus Verbrauch – sonst keins.
    Ist der Verbrauch gerade nicht lesbar (z. B. 429 von Cost Management), gilt der zuletzt gelesene mit seinem Zeitpunkt."""
    api = azure.Azure(azure.konto())
    alt = stand()
    heute = dt.date.today()
    abos = _abos(api)
    gew = next((a for a in abos if a["id"] == api.sub), {"name": "", "sponsored": False})
    r = {"ts": time.time(), "abo": gew["name"], "art": "", "monat": None, "waehrung": "", "guthaben": None, "ablauf": "",
         "posten": [], "hinweis": "", "abos_ohne": []}
    hinweise = []
    try:
        r["posten"] = _lots(api, _profile(api, abos))
    except ApiError as ex:
        hinweise.append(f"Guthaben am Abrechnungsprofil nicht lesbar ({ex})")
    z = zuschuss()
    monatsanfang = heute.replace(day=1)
    von = min(monatsanfang, dt.date.fromisoformat(z["von"])) if z else monatsanfang
    # Verbrauch: eine Abfrage je Abonnement
    je, fehler = {}, ""
    for a in abos:
        try:
            je[a["id"]] = _verbrauch(api, a["id"], von, heute)
        except ApiError as ex:
            fehler = str(ex)
            break
    if fehler:
        r["verbrauch_von"] = alt.get("verbrauch_von") or {}
        r["verbrauch_stand"] = alt.get("verbrauch_stand") or 0
        hinweise.append("Verbrauch gerade nicht lesbar (" + fehler + ")" +
                        (f" – Stand vom {dt.datetime.fromtimestamp(r['verbrauch_stand']).strftime('%d.%m. %H:%M')}" if r["verbrauch_stand"] else ""))
    else:
        r["verbrauch_von"] = {sid: {"tage": t, "w": w} for sid, (t, w) in je.items()}
        r["verbrauch_stand"] = time.time()
    vv = r["verbrauch_von"]

    def summe(subs, ab, usd=False):
        """Verbrauch der Abonnements ab einem Tag – in der Abrechnungswährung oder (usd) in USD laut Azure."""
        w = next(((vv.get(sid) or {}).get("w") for sid in subs if (vv.get(sid) or {}).get("w")), "")
        return round(sum(v[1 if usd else 0] for sid in subs for tag, v in (vv.get(sid) or {}).get("tage", {}).items()
                         if tag >= str(ab)), 2), ("USD" if usd else w)

    r["monat"], r["waehrung"] = summe([api.sub], monatsanfang) if vv else (None, "")
    server = _server_abos()
    if r["posten"]:
        profile = {x["profil"] for x in r["posten"]}
        drin = [a["id"] for a in abos if a["profil"] in profile]
        r["art"] = "mca"
        verbraucht, w = summe(drin, monatsanfang) if vv else (0.0, "")
        # Stand nach der letzten Rechnung (wie das Portal) – der Verbrauch seitdem (dieser Monat) geht noch ab
        r["nach_rechnung"] = round(sum(x["rest"] for x in r["posten"]), 2)
        r["guthaben"] = round(max(0.0, r["nach_rechnung"] - verbraucht), 2)
        r["waehrung"] = r["posten"][0]["waehrung"] or w
        r["ablauf"] = min((x["ablauf"] for x in r["posten"] if x["ablauf"]), default="")
        r["abos_ohne"] = [{"abo": a["name"], "server": server[a["id"].lower()]} for a in abos
                          if a["id"] not in drin and a["id"].lower() in server]
    elif z:
        sp = [a["id"] for a in abos if a["sponsored"]] or [api.sub]
        verbraucht, w = summe(sp, z["von"], usd=z["waehrung"] == "USD") if vv else (0.0, "")
        rest = round(max(0.0, z["betrag"] - verbraucht), 2)
        tage = max(1, (heute - dt.date.fromisoformat(z["von"])).days)
        eigen = tagessatz_eur() * (USD_JE_EUR if z["waehrung"] == "USD" else 1)
        r.update(art="zuschuss", guthaben=rest, ablauf=z["bis"], waehrung=z["waehrung"], abos=len(sp), verbraucht=verbraucht,
                 satz=round(max(verbraucht / tage, eigen) if tage >= 7 else eigen, 2),   # erste Woche: zu wenig Verlauf, Preise der Automatik
                 posten=[{"quelle": "Zuschuss (eingetragen)", "rest": rest, "start": z["betrag"], "waehrung": z["waehrung"], "ablauf": z["bis"]}])
        if heute > dt.date.fromisoformat(z["bis"]):
            r.update(keins=True, guthaben=0.0)
    else:
        r.update(art="sponsorship" if gew["sponsored"] else "mca", guthaben=0.0, keins=True)
    r["hinweis"] = " · ".join(hinweise)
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
