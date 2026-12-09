"""Kosten der Cloud-Server (08.12.2026): je Tag und je Monat, wie die Anbieter abrechnen – angefangene Stunden × Stundenpreis,
je Kalendermonat höchstens der Monatspreis (Hetzner und DigitalOcean deckeln so). Bei Hetzner kommt die öffentliche IPv4 dazu, bei Azure Festplatte und IP
(eigener Posten, ebenfalls je Monat gedeckelt). Dazu die Vorschau bis zur Kostensperre (Deckel bzw. Löschdatum).
Alles brutto, gerechnet aus den Preisen beim Anlegen – keine Abrechnung des Anbieters."""
import calendar
import datetime as dt
import math
import time

# Posten neben der VM (brutto, je Stunde, höchstens je Monat): Hetzner die primäre IPv4; Azure Festplatte (Standard SSD E10, 128 GB)
# und feste IPv4 – ungefähr, Stand 12/2026. Sie laufen auch, während ein Azure-Server angehalten ist (p["halt"]).
IPV4 = {"hetzner": (0.00095, 0.595), "azure": (0.0211, 15.40)}
TZ = dt.timezone(dt.timedelta(hours=1))   # Abrechnungstag wie im Büro (MEZ; Sommerzeit verschiebt nur die Tagesgrenze um eine Stunde)


def _preise(p):
    s, m = float(p.get("stunde") or 0), float(p.get("monat") or 0) or math.inf
    i = IPV4.get(p.get("anbieter"), (0.0, 0.0))
    return s, m, i[0], i[1] or math.inf


def _stunden_je_tag(von, bis):
    """{date: angefangene Stunden} – die erste angefangene Stunde zählt am Anfangstag."""
    out, t = {}, von
    while t < bis:
        d = dt.datetime.fromtimestamp(t, TZ).date()
        out[d] = out.get(d, 0) + 1
        t += 3600
    return out


def verlauf(p, bis=None):
    """Tage [{tag, stunden, betrag, summe, vorschau}] von „seit“ bis jetzt (bzw. bis zum Löschen) – Monatsdeckel eingerechnet.
    bis > jetzt: dahinter die Vorschau (vorschau = True)."""
    zeiten = [tuple(x) for x in p.get("abschnitte") or []]   # frühere Laufzeiten (vor einer Pause)
    jetzt = p.get("geloescht") or (zeiten[-1][1] if p.get("pausiert") and zeiten else time.time())
    if p.get("seit"):
        zeiten.append((p["seit"], max(jetzt, bis or 0)))
    if not zeiten:
        return []
    st, mo, ist, imo = _preise(p)
    monat_s, monat_i, summe, out = {}, {}, 0.0, []
    tage, tage_z = {}, {}
    for von, b in zeiten:
        for d, h in _stunden_je_tag(von, b).items():
            tage_z[d] = tage_z.get(d, 0) + h
        for v2, b2 in _ohne_halt(von, b, p.get("halt") or []):
            for d, h in _stunden_je_tag(v2, b2).items():
                tage[d] = tage.get(d, 0) + h
    heute = dt.datetime.fromtimestamp(jetzt, TZ).date()
    for d in sorted(tage_z):
        h, k = tage.get(d, 0), (d.year, d.month)
        a = min(h * st, max(0.0, mo - monat_s.get(k, 0.0)))
        b = min(tage_z[d] * ist, max(0.0, imo - monat_i.get(k, 0.0)))
        monat_s[k], monat_i[k] = monat_s.get(k, 0.0) + a, monat_i.get(k, 0.0) + b
        summe += a + b
        out.append({"tag": d, "stunden": h, "betrag": a + b, "summe": summe, "vorschau": d > heute})
    return out


def _ohne_halt(von, bis, halt):
    """Laufzeit [von, bis) ohne die Zeiten, in denen der Server angehalten war ([[von, bis|None], …], None = hält noch)."""
    teile = [(von, bis)]
    for hv, hb in halt:
        hb = hb or math.inf
        neu = []
        for a, b in teile:
            if hb <= a or hv >= b:
                neu.append((a, b))
                continue
            if a < hv:
                neu.append((a, hv))
            if hb < b:
                neu.append((hb, b))
        teile = neu
    return teile


def bisher(p):
    return round(sum(x["betrag"] for x in verlauf(p) if not x["vorschau"]), 2)


def monate(tage):
    m = {}
    for x in tage:
        k = (x["tag"].year, x["tag"].month)
        e = m.setdefault(k, {"monat": k, "stunden": 0, "betrag": 0.0, "vorschau": False})
        e["stunden"] += x["stunden"]
        e["betrag"] += x["betrag"]
        e["vorschau"] = e["vorschau"] or x["vorschau"]
    return [m[k] for k in sorted(m)]


