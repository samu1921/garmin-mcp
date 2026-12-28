# Lauf-Workouts anlegen und einplanen

> **Status: mit Garmin Connect und einer Forerunner geprüft (Dezember 2026).**
> Anlegen, Einplanen, Anzeige in App und Uhr, Duplikatschutz und Löschen samt Kalendereintrag
> funktionieren. Ein aus Garmin Connect ausgelesenes Workout mit Distanz und Pace-Ziel
> (`tests/fixtures/workout_reference_pace.json`) sichert das Format in den Tests ab. Der
> Vergleich für Pulsziele und Wiederholungen wird übersprungen, solange
> `tests/fixtures/workout_reference.json` fehlt. Nicht live geprüft sind `hr_zone` und `rest`,
> sie folgen den Typ-IDs von `garminconnect` 0.3.22.

Code: `garmin_mcp/workouts.py` (Schema, Payload, Prüfungen), `garmin_mcp/tools.py` (Tools).
Die Schreib-Tools gibt es nur mit `GARMIN_WRITE_ENABLED=true`.

## Endpunkte

| Methode und Pfad | Zweck |
|---|---|
| `GET /workout-service/workouts?start=0&limit=100&orderBy=CREATED_DATE&orderSeq=DESC` | Die 100 neuesten Workouts der Bibliothek (ohne Schritte) |
| `GET /workout-service/workout/{workoutId}` | Ein Workout mit Schritten |
| `GET /calendar-service/year/{jahr}/month/{monat}` | Kalender eines Monats. **`{monat}` in der URL zählt ab 0** (Januar = 0) |
| `POST /workout-service/workout` | Workout anlegen (Body: Payload unten) |
| `POST /workout-service/schedule/{workoutId}` | Einplanen, Body `{"date": "YYYY-MM-DD"}` |
| `DELETE /workout-service/workout/{workoutId}` | Workout löschen |

Die Umrechnung des Monats übernimmt die Bibliothek; `get_scheduled_workouts(year, month)` erwartet
1 bis 12. Aus dem Kalender werden nur `calendarItems` mit `itemType == "workout"` gelesen (`id`,
`workoutId`, `title`, `date`). Fehlt `calendarItems` oder eines der Felder `id`, `title`, `date`,
bricht der Aufruf mit einem Fehler ab.

## Payload

```json
{
  "workoutName": "[Claude] Intervalle",
  "sportType": {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
  "estimatedDurationInSecs": 2220,
  "workoutSegments": [{
    "segmentOrder": 1,
    "sportType": {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
    "workoutSteps": [{
      "type": "ExecutableStepDTO",
      "stepOrder": 1,
      "stepType": {"stepTypeId": 1, "stepTypeKey": "warmup", "displayOrder": 1},
      "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time",
                       "displayOrder": 2, "displayable": true},
      "endConditionValue": 600.0,
      "targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone",
                     "displayOrder": 4},
      "zoneNumber": 2
    }]
  }]
}
```

Das Beispiel zeigt nur den ersten Schritt, die Dauer gilt für das ganze Eingabebeispiel unten.

- **Wiederholung:** `"type": "RepeatGroupDTO"` mit `numberOfIterations`, `smartRepeat: false`,
  `endCondition` `iterations`, `endConditionValue` (= Anzahl) und eigenen `workoutSteps`.
  `stepOrder` zählt über die Gruppe und ihre Schritte durchgehend weiter.
- **Zeit** in Sekunden, **Distanz** in Metern.
- **Pulsbereich:** `targetValueOne` (unten) und `targetValueTwo` (oben) in bpm. Bei `hr_max` ist
  die Untergrenze der Beginn von Zone 1.
- **Pulszone:** nur `zoneNumber`.
- **Pace:** `targetValueOne` und `targetValueTwo` in m/s, die schnellere Pace zuerst
  (an einem echten Workout geprüft).

## IDs

| Schritttyp | `stepTypeId` | `displayOrder` |
|---|---|---|
| `warmup` | 1 | 1 |
| `cooldown` | 2 | 2 |
| `interval` | 3 | 3 |
| `recovery` | 4 | 4 |
| `rest` | 5 | 5 |
| `repeat` | 6 | 6 |

| Endbedingung | `conditionTypeId` | `displayOrder` |
|---|---|---|
| `time` | 2 | 2 |
| `distance` | 3 | 3 |
| `iterations` (`displayable: false`) | 7 | 7 |

| Ziel | `workoutTargetTypeId` | `displayOrder` |
|---|---|---|
| `no.target` | 1 | 1 |
| `heart.rate.zone` | 4 | 4 |
| `pace.zone` | 6 | 6 |

Sportart: `running`, `sportTypeId` 1.

## Eingabeschema

Parameter von `create_running_workout`: `name`, `steps`, `dry_run`.

