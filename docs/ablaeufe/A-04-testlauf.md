# A-04 — Testfall-Ausführung

> **Status:** Der Step-Executor ist umgesetzt (`Bench._run_task`/`_exec_case`
> in `core.py`, Katalog-Lader `canopen_bench/testcases.py`) und seit
> Format v2 eine kleine VM: Programmzähler, Register R0–R15, Sprünge und
> Arithmetik, Schrittzähler-Guard (`_run_program`/`_exec_one`). Dieselbe VM
> führt auch die Ablauf-Dateien der Machine Control aus (A-05 Teach).
> Die [Ist]-Markierungen unten beschreiben den implementierten Stand;
> der `data.TESTS`-Fallback läuft weiterhin über die alte Tick-Simulation.

## Zweck und Auslöser

Lebenszyklus eines Testlaufs auf der Tests-Seite: ausgewählte Testfälle
in definierter Reihenfolge ausführen, je Testfall ein Verdikt bilden,
am Ende einen Report erzeugen. Die Ausführung läuft über den
Step-Executor (`_run_step`-Tick-Simulation aus `data.FAILING_TESTS`
bleibt nur als Fallback, wenn kein Testfall-Katalog geladen ist).

- Auslöser: Run-Button → `act_run_start` (`core.py`),
  Stop → `act_run_stop` (`core.py`).

## Vorbedingungen

- Verbunden (A-01) und mindestens ein Gerät gescannt/ausgewählt — der
  Executor braucht ein Ziel für die Bus-Primitive.
- Testfälle ausgewählt (`test_sel`); Wiederholungen (`repeat_case`,
  `repeat_run`) und `stop_on_err` wie gewünscht.

## Akteure

UI → `Bench.act_run_start` → Step-Executor →
`BusInterface` (nmt/sdo_read/sdo_write/poll_frames) → DUT; bei
`manual`-Schritten zusätzlich der Bediener.

## Ablauf

1. **Katalog laden [Ist]:** Die Tests-Seite listet die `.yaml`-Dateien
   aus dem konfigurierten TestCases-Ordner (`paths["tc"]`,
   Format siehe [`testfall-format.md`](testfall-format.md)); Anzeige von
   `id`, `name`, `tools`, `est` wie heute aus `data.TESTS`. Fehlt der
   Ordner oder ist er leer, bleibt `data.TESTS` als Demo-Katalog aktiv.
   Nicht parsebare Dateien erscheinen im Katalog als fehlerhaft markiert
   und sind nicht wählbar (Fehlerpfad 1). Der Ordner wird über **↻ reload**
   in der Katalogleiste neu eingelesen und zusätzlich bei jedem Start eines
   Laufs — eine geänderte YAML braucht also weder Rescan noch Neustart.
   War ein ausgewählter Fall vor dem Neueinlesen lauffähig und ist es
   danach nicht mehr, nennt das Zustandsprotokoll ihn, statt ihn still
   aus dem Lauf zu nehmen.
2. **Expansion [Ist]:** `act_run_start` expandiert die Auswahl zu
   `run_order`: für jeden Run-Durchlauf (`repeat_run`) jede gewählte ID
   × `repeat_case`. Log `RUN  started — N test cases`.
3. **Je Testfall — Vorbedingungen [Ist]:** die `preconditions`-Schritte
   der Testdatei ausführen. Schlägt eine fehl, ist das Verdikt **SKIP**
   (nicht FAIL): der Testfall wurde nicht ausgeführt, weil sein Umfeld
   nicht stimmt. SKIP zählt im Report gesondert und löst `stop_on_err`
   nicht aus.
4. **Je Testfall — Schritte [Ist]:** die `steps` sequenziell ausführen
   (Semantik der Primitive in `testfall-format.md`). Ein fehlgeschlagener
   Erwartungs-Schritt macht das Verdikt **FAIL**; der Fall läuft
   standardmäßig weiter (`on_fail`, Default `continue`), damit seine
   letzten Schritte den Prüfstand wieder herrichten können und
   `jump_on_error` dorthin springen kann. Ein explizites `fail:` beendet
   den Fall immer. Technische Fehler (Ausnahme, Verbindungsverlust,
   `manual` ohne Bestätigung) ergeben **ERROR** und brechen ab. Laufen
   alle Schritte ohne Fehlschlag durch: **PASS**.
