import os

# Wird beim Build über die Pipeline gesetzt (APP_VERSION=vX.Y.Z); ohne Pipeline gilt der Wert hier.
APP_VERSION = os.environ.get("APP_VERSION", "1.24.5").lstrip("vV") or "1.23.0"
