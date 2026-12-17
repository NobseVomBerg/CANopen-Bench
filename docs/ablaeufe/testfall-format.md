# Sequenz-Format (YAML) — Testfälle und Abläufe

Das Format beschreibt deklarative Schrittfolgen auf dem Bus. Es wird an
zwei Stellen verwendet:

- **Testfälle**: Dateien `TC<id>_<kurzname>.yaml` im konfigurierten
  TestCases-Ordner (Setup-Seite, `paths["tc"]`).
- **Abläufe** (Format v2): austauschbare Prozedur-Dateien wie die
  Button-Teach-Adressierung (`data/flows/teach_addressing.yaml`, A-05) —
  gleiche Syntax, ohne die `TC<id>_`-Dateinamenspflicht.

Version 2 erweitert das ursprünglich rein lineare Format um **Variablen
(Register), Sprünge zu Labels und einfache Arithmetik** nach dem Vorbild
eines simplen Assembler-Befehlssatzes — bewusste Weiterentwicklung, um
herstellerspezifische Abläufe als Dateien abbilden zu können statt als
Code. Bestehende v1-Dateien sind unverändert gültig.

Ausführungssemantik (Verdikte, Executor, Abbruch): siehe
[`A-04-testlauf.md`](A-04-testlauf.md). Beispiele:
[`../../examples/testcases/`](../../examples/testcases/).

## Kopf

```yaml
id: "0070"                  # Pflicht; Katalog-ID, eindeutig im Ordner (s.u.)
name: "Aux power off handling, under-voltage"   # Pflicht; Anzeige
desc: "Prüft, dass ..."     # optional; ein Satz für den Report-Kopf
grade: automated            # optional; automated | semi | manual | production
                            #   steuert auch den Schleifen-Schutz (s.u.)
tools: [PSU]                # optional; benötigte Zusatzgeräte, [] = keine
est: "8.4 s"                # optional; erwartete Dauer, nur Anzeige
dut: selected               # optional; Zielgerät der Bus-Schritte:
                            #   selected (Default) | {code: "D28"} | none
variants: ["820", "920"]    # optional; HW-Varianten, für die der Fall gilt,
                            #   so wie das Gerät sie meldet. [] = alle
on_fail: continue           # optional; continue (Default) | stop
button: "Gerät → Node 1"    # nur Abläufe; Aufschrift eines eigenen Knopfes
inputs: {fw: "Firmware"}    # nur Abläufe; Firmware-Dateien, die vor dem Start
                            #   gewählt werden, in den Schritten als $fw
preconditions: []           # optional; Schritte; Fehlschlag → SKIP
steps: []                   # Pflicht; die eigentliche Sequenz
```

Die Node-ID des Prüflings steht **nie** in der Datei — sie wird zur
Laufzeit über die `dut`-Angabe aufgelöst (Builtin `$node`). Ein einzelner
Bus-Schritt darf per `node:` ein anderes Gerät ansprechen: ein Fall
handelt von einem Prüfling, aber am Bus hängt manchmal mehr — ein zweites
Gerät, das Material verbraucht, ein Gateway. Ohne diese Angabe ließe sich
so ein Fall gar nicht aufschreiben.

`dut: none` (ab 1.0.213) sagt, dass der Fall kein Gerät hat: Er besteht
aus Schritten einer Erweiterung, Wartezeiten und Dialogen, etwa eine
Vorführung am Prüfstand. Er startet, ohne dass in der Geräteliste etwas
angehakt ist; verbunden sein muss die Bench weiterhin. Ein Schritt, der
zum Gerät des Falls ginge, ist darin ein Fehler beim Einlesen: `$node`
sowie `sdo_read`, `sdo_write`, `adjust`, `nmt` und `wait_for` mit
`heartbeat` ohne eigenes `node:`. Mit `node:` dürfen sie stehen. Ein
Schritt einer Erweiterung bekommt als Node-ID 0, wie in einem Ablauf.
Eine ältere Bench kennt die Angabe nicht und zeigt den Fall als
fehlerhaft.

### `button` — ein Ablauf mit eigenem Knopf

Eine Prozedur, die jemand auf Tastendruck braucht — ein einzelnes Gerät
auf eine bekannte Node-ID zwingen, eine Familie in einen Servicemodus
setzen — ist eine Folge von Frames wie das Adressierungsverfahren auch.
Das Einzige, was das Werkzeug nicht selbst herausfinden kann, ist ihr
Name: `button:` ist ihr Kurzname, und die Datei bekommt in der
Box „Addressing" eine eigene Zeile mit dem Knopf „Run once". Der Kurzname
steht im Tooltip des Knopfs und, während der Ablauf läuft, über dessen
Fortschritt.

Ein Lauf über diesen Knopf verteilt **keine** Session-Identität,
übernimmt nichts als Soll-Zustand und verifiziert danach nichts — er
führt die Frames der Datei aus und sagt, wie es ausgegangen ist. Ein
Ablauf, der `$session` braucht, ist das Adressierungsverfahren und gehört
auf dessen Knopf, wo die Session entsteht.

Eine Datei ist das eine **oder** das andere: ein Ablauf mit `button:`
lässt sich nicht als Verfahren der Maschinensteuerung wählen („Re-address
with" in den Optionen der Box „Machine control"). Auto-Re-Adressierung
startet das ausgewählte Verfahren von sich aus, auf einem Bus mit allen
Geräten daran — eine Prozedur, die ein Gerät auf eine feste Node-ID legt,
darf von dort nicht erreichbar sein.

Bei Testfällen (`TC<id>_…`) steht der Schlüssel nur herum: sie werden über
den Katalog gestartet, nicht über einen Knopf.

### `grade: production` — ein Ablauf für die Fertigung