5. **Ergebnis [Ist-Format]:** `results[tid]`, Logzeile
   `TEST <tid> passed` / `TEST <tid> FAILED` (Typ `test` bzw. `emcy0`).
6. **stop_on_err [Ist]:** bei FAIL und ERROR mit gesetzter Option: Lauf
   abbrechen, Log `RUN  aborted — stop on error (after k of N)`, Report
   über die gelaufenen Fälle. **Standardmäßig aus**: ein
   fehlgeschlagener Fall ist ein Ergebnis, kein Grund, über die
   restlichen nichts mehr zu erfahren.
7. **Abschluss [Ist]:** `RUN  finished — report created`, Report via
   `_push_report` (`core.py`) mit Score `passed/total` in die
   Report-Historie. Der Eintrag verlinkt die Datei — `GET
   /api/report/<name>` reicht sie aus dem Ergebnisordner heraus, unter
   einem gemeinsamen Präfix, damit die relativen Links *im* Report (die
   Fallseiten, das Stylesheet) weiter auflösen. Nur ein einfacher
   Dateiname aus genau diesem Ordner wird bedient, und nur `.html`,
   `.json`, `.css`. Die Beispielreports der Demo tragen keine Datei und
   werden deshalb als Text statt als Link gezeigt.

### Zustand auf den Schirm **[Ist]**

Der Executor meldet nach jedem Schritt eine Zustandsänderung, und eine
Meldung ist ein vollständiger Snapshot. Ungebremst waren das an drei
kurzen Fällen 3627 Pushes und 41 MB in fünf Sekunden: die Seite kam
nicht mehr zum Zeichnen, das Panel nannte bis zum Schluss den ersten
Fall, und der Lauf selbst dauerte siebzehnmal so lange.

`_changed()` fasst deshalb zusammen — einer unterwegs, und was während
dessen anfragt, wird zu *einem* nachlaufenden Push. Das Nachlaufen ist
der Punkt: die letzte Anfrage trägt „der Lauf ist fertig", und genau
die würde reines Wegwerfen verlieren. Der Tick-Loop geht durch dieselbe
Schleuse, damit Tick und laufender Fall nicht gleichzeitig auf denselben
Socket schreiben.

Ein Push geht nur hinaus, während der Lauf-Task den Event-Loop freigibt
— Tick und Stop warten auf dieselbe Lücke. Das war den Schritten
überlassen: jeder Bus-Schritt wartet auf einen Thread
(`asyncio.to_thread`), und bis Python 3.12 hat dieses `await` immer
unterbrochen. Ab 3.13 nicht mehr, wenn der Thread fertig ist, bevor
jemand auf ihn wartet — beim Aufruf, der den ersten Worker des Pools
startet, immer, danach ab und zu. Ein Fall auf dem Demo-Bus kam so bis
zu seinem letzten Schritt oder bis zum Ende, ohne dass etwas auf dem
Schirm stand. `_run_program` gibt den Event-Loop deshalb selbst frei,
nach jedem Schritt, der nicht Buchhaltung des Falls ist (Label, Sprung,
Registerrechnung, Schleife — `_FLOW_KEYS`): die macht die meisten
Schritte eines Falls aus, und genau die fasst `_changed()` zusammen.
Nach dem Schritt und nicht davor, damit ein Stop aus dieser Lücke vor
dem nächsten Schritt ankommt.

### Step-Executor **[Ist]**

Die frühere Tick-getriebene Simulation ist durch einen **eigenen
asyncio-Task pro Lauf** ersetzt (nicht durch mehr Tick-Logik):

- Schritt-Timing (`wait`, `wait_for`-Timeouts, SDO-Dauer) ist vom
  0,8-s-Raster unabhängig; ein Task mit `await` bildet das natürlich ab.
- Blockierende Bus-Aufrufe laufen über `asyncio.to_thread` (dasselbe
  Muster wie für den Scan, A-02/F-2).
- Der Task prüft zwischen den Schritten ein Abbruch-Flag
  (`act_run_stop` setzt es; Verdikt des angebrochenen Falls: ERROR mit
  Log `stopped by user`).
- Fortschritt wandert in den Snapshot: `{tid, step, of, text}` — die UI
  zeigt daraus die Zeile `TEST 0070 step 3/9  <text>` und den Balken.