```json
{
  "name": "Intervalle",
  "steps": [
    {"type": "warmup", "duration_min": 10, "hr_zone": 2},
    {"type": "repeat", "times": 3, "steps": [
      {"type": "interval", "duration_min": 4, "hr_zone": 4},
      {"type": "recovery", "duration_min": 3, "hr_zone": 1}
    ]},
    {"type": "cooldown", "duration_min": 6}
  ]
}
```

- `type`: `warmup`, `interval` (jeder Hauptblock, auch ein ruhiger Dauerlauf), `recovery`, `rest`,
  `cooldown` oder `repeat`.
- Genau eines von `duration_min` (0,25 bis 120) oder `distance_km` (0,05 bis 30).
- Höchstens ein Ziel: `hr` (`[unten, oben]`), `hr_max`, `hr_zone` (1 bis 5) oder `pace`
  (zwei verschiedene Werte `"m:ss"` pro km, 2:30 bis 15:00). Ohne Angabe: kein Ziel.
- `repeat`: `times` 2 bis 30, 1 bis 10 Schritte, nicht verschachtelbar.
- Unbekannte Felder werden abgelehnt.

## Leitplanken (serverseitig)

- **Feature-Flag:** ohne `GARMIN_WRITE_ENABLED=true` sind die Schreib-Tools nicht registriert.
- **Präfix:** jedes angelegte Workout heißt `[Claude] <Name>` (Name höchstens 60 Zeichen).
  Einplanen und Löschen geht nur mit diesem Präfix.
- **Größe:** höchstens 50 Schritte, Gesamtdauer 15 bis 120 Minuten. Distanzschritte werden mit der
  mittleren Ziel-Pace geschätzt, ohne Pace-Ziel mit 6:30/km.
- **Pulsziele:** vom Beginn von Zone 1 bis Laktatschwelle + 5 bpm, nie über dem Maximalpuls. Fehlen
  Zonen oder Schwelle, werden Pulsziele abgelehnt. Zone 5 endet beim Maximalpuls und wird deshalb
  meist abgelehnt.
- **Datum:** heute bis heute + 14 Tage.
- **Menge:** höchstens 4 `[Claude]`-Workouts pro Kalenderwoche (Montag bis Sonntag).
- **Doppelte:** Gibt es unter den 100 neuesten Workouts eines mit gleichem Namen und gleichen
  Schritten, wird es wiederverwendet (`already_existed`). Ist am selben Tag schon eines mit
  gleichem Namen eingeplant, passiert nichts (`already_scheduled`).
- **Schreibzugriffe:** nacheinander, mindestens 2 s Abstand, höchstens 20 pro Stunde. Wiederholt
  wird nur nach HTTP 429.
- **Log:** jeder Schreibversuch mit Zeitpunkt, Tool, Ergebnis, Name, Dauer, Datum bzw. IDs, ohne
  Pulswerte und Tokens.

`dry_run: true` prüft und ändert nichts; `create_running_workout` liefert dabei den fertigen
Payload.

## Referenz erfassen

Für den Vergleichstest mit Pulszielen, und erneut, falls Garmin das Format ändert.

1. Ein Lauf-Workout anlegen (in Garmin Connect oder mit `create_running_workout`): Aufwärmen,
   3× (Intervall + Pause), Auslaufen, **Herzfrequenz als Ziel**, Schritte nach Zeit oder Distanz.
2. Lokal ein Token erzeugen, falls noch keines da ist (README, Abschnitt 3):
   `uv run python scripts/garmin_login.py --token-dir ./garmin-tokens`
3. Workouts auflisten und die ID des Testworkouts ablesen:
   `uv run python scripts/capture_workout.py --token-dir ./garmin-tokens`
4. Speichern:
   `uv run python scripts/capture_workout.py --token-dir ./garmin-tokens --id <ID>`
5. `uv run pytest` ausführen. Schlägt der Contract-Test fehl, muss der Builder
   an das Referenzformat angepasst werden.

Das Script liest nur und speichert ausschließlich die Felder, die das Workout beschreiben (keine
Konto-Daten, IDs oder Zeitstempel; der Name wird zu `Reference`). Die Pulsziele stehen aber in der
Datei: Da das Repo öffentlich ist, im Testworkout **erfundene Werte** verwenden.

## Checkliste für einen Live-Test

- [ ] `create_running_workout` mit `dry_run: true`: Payload und Zusammenfassung plausibel
- [ ] Workout anlegen (`dry_run: false`)
- [ ] `schedule_workout` mit der `workout_id`
- [ ] Im Garmin-Kalender und nach dem Sync auf der Uhr prüfen: Stimmen Schritte und Ziele?
- [ ] `list_planned_workouts` zeigt den Eintrag mit `created_by_claude: true`
- [ ] Dasselbe nochmal einplanen: Antwort `already_scheduled: true`
- [ ] `delete_workout`
- [ ] Prüfen, ob der Kalendereintrag mit verschwindet