Ein Ablauf mit `grade: production` erscheint nur in der Ansicht
**Production** (Umschalter Development/Production oben rechts), nicht
unter Addressing und nicht als Verfahren der Maschinensteuerung. Dort
steht er mit den Dateien, die er unter `inputs:` verlangt (Auswahllisten
aus der Firmware-Bibliothek, die Wahl wird je Arbeitsbereich gemerkt),
einem Start-Knopf und rechts seiner `desc` als Anleitung. Während er
läuft, steht dort, was sein letzter `log`-Schritt sagt, der Fortschritt
und jede Rückfrage (`manual`/`ask`) an die Person an der Bench.

Er läuft wie eine Adressierung mit einer eigenen Session (`$session`),
übernimmt danach aber nichts als Soll-Zustand. Ein Hersteller-Paket
bringt solche Abläufe über `flow_dirs()` mit.

### `id` — eindeutig, und zwar nachprüfbar

Der Katalog ist nach `id` geschlüsselt: Laufreihenfolge, Ergebnis und
Report werden alle gegen sie geschrieben. Beanspruchen zwei Dateien im
Ordner dieselbe `id`, ist also nur eine von beiden im Katalog — welche,
entscheidet die Verzeichnisreihenfolge.

Das passiert lautlos, wenn niemand es meldet: 85 Dateien im Ordner, 81
Einträge in der Liste. Deshalb protokolliert der Scan jede Kollision und
hängt sie als Schema-Fehler an den Fall, der übrig geblieben ist — mit
dem Namen der Datei, die verdrängt wurde. Die Liste zeigt ihn dann rot,
und der fehlende Fall ist nicht mehr unsichtbar, sondern benannt.

Zu beheben ist das nur in der Quelle: eine der beiden Dateien bekommt
eine andere `id`.

### EMCY prüfen — welcher Teil des Frames gemeint ist

Ein EMCY-Frame hat nach CiA 301 drei Teile: **Error-Code** (Byte 0–1,
u16 LE), **Error-Register** (Byte 2) und **5 Byte herstellerspezifisch**
(Byte 3–7). Was in den letzten fünf steht, sagt die Norm nicht — und
genau dort legt eine Gerätefamilie ihren eigenen Fehlercode ab, gegen
den ihre Testfälle geschrieben sind. Ein Gerät kann normkonform `0x1000`
(generic error) in den Error-Code schreiben und *welcher* Fehler es ist
in die Herstellerbytes.

Verbreitet, und was `mec` liest: die ersten beiden Herstellerbytes
(3–4) als **u16 little-endian**, gleiche Byte-Reihenfolge wie der
Error-Code. Byte 5–7 werden nicht verglichen; braucht ein Fall etwas
daraus, ist das ein eigenes Feld wert und keine stillschweigende
Umdeutung von `mec`.

Jeder Teil wird einzeln benannt, und **jedes angegebene Feld muss
passen**:

| Feld | Vergleicht | Maske |
|---|---|---|
| `code` | Error-Code, Byte 0–1 (u16 LE) | `mask`, Default `0xFFFF` |
| `mec` | Manufacturer Error Code, Byte 3–4 (u16 LE) | `mec_mask`, Default `0xFFFF` |
| `reg` | Error-Register, Byte 2 (u8) | — |

```yaml
- expect_emcy: {mec: $eErrCode_MotorStalled}      # nur der Herstellercode
- expect_emcy: {mec: "0x6D", reg: "0x01"}         # zusammen mit dem Register
- expect_emcy: {code: "0x8110", mask: "0xFF00"}   # nur die CiA-Klasse
- expect_emcy: {code: "0x00", mask: "0x00"}       # irgendeine, egal welche
```

Mindestens eines von `code`, `mec`, `reg` muss dastehen. Ein Schritt, der
keines nennt, prüft nichts und sieht dabei aus, als täte er es — „gar
keine EMCY" ist `expect_no_emcy`, und das ist eine andere Aussage.

Der Grund für die Trennung: `code` und `mec` sind zwei voneinander
unabhängige Dinge. In einem echten Frame `00 10 01 72 00 00 00 00` ist
der Error-Code `0x1000`, das Register `0x01` und der Herstellercode
`0x0072` — eine einzelne Zahl für beides wäre eine Zahl, die zwei Sachen
bedeutet, und ein `expect_emcy 0x72` verglich dann `0x1000` gegen `0x72`
und meldete „keine EMCY gesehen" über eine, die längst dalag.

Fehlschlägt der Schritt, nennt die Begründung deshalb auch, **was
stattdessen kam** — mit Code, Register und Herstellercode.

### `variants` — für welche Hardware der Fall gilt

Die Varianten, wie das Gerät sie selbst meldet (Scan liest sie aus dem
Objekt, das der EDS-Eintrag dafür benennt). Leer heißt: für alle.

Einmal im Kopf, nicht als Vorbedingung aus Sprüngen: der Katalog kann
danach filtern, ohne irgendetwas auszuführen, und der Executor
überspringt eine Abweichung von selbst (Verdikt **SKIP** mit
Begründung). **Nur eine bekannte Abweichung überspringt** — meldet das
Gerät keine Variante, läuft der Fall. Nicht zu prüfen, weil eine Zahl
nicht gelesen werden konnte, ließe Abdeckung lautlos verschwinden.

### `on_fail` — ob der Fall seinen eigenen Fehlschlag überlebt

`continue` (**Default**) merkt sich den ersten Fehlschlag — er bleibt die
Begründung des Verdikts **FAIL** — und läuft weiter. Zwei Gründe, warum
das die Vorgabe ist: die letzten Schritte eines Falls richten oft den
Prüfstand wieder her, und ein Lauf, der bei 12 V stehen bleibt, lässt das
Gerät bei 12 V stehen. Und ein Fall, der von vier kaputten Dingen
berichten könnte, berichtet von einem — man repariert es, startet neu,
findet das nächste.