- `manual`-Schritte setzen den Zustand `waiting_operator` mit dem
  Anweisungstext; die UI zeigt einen Bestätigen/Abbrechen-Dialog, der
  über neue Aktionen `act_manual_confirm` / `act_manual_abort` auflöst.
- Ein `wait_for` mit `text` zeigt den Text im selben Kasten, nur mit
  Abbrechen: der Kasten geht von selbst, sobald das Frame oder der
  Zustand da ist, auf den der Schritt wartet.
- Nur die Tests-Seite ist auf den Executor umgestellt; SWDL- und
  Trace-Simulation in der Tick-Loop bleiben unberührt.

## Timing und Timeouts

- Schrittdauer bestimmen die Primitive (SDO ~0,3 s Timeout je Versuch,
  `wait`/`wait_for` explizit).
- `manual` ohne Reaktion: Timeout konfigurierbar je Schritt, Default
  120 s → ERROR (verhindert unbemerkt hängende Läufe).

## Verdikte

| Verdikt | Bedeutung | löst `stop_on_err` aus |
|---|---|---|
| PASS | alle Schritte erfolgreich | nein |
| FAIL | eine Erwartung (`expect`/`expect_abort`/`wait_for`) nicht erfüllt | ja |
| ERROR | technischer Fehler: Ausnahme, Verbindungsverlust, `manual`-Timeout/-Abbruch, Abbruch im Dialog eines `wait_for` mit `text`, Datei fehlerhaft | ja |
| SKIP | Vorbedingung nicht erfüllt — Testfall nicht ausgeführt | nein |

## Fehlerpfade

| # | Fehler | Soll-Verhalten |
|---|---|---|
| 1 | Testdatei nicht parsebar (YAML-/Schemafehler) | beim Katalog-Laden markieren, nicht wählbar; gerät sie dennoch in einen Lauf (Datei zwischenzeitlich geändert): Verdikt ERROR |
| 2 | Kein Gerät ausgewählt / `dut`-Rolle nicht auflösbar | Lauf startet nicht, Log `RUN  no target device` (`emcy0`) |
| 3 | Verbindungsverlust während des Laufs | laufender Testfall ERROR, Lauf abbrechen (unabhängig von `stop_on_err`), Log |
| 4 | Server-Shutdown während des Laufs | Executor-Task wird gecancelt; auf der Platte steht, was bis dahin geschrieben wurde — Ergebnis `RUNNING`, siehe unten. Log wie `act_run_stop` |

## Beobachtbares Ergebnis

- Ergebnis-Badges je Testfall, Fortschrittszeile `step k/n`, Lauf-Log,
  Report-Eintrag mit Score in der Historie.
- Kasten „Overview by variant“ auf der Tests-Seite: Zeitraum wählen,
  erzeugen, danach je Variante Erfolgsquote und letztes Verdikt — die
  Datei selbst liegt bei den Reports.

## Reports **[Ist]**

Ein Lauf schreibt in den Results-Ordner (`paths["res"]`, sonst
`<workspace>/results`):

| Datei | Inhalt |
|---|---|
| `<stamp>__<tid>__<name>.html` | ein Testfall: Kopfdaten, dann je Schritt bis zu drei Zeilen — was lief (mit EDS-Objektnamen), die `note` des Autors, und was zurückkam (auch im Gutfall, mit Enum-Bedeutung wo bekannt). Buchhaltung des Falls (Label, Sprung, Registerrechnung) ist hellbraun abgesetzt, damit eine Schleife als Schleife lesbar bleibt. Spalte **Line** ist die Zeilennummer in der Testdatei (1-basiert), nicht die Nummer des ausgeführten Schritts — ein Schritt im Report und ein Schritt im Editor sind damit dasselbe zum Nachschlagen — bei langen Fällen nicht jeder Schritt, siehe „Lange Fälle" unten |
| `<stamp>__summary.html` | der Lauf: eine Zeile je Testfall, verlinkt auf dessen Datei |
| `<stamp>__summary.json` | derselbe Lauf als Daten — Grundlage der Übersicht unten |
| `testReportStyle.css` | einmal geschrieben, von allen Reports verlinkt, **nie überschrieben** |
| `testSteps.log` | jeder Schritt jedes Laufs, eine Zeile je Schritt: Zeitstempel, Testfall, Zeile, Zustand, Schritt, `note`, Antwort — dazu je eine Zeile für Beginn und Ende von Lauf und Testfall. **Fester Name**, über alle Läufe angehängt; über 100 MB fallen die ältesten ~10 MB weg, an einer Zeilengrenze und mit einer Zeile, die es sagt |