def vorschau(p):
    """Bis wann rechnen und wann die Sperre greift: (bis_ts, sperre_tag, grund) – ohne Sperre 60 Tage, höchstens 400 Tage."""
    if p.get("geloescht") or p.get("pausiert") or not p.get("seit"):
        return None, None, ""
    jetzt = time.time()
    deckel = float(p.get("deckel") or 0)
    ablauf = dt.datetime.strptime(p["ablauf"], "%Y-%m-%d").replace(tzinfo=TZ) + dt.timedelta(days=1) if p.get("ablauf") else None
    grenze = ablauf.timestamp() if ablauf else jetzt + (400 if deckel else 60) * 86400
    grenze = min(grenze, jetzt + 400 * 86400)
    tage = verlauf(p, grenze)
    if deckel:
        treffer = next((x for x in tage if x["summe"] >= deckel), None)
        if treffer and (not ablauf or treffer["tag"] < ablauf.date()):
            return dt.datetime.combine(treffer["tag"], dt.time(23, 59), TZ).timestamp(), treffer["tag"], f"Kostendeckel {deckel:.2f} €"
    if ablauf:
        return grenze, (ablauf - dt.timedelta(days=1)).date(), f"Löschdatum {p['ablauf']}"
    return grenze, None, ""


def diagramm(p):
    """Daten fürs Diagramm auf der Server-Seite: Tage mit Summe, Deckel, Sperrtag."""
    bis, sperre, grund = vorschau(p)
    tage = verlauf(p, bis)
    if sperre:
        tage = [x for x in tage if x["tag"] <= sperre]
    return {"tage": tage, "ist": verlauf(p), "monate": monate(tage), "deckel": float(p.get("deckel") or 0), "sperre": sperre, "grund": grund,
            "monatsname": lambda k: f"{calendar.month_name[k[1]]} {k[0]}"}


def je_monat_alle(projekte):
    """Gesamtübersicht: alle Cloud-Server je Kalendermonat (bisher, ohne Vorschau)."""
    m = {}
    for p in projekte:
        d = p["data"]
        if d.get("kind") != "server" or not (d.get("seit") or d.get("abschnitte")):
            continue
        for x in monate(verlauf(d)):
            e = m.setdefault(x["monat"], {"monat": x["monat"], "betrag": 0.0, "server": {}})
            e["betrag"] += x["betrag"]
            e["server"][p["name"]] = e["server"].get(p["name"], 0.0) + x["betrag"]
    return [m[k] for k in sorted(m, reverse=True)]


def svg(dg, breite=760, hoehe=220):
    """Summe der Kosten über die Tage als Linie: bisher durchgezogen, Vorschau gestrichelt; Deckel rot, Sperrtag als Strich."""
    tage = dg["tage"]
    if not tage:
        return ""
    links, unten, oben, rechts = 48, 26, 12, 12
    w, h = breite - links - rechts, hoehe - oben - unten
    ymax = max([x["summe"] for x in tage] + [dg["deckel"] or 0]) * 1.08 or 1
    n = max(1, len(tage) - 1)
    X = lambda i: links + w * i / n
    Y = lambda v: oben + h - h * v / ymax
    teile = []
    for v in _achse(ymax):
        teile.append(f'<line x1="{links}" x2="{breite - rechts}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="kd-gitter"/>'
                     f'<text x="{links - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" class="kd-t">{v:g} €</text>')
    schritt = max(1, len(tage) // 8)
    for i, x in enumerate(tage):
        if i % schritt == 0 or i == len(tage) - 1:
            teile.append(f'<text x="{X(i):.1f}" y="{hoehe - 8}" text-anchor="middle" class="kd-t">{x["tag"].day}.{x["tag"].month}.</text>')
    ist = [(X(i), Y(x["summe"])) for i, x in enumerate(tage) if not x["vorschau"]]
    vor = [(X(i), Y(x["summe"])) for i, x in enumerate(tage) if x["vorschau"]]
    if ist and vor:
        vor = [ist[-1]] + vor
    pfad = lambda P: " ".join(f"{a:.1f},{b:.1f}" for a, b in P)
    if dg["deckel"]:
        teile.append(f'<line x1="{links}" x2="{breite - rechts}" y1="{Y(dg["deckel"]):.1f}" y2="{Y(dg["deckel"]):.1f}" class="kd-deckel"/>'
                     f'<text x="{breite - rechts}" y="{Y(dg["deckel"]) - 5:.1f}" text-anchor="end" class="kd-t kd-rot">Deckel {dg["deckel"]:.2f} €</text>')
    if dg["sperre"]:
        i = len(tage) - 1
        teile.append(f'<line x1="{X(i):.1f}" x2="{X(i):.1f}" y1="{oben}" y2="{oben + h}" class="kd-sperre"/>')
    if len(ist) > 1:
        teile.append(f'<polyline points="{pfad(ist)}" class="kd-ist"/>')
    if ist:
        a, b = ist[-1]
        teile.append(f'<circle cx="{a:.1f}" cy="{b:.1f}" r="3.5" class="kd-punkt"/>')
    if len(vor) > 1:
        teile.append(f'<polyline points="{pfad(vor)}" class="kd-vor"/>')
    return (f'<svg viewBox="0 0 {breite} {hoehe}" class="kd" role="img" aria-label="Kosten über die Zeit">{"".join(teile)}</svg>')


def _achse(ymax):
    for s in (0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000):
        if ymax / s <= 5:
            return [i * s for i in range(int(ymax / s) + 1)]
    return [0, round(ymax)]
