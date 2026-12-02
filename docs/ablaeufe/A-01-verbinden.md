# A-01 — Verbinden / Trennen

## Zweck und Auslöser

Aufbau und Abbau der Verbindung zum CAN-Adapter. Erst danach sind Scan,
SDO/NMT und Trace möglich — das Tool startet grundsätzlich offline.

- Auslöser: Setup-Seite „connect"-Button → `act_connect_toggle`
  (`core.py`), außerdem `act_set_bitrate` (Bitrate-Änderung bei laufender
  Verbindung wendet sich automatisch an: Reconnect mit der neuen Bitrate,
  Log `BUS  bitrate applied — reconnected @ <rate> kbit/s`, bei Fehler
  `BUS  reconnect failed — …` und Trennen) und `Bench.shutdown`
  (`core.py`, Trennen bei Server-Stopp). Ein Adapterwechsel trennt
  stattdessen automatisch (kein Auto-Reconnect).
- Adapterwahl (`cpc` / `ixxat` / `pcan` / `vector` / `socketcan` / `demo`) und Bitrate kommen aus dem
  Setup-Zustand; `demo` geht am Hardware-Pfad vorbei zum `EdsDemoBus`
  (`Bench.bus`-Property, `core.py`).

## Vorbedingungen

- Hardware-Adapter (CPC/IXXAT/PCAN) auf der Setup-Seite gewählt — jeder
  Hardware-Adapter geht immer auf den echten `CanopenBus`; ohne Hardware
  ist „Demo mode" der Weg (ein separater Simulator existiert nicht mehr).
- IXXAT: Windows-PC, **VCI4-Treiber installiert**, Adapter am USB, Kanal
  nicht von einem anderen Programm (canAnalyser o. ä.) belegt.
- SocketCAN: Linux (Karte nur dort sichtbar, auch im Container mit
  `--network host`), Interface auf dem Host mit Bitrate hochgefahren:
  `sudo ip link set can0 up type can bitrate 500000`. Die Bitrate setzt
  das Betriebssystem, nicht python-can.
- Bitrate passend zum Bus konfiguriert (Standard 500 kbit/s). Achtung:
  eine falsche Bitrate fällt beim Verbinden **nicht** auf — siehe
  Fehlerpfade. Ausnahme SocketCAN: dort wird sie geprüft (Schritt 2a).

## Akteure

UI → `Bench.act_connect_toggle` → `CanopenBus.connect`
(`canopen_bench/bus/canopen_bus.py`) → python-can-Backend
(`ixxat` = IXXAT-VCI-Backend von python-can) → Adapter.

## Ablauf: Verbinden

1. **[Ist]** `act_connect_toggle` setzt `connected = True` und ruft
   `bus.connect(adapter, bitrate)`.
2. **[Ist]** `CanopenBus.connect` mappt den Adapter-Key auf das
   python-can-Backend: eingebaut sind `ixxat → ("ixxat", 0)`,
   `pcan → ("pcan", "PCAN_USBBUS1")`, `vector → ("vector", 0)` und
   `socketcan → ("socketcan", "can0")` (`_ADAPTER_BACKENDS`,
   `canopen_bus.py`); Plugin-Adapter steuern ihr Mapping über
   `BenchPlugin.adapter_backends()` bei (z. B. `cpc → ("cpcusb", None)`
   aus dem Paket `cob-cpcusb`, das Karte und Treiber gemeinsam
   trägt). Besteht bereits eine Verbindung, wird sie zuerst getrennt.
2a. **[umgesetzt]** Nur SocketCAN: python-can übergeht die Bitrate dort
   stillschweigend, also fragt `link_problem` (`bus/socketcan.py`) vorher
   `ip -details -json link show <kanal>`. Fehlt das Interface, ist es
   down, bus-off oder läuft es mit anderer Bitrate, bricht `connect` mit
   `ConnectionError` ab — Log `BUS  connect failed — <Grund> — on the
   host: sudo ip link set …`, der passende `ip`-Befehl steht drin. Selbst
   gesetzt wird nichts (bräuchte root). vcan hat keine Bitrate, dort nur
   die Frage „up?". Ohne `ip` (oder zu alt für `-json`) keine Prüfung.