### Geschrieben *während* der Lauf läuft **[Ist]**

Die Dateien entstehen nicht erst am Ende, und sie werden **angehängt**,
nicht neu geschrieben:

| Zeitpunkt | Was auf die Platte geht |
|---|---|
| Lauf beginnt | Kopf der Zusammenfassung (`summary_head`) |
| Testfall beginnt | Kopf seiner Seite (`case_head`) + seine Zeile in der Zusammenfassung |
| je Schritt | **eine Zeile** (`step_row`), angehängt |
| Testfall endet | restliche Zeilen, die zwei Kopfzeilen (Ergebnis, Dauer) **an Ort und Stelle überschrieben**, schließende Tags angehängt; die Zeile in der Zusammenfassung wird ebenso ersetzt |
| Lauf endet | Zusammenfassung vollständig (Ergebnis des Laufs), `__summary.json` |

Ein Schritt kostet damit seine eigene Zeile, nicht das Dokument, in dem
sie landet. Über einen Fall mit 10 000 Schritten sind das ~2,4 MB statt
~6 GB — der Unterschied, der einen Dauerlauf über Nacht von einer
Belastung des Datenträgers unterscheidet.

Am Ende eines Falls bewegt sich deshalb nichts außer zwei Zeilen und dem
Abschluss — die Datei wächst um genau `page_tail()`.

**Warum die Kopfzeilen aufgefüllt sind:** Ergebnis und Dauer stehen erst
am Ende fest, aber oben in der Datei. Keine Datei kann die *Länge* von
etwas in ihrer Mitte ändern — `seek` + `write` ersetzt Bytes, und nur so
viele, wie da waren. Beide Zeilen werden deshalb von Anfang an auf feste
Breite geschrieben (`PATCH_WIDTH`, 120 Zeichen Inhalt; das
Klassenattribut auf 14, weil `resultOk` und `resultCanceled` verschieden
lang sind). Gezahlt wird mit Leerzeichen, die HTML ohnehin zusammenfasst.
Eine Begründung, die nicht hineinpasst, wird **in der Kopfzeile** gekürzt
— vollständig steht sie in der Zeile des Schritts, der fehlschlug.

Vor dem Überschreiben wird geprüft, dass an der Stelle wirklich diese
Zeile steht (Label am Anfang, Zeilenende nach exakt so vielen Bytes).
Passt das nicht — Datei von Hand bearbeitet, von einer älteren Version
geschrieben —, wird die Seite stattdessen einmal ganz gerendert. Ein
Report mit einer Zeile, die an der falschen Stelle überschrieben wurde,
wäre schlimmer als beides.

Weil die laufende Zeile in der Zusammenfassung immer die **letzte** ist,
wird sie am Ende des Falls nicht gesucht, sondern abgeschnitten und neu
geschrieben (gemerkter Byte-Offset). Auch die Zusammenfassung wächst
damit nur.

- **`RUNNING`** steht als Ergebnis, solange eines fehlt — im Kopf der
  Fall-Seite, in der Zeile der Zusammenfassung und als Ergebnis des
  Laufs. Ein leeres Feld läse sich wie „ohne Ergebnis beendet".
  `Finished` zeigt `(running)`.
- Eine Seite, an die noch angehängt wird, hat **keine schließenden Tags**
  — genau daran ist sie zu erkennen. Browser stellen sie trotzdem dar.
- **Ein Stempel für den ganzen Lauf**: die Dateien während des Laufs sind
  dieselben wie die am Ende, unter denselben Namen. Ein Link, dem jemand
  mitten im Lauf gefolgt ist, zeigt hinterher auf das fertige Dokument.
- Ein wiederholter Fall wird nach dem **Plan** nummeriert (`__001`,
  `__002`, …), nicht nach dem Ergebnis — der Name muss stehen, bevor der
  Fall läuft. Ein früh abgebrochener Lauf hinterlässt deshalb `__001` an
  einem Fall, der am Ende nur einmal lief.