`stop` beendet den Fall beim ersten verfehlten Erwartungs-Schritt, für
die Fälle, in denen danach ohnehin nichts mehr aussagekräftig ist.

Ein explizites `fail:` ist dabei **ein Fehlschlag wie jeder andere** und
kein Ausgang: es merkt sich den Grund und läuft weiter. Der Grund ist
Erfahrung an echter Hardware — ein `fail:` steht in einem Fehlerzweig,
und den Fall dort abzuschneiden lässt das Gerät stehen, wo der Fehler es
angetroffen hat. Beobachtet: ein Fall scheiterte, während das Gerät noch
bootete, sein abschließendes `wait` lief nie, und der **nächste** Fall
scheiterte an einem Gerät, das den Startup nie verlassen hatte. Ein
Fehlschlag, der auf den Folgefall übergreift, ist schlimmer als ein Fall,
der noch ein paar Schritte weiterläuft.

Soll ein Fall dort wirklich enden, sagt er es: `end:` hinter dem `fail:`,
oder `on_fail: stop` im Kopf.

Technische Fehler (ERROR) brechen weiterhin ab: durch einen
Verbindungsverlust lässt sich nicht hindurchlaufen. Für `preconditions`
gilt `on_fail` nicht — dort heißt Fehlschlag SKIP, und es gibt nichts
rückgängig zu machen.

`jump_on_error` ist nur mit `continue` erreichbar; mit `stop` wäre der
Fall am Fehlschlag schon beendet.

### `note` — der Satz daneben

Jeder Schritt mit einer Mapping-Form darf ein `note: "…"` tragen. Es
landet im Report unter dem Schritt, in einer eigenen Zeile:

```yaml
- sdo_write: {index: "0x1F51", sub: "0x02", value: 2, size: 1, note: "Reboot DUT"}
```

```
14   write 0x1F51:0x02 = 2  (Program control)
     Reboot DUT
```

Der Report zeigt je Schritt bis zu drei Zeilen: **was lief** (mit dem
Objektnamen aus dem EDS, wenn er bekannt ist), **warum** (`note`) und
**was zurückkam** — auch im Gutfall, samt Enum-Bedeutung, wo ein Plugin
das Objekt beschreibt. Eine Zeile pro Schritt ist kompakt und eine Woche
später nicht mehr nachvollziehbar.

Ein **geglückter `sdo_write` hat keine dritte Zeile**: das Gerät antwortet
darauf mit nichts, und der geschriebene Wert steht schon in der ersten.
Kommt er aus einem Register oder einem Builtin, steht er dort *auch* —
aufgelöst, hinter dem Namen:

```
20   write 0x220B:0x02 = R12 = 0x00007211  (Menu.IdWithValue)
     Write the calculated Value
```

Sonst stünde die Zahl, die auf den Bus ging, nirgends. Anzeige und
Businhalt kommen aus derselben Funktion, damit ein Report nicht einen
Wert nennen kann, den das Gerät nie gesehen hat. Scheitert der Schreib­vorgang,
steht der Abort wie gehabt darunter.

In `note` und `log` sind einfache Formatierungs-Tags erlaubt (`<b>`,
`<i>`, `<u>`, `<em>`, `<strong>`, `<code>`, `<small>`, `<sub>`, `<sup>`,
`<br>`, `<hr>`) — alles andere wird escaped.

### Das Zahlensystem der Antwort

Ein `sdo_read` zeigt seine Antwort im Report **in der Basis, in der die
Erwartung geschrieben ist**:

```yaml
- sdo_read: {index: "0x2007", sub: "0x05", expect: 30}        # Response: 30
- sdo_read: {index: "0x2007", sub: "0x05", expect: "0x1E"}    # Response: 0x0000001E
```

Ein Zähler oder eine Spannung liest sich dezimal, eine Screen-ID oder ein
Bitfeld nur hexadezimal — und welches davon gemeint ist, weiß der Fall
und sonst niemand. Ohne `expect` gibt es nichts abzuleiten, dann bleibt
die Antwort so, wie das Gerät sie geschickt hat.

## Register und Werte (v2)

- **16 vordefinierte Register `R0`…`R15`**, je Lauf mit 0 initialisiert;
  Inhalt: ganze Zahlen, Arithmetik mit 32-bit-Wrap (unsigned).