3. **[Ist]** `canopen.Network()` wird erzeugt, der `_TraceListener`
   **vor** `connect()` registriert (sonst verpasst der Notifier-Thread ihn),
   dann `network.connect(interface=…, channel=…, bitrate=bitrate·1000)`
   (App rechnet in kbit/s, python-can in bit/s).
4. **[Ist]** python-can öffnet das Gerät, initialisiert den Controller mit
   der Bitrate und startet den Notifier-Thread; ab jetzt landen alle
   empfangenen Frames im Trace-Puffer.
5. **[Ist]** Log `BUS  connected — <Adapter> @ <Bitrate> kbit/s`; die
   Tick-Loop (`core.py`) beginnt, `poll_frames()` in den Trace zu
   schieben.
6. **[Ist]** Ist der Autosave des Trace eingeschaltet (Chip auf der
   Trace-Seite, Einstellung persistent), beginnt mit dem **ersten Frame**
   nach dem Verbinden ein neues Segment `traces/auto_*.jsonl` — eine
   Datei pro Verbindung. Offline entsteht keine: es kommt ja nichts an,
   und eine leere Datei würde nur verwischen, wo die Lücke liegt.
   Beim Öffnen wird aufgeräumt: Segmente älter als 14 Tage
   (`AUTOSAVE_KEEP_DAYS`) fallen weg, und solange weniger als 2 GB frei
   sind (`AUTOSAVE_FREE_BYTES`) auch jüngere, das älteste zuerst. Das
   jüngste Segment und von Hand gespeicherte Captures bleiben in jedem
   Fall stehen, jede Löschung steht mit Grund im State-Log.
7. **[Ist]** Reicht das nicht, **pausiert** der Autosave, statt sich
   abzuschalten (`_autosave_wait`): Chip rot mit Grund, **eine** Zeile im
   State-Log, und alle `AUTOSAVE_RETRY_S` ein neuer Versuch — sobald
   wieder Platz da ist, schreibt er weiter und sagt es. Ein Dauerlauf
   läuft womöglich monatelang; ein Rekorder, der sich in der einen engen
   Nacht abschaltet, ist auch Wochen später noch aus, wenn der gesuchte
   Fehler endlich auftritt. Abgeschaltet wird nur vom Bediener.

## Ablauf: Trennen

1. **[Ist]** `act_connect_toggle` setzt `connected = False`, ruft
   `bus.disconnect()` (→ `network.disconnect()`, Notifier-Thread stoppt,
   Gerät wird freigegeben), leert die Geräteliste, schließt ein offenes
   Autosave-Segment (`_autosave_close`), Log `BUS  disconnected`.
2. **[Ist]** Beim Server-Shutdown identisch über `Bench.shutdown`
   (Log `BUS  disconnected — server shutdown`).
3. **[Ist]** `CanopenBus.disconnect` ist gegen ein totes Interface
   gehärtet: schlägt `network.disconnect()` fehl (jeder Teilschritt kann
   am abgezogenen Adapter werfen; `Network.check()` wirft am Ende sogar
   die gespeicherte Notifier-Exception erneut), werden Notifier und Bus
   einzeln best-effort gestoppt (`_shutdown_network`,
   `canopen_bus.py`). Ein manuelles Trennen nach Adapterverlust bleibt
   damit immer möglich.

## Ablauf: Verbindungsverlust (Auto-Disconnect)

Wird der Adapter im laufenden Betrieb abgezogen (oder der Treiber-Port
geschlossen), wirft `bus.recv()` im Notifier-RX-Thread — beim IXXAT z. B.
`VCIError: function canControlGetStatus failed (Attempt to send a message
to a disconnected communication port.)`. Früher starb dieser Thread mit
Traceback auf stderr, die App blieb scheinbar „verbunden", und weil
`canopen.Network.send_message` nach jedem Senden `check()` aufruft, warf
anschließend **jede** SDO/NMT-Operation dieselbe Exception (bis zur API
als HTTP 500). Jetzt:

