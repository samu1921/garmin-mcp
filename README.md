# Garmin MCP

Remote-MCP-Server für **Garmin Connect**: Claude (claude.ai, Mobile-App, Claude Code,
Claude Desktop) kann damit deine Trainings- und Gesundheitsdaten abfragen und analysieren.
Standardmäßig wird nur gelesen. Auf Wunsch kann Claude außerdem Lauf-Workouts anlegen und im
Garmin-Kalender einplanen (`GARMIN_WRITE_ENABLED=true`).

> **Platzhalter:** `garmin-mcp.example.org` steht in dieser Anleitung für den Hostnamen deines
> Servers. Bitte überall ersetzen.

## 1. Was ist das?

### Tools

| Tool | Zweck |
|---|---|
| `list_activities` | Aktivitäten im Zeitraum (optional nach Typ), neueste zuerst |
| `get_activity` | Details einer Aktivität: Zusammenfassung, Runden, HF-Zonen, Wetter |
| `get_activity_timeseries` | Zeitreihe (HF, Pace, Kadenz, Höhe …) einer Aktivität, auf max. 500 Punkte reduziert |
| `get_daily_summary` | Tageswerte: Schritte, Kalorien, Ruhepuls, Stress, Body Battery, Intensitätsminuten |
| `get_sleep` | Schlaf pro Nacht: Dauer, Phasen, Score, HRV, Atmung |
| `get_hrv` | HRV pro Tag inkl. Baseline und Status |
| `get_body_battery_and_stress` | Body Battery und Stress pro Tag |
| `get_resting_hr` | Ruhepuls-Verlauf mit Durchschnitt/Min/Max |
| `get_training_status` | Trainingsstatus, Readiness, Belastung (akut/chronisch), VO2max |
| `get_race_predictions` | Wettkampfprognosen 5K / 10K / Halbmarathon / Marathon |
| `get_personal_records` | Persönliche Bestleistungen |
| `get_weekly_summary` | Wochenumfänge (Distanz, Dauer, Pace, HF, Load) über einen Zeitraum |
| `get_profile_and_zones` | Max-/Ruhepuls, Laktatschwelle, HF-Zonen, Gewicht, VO2max |
| `list_planned_workouts` | Im Kalender eingeplante Workouts (Standard: heute + 14 Tage) |

Nur mit `GARMIN_WRITE_ENABLED=true`:

| Tool | Zweck |
|---|---|
| `create_running_workout` | Strukturiertes Lauf-Workout anlegen, liefert die `workout_id` |
| `schedule_workout` | Ein `[Claude]`-Workout an einem Tag einplanen (kommt per Sync auf die Uhr) |
| `delete_workout` | Ein `[Claude]`-Workout löschen |

Alle drei haben `dry_run` (nur prüfen, nichts ändern). Schema, Leitplanken und Prüfstand:
[docs/workouts.md](docs/workouts.md). **Das Workout-Format ist erst teilweise gegen ein
echtes Workout geprüft**, vor unbeaufsichtigter Nutzung den dortigen Live-Test durchführen.

Prompts: `weekly_analysis` (Woche auswerten), `recovery_check` (Heute hart/locker/Pause?),
`form_curve` (Formkurve der letzten Wochen).

### Architektur

```
Claude (claude.ai / App / Code)
        |  HTTPS  (Authorization: Bearer <Token>)
        v
Reverse Proxy (mitgelieferter Caddy oder ein vorhandener Proxy, Port 443)
        |  nur /mcp und /health, Docker-Netz "edge"
        v
garmin-mcp :8000  (Cache: SQLite)  -->  Garmin Connect (lesend; Workouts schreiben nur mit Flag)
```

### Sicherheitsmodell

- Zugriff nur mit statischem **Bearer-Token** (`MCP_BEARER_TOKEN`); nur `GET /health` ist offen
  und liefert `{"status":"ok"}`. Tokens in der URL werden nie akzeptiert.
- **Kein Garmin-Passwort auf dem Server.** Nur ein lokal erzeugtes Token-File
  (`garmin_tokens.json`), das sich selbst erneuert.
- **Whitelist:** der Server ruft nur festgelegte lesende Garmin-Methoden auf. Mit
  `GARMIN_WRITE_ENABLED=true` kommen genau drei schreibende dazu: Workout anlegen, einplanen,
  löschen.
