# Deploy-Automatik

Legt für eine neue App alles an, was wir bisher von Hand gemacht haben:
GitHub-Repository mit Pipeline → Testserver (jeder Push) → Freigabe per Release → Produktivserver,
jeweils mit Portainer-Stack und Proxy-Host im Nginx Proxy Manager.

## 1. Einmal starten

ZIP auf den Docker-Server kopieren (z. B. Docker 1) und entpacken, dann im Ordner:

    docker compose up -d --build

Danach `http://<server>:8095` öffnen und beim ersten Aufruf ein Passwort festlegen.
Port ändern: in `docker-compose.yml` die Zeile `"8095:8000"`.

## 2. Zugänge eintragen (Einstellungen)

- **Docker-Server**: je Server Portainer-Adresse, API-Schlüssel (Portainer → Benutzer → Access tokens),
  „Umgebungen laden“, Umgebung wählen, IP des Servers für den Proxy. Docker 1 und Docker 2 eintragen.
- **GitHub**: klassisches Token mit `repo`, `workflow`, `write:packages` (Link steht daneben). Ein neues Token übernimmt die
  Automatik beim Speichern auch in alle Portainer, die schon einen Eintrag für ghcr.io mit deinem Benutzernamen haben,
  und in die Stacks privater Projekte. Holt Portainer ein privates Repository nicht: „Einstellungen bearbeiten“ öffnen und
  ohne Änderung speichern, dann trägt sie die Anmeldung neu ein.