1. **[umgesetzt]** Ein `_ErrorListener` am Notifier (registriert in
   `CanopenBus._install_listeners`, vor `network.connect()`) fängt den
   RX-Fehler ab → `CanopenBus._connection_lost(exc)`.
2. **[umgesetzt]** `_connection_lost` ist idempotent (nur der erste
   Melder wirkt), hängt das tote `network` sofort aus und räumt auf
   einem eigenen Thread auf — `Notifier.stop()` joint den RX-Thread und
   darf deshalb nie auf diesem selbst laufen. Zuerst wird
   `BusInterface.on_lost(reason)` gerufen, dann das Netz abgebaut.
3. **[umgesetzt]** Auch die Sendepfade melden den Verlust: `sdo_read`/
   `sdo_write` fangen `(can.CanError, OSError, RuntimeError)` und liefern
   `abort = "connection lost"`, `nmt`/`send_raw` schlucken den Fehler nach
   der Meldung, `scan`/`lss_readdress` werfen `ConnectionError` („SCAN
   failed — CAN interface lost" im Log).
4. **[umgesetzt]** `Bench._on_bus_lost` (Callback, threadsicher über
   `loop.call_soon_threadsafe`) setzt `connected = False`, leert die
   Geräteliste, loggt `BUS  connection lost — <Fehlertext> —
   auto-disconnected` (`emcy0`) und pusht den Snapshot an die Browser.
   Ein laufender Testlauf bricht über die bestehende
   `connected`-Prüfung im Step-Executor mit „connection lost" ab.
5. **[umgesetzt]** Ein gestörter Bus ist kein abgezogener Adapter: Nennt
   der Fehlertext eine Störung (`TRANSIENT_BUS_ERRORS` in `core.py`: Error
   Warning Limit, Bus-Off, Overrun, Bus Coupling Error — beim IXXAT etwa
   nach Acknowledgment- und CRC-Fehlern durch einen Wackler), verbindet
   die Bench selbst neu (`_schedule_reconnect`), nach 1, 2, 5, 10 und
   20 s (`RECONNECT_DELAYS_S`), und scannt danach, wenn vorher Geräte da
   waren. Log: `BUS  reconnecting in <n> s (attempt <i> of <k>)`. Fällt
   der Bus wieder aus, bevor er 60 s gehalten hat
   (`RECONNECT_SETTLED_S`), zählt das als nächster Versuch; nach dem
   letzten gibt die Bench auf (`BUS  not reconnecting — …`). Ein
   Verbinden, Trennen oder Adapterwechsel von Hand bricht ein wartendes
   Neuverbinden ab. Ein abgebrochener Test oder Download startet nicht
   von selbst neu.
6. **[umgesetzt]** Ein Error Warning Limit ist kein verlorener Bus,
   solange noch Frames ankommen: Es heißt nur, dass Frames der Bench eine
   Weile niemand quittiert hat — etwa wenn alle Geräte zugleich neu
   starten, beim Download in den Bootloader. Kam der letzte Frame vor
   weniger als 5 s (`WARNING_GRACE_S` in `bus/canopen_bus.py`), bleibt die
   Verbindung, und das Log sagt es höchstens einmal pro Minute: `BUS
   Error warning limit exceeded — frames went unacknowledged for a
   moment; the connection stays`. Ist der Bus länger stumm, gilt Punkt 5.
   Die Warnungen, die python-can für jeden Fehler-Frame des IXXAT
   ausgibt, sind stummgeschaltet — allein am Bus wären das tausende Zeilen
   pro Sekunde auf der Konsole.

## Timing und Timeouts

- `connect()`/`disconnect()` laufen synchron im Event-Loop; am echten
  Adapter typischerweise < 1 s. Länger blockierende Treiber wären ein
  Grund, auf `asyncio.to_thread` auszuweichen (wie für den Scan gefordert,
  siehe A-02 / F-2) — erst am realen Gerät bewerten.

## Fehlerpfade

| # | Fehler | Symptom | Soll-Verhalten |
|---|---|---|---|
| 1 | VCI4-Treiber fehlt | python-can wirft beim Backend-Laden (`CanInterfaceNotImplementedError`/ImportError) | **[umgesetzt]** Fehler wird gefangen, Log `BUS  connect failed — <Fehlertext>` (`emcy0`), Zustand bleibt getrennt |
| 2 | Adapter nicht gesteckt | VCI-Fehler „device not found" beim Öffnen | wie 1 (gleicher Fangpfad) |
| 3 | Kanal belegt (anderes Tool) | VCI-Fehler beim Öffnen des Kanals | wie 1 (gleicher Fangpfad) |
| 4 | Falsche Bitrate | **Verbinden gelingt fehlerfrei.** Probleme erst beim ersten Sendeversuch: kein ACK → TX-Error-Counter steigt → Controller error-passive/bus-off | Erkennung gehört in den Scan (A-02, Fehlerpfad 1), nicht ins Verbinden — außer bei SocketCAN, wo das Betriebssystem die Bitrate kennt: **[umgesetzt]** Abbruch beim Verbinden (Schritt 2a) |
| 5 | Adapter im laufenden Betrieb abgezogen | `bus.recv()` im Notifier-RX-Thread wirft (IXXAT: `VCIError … disconnected communication port`); danach würfe jede Bus-Operation dieselbe Exception | **[umgesetzt]** Fehler wird gefangen und löst den Auto-Disconnect aus — siehe „Ablauf: Verbindungsverlust"; Log `BUS  connection lost — <Fehlertext> — auto-disconnected` (`emcy0`) |

**Befund F-3 — BEHOBEN:** `act_connect_toggle` setzte `connected = True`,
*bevor* `bus.connect()` lief; ein Treiberfehler ließ die UI fälschlich
auf „verbunden" stehen (und schlug als HTTP 500 bis zur API durch).
Umsetzung: `try/except` um `bus.connect()` in `act_connect_toggle` und um
den Reconnect-Pfad in `act_set_bitrate` — bei Fehler bleibt/wird der
Zustand getrennt, Log `BUS  connect failed — <exc>` bzw.
`BUS  reconnect failed — <exc>` (`emcy0`), keine Exception zur
API-Schicht (Test: `test_connect_failure_leaves_tool_disconnected`).

**Offener Punkt (am Gerät bestätigen):** `_ADAPTER_BACKENDS` übergibt
den IXXAT-Kanal jetzt als Integer `0` (python-can-Doku nutzt int) —
beim ersten Verbindungsversuch bestätigen. Außerdem klären, wie bei
**mehreren** gesteckten IXXAT-Adaptern der richtige gewählt wird
(python-can-Parameter `unique_hardware_id`) — bis dahin gilt: genau ein
Adapter am PC.

## Beobachtbares Ergebnis

- `state.connected` im Snapshot, Button-Zustand in der UI.
- Logzeilen wie oben; bei aktivem Bus füllt sich die Trace-Seite.

## Abnahme-Checkliste IXXAT

Der IXXAT ist am Bench-PC im regulären Einsatz; diese Liste ist nie
förmlich abgehakt worden und dient als Vorlage für eine dokumentierte
Abnahme oder die Inbetriebnahme eines weiteren Adapters.

- [ ] VCI4 installiert, Adapter im Windows-Geräte-Manager sichtbar.
- [ ] `python -m canopen_bench`, Adapter „IXXAT" wählen, 500 kbit/s,
      verbinden → Log `BUS  connected`, keine Exception im Server-Log.
      (Kanal wird als int `0` übergeben — siehe offener Punkt.)
- [ ] Mit sendendem Gerät am Bus: Trace zeigt Frames mit plausibler
      COB-ID-Dekodierung.
- [ ] Trennen und erneut Verbinden funktioniert (Kanal wird sauber
      freigegeben).
- [ ] Negativtest: Adapter abziehen, verbinden → definierte Fehlermeldung
      (`BUS  connect failed — …`) statt hängender „verbunden"-Anzeige.
- [ ] Negativtest: im **verbundenen** Zustand Adapter abziehen → Tool
      trennt automatisch (Log `BUS  connection lost — … —
      auto-disconnected`, UI zeigt getrennt, Geräteliste leer), kein
      Traceback `Exception in thread Notifier` im Server-Log; erneutes
      Verbinden nach Wiederanstecken funktioniert.