- **Wert-Angaben** — überall, wo ein Wert erwartet wird (`value`,
  `expect`, `mask`, `cob`, `data`-Bytes, Vergleichsoperanden `a`/`b`,
  `node`), sind gleichwertig erlaubt:
  - Hex-String `"0x2050"`, Binär-String `"0b1100"`, Ganzzahl-Literal `42`,
  - Registername `R3`,
  - Builtin: `$node` (aufgelöste DUT-Node-ID), `$expected`
    (Soll-Geräteanzahl aus dem übernommenen Soll-Zustand (Machine
    Control)), `$line` (die Zeile, die der Report vor diesem Schritt
    ausgibt — die Zeilennummer der Datei selbst, außerhalb eines Laufs 0).
    `$line` ist für Schritte da, die eine Marke auf den Bus legen: was im
    Trace steht, steht dann auch im Report und im Editor. Als `data`-Byte
    kommt wie bei Registern das Low-Byte an; ein Schritt, der die ganze
    Zahl braucht, ist ein Plugin-Schritt (`<plugin>.<key>`), der sie sich
    selbst zerlegt.
  - `$session` (die Session-Identität des Tools: Master-SerialNr 4 Byte,
    je Workspace einmalig erzeugt + SessionId 1 Byte, je Adressierungslauf
    inkrementiert) ist **nur** in `can_send`-Daten erlaubt — als ganze
    `data`-Quelle oder als Listeneintrag, der an Ort und Stelle zu seinen
    Bytes expandiert (`data: [$session, "0x02", 0, 0]`).
  Ein String ohne Präfix wird als **Hex** gelesen (`"30"` ist 48), ein
  YAML-Integer als Dezimalzahl. Ein Präfix wird aber **zuerst beim Namen
  geprüft**, und es muss eines sein, das es gibt: `"0b1100"` *ist*
  gültiges Hex — 0, B, 1, 1, 0, 0 — und `"0d15"` und `"0e10"` ebenso. Als
  Hex gelesen wären das 725248, 3349 und 3600, lautlos. Deshalb ist
  `0x…`/`0b…` erlaubt und alles andere mit führender `0` plus Buchstabe
  **kein Wert**: der Fall lädt dann nicht, statt mit einer Zahl zu
  laufen, die niemand hingeschrieben hat.

  Ein `expect`, das keine Zahl ist, ist **Text**: die Antwort wird in
  Zeichen zurückübersetzt und so verglichen. Bei einem Objekt, das die
  EDS des gelesenen Geräts als String führt, werden **zuerst die Zeichen**
  verglichen, auch wenn sie wie eine Zahl aussehen: `expect: "1"` trifft
  die Antwort `0x31`. Stimmen die Zeichen nicht, gilt der Zahlenvergleich
  (`expect: "0x31"` trifft dieselbe Antwort weiterhin). Ein Objekt, das die EDS als
  String führt, wird auch im Report so gezeigt — `0x0000003332315F4F4D4544`
  ist `"DEMO_123"`, rückwärts geschrieben, und in der Zahl erkennt das
  niemand wieder.

  - **Symbol** aus den C-Headern des Geräts, `$eObjIdx_LampControl`
    — überall erlaubt, wo ein Wert steht, also auch für `index` und `sub`:

    ```yaml
    - sdo_write: {index: $eObjIdx_LampControl, sub: "00", value: "0x01", size: 4}
    - sdo_read:  {index: $eObjIdx_Process, sub: $eSubProcess_Status, into: R1}
    ```

    Aufgelöst wird beim **Laden** der Datei, nicht zur Laufzeit: ein
    Tippfehler macht den Testfall im Katalog ungültig, statt mitten im Lauf
    an echter Hardware zu scheitern. Woher die Symbole kommen und wie man
    eigene ergänzt: `docs/extending.md`, Abschnitt „Symbol tables".

    Ein Testfall oder Ablauf, den ein Plugin mitbringt, löst bloße Namen in
    den Headern **dieses Plugins** auf — auch wenn ein anderes Plugin
    denselben Namen anders definiert; die Datei muss nichts qualifizieren
    und lädt weiter, wenn eine zweite Geräte-Familie dazukommt. Nur eine
    Datei, die kein Plugin mitbringt (ein eigener Testfall im
    TestCases-Ordner), sieht die Header aller Verzeichnisse unter `symbols/`
    zusammen, und nur dort braucht ein Name, den zwei von ihnen verschieden
    definieren, den Präfix: `$acme:eObjIdx_LampControl`.

## Schritt-Primitive

Jeder Schritt ist ein Ein-Schlüssel-Mapping.

### Bus (v1, mit v2-Erweiterungen)

