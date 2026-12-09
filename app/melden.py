"""Mails der Deploy-Automatik (08.12.2026): Warnungen der Kostensperre und gestörte Zugänge – über den Mailserver unter „Zugänge“.
Ohne Mailserver steht die Warnung nur im Protokoll. Kennwort verschlüsselt (db.SECRET_SETTINGS)."""
import smtplib
import ssl
import traceback
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import db

FELDER = ("smtp_host", "smtp_port", "smtp_benutzer", "smtp_absender", "smtp_an")


def eingerichtet():
    return bool(db.get_setting("smtp_host") and db.get_setting("smtp_an"))


def senden(betreff, text, an=None):
    """Mail schicken; Fehler gehen als Exception hinaus (der Test zeigt sie an)."""
    host, port = db.get_setting("smtp_host"), int(db.get_setting("smtp_port") or 587)
    benutzer, kennwort = db.get_setting("smtp_benutzer"), db.get_setting("smtp_kennwort")
    absender = db.get_setting("smtp_absender") or benutzer
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = f"Deploy-Automatik: {betreff}", absender, an or db.get_setting("smtp_an")
    m["Date"], m["Message-ID"] = formatdate(localtime=True), make_msgid(domain=(absender.split("@")[-1] if "@" in absender else None))
    m.set_content(text + "\n\n– Deploy-Automatik")
    kontext = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, context=kontext, timeout=30)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        s.starttls(context=kontext)
    with s:
        if benutzer:
            s.login(benutzer, kennwort)
        s.send_message(m)


def warnen(betreff, text):
    """Für die Wächter: nie mit einem Fehler aussteigen – ohne Mailserver bleibt es beim Protokoll."""
    if not eingerichtet():
        return False
    try:
        senden(betreff, text)
        return True
    except Exception:  # noqa: BLE001 – eine gestörte Mail darf die Kostensperre nicht anhalten
        traceback.print_exc()
        return False


# Wann gemailt wird – in der App wählbar (Zugänge → Mailserver), ab Werk alle an
ANLAESSE = [("deckel80", "bei {p} % des Kostendeckels"), ("vortag", "einen Tag vor dem Löschen (Deckel laut Vorschau oder Löschdatum)"),
            ("geloescht", "wenn ein Server gelöscht wurde"), ("zugang", "wenn ein Zugang gestört ist (dann kann die Kostensperre nicht löschen)"),
            ("guthaben", "wenn das Azure-Guthaben (z. B. Non-Profit) nicht bis zu seinem Ablauf reicht oder aufgebraucht ist")]


def an(anlass):
    aus = set((db.get_setting("meldung_aus") or "").split(","))
    return anlass not in aus


def schwelle():
    try:
        return min(99, max(10, int(db.get_setting("meldung_prozent") or 80)))
    except ValueError:
        return 80


def melden(anlass, betreff, text):
    return an(anlass) and warnen(betreff, text)