- **Leitplanken beim Schreiben:** Einplanen und Löschen nur für Workouts mit dem Präfix
  `[Claude]`, Grenzen für Dauer, Puls, Datum und Anzahl pro Woche, höchstens 20 Schreibzugriffe
  pro Stunde (Details: [docs/workouts.md](docs/workouts.md)).
- Der **Cache enthält Gesundheitsdaten** (SQLite, Dateimodus 0600, Volume `data/cache`).
- **Logs enthalten keine Gesundheitsdaten**, keine Tokens, keine Tool-Argumente/-Ergebnisse.
  Ausnahme: Jeder Schreibversuch wird mit Workout-Name, Dauer, Datum bzw. IDs protokolliert, ohne
  Pulswerte.
- Container: läuft als eigener System-User (nicht root), read-only Dateisystem, alle Capabilities
  entfernt, kein veröffentlichter Host-Port (nur über den Reverse Proxy erreichbar).

## 2. Voraussetzungen

- Ein Linux-Server (z. B. ein VPS) mit Docker + Docker Compose und ein User mit `sudo`.
- Ein Hostname, der per DNS auf den Server zeigt. claude.ai braucht eine öffentlich erreichbare
  HTTPS-Adresse mit gültigem Zertifikat.
- Lokaler Rechner (zu Hause) mit [uv](https://docs.astral.sh/uv/) für den Garmin-Login.
- Ein Garmin-Connect-Konto.

## 3. Token lokal erzeugen (zu Hause)

Der Login passiert **bewusst nicht auf dem Server**: Garmin/Cloudflare blockiert Rechenzentrums-IPs
oft. Von der Heim-IP klappt es zuverlässig.

```bash
git clone https://github.com/samu1921/garmin-mcp.git
cd garmin-mcp
uv run python scripts/garmin_login.py --token-dir ./garmin-tokens
```

Das Script fragt E-Mail, Passwort und – falls aktiviert – den MFA-Code ab und schreibt
`./garmin-tokens/garmin_tokens.json` (Modus 0600). Das Passwort wird nirgends gespeichert.
Behandle die Datei wie ein Passwort.

## 4. Auf dem Server installieren

Empfohlener Aufbau: garmin-mcp und der Reverse Proxy sind getrennte Compose-Projekte mit je einem
eigenen System-User. Sie sind nur über das Docker-Netz `edge` verbunden.

| Pfad | Linux-User | Inhalt |
|---|---|---|
| `/opt/edge` | `edge` | Caddy (Ports 80/443) und Zertifikate, entfällt bei vorhandenem Proxy |
| `/opt/garmin-mcp` | `garminmcp` | dieser Server |

> Die Mitgliedschaft in der Gruppe `docker` entspricht Root-Rechten, deshalb bekommen sie hier nur
> die System-User. `sudo -iu <user>` immer einzeln ausführen und die folgenden Befehle erst
> eingeben, wenn die neue Shell da ist. `exit` führt zurück.

### 4.1 Reverse Proxy

**Variante A: Ports 80/443 sind frei → mitgelieferter Caddy** (`deploy/edge/`, holt die Zertifikate
automatisch)

```bash
sudo useradd --system --create-home --home-dir /var/lib/edge --shell /bin/bash edge
sudo usermod -aG docker edge
sudo install -d -o edge -g edge -m 750 /opt/edge
sudo -iu edge
```

Als `edge`:

```bash
git clone --depth 1 https://github.com/samu1921/garmin-mcp.git ~/src
cp -r ~/src/deploy/edge/. /opt/edge/ && rm -rf ~/src
cd /opt/edge && chmod -R a+rX config     # Caddy läuft ohne Sonderrechte und muss lesen können
cp .env.example .env
sed -i 's|^GARMIN_MCP_HOST=.*|GARMIN_MCP_HOST=garmin-mcp.example.org|' .env   # anpassen!
docker compose run --rm -T --no-deps caddy caddy validate --config /etc/caddy/Caddyfile </dev/null
docker compose up -d                     # legt auch das Netz "edge" an
docker compose logs --tail 30 caddy      # keine Zertifikatsfehler
exit
```

**Variante B: Es läuft schon ein Reverse Proxy.** Der Proxy muss `/mcp`, `/mcp/*` und `/health` an
garmin-mcp weiterleiten, den `Authorization`-Header durchreichen und darf Antworten nicht puffern
(Streamable HTTP/SSE). Eine Vorlage für Caddy ist
[deploy/edge/config/sites/garmin-mcp.caddy](deploy/edge/config/sites/garmin-mcp.caddy).

Das Netz einmalig anlegen:

```bash
sudo docker network create edge
```

- *Proxy in Docker:* den Proxy-Container in seiner Compose-Datei zusätzlich ins externe Netz
  `edge` hängen. Das Ziel ist dann `garmin-mcp:8000`.
- *Proxy direkt auf dem Host:* in `/opt/garmin-mcp` (nach 4.2) eine `compose.override.yaml` anlegen.
  Das Ziel ist dann `127.0.0.1:8000`:

  ```yaml
  services:
    garmin-mcp:
      ports:
        - "127.0.0.1:8000:8000"
  ```

### 4.2 garmin-mcp

```bash
sudo useradd --system --create-home --home-dir /var/lib/garminmcp --shell /bin/bash garminmcp
sudo usermod -aG docker garminmcp
sudo install -d -o garminmcp -g garminmcp -m 750 /opt/garmin-mcp
sudo -iu garminmcp
```

Als `garminmcp`:

```bash
git clone https://github.com/samu1921/garmin-mcp.git /opt/garmin-mcp
cd /opt/garmin-mcp
install -d -m 700 data data/tokens data/cache
cp .env.example .env && chmod 600 .env
sed -i "s|^MCP_BEARER_TOKEN=.*|MCP_BEARER_TOKEN=$(openssl rand -hex 32)|" .env
sed -i "s|^APP_UID=.*|APP_UID=$(id -u)|; s|^APP_GID=.*|APP_GID=$(id -g)|" .env
exit
```

Die Zeitzone (`TZ` in `.env`, Standard `Europe/Berlin`) bei Bedarf anpassen. Sie bestimmt, was
„heute“ ist.

Die Token-Datei aus Schritt 3 hochladen und an den richtigen Platz legen:

```bash
# zu Hause
scp ./garmin-tokens/garmin_tokens.json <dein-user>@<server>:
# auf dem Server
sudo install -o garminmcp -g garminmcp -m 600 ~/garmin_tokens.json \
  /opt/garmin-mcp/data/tokens/garmin_tokens.json && shred -u ~/garmin_tokens.json
```

Starten, als `garminmcp` (`sudo -iu garminmcp`):

```bash
cd /opt/garmin-mcp
docker compose up -d --build
docker compose ps                    # Status "healthy" abwarten
exit
```

Das Bearer-Token für Claude liest du einmal aus und legst es in deinen Passwortmanager:
`sudo grep '^MCP_BEARER_TOKEN=' /opt/garmin-mcp/.env`.

Der Container läuft unter der UID/GID von `garminmcp` (`APP_UID`/`APP_GID` in `.env`). `data/`
gehört also einfach diesem User. Das Token-Verzeichnis muss **beschreibbar** bleiben, weil der
Token-Refresh zurückgeschrieben wird. Keine Symlinks verwenden, die Bibliothek lehnt sie ab.

### 4.3 Optional: weitere Apps über denselben Caddy

Jede App bekommt einen eigenen Hostnamen und eine eigene Datei:

1. DNS-Eintrag für den Hostnamen setzen (A-Record, bei IPv6 auch AAAA).
2. In der Compose-Datei der App **kein** `ports:`, dafür das externe Netz `edge` mit eindeutigem
   Containernamen oder Alias (nicht nur `app` oder `web`). Datenbanken bleiben im eigenen Netz der
   App.
3. `/opt/edge/config/sites/<app>.caddy` anlegen:

   ```caddyfile
   app.example.org {
   	reverse_proxy my-app:8080
   }
   ```

4. Als `edge` in `/opt/edge` laden (eine fehlerhafte Konfiguration wird abgelehnt, die alte läuft
   weiter): `docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile`.

## 5. Testen

```bash
# Health (ohne Token)
curl https://garmin-mcp.example.org/health

# ohne Token -> 401
curl -i -X POST https://garmin-mcp.example.org/mcp

# mit Token: initialize (Token aus .env lesen statt abtippen – landet so nicht in der History)
TOKEN=$(sudo sed -n 's/^MCP_BEARER_TOKEN=//p' /opt/garmin-mcp/.env)
curl -i -X POST https://garmin-mcp.example.org/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

**MCP Inspector:** `npx @modelcontextprotocol/inspector` → Transport *Streamable HTTP*, URL
`https://garmin-mcp.example.org/mcp`, Header `Authorization: Bearer <token>`.

## 6. In Claude einbinden

**claude.ai (Web) → Mobile:** Einstellungen / Anpassen → Konnektoren → „Eigenen Konnektor
hinzufügen“.

- URL: `https://garmin-mcp.example.org/mcp` (ohne abschließenden `/`)
- Request-Header: Name `Authorization`, Wert `Bearer <token>` – der Wert wird unverändert
  gesendet, das Präfix `Bearer ` (mit Leerzeichen) musst du selbst eintippen.

Die Header-Option ist eventuell noch nicht in jedem Account sichtbar. Alternativen:

```bash
# Token einmalig in eine nur für dich lesbare Datei legen (nicht direkt in die Kommandozeile
# tippen – sonst steht es in der Shell-History und in `ps`):
install -m 600 /dev/null ~/.garmin-mcp-token && $EDITOR ~/.garmin-mcp-token

# Claude Code (speichert den Header im Klartext in ~/.claude.json – Datei ist nur für dich lesbar)
claude mcp add --transport http garmin https://garmin-mcp.example.org/mcp \
  --header "Authorization: Bearer $(cat ~/.garmin-mcp-token)"

# Claude Desktop (über mcp-remote)
npx mcp-remote https://garmin-mcp.example.org/mcp \
  --header "Authorization: Bearer $(cat ~/.garmin-mcp-token)"
```

Den Smoke-Test gegen den Server startest du ebenfalls ohne Token in der Kommandozeile:
`MCP_BEARER_TOKEN=$(cat ~/.garmin-mcp-token) uv run python scripts/smoke_test.py --url https://garmin-mcp.example.org/mcp`

Auf claude.ai eingerichtete Konnektoren stehen automatisch auch in der Mobile-App bereit.
Fehlen nach einem Update oder nach dem Aktivieren der Schreib-Tools neue Tools, den Konnektor in
claude.ai aktualisieren (ggf. trennen und neu verbinden).

**Beispielfragen:**
- „Wie sah meine Trainingswoche aus? Nutze weekly_analysis.“
- „Bin ich heute fit für Intervalle?“ (recovery_check)
- „Wie entwickelt sich meine Form seit 12 Wochen?“ (form_curve)
- „Vergleiche meine letzten drei Long Runs: Pace, Puls, Kadenz.“
- „Wie war mein Schlaf und HRV in den letzten 14 Tagen?“

## 7. Lokale Entwicklung

```bash
uv sync
uv run pytest
uv run ruff check .

# Server mit Fake-Daten (ohne Garmin) im Hintergrund starten, nur auf localhost
export MCP_BEARER_TOKEN=$(openssl rand -hex 32)
GARMIN_FAKE=1 HOST=127.0.0.1 uv run garmin-mcp &

# Smoke-Test aller Tools (liest MCP_BEARER_TOKEN aus der Umgebung), danach Server stoppen
uv run python scripts/smoke_test.py --url http://127.0.0.1:8000/mcp
kill %1
```

Fake-Modus im Container: `GARMIN_FAKE=1` in `.env` (Fixtures liegen unter `/app/tests/fixtures`).

## 8. Betrieb

Alle Befehle als `garminmcp` in `/opt/garmin-mcp` (`sudo -iu garminmcp`, `cd /opt/garmin-mcp`):

- **Token-Refresh** passiert automatisch und wird in `data/tokens/garmin_tokens.json`
  zurückgeschrieben.
- **Neu einloggen:** Schritt 3 wiederholen, Datei wie in 4.2 hochladen, dann
  `docker compose restart garmin-mcp`. Nach einem Auth-Fehler blockt der Server Garmin-Aufrufe
  60 s lang (Schutz des Kontos); ein Neustart hebt das sofort auf.
- **Schreib-Tools aktivieren:** in `.env` `GARMIN_WRITE_ENABLED=true` setzen (Zeile ggf.
  ergänzen), dann `docker compose up -d`. Ein bloßes `docker compose restart` liest `.env` nicht
  neu ein. Zum Abschalten auf `false` setzen und ebenso vorgehen.
- **Cache:** `data/cache/garmin-cache.sqlite3`. Leeren:
  `docker compose stop garmin-mcp && rm data/cache/garmin-cache.sqlite3* && docker compose start garmin-mcp`.
- **Update:** Release per Tag (`v0.2.0`, Version in `pyproject.toml` vorher anheben). Der Workflow
  pusht das Image nach GHCR, der Server holt `:latest` automatisch (Timer `app-autodeploy`).
  Manuell: `docker compose pull && docker compose up -d`. Ohne `APP_IMAGE` lokal bauen:
  `git pull && docker compose up -d --build`.
- **Mitgelieferter Caddy** (als `edge` in `/opt/edge`): nach Änderungen an `config/`
  `docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile`, nach Änderungen an
  `.env` stattdessen `docker compose up -d`. Caddy-Image etwa monatlich aktualisieren:
  `docker compose pull && docker compose up -d`.
- **Backups:** `data/cache` nur verschlüsselt sichern (Gesundheitsdaten). Das Token-File nie
  unverschlüsselt sichern, im Zweifel lieber neu einloggen. `/opt/edge/config` und die
  `.env`-Dateien gehören in die Server-Sicherung.

## 9. Fehlersuche

| Problem | Ursache / Lösung |
|---|---|
| `401 unauthorized` | Header fehlt, `Bearer `-Präfix vergessen, Token falsch, oder der Proxy entfernt `Authorization`. |
| Tool meldet „Re-Login nötig“ | Garmin-Token abgelaufen/ungültig → Schritt 3 und den Upload aus 4.2 wiederholen, Container neu starten. |
| Schreib-Tools fehlen | `GARMIN_WRITE_ENABLED=true` in `.env`, danach `docker compose up -d`; Konnektor in Claude aktualisieren. |
| „Garmin did not confirm the write“ | Unklar, ob geschrieben wurde. Erst mit `list_planned_workouts` bzw. in Garmin Connect prüfen (ein neu angelegtes, nicht eingeplantes Workout steht nur in der Workout-Liste). |
| „Write limit of this server reached“ | Höchstens 20 Schreibzugriffe pro Stunde; später erneut versuchen. |
| 429 / Rate-Limit | Kurz warten; der Cache entlastet bei Wiederholung. Keine riesigen Zeiträume abfragen. |
| 403 / Cloudflare von Garmin | Rechenzentrums-IP blockiert. Zu Hause erzeugte Tokens funktionieren meist trotzdem; Residential-Proxy/VPN ist nicht Teil dieses Projekts. |
| Streaming hängt | `flush_interval -1` in `sites/garmin-mcp.caddy` fehlt. |
| `permission denied` auf `/data` | `APP_UID`/`APP_GID` in `.env` müssen zu `id garminmcp` passen; `data/` muss `garminmcp` gehören. |
| 421 / Host-Probleme | Proxy muss den Host-Header durchreichen; Host-Origin-Schutz ist im Server deaktiviert. |
| 502 vom Proxy | Container nicht im Netz `edge` oder noch nicht `healthy` (`docker compose ps`). |
| Port 80/443 belegt beim Start von Caddy | Es läuft schon ein anderer Webserver/Proxy: Variante B in 4.1 verwenden. |
| Fehler „Range of N days exceeds the maximum of 90 days“ | Zeitraum auf höchstens 90 Tage begrenzen (`MAX_RANGE_DAYS`). |
| Kein Zertifikat (TLS-Fehler) | `docker compose logs caddy`: DNS und Ports 80/443 prüfen. Bei „too many certificates“ ist das Let's-Encrypt-Limit der Domain erschöpft, das sich bei Provider-Hostnamen alle Kunden teilen. Dann im `Caddyfile` den `email`-Block aktivieren (Caddy nutzt zusätzlich ZeroSSL) und `docker compose restart caddy`, oder eine eigene Subdomain nehmen. |