| Primitive | Form | Semantik | Verdikt-Wirkung |
|---|---|---|---|
| `nmt` | `nmt: start` oder `nmt: {cmd, node: all\|<wert>}` | NMT-Kommando; Kurzform zielt auf das DUT, `node: all` = Broadcast | Fehler nur ohne Verbindung → ERROR |
| `sdo_read` | `{index, sub, into?, expect?, expect_abort?, mask?, node?}` | SDO-Upload; **das Ergebnis landet nur mit `into` in einem Register** — ohne `into` wird keines beschrieben, ein früher gemerkter Wert in R0 bleibt also stehen; numerisch als int, nicht-numerische Antworten (Strings) als 0 | Abort/Timeout ohne `expect_abort` → FAIL; `expect` verfehlt → FAIL |
| `sdo_write` | `{index, sub, value \| text, size?, expect_abort?, node?}` | SDO-Download; `value` darf Register/Builtin sein — dann bestimmt `size` (1/2/4 Bytes, Default 4) die Breite; literale Hex-Strings behalten ihre eigene Breite. Mit `text` statt `value` gehen die Zeichen eines String-Objekts hinaus (siehe „`sdo_write` im Detail") | Abort/Timeout ohne `expect_abort` → FAIL; mit `expect_abort` (wie bei `sdo_read`) muss **genau dieser** Abort-Code kommen — ein erfolgreicher Write oder ein anderer Code → FAIL |
| `wait` | `wait: 1.5` oder `{s, note?}` oder `{ms, note?}` | Sekunden (`s`) bzw. Millisekunden (`ms`) warten. Die Mapping-Form gibt es, damit ein Warten seine `note` tragen kann: „wait 4 s" sagt im Report nichts, „warten auf Reset und Lifter-Zyklus" sagt, warum vier. `ms` ist ein Wert wie jeder andere — Zahl, Hex-String oder **Register** (`{ms: R0}`) — und wird erst beim Ausführen aufgelöst: ein Fall liest, wie lange das Gerät etwas sperrt (eine Verzögerung in ms), und wartet genau so lange. Im Bericht: `wait R0 = 2000 ms`. `s` bleibt eine Zahl. Ein Stopp beendet auch ein laufendes Warten | — |
| `wait_for` | `{heartbeat: <zustand>, timeout, node?, on_timeout?, text?}` **oder** `{cob: <wert> \| [<wert>, …], timeout, data?: "00" \| [...], into?: Rn, value_into?: Rn, on_timeout?, text?}` | auf Heartbeat-Zustand warten oder (v2) auf einen Frame mit dieser COB-ID, optional mit Datenpräfix. `cob`/`data` als **Liste** racen mehrere (COB, Präfix)-Paare **gleichzeitig in einem Wait** (nicht nacheinander) — mit `into: Rn` landet der Index des zuerst getroffenen Paars in diesem Register (ohne `into` wird kein Register beschrieben); mit `value_into: Rn` landen die **Nutzdaten** des getroffenen Frames in diesem Register — als Zahl, niedrigstes Byte zuerst wie jeder CANopen-Wert, über **alle** Bytes des Frames: eine 4-Byte-PDO kommt als der U32 an, den das Gerät gesendet hat, ein längeres Frame als entsprechend breitere Zahl (ein Register ist eine ganze Zahl ohne Breite; ein Teilfeld holt man mit `and`/`div` heraus). Damit kann ein Fall mit dem Wert einer PDO rechnen statt ihn nur zu vergleichen; damit lässt sich ein Nebensignal (z. B. Addr-End) nicht mehr verpassen, während auf das Hauptsignal gewartet wird — kein blindes Zeitfenster zwischen zwei getrennten Polls mehr nötig. Der Schritt liest den **Trace** (die Aufzeichnung dessen, was der Bus tatsächlich getragen hat), nicht eine ab Schrittbeginn laufende Subskription: es zählt daher auch ein Frame, das **kurz vor** dem Schritt eingetroffen ist (`core.FRAME_LOOKBACK_S`, 400 ms — nicht das `timeout`: wie lange der Fall zu warten bereit ist und wie alt ein Frame sein darf, um noch das Jetzt zu beschreiben, sind zwei verschiedene Fragen. Das Fenster überbrückt ein Gerät, das kurz still ist — eine Kalibrierung kann seine Threads 150–180 ms anhalten, in denen nichts eine PDO auslöst). **Nie über den Start des Testfalls hinaus**: was davor auf dem Bus lag, beschreibt ein Gerät, das seither umgeschaltet, zurückgesetzt oder neu adressiert wurde — bei einem wiederholten Fall den vorherigen Durchlauf. Ein Gerät antwortet, wenn es soweit ist — nicht, wenn der Prüfstand gerade hinsieht. Von einer **PDO** wird dabei **nur das neueste** Frame ihrer COB-ID befragt: eine PDO trägt einen Zustand, den das Gerät wiederholt, und das Frame davor beschreibt einen vergangenen Moment. Ein Schritt, der auf eine Änderung wartet, wird also nicht vom Zustand davor bedient. Alles andere ist ein Ereignis und zählt im Fenster auch dann, wenn auf derselben COB-ID danach noch etwas kam — der Boot-up hinter dem ersten Heartbeat etwa. **Ein Boot-up beantwortet nur ein `wait_for`**: er sagt „ich bin gerade gestartet", einmal je Start. Hat er ein `wait_for` erfüllt, zählt er für kein späteres desselben Falls mehr, und ein älterer auch nicht — ein Fall, der ein Gerät zweimal neu startet, wartet beim zweiten Mal also auf den zweiten Boot-up, auch wenn der erste noch im Fenster liegt. Heartbeats sind davon ausgenommen (sie sagen einen Zustand). Eigene gesendete Frames (TX) zählen nicht als Antwort. Mit `on_timeout: <label>` wird bei Timeout dorthin **gesprungen** statt FAIL. Mit `text` steht der Text, solange der Schritt wartet, als Dialog an der Bench — für eine Handlung am Gerät (Taste drücken, Versorgung schalten), auf die das Gerät antwortet. Der Dialog hat kein OK: er geht von selbst, sobald das Frame oder der Zustand da ist. Ein `manual` davor brauchte ein OK, und was das Gerät antwortete, während dessen Dialog noch offen war, lag bei Beginn des Wartens schon vor dem Rückblick | Timeout → FAIL (ohne `on_timeout`); Abbrechen im Dialog (`text`) → ERROR |
| `expect_no_frame` | `{cob: <wert>, timeout: <s>}` | prüft, dass auf dieser COB-ID `timeout` Sekunden lang **kein** Frame kommt (eigene TX zählen nicht) — ein Heartbeat, der aufhören muss, ein Gerät, das schweigen muss. Gezählt wird **ab Schrittbeginn**, ohne den Rückblick von `wait_for`: das Frame kurz davor gehört zum Schritt davor (der letzte Heartbeat vor einem Befehl, der das Gerät verstummen lässt) | Frame auf der COB-ID → FAIL, mit Inhalt und Zeitpunkt |
| `can_send` | `{cob: <wert>, data: [<byte-werte>] \| $session}` | (v2) rohen CAN-Frame senden; Listeneinträge liefern je 1 Byte (Register: Low-Byte); `$session` als Eintrag expandiert zu seinen Bytes. `data: []` sendet einen Frame **ohne Daten** — ein CiA-301-SYNC trägt genau dann keine, wenn kein Zähler konfiguriert ist. Ohne installierten Addressing-Provider (Vendor-Plugin) gibt es keine Session-Identität — ein Schritt mit `$session` schlägt dann fehl | Fehler ohne Verbindung → ERROR; `$session` ohne Provider → FAIL |
| `lss_assign` | `{count: <wert>, into?: Rn}` | (v2) Standard-Adressierung nach CiA 305: unkonfigurierte Slaves (Node-ID 0xFF) einzeln per LSS-Fastscan identifizieren und auf die Node-IDs 1..count konfigurieren/speichern; genau ein bereits konfiguriertes Gerät wird per globalem State-Switching umadressiert. Die Anzahl tatsächlich zugewiesener Nodes landet in `into` (ohne `into` in keinem Register) — auf echter LSS-Hardware bislang **ungetestet** (A-03) | Fehler nur ohne Verbindung → ERROR; Unterzahl per `jump_lt`/`fail` im Ablauf behandeln |
| `scan` | `scan:` oder `{expect?: <anzahl>}` | den Bus scannen wie der Knopf Scan und warten, bis er fertig ist; mit `expect` muss danach genau so viele Geräte finden. Läuft schon ein Scan von der Seite, wird auf den gewartet | falsche Anzahl → FAIL |
| `swdl` | `{file: <datei> \| $input, node?: <wert>, mode?: sdo \| pdo}` | eine Firmware-Datei aus der Bibliothek per SWDL auf **ein** Gerät laden und auf das Ende warten. Ohne `node` der Prüfling, im Ablauf das einzige Gerät am Bus. Wählt dafür selbst Gerät, Datei und Übertragungsart (`mode`, Default SDO) und stellt die Einstellungen der SWDL-Seite danach wieder her. Fertig heißt: die Download-Strategie meldet „done“ für dieses Gerät | Datei unbekannt, kein Gerät, Download-Fehler → FAIL; läuft schon ein Download → ERROR |
| `lss_fastscan` | `{vendor?, product?, revision?, serial?: <wert>, first?: <wert>, last?: <wert>, timeout?: <s>, bootup?: <s>, into?: Rn, expect?: <wert>, others?: leave, switch?: false}` | (v2) LSS-Fastscan nach CiA 305 auf Rohframes (0x7E5 fragt, 0x7E4 antwortet, immer 8 Byte): erst *Switch state global* Waiting, dann je Runde den unkonfigurierten Slave (Node-ID 0xFF) mit der kleinsten LSS-Adresse finden, ihm die nächste Node-ID ab `first` (Default 1) geben, *Store*, und **sofort** wieder Waiting — ein Slave, der in Configuration bliebe, nähme die nächste Node-ID mit. Danach muss sein Boot-up auf der neuen ID binnen `bootup` Sekunden (Default 0,5) kommen. Schluss, wenn auf den Start eines Fastscans niemand antwortet. Bekannte Teile der Adresse (`vendor`, `product`, …) werden mit **einer** Frage bestätigt statt mit 32 abgefragt; `timeout` ist das Antwortfenster je Fastscan-Frage (Default 0,01 s), und es wird **ganz** abgewartet: mehrere Slaves antworten einzeln, um eine Millisekunde versetzt, und eine späte Antwort darf nicht der nächsten Frage zufallen. Configure und Store warten bis 0,5 s auf ihre Antwort. Die Zahl der vergebenen IDs landet in `into`, jede Zuweisung im Log und im Bericht; mit `expect` ist eine andere Zahl ein FAIL. Mit `switch: false` geht nach dem *Store* kein *Switch* nach Waiting hinaus und es wird auf kein Boot-up gewartet — für Slaves, die die Konfiguration schon beim Store verlassen und den Switch ignorieren (nicht CiA-305-konform). Ein normgerechter Slave bliebe so in Configuration und nähme jede weitere Node-ID mit, ein solcher Schritt gehört deshalb ans Ende und nennt sein `product`. Mit `others: leave` bleiben Geräte, die in einem bekannten Adressteil abweichen, unkonfiguriert stehen und der Schritt endet mit den gefundenen — so adressiert ein Ablauf an einem Bus mit mehreren Produkten eines nach dem anderen (`first` des nächsten Schritts aus `into`) | Kein unkonfiguriertes Gerät → ok mit 0; Gerät mit anderem bekanntem Adressteil (ohne `others: leave`), Fehlerantwort, fehlender Boot-up, mehr Geräte als IDs bis `last` (Default 127) → FAIL (Rest wieder Waiting) |
| `manual` | `manual: "Text"` bzw. `{text, timeout?}` | Bedieneranweisung, wartet auf Bestätigung (Default 120 s) | Abbruch/Timeout → ERROR |
| `ask` | `ask: "Frage?"` bzw. `{text, title?, timeout?}` | Frage an den Bediener mit **drei** Antworten. Ja läuft weiter, Nein ist eine Aussage über das Gerät (kein Abbruch), Abbrechen heißt „gilt hier nicht" | Nein → FAIL mit der Frage als Begründung; Abbrechen → SKIP; Timeout → ERROR |
| `adjust` | `{index, sub, text?, size?, node?}` | Objekt lesen, dem Bediener zum Ändern anbieten, den eingetippten Wert zurückschreiben (Ersatz für eine Mini-Form im Altwerkzeug). **Die Eingabe ist dezimal, außer sie beginnt mit `0x`** — anders als überall sonst im Format, weil hier ein Mensch neben einem Messgerät tippt. Der geschriebene Wert landet in `R0` | Lese-/Schreib-Abort → FAIL; Abbrechen → SKIP; Timeout oder keine Zahl → ERROR |
| `psu` | `{ch?, volt?, curr?, output?}` | Labornetzteil stellen (`canopen_bench/instruments/`): Spannung/Strom eines Kanals (`ch`, Default 1) und/oder Ausgang `on`/`off`. Mindestens eines von `volt`/`curr`/`output`. Volt/Ampere dürfen Kommazahlen sein | kein Netzteil verbunden oder Fehler am Gerät → ERROR (Prüfmittel fehlt, das ist kein Fehlverhalten des DUT) |
| `log` | `log: "Text"` | Annotation im Lauf-Log | — |
| `emcy_clear` | `emcy_clear:` | verwirft die bis hier aufgezeichneten EMCYs | — |
| `dump_registers` | `dump_registers:` oder `{note}` | schreibt alle 16 Register mit ihrem Inhalt in den Report — hex und dezimal, weil ein Fall beides mischt. Ein Debug-Schritt, der nichts prüft und nichts am Bus tut | keine |
| `expect_no_emcy` | `{code?, mask?, mec?, mec_mask?, reg?, node?}` | prüft, dass **keine** passende EMCY kam — ohne Feld: gar keine. Wartet nicht: kein Warten beweist, dass nichts mehr kommt. Geprüft wird der **ganze Testfall** (nicht nur die letzten Millisekunden wie bei `expect_emcy`): ein kurzes Fenster macht „ist X gekommen" strenger, „ist nichts gekommen" aber schwächer — ein Fehler früh im Fall fiele einfach aus dem Blick | passende EMCY vorhanden → FAIL, mit ihren Feldern in der Begründung |
| `expect_emcy` | `{code?, mask?, mec?, mec_mask?, reg?, node?, timeout?}` | prüft, ob eine passende EMCY kam — **auch eine, die vor diesem Schritt eintraf** (Fenster s.u.); sonst wird bis `timeout` (Default 1 s) darauf gewartet. Was eintrifft, **während der Schritt wartet**, zählt in jedem Fall — auch wenn das Gerät den Fehler gleich wieder löscht (Bus-off: 0x8140 und 3 ms später der Reset). Mindestens eines von `code`, `mec`, `reg` ist Pflicht (s.u.) | keine passende EMCY → FAIL, mit dem, was stattdessen kam |

Beide EMCY-Prüfungen sehen dasselbe Fenster: **alle** EMCYs seit Fallbeginn — anders als bei einer PDO zählt nicht nur die neueste, denn ein Gerät mit drei Fehlern meldet drei EMCYs. Begrenzt wird das Fenster durch den Start des Testfalls (was davor kam, gehört zum vorherigen Lauf) und durch eine **EMCY mit Code 0x0000**: das ist die Aussage des Geräts, dass alle Fehler quittiert oder gelöscht sind, und alles davor gilt damit nicht mehr. Die eine Ausnahme: ein `expect_emcy` hört auch, was während seiner eigenen Wartezeit gemeldet und wieder gelöscht wurde — der Reset nimmt zurück, was vor dem Schritt gemeldet war, nicht, was der Schritt selbst gehört hat.

### Variablen, Arithmetik, Sprünge (v2)

| Primitive | Form | Semantik |
|---|---|---|
| `mov` | `{to: Rn, value: <wert>}` | Rn := value |
| `add` / `sub` / `mul` / `div` / `and` / `or` / `xor` | `{to: Rn, value: <wert>}` | Rn := Rn OP value (32-bit-Wrap); `div` ist ganzzahlig, Division durch 0 → ERROR |
| `label` | `label: <name>` | Sprungmarke (eindeutig je Schrittliste) |
| `jump` | `jump: <name>` | unbedingter Sprung |
| `loop` | `loop: <n>` **oder** `{n: <n>, note?}` | öffnet eine Schleife über die folgenden Schritte bis zum `loop_end`; der Rumpf läuft `n` mal. `n: 0` überspringt ihn. `n` darf auch ein Register sein (`{n: R11}`) — die Anzahl steht nicht immer schon beim Schreiben des Falls fest, sondern wird erst vom Gerät gelesen. Der **Zähler** gehört trotzdem dem Ausführer: er übernimmt den Wert einmal beim Öffnen, ein späterer Schreibzugriff auf dasselbe `Rn` bewegt die laufende Schleife also nicht. Im Bericht: `LoopBegin <n>`, bei einem Register `LoopBegin R11 = 17` |
| `loop_end` | `loop_end:` | schließt die Schleife. Im Bericht: `LoopEnd, loopsLeft: <übrig>` — damit ist an den Zeilen ablesbar, dass sie eine Schleife sind und die wievielte Runde läuft |
| `loop_break` | `loop_break:` | verlässt die Schleife und macht **hinter** dem `loop_end` weiter, nicht am Fallende — die Schritte danach sind die, die den Prüfstand zurücksetzen. Bedingt abzubrechen geht über einen bedingten Sprung auf ein Label unmittelbar vor dem `loop_break` |
| `jump_on_error` | `jump_on_error: <name>` | springt, wenn der Fall bereits fehlgeschlagen ist. Nur mit `on_fail: continue` überhaupt erreichbar — sonst wäre der Lauf am Fehlschlag schon beendet |
| `rand` | `{to: Rn, min?, max?}` | Zufallszahl im Bereich (inklusive), Default 0…2³²−1 |
| `jump_eq` / `jump_ne` / `jump_gt` / `jump_lt` / `jump_ge` / `jump_le` | `{a: <wert>, b: <wert>, to: <name>}` | Sprung, wenn a == / ≠ / > / < / ≥ / ≤ b |
| `fail` | `fail: "Text"` | Fall sofort mit **FAIL** beenden (typisches Sprungziel) |
| `skip` | `skip: "Text"` | Fall sofort mit **SKIP** beenden — „gilt hier nicht", etwa für eine Gerätevariante, die der Fall nicht abdeckt. Kein Fehler, färbt einen Lauf nicht rot |
| `end` | `end:` | Fall sofort mit **PASS** beenden |

Sprungziele müssen in **derselben** Schrittliste liegen (`preconditions`
und `steps` sind getrennte Programme) und werden beim Parsen geprüft.

### `sdo_read` im Detail

- `expect`: Vergleich numerisch — `"0x2A"` matcht einen gelesenen Wert
  `0x0000002A`; nicht-numerische Werte (Strings) literal.
- `mask`: optional zu `expect`; verglichen wird `(wert & mask) == (expect & mask)`.
- `expect_abort`: erwarteter SDO-Abort-Code; ein Wert oder anderer Abort → FAIL.
  `expect` und `expect_abort` schließen sich aus.
- Ein Objekt, das die EDS einen String nennt, wird als Zeichen verglichen:
  `expect: "Hello"`. Ein leerer String ist `expect: ""`.

### `sdo_write` im Detail

Ein Schritt schreibt entweder eine Zahl (`value`) oder einen Text (`text`),
nie beides.

```yaml
- sdo_write: {index: "0x2400", sub: 2, text: "Hello"}            # 5 Bytes
- sdo_write: {index: "0x2400", sub: 2, text: "Hello", size: 20}  # 20 Bytes
- sdo_write: {index: "0x2400", sub: 2, text: "123456789012345678901",
              expect_abort: "0x06070012"}
```

- `text` sind die Zeichen eines String-Objekts (VISIBLE_STRING), ein Byte
  je Zeichen. Übertragen wird der Text so lang, wie er ist: CiA 301
  erlaubt, einen String kürzer zu schreiben, als das Objekt ist.
- `size` füllt den Text mit Null-Bytes auf diese Länge in Bytes auf, für
  ein Gerät, das immer das ganze Objekt verlangt. Die Länge eines
  String-Objekts steht in keiner EDS, deshalb nennt sie der Schritt.
- Ein Text wird nie gekürzt, auch nicht auf `size`. Ein zu langer Text
  geht hinaus, wie er ist, und das Gerät lehnt ihn ab. So prüft ein Fall
  den Abbruch `0x06070012`.
- Der Text steht in Anführungszeichen und ist wörtlich gemeint: `"R0"`
  und `"$node"` sind die Zeichen, kein Register und kein Builtin. Ohne
  Anführungszeichen liest YAML `0x10` als die Zahl 16; das ist ein
  Schemafehler.
- Nur ASCII. Ein Umlaut ist je nach Kodierung ein Byte oder zwei, und
  der Prüfstand wählt keine Kodierung für das Gerät. Bytes, die keine
  Zeichen sind, schreibt `value` als Hex-Literal (niedrigstes Byte
  zuletzt geschrieben: `"0x6F6C6C6548"` sind die Bytes von „Hello").
- Ein leerer Text (`text: ""`) geht als ein Null-Byte hinaus, weil ein
  Transfer mindestens ein Byte trägt.
- Im Report steht der Text in Anführungszeichen, mit `size` auch die
  Länge: `write 0x2400:0x02 = "Hello" (20 bytes)`.

## Vollständigkeits- und Schutzregeln

- Pflichtfelder: `id`, `name`, `steps` (nicht leer).
- Unbekannte Schlüssel (Kopf oder Schritt) sind Schemafehler — die Datei
  erscheint rot im Katalog und ist nicht ausführbar.
- Testfälle: `id` muss zum Dateinamen-Präfix `TC<id>_` passen
  (Ablauf-Dateien sind davon ausgenommen).
- **Schleifen-Schutz:** maximal 10 000 Schrittausführungen je Fall,
  Vorbedingungen und Schritte zusammengezählt (ein Ablauf: je Lauf);
  Überschreitung → ERROR („step limit exceeded"). Gilt für
  `grade: automated` und für Fälle ohne `grade`. `semi`, `manual` und
  `production` laufen ohne Grenze: Sie laufen einzeln, mit jemandem am
  Prüfstand, und ein Dauerlauf soll nicht an einer Schrittzahl enden —
  beendet wird er mit Stop. Wie lange so ein Fall auch läuft, sein
  Report bleibt begrenzt (A-04, „Lange Fälle").

## Plugin-Schritte

Erweiterungspakete können eigene Schritt-Primitive registrieren
(`BenchPlugin.step_types()`, siehe `docs/extending.md`). Sie
werden in YAML als `<plugin>.<key>` referenziert (z. B.
`- acme.block_download: {...}`), zur Parse-Zeit vom Plugin validiert und
in derselben VM ausgeführt. Eine Datei, die Plugin-Schritte nutzt, ist
ohne das installierte Plugin ein Schema-Fehler im Katalog („unknown step
primitive") — gewollt, damit Vendor-Abläufe nicht stumm falsch laufen.

## Abgrenzung

- **Prüfmittel nur, soweit fernsteuerbar:** für Labornetzteile gibt es
  `psu` (siehe oben). Alles andere läuft weiter als `manual`-Schritt.
- **Keine PDO-Primitive** in dieser Ausbaustufe.

## Anforderungen an die Engine — umgesetzt

- Parser/Katalog: `canopen_bench/testcases.py` (`parse_testcase`,
  `load_catalog`); Label-Prüfung beim Parsen; `pyyaml` Basis-Abhängigkeit.
- Ausführung: `Bench`-Executor (asyncio-Task) mit Programmzähler,
  Registerbank je Lauf und Schrittzähler-Guard; Raw-CAN senden über die
  Bus-Primitive `send_raw`, Empfang über den Trace (`wait_for` prüft
  gegen `Bench._match_traced`, nicht gegen den Bus), Standard-
  Adressierung über `lss_assign` (`BusInterface`). `lss_fastscan`
  (`canopen_bench/lss.py`) wartet dagegen am Bus selbst
  (`BusInterface.listen`): eine Fastscan-Frage ist nach 10 ms vorbei,
  der Trace wird nur einmal je Tick geleert.
- Schleifen sind **flach**: eine Schleife muss geschlossen sein, bevor die
  nächste öffnet, und ein `loop` ohne `loop_end` (oder umgekehrt) ist ein
  Ladefehler, kein Laufzeitproblem — sonst liefe der Rumpf einmal und der
  Bericht sähe aus wie eine fertig durchlaufene Schleife. Verschachtelung
  bräuchte einen Zähler je Ebene und einen Abbruch, der sagt welche Ebene
  er verlässt; beides steht in keiner CSV, die nur LoopBegin und LoopEnd
  kennt.
- YAML-Eigenheit: unquotierte `0x…`-Literale parst YAML als int — die
  Engine normalisiert beides; in Dateien Hex-Werte bevorzugt quoten.
  Achtung: unquotiertes `no`/`yes`/`on`/`off` parst YAML als bool.
