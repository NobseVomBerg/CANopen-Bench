# Changelog

All notable changes to this project will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

**`main` is the current state** and the version to use. PyPI carries
states of `main` published from it by hand (`pip install canopen-bench`),
each under the version it had there, so a PyPI version and a `main`
version name the same state. Each of those is tagged (`v1.0.171`) and has
a [GitHub Release](https://github.com/NobseVomBerg/CANopen-Bench/releases)
listing the merges since the previous one. The version in
`pyproject.toml` moves once per merge into
`main` that changes the tool itself, so it always identifies one specific
state of the tool; the rules are in
[`CONTRIBUTING.md`](CONTRIBUTING.md#versioning).

This file is therefore not a log of every bump. It gets one dated
section per second-position change, covering everything since the
previous one. Plugin packages such as `plugins/cob-cpcusb/` version
and document themselves separately.

## 1.0.x — from 2026-07-26

The day the repository went public. Everything before it was internal
development; the version counts from here.

The entries are grouped by the part of the tool they belong to. Each
says what the tool does now; why, and what it did before, is in the
commit behind it.

### Added

#### Connection and adapters

- Hardware backends via python-can: IXXAT VCI4 (the adapter this was
  built on), Vector VN1600 through the free XL driver, PCAN (wired up,
  never run against a device here) and CPC-USB — plus a hardware-free
  demo mode that simulates devices from real EDS files
- Which channel of a multi-port adapter to open is picked on the Setup
  page from what the driver reports as attached, and the connect line
  names it
- SocketCAN adapter card, on Linux: one card for every adapter the
  kernel drives as a network interface (PCAN-USB, Kvaser,
  candleLight/CANable, CPC-USB), in a container too (`--network host`).
  The OS owns the bitrate there, so connect reads the interface's back
  and refuses a mismatch, a down or a missing interface, with the `ip`
  line that fixes it. Run against `vcan` in CI; on a device it has
  connected with a CPC-USB through `ems_usb`, with nothing else on the
  bus, so no frame has gone either way yet
- A disturbed bus is connected again by itself: after bus-off, overrun,
  a bus coupling error or an error warning limit on a bus that has gone
  quiet, the bench reconnects after 1, 2, 5, 10 and 20 s and scans the
  devices it had. An unplugged adapter still only disconnects
- An error warning limit while frames still come in keeps the
  connection and is said in the log, at most once a minute: the bench's
  frames went unacknowledged for a moment, as while every device
  restarts at once
- CPC-USB/ARM7 support comes with the install from 1.0.171:
  `canopen-bench` depends on `cob-cpcusb`
- With several CPC-USB attached, Detect lists them by serial number and
  the channel field keeps the choice as `serial=<number>`. That is
  `cob-cpcusb` 1.2.0, which also moves the adapter to the libusb-win32
  driver on Windows; from 1.0.209 the install brings it
- A remote-controllable lab power supply on a serial port, set from the
  Setup page and from a test case (`psu` step)

#### Devices and EDS

- EDS registry with identity matching (0x1018). A row can also be for a
  state of a device (`when: {index, sub, value}`): a bootloader that
  answers with the firmware's identity gets its own EDS
- A row can take devices of another identity too, while an object answers
  (`also: [{ident, when}]`): a device that answers as an older product it
  stands in for stays what it is. A `when` without `value` asks only that
  the object answers
- A device that boots up is read again the way the scan read it, once
  nothing else talks to it: a bootloader under a product code of its own
  gets the EDS of that identity, a device on new firmware shows the new
  version, and another unit on the node-ID brings its own values
- Devices box: node, name, badges and NMT state in fixed columns; the
  name's tooltip gives the full name, the variant and the object it was
  read from, the EDS file and the serial number
- Machine Control: expected-state verification with adopt and teach.
  An operator-initiated teach addresses across the whole address range
  and adopts the result as the new expected state; heartbeat loss of
  the adopted devices is monitored while active, with a configurable
  timeout
- Multi-workspace mode under `data/`: each workspace is a complete,
  self-contained configuration (db, EDS folder, traces, test cases,
  results)

#### Objects

- Object browser from the EDS, with favorites and typed RAW rows
  (SDO / PDO / NMT, per-row node-id). What an object is — signed or not,
  text or number, width, range — is read once from the EDS and used by
  the table, the panel, the trace and the report alike
- Editable values in the object table and the favorites panel (stage a
  value, then Write sends it), sized to the EDS-declared width
- A string object takes text: what is typed into its box in the table or
  a panel is written as its characters, as many bytes as it has. A panel
  field's `size` fills it up with zero bytes for a device that wants the
  whole object
- A plugin's headers name objects, and that name wins over the EDS's in
  every view; `object_units` adds the physical unit and scaling no EDS
  carries
- Panel view: a device's values as named, grouped boxes, read per field,
  per box or per page and never on a timer. Symbolic values appear as
  dropdowns and single-bit checkboxes; `when:` leaves out a box the
  machine does not have. Described by a `*.panel.yaml`
  (`docs/panel-format.md`); the core ships one for the objects CiA 301
  makes mandatory and one for its demo device
- Cyclic transmit: PDO RAW rows send on a per-row cycle time, and a SYNC
  producer with a configurable interval runs from the Setup page

#### Trace

- Live monitor on a 200k-frame ring buffer, newest frame at the top, the
  whole buffer or an opened capture scrollable, server-side class and
  node filters, µs timestamps, capture save and load
- Autosave: every recorded frame appended to a capture file as it
  arrives and kept for two weeks, for runs longer than the ring is
  deep. It gives way early below a 2 GB disk reserve and resumes by
  itself after a write error
- EMCY decoding: CiA 301 error-code texts and error-register bits in
  the trace and the state log; vendor codes through the `emcy_codes`
  hook
- PDO payload decoding: signals named and unpacked by the EDS default
  mapping, bit-exact with sign extension
- Statistics view: frame counts and frames/s per COB-ID, per-class
  totals, 60 s bus-load history, error-frame counter
- Signal plot: up to 4 object values over time, from the same decoding
  the trace already does

#### Tests

- Test executor for YAML test cases (format v2: registers, jumps,
  arithmetic, loops, `wait_for`, manual steps) with HTML and JSON
  reports, and an overview by hardware variant over the last days
- LSS: `lss_assign` and `lss_fastscan` (CiA 305). A fastscan takes
  `expect:` for the count, and `others: leave` lets a procedure address
  a bus with several products one product at a time. With
  `switch: false` it addresses slaves that leave the configuration at
  the store and ignore the switch back to waiting
- `expect_no_frame {cob, timeout}`: no frame on that COB-ID for so long
- `wait_for` can keep what it heard (`value_into: Rn`), and `wait` can
  take its length from a register (`{ms: Rn}`)
- `wait_for` takes a `text` for the person at the bench: it shows as a
  dialog while the step waits and closes by itself when the frame or
  state comes, so an action on the device needs no OK
- The Result filter's `not run · 30 d` lists the cases with no run in
  that window; a SKIP does not count as a run
- With several device families in one bench, the test list shows the
  cases of the selected devices' families
- A long case's page lists its first 2 000 steps, then only what stood
  out, and its last 500. Every step of every run goes to
  `testSteps.log` in the results folder, capped at 100 MB
- `expect_emcy` and `expect_no_emcy` name the node they are about in
  the report
- `dut: none` in a case's header: a case of plugin steps, waits and
  dialogs has no device and starts with none ticked. A step that
  would go to the case's device is an error when the file is read
- `sdo_write` takes `text` in place of `value`: the characters of a
  string object, as many bytes as the text has, filled up to `size`
  where one is given and never cut. `sdo_read` reads an empty string
  as `expect: ""`

#### Firmware download (SWDL)

- Firmware library from a folder, with drag and drop; a ✕ on every file
  deletes it after asking. Download protocols come from extension
  packages
- `bus.send_frames`: a burst of frames on one COB-ID, as fast as the
  adapter takes them, with an optional exact gap — what a PDO firmware
  download sends its blocks with
- `bus.sdo_download` reports the abort a device ended the transfer with —
  a bootloader refusing an image header says why, rather than the abort
  it gives the segment python-canopen sends while closing the stream

#### MCP server

- The bench as an MCP server at `/mcp` for AI assistants (Claude Code,
  GitHub Copilot): status, scan, SDO, NMT, raw frames, device commands,
  the power supply, test runs, firmware download and the trace as tools
  that describe themselves (`docs/mcp.md`). Plugins add their own
- `sdo_read` answers what the value means, as a report line does: text,
  signed value, flag and enum names, unit
- `sdo_write` takes `text` in place of `value` for a string object
- `swdl` takes several devices in one run and uses the transfer the
  installed strategy prefers; `firmware_upload` copies a file from the
  bench's computer into the library
- `tests_status` with `wait_s` waits through a dialog that closes by
  itself (a `wait_for` with a `text`) once it has reported it, instead
  of returning at once again

#### Plugins

- Plugin system (`canopen_bench.plugins` entry-point group, 25 hooks)
  for vendor hardware, device families and custom flows. In
  multi-workspace mode a plugin package (`.whl`) installs and activates
  from Setup > Extensions, with no shell and no restart
- Two device-family plugins side by side: symbols, object fields,
  units, object names and EMCY texts are answered per family, so two
  families whose headers share names no longer disturb each other.
  `bench.symbols_for("<plugin>")` is that view for a plugin's own code
- A plugin says what it is missing: the upload reads the wheel's
  Requires-Dist and names in the state log what this Python lacks, with
  the pip command for the interpreter running the bench. Any plugin
  load failure reaches the state log, not only the console
- The same package installed in two places is loaded once and reported,
  naming both places
- A device panel hears when a click makes its device the one shown
  (`DevicePanel.shown`) and may read what it mirrors, once
- `plugins/cob-cpcusb/`: CPC-USB/ARM7 support as a worked reference for
  a plugin package — a python-can driver over pyusb plus the adapter
  card, its own tests and `PROTOCOL.md`, MIT, a distribution of its own

#### Packaging

- On PyPI as `canopen-bench` from 1.0.170: `publish.yml`, run by hand,
  uploads `main` through Trusted Publishing. Each upload is tagged and
  gets a GitHub Release
- A container image with every PyPI upload:
  `ghcr.io/nobsevomberg/canopen-bench`, for amd64 and arm64. CI builds
  and starts the `Dockerfile` on every push
- `THIRD-PARTY-NOTICES.md` travels with every wheel, sdist and image:
  attribution for the bundled Preact and htm, the LGPL note for
  python-can, and the trademark position on CANopen® and CiA®
- `packaging` is a direct dependency (python-can already required it)

### Changed

- The Addressing box says for each procedure which package its flow file
  comes from: the plugins that ship it, `core` for the bench's own, or
  `workspace` for a file nobody ships. Each row has one button, `Address
  bus` or, for a flow with `button:`, `Run once`. Which procedure machine
  control re-addresses with is chosen among its options (`Re-address
  with`), no longer by a mark in the row
- The page asks with its own dialog — deleting a firmware file,
  switching or creating a workspace, saving a suite — instead of the
  browser's confirm and prompt boxes, which a browser lets the operator
  silence for good
- The 10 000-step loop guard counts a case's preconditions and steps
  together, and applies to automated cases and cases without a grade
  only; semi-automated, manual and production cases run without one
- `sdo_read` and `lss_assign` write a register only with `into`; there
  is no implicit R0
- Write in the Objects view sends the staged value to every selected
  device, not only the first
- `nmt` with node 0 goes to all devices, as CiA 301 writes it
- The bench answers before the TestCases folder is read: the server
  start, a workspace switch and a plugin reload read it in the
  background, and the Tests page says so until the catalog is there.
  Each file is parsed once instead of twice. With 121 cases the page
  came after 2.2 s instead of 4.7 s
- The bench listens on both loopback addresses, 127.0.0.1 and ::1,
  where the machine has both. `http://localhost:8000` asks ::1 first,
  and on Windows every new connection waited 2 s there before it
  tried 127.0.0.1
- The favorite star and the plot wave in the Objects table are larger,
  and the wave of a plotted object is amber and bold
- A Vector adapter whose DLL python-can cannot load says on connect what
  it needs: Vector's device driver and `vxlapi64.dll` in a folder on
  PATH, then a restart of the bench

### Fixed

- A device whose EDS has a DOMAIN or OCTET_STRING object with a default
  (also an empty one, `DefaultValue=`, as a program-download object
  0x1F50 has) can be selected: its object list could not be built, the
  page stopped updating and the log repeated "state not pushed"
- A boot-up answers one `wait_for`. A case that restarts a device twice
  within the 400 ms look-back had its second wait answered by the first
  boot-up and went on talking to the program it had just told to leave
- `expect_emcy` counts an EMCY that arrives while the step is waiting,
  also when the device clears it again before the step looks next (a
  node back from bus-off reports 0x8140 and resets it 3 ms later)
- `sdo_read` compares an object the EDS calls a string as characters
  first: `expect: "1"` matches the one-byte answer 0x31
- Two plugins whose headers define the same names differently are two
  device families, and the state log says so in one line instead of one
  red line per name at every start
- A RAW row with an empty NODE field and no device ticked is no longer
  sent to node 1: it is not sent, and the box says there is no target. A
  row with its own node-id shows it in colour, and `02` is accepted;
  the fields of an SDO row name themselves on hover
- A device that restarts has its device commands switched off in the
  bench too, on its boot-up or on a reset the bench sends
- The device list's NMT state follows the heartbeat, so a device that
  starts itself into Operational is shown as such without a scan
- A value read stays with the device that answered, also when another
  device was selected before the answer came
- A device panel no longer shows an edit that has not been sent
- A full transmit queue is waited out instead of being taken for a lost
  adapter; a stop ends a running `wait`
- Every row of a panel box has one height, so a value no longer moves
  between columns
- A client's `GET /mcp` is answered 405 by design; the console line
  after it now says so
- The Setup page's SDO timeout is what every SDO transfer waits for each
  answer: 500 ms unless changed, 50 ms to 10 s, kept per workspace
- A bus the bench connects again by itself comes back with the devices
  ticked that were ticked before, where the same serial number answers
  on the node
- Without pyserial, the power supply's hint names the command that
  works for an installed bench: `pip install "canopen-bench[serial]"`
- A page left open in Firefox while the bench restarts is back as soon
  as the bench answers. Firefox delays a WebSocket further with every
  one that failed, so the page asks over HTTP until the bench is there
  and opens the WebSocket then