- **Nginx Proxy Manager**: Adresse (meist Port 81), Anmelde-E-Mail und Passwort, Zertifikat
  (neues Let's Encrypt je Domain oder vorhandenes Wildcard-Zertifikat).

Alle Zugänge liegen verschlüsselt im Volume `deploy-automatik-daten`.

## 3. Neues Projekt

Name, Vorlage (Python, Node.js, statisch oder eigenes Programm als ZIP), Test- und Produktivserver mit Port und optional Domain.
Die App arbeitet die Schritte ab und zeigt jeden einzeln an:

1. Vorabprüfung – Repo-Name, Ports, Volumes und Domains frei (vorher wird nichts angelegt)
2. Repository mit Startprogramm, Dockerfile und Pipeline
3. erster Build in GitHub
4. Testserver: Portainer-Stack + Proxy-Host
5. wartet auf deine Freigabe (Release in GitHub, Knopf „vX.Y.Z freigeben“ auf der Projektseite)
6. Produktivserver: Portainer-Stack + Proxy-Host

## Kennwort vergessen: Zugang setzen

Im Projekt **Zugang setzen …**: Test und/oder Produktiv wählen, Anmeldename und neues Kennwort eintragen. Die App startet einmal
mit dem Notfallzugang (`NOTFALL_ANMELDENAME`, `NOTFALL_KENNWORT`) – das Konto bekommt das Kennwort, wird Administrator:in und
eine Sperre fällt weg; gibt es den Namen nicht, wird das Konto angelegt. Gleich danach startet der Stack wieder ohne die beiden
Werte. Das Kennwort wird nirgends gespeichert und nicht protokolliert.

Geht für Apps mit dem Kern des neuen Bauportals (Bauportal, Vereinssoftware, Casalo). Die Compose-Vorlage muss die beiden Werte
beim Dienst `app` weiterreichen – neue Projekte haben das von selbst, bei eigenen Vorlagen:

```
      NOTFALL_ANMELDENAME: ${NOTFALL_ANMELDENAME:-}
      NOTFALL_KENNWORT: ${NOTFALL_KENNWORT:-}
```

Eigene Compose-Vorlagen (mehr als der Dienst `app`, z. B. mit Datenbank) ersetzt die Deploy-Automatik nicht mehr, wenn du
Umgebungsvariablen änderst – sie ergänzt nur fehlende Variablen beim Dienst `app`.

## Daten (Named Volumes)

Jede App bekommt ein Named Volume mit festem Namen, für Test und Produktiv getrennt (`<name>-test`, `<name>-prod`).
Es liegt im Docker-Datenordner des Servers, bei dir also unter `/docker/volumes/<name>/_data`.
Das Formular zeigt beim Anlegen, wo genau. Ist der Docker-Datenordner auf einem Server nicht `/docker`, steht dort ein Hinweis.

## Eigenes Programm hochladen

Vorlage „Eigenes Programm (ZIP hochladen)“: Die ZIP braucht ein `Dockerfile` im obersten Ordner.
Die App übernimmt alle Dateien ins Repository (ohne `node_modules`, `.git`) und legt Pipeline und Compose-Vorlage dazu.
Port im Container und Datenordner im Container trägst du wie bei den Vorlagen ein, Zugangsdaten als Umgebungsvariablen je Server.

**Mehrere Container (z. B. App + Telefon):** Bringt die ZIP eine eigene `deploy/compose.template.yml` mit,
wird sie unverändert übernommen. Platzhalter, die die Pipeline ersetzt:

| Platzhalter | wird zu |
|---|---|
| `__IMAGE__` | Haupt-Image mit Tag (Pflicht) |
| `__IMAGE_BASE__` / `__TAG__` | Image ohne Tag / nur der Tag – für weitere Images: `__IMAGE_BASE__-telefon:__TAG__` |
| `__APP_ENV__` | `test` oder `prod` |

`${HOST_PORT}`, `${VOLUME_NAME}` und die Umgebungsvariablen aus dem Formular setzt Portainer ein.
Weitere Images stehen in `deploy/images.txt`, je Zeile `<name> <ordner>` (z. B. `telefon telefon`);
die Pipeline baut sie aus dem Dockerfile im Ordner mit demselben Tag wie das Haupt-Image – Test und
Produktiv bekommen so immer zusammenpassende Stände. Auch `network_mode: host` ist in der eigenen Vorlage möglich.

## Die App selbst über GitHub aktualisieren

Einstellungen → „Diese App selbst“ → Server wählen, auf dem sie läuft. Die App
1. legt das Repository `deploy-automatik` mit ihrem Programmcode und derselben Pipeline an,
2. trägt die laufende Version als erste Freigabe ein,
3. hält die von Hand gestartete Instanz an, kopiert die Daten (Zugänge, Projekte) ins Volume `deploy-automatik`
   und startet sich als Portainer-Stack neu (etwa eine Minute weg).

Klappt der Stack nicht, startet die alte Instanz automatisch wieder. Danach kommt jede neue Version
über eine Freigabe. Den angehaltenen Container `deploy-automatik-alt` und das alte Volume kannst du löschen.

## Automatisch aktualisieren

Je Server stellst du ein, ob und wie oft Portainer im Repository nach einer neuen Version schaut (Standard: jede Minute).
Ohne Haken holst du neue Versionen in Portainer selbst („Pull and redeploy“). Nachträglich: Projekt → „Einstellungen bearbeiten“.

## Mehrere Proxy Manager

Einstellungen → Nginx Proxy Manager → „Hinzufügen“ (z. B. Büro und Zuhause). Beim Docker-Server wählst du,
welcher Proxy Manager die Domains seiner Apps bekommt; ohne Auswahl gilt der erste. Ein bisher eingetragener
Proxy Manager wird beim Update automatisch übernommen.

## App auf einen anderen Server umziehen

Projekt → „Umziehen …“: Test oder Produktiv wählen, neuen Server und Port. Die App wird kurz angehalten, alle Volumes
werden mit Inhalt übertragen, der Stack startet am neuen Ort mit denselben Einstellungen und die Domain zeigt auf den
neuen Server (bei anderem Proxy Manager wird der Eintrag dort neu angelegt). Wahlweise wird der alte Server aufgeräumt.
Geht vor dem Start am neuen Ort etwas schief, läuft die App am alten Ort weiter.

Hat der neue Server einen anderen Proxy Manager und zeigt die Domain noch nicht auf ihn, nennt die Seite vor dem Umzug den
nötigen A-Eintrag. Ändern musst du ihn selbst beim Anbieter der Domain. Solange er fehlt, wartet der Schritt „Proxy-Host anlegen“
und fordert kein Zertifikat an; danach geht es innerhalb einer Minute von selbst weiter.
Läuft der Proxy Manager auf demselben Cloud-Server wie die App, leitet er an die interne Adresse des Servers weiter
(meist `172.17.0.1`). Der Port der App bleibt so in der Firewall zu.

## Stack in Portainer neu angelegt

Wurde ein Stack in Portainer gelöscht und neu angelegt, hat er dort eine neue Nummer und der Link „Portainer-Stack“ geht ins
Leere. Projektseite → Ziele → „Stack neu zuordnen“ sucht ihn über seinen Namen und merkt sich die neue Nummer. An Stack und
Daten ändert sich nichts. Gemeldet wird auch, wenn der Stack neue Versionen nicht mehr von selbst holt.

## App umbenennen

Auf der Projektseite den Stift neben dem Namen anklicken. Ohne Haken ändert sich nur der Name in der Deploy-Automatik.
Mit „Auch bei GitHub und auf den Servern umbenennen“ heißen auch das Repository und die Stacks neu:

- Portainer kann Stacks nicht umbenennen, darum legt die Automatik sie unter dem neuen Namen neu an. Die App ist dabei kurz weg.
- Das Volume mit den Daten behält seinen Namen und wird weiterbenutzt. Volumes, deren Name aus dem Stack-Namen entsteht
  (`<stack>_…`, nur bei eigenen Compose-Vorlagen), werden kopiert; die bisherigen bleiben liegen, bis die App gelöscht wird.
- Domain und Port bleiben. Der Container heißt auf dem Testserver nach dem nächsten Build neu, auf dem Produktivserver nach
  der nächsten Freigabe. Eigene Compose-Vorlagen bleiben unverändert.
- Klappt der neue Stack nicht, startet der alte wieder; auf der Projektseite steht dann „Umbenennen erneut versuchen“.

Bei übernommenen Apps, Büros und dem Bauportal, von dem die Büros ihre Versionen holen, ändert sich nur der Name in der Automatik.

## Vorhandene Apps übernehmen

Projekte → „Vorhandene übernehmen“: Repository angeben und je Server den laufenden Portainer-Stack wählen
(Produktiv Pflicht, Test freiwillig). Die App liest Umgebungsvariablen, Zweig, Compose-Datei, Port und automatisches
Abfragen aus und findet den passenden Proxy-Host. Es wird nichts verändert. Danach gehen Freigabe, Einstellungen,
Zugang setzen, Umziehen und Löschen wie bei den anderen Projekten. Der Port bleibt, wie er in der Compose-Datei der App
steht; beim Löschen sind Repository und GitHub-Images nicht vorausgewählt.

## So läuft es danach

- **Push auf `main`** → Pipeline baut das Image, schreibt den Zweig `deploy-test` → Portainer
  holt es spätestens nach einer Minute auf den Testserver (Banner „Testserver – wird vX.Y.Z“).
- **Release freigeben** → Pipeline baut `vX.Y.Z`, schreibt `deploy-prod` → Produktivserver.
- Test und Produktiv haben getrennte Stacks, Container und Volumes.
- Proxy-Hosts sind ganz normale Einträge (nichts unter „Erweitert“) und lassen sich im Proxy Manager bearbeiten.
- „Löschen …“ auf der Projektseite entfernt alles, was die App angelegt hat: Stacks und Container, Volumes, Images auf den
  Servern, Proxy-Hosts samt eigenem Zertifikat, Images auf GitHub und das Repository – einzeln abwählbar, mit Bestätigung.
  Fremde Volumes, Images anderer Apps und Wildcard-Zertifikate bleiben unberührt. Das Token braucht dafür zusätzlich
  `delete_repo` und `delete:packages`. Nichts angehakt = nur aus der Liste entfernen.