Kopf, Zeile und Abschluss sind dieselben Funktionen, aus denen
`case_html` bzw. `summary_html` bestehen — die Tests
`test_a_case_page_is_its_head_its_rows_and_its_tail` und
`test_a_summary_is_its_head_its_rows_and_its_tail` halten beide Hälften
darauf fest, dass sie zusammengesetzt exakt das ergeben, was der
Komplett-Renderer liefert.

Schlägt das Schreiben fehl (volle Platte, ungültiger Pfad), ist das eine
Logzeile `RUN  report not written — …` (einmal je Lauf, nicht je Schritt)
und **kein** fehlgeschlagener Lauf: die Verdikte stehen bereits im Log
und auf dem Schirm.

### Lange Fälle **[Ist]**

Ein Dauerlauf kann Millionen Schritte ausführen, und eine Seite mit
Millionen Zeilen öffnet kein Browser. Die Seite eines Falls listet
deshalb:

| Teil | Was |
|---|---|
| Anfang | die ersten 2 000 Schritte vollständig |
| Mitte | nur Schritte, die auffallen: nicht bestanden, `log`-Schritte, Bediener-Schritte (`manual`, `ask`, `adjust`) — höchstens 1 000; wo dazwischen Schritte ausgelassen sind, sagt eine Zeile, wie viele, über welche Zeit und wie viele davon nicht bestanden |
| Ende | die letzten 500 Schritte vollständig |

Eine Seite hat damit höchstens rund 4 500 Zeilen, gut 1 MB, egal wie
lange der Fall läuft, und der Speicher des Prüfstands wächst ebenso
wenig mit. Ein Fall bis 2 500 Schritte verliert nichts.

Was nach den ersten 2 000 Schritten auffällt, erscheint auf der Seite
erst 500 Schritte später: So lange könnte es noch zum Ende gehören, und
die Seite wird nur angehängt, nie umgeschrieben. Jeden Schritt sofort
hat `testSteps.log`, auch die, die eine Seite auslässt.

Die Grenzen sind `PAGE_HEAD_STEPS`, `PAGE_NOTABLE_STEPS` und
`PAGE_TAIL_STEPS` in `canopen_bench/report.py`.

### Übersicht nach HW-Varianten **[Ist]**

Aktion `report_overview` mit `{days: N}` (1…90, Vorgabe 7) faltet die
Läufe der letzten N Tage zu `__overview.html` zusammen — je
Hardware-Variante ein aufklappbarer Abschnitt mit Läufen, Erfolgen und
letztem Status je Testfall, verlinkt auf dessen jüngsten Einzelreport.
Sie beantwortet die Frage, die die Zusammenfassung eines einzelnen Laufs
nicht beantworten kann: *ist nur die 920 kaputt oder alle?*

- Gelesen wird `*__summary.json`, nicht das HTML, das verlinkt werden
  soll.
- Gefiltert wird über das `started` des Laufs, **nicht** über die
  Dateizeit: ein Results-Ordner wird kopiert und synchronisiert, mtime
  überlebt das nicht.
- Ein Gerät ohne gemeldete Variante wird unter seinem Gerätenamen
  gruppiert statt weggelassen — sonst wäre die Übersicht unbemerkt
  unvollständig.
- Das Verdikt einer Variante ist das des **jüngsten** Laufs, kein
  Mittelwert: „12 von 14 bestanden“ sagt nichts darüber, ob es heute
  funktioniert.
- Erzeugt wird sie auf Anforderung, nicht nach jedem Lauf: sie liest den
  ganzen Ordner, und die meisten Läufe sind ein weiterer Datenpunkt in
  einem Bild, das gerade niemand ansieht.

## Verifikation ohne Hardware

Der Executor spricht ausschließlich `BusInterface` — damit ist er komplett
ohne Adapter testbar:

- Unit-/Service-Tests gegen `EdsDemoBus` (virtuelle DUTs aus echten
  EDS-Dateien) analog `tests/test_demo.py`.
- Protokoll-Ende-zu-Ende gegen `CanopenBus` + python-can-`virtual`-Bus
  mit `canopen.LocalNode` als Gegenstelle, analog
  `tests/test_canopen_bus.py` — so lässt sich z. B. ein kompletter
  YAML-Testfall inklusive `wait_for`-Heartbeat real durchspielen.
