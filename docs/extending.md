# Extending CANopen-Bench with plugins

The core is strictly vendor-neutral CiA-301. Everything a specific
device family, adapter, or machine builder needs — extra hardware
cards, EDS seeds, addressing protocols, firmware download, custom test
steps — arrives through plugins. A plugin is an ordinary pip package;
installing it activates it, there is no configuration step.

(The authoritative API reference is the docstrings in
[`canopen_bench/plugin.py`](../canopen_bench/plugin.py).)

## Mechanics

Register a `BenchPlugin` subclass under the entry-point group
`canopen_bench.plugins`:

```toml
# pyproject.toml of your plugin package
[project]
name = "cob-acme"
dependencies = ["canopen-bench>=1,<2"]

[project.entry-points."canopen_bench.plugins"]
acme = "cob_acme.plugin:AcmePlugin"
```

At startup the bench discovers all installed plugins (sorted by
entry-point name for a stable order) and reads their hooks once. A
plugin that raises during load is logged and skipped — it can never
take the bench down.

An entry-point name that appears twice is loaded once, and the state log
says so. Two installations of the same package both register it — a wheel
uploaded under Setup > Extensions plus the same package installed into
the environment is how it happens — and reading both would give one bench
two of every hook. Which of the two the import resolves to is decided by
`sys.path`, so the message names both places and the file the code came
from: the version shown under Extensions belongs to one of them, and the
running code may be the other. That looks exactly like a change that did
not arrive.

A wheel uploaded under Setup > Extensions is unpacked into the workspace,
not installed: nothing fetches what it depends on. The bench reads the
wheel's `Requires-Dist` and says in the state log which of them this
Python lacks — missing or too old — with the pip command that adds them,
naming the interpreter that runs the bench. A plugin that then fails to
load says the same instead of a traceback; any other load failure is said
in the state log as well, not only on the console.

Every hook is optional and defaults to "contributes nothing"; override
only what you provide.

## What a plugin can rely on

A plugin is built once and stays on a bench as it is, while the core under
it moves with every `pip install --upgrade canopen-bench`. Within one major
version, therefore, what plugins import and call keeps its names and its
call shapes, and every hook keeps the arguments it is called with. That
list is pinned in [`tests/test_plugin_contract.py`](../tests/test_plugin_contract.py),
which is why a plugin declares `canopen-bench>=<what it needs>,<2`. A break
of it is the next major version.

## Hooks

| Hook | Returns | What it contributes |
|---|---|---|
| `adapters()` | `list[dict]` | Extra adapter cards on the Setup page (listed before the built-ins) |
| `adapter_backends()` | `dict` | Adapter key → (python-can interface, default channel) for those cards; the python-can driver itself ships via python-can's own `can.interface` group |
| `seed_eds()` | `list[dict]` | EDS registry rows, added on every start where no row names the file yet; a row may bring its `commands` and its `variant` (`{index, sub, map?}` — where this family keeps its variant number) instead of the operator configuring both by hand, and `when` (`{index, sub, value}`): the row is for a state of the device that answers with the same identity — its bootloader beside the firmware — and is chosen over the plain row of that identity while the object answers that value. The scan reads it, and so does every boot-up of the device, once nothing else talks to it (no download, run, scan, addressing run or production flow). A bootloader under a product code of its own needs no `when`: a boot-up has the device read again the way the scan reads it, and it gets the row of the identity it answers with. A `when` without `value` asks only that the object answers. `also` (`[{ident, when}]`) lets a row take devices of another identity too, while the object its `when` names answers: a device that answers as an older product it stands in for, and is still this one, told apart by an object the older product does not have. `commands`, `when` and `also` are the plugin's: a row that is already there takes them from the plugin on every start. The rows also say which devices are this plugin's own family ([Object fields](#object-fields)) |
| `firmware()` | `list[dict]` | Firmware library entries for the SWDL page that have no file of their own — a fixed list, shown beside the folder |
| `describe_firmware(path)` | `dict \| None` | What one file in the firmware folder is: `{ver, tag?, meta?}` for a file of this vendor's format, `None` for anything else. The core lists the folder and knows no format; first plugin with an answer wins, and a file nobody claims is listed as unknown and cannot be selected |
| `flow_dirs()` | `list[Path]` | Directories with packaged flow files (format-v2 YAML); copied into the workspace flows dir on every start, over the copy there where it differs — a flow of one's own goes in under another name. A flow with `grade: production` is a procedure for the Production view instead, with the firmware files it asks for under `inputs:`. A fresh workspace picks one of these as its addressing procedure over the standard-LSS flow the core ships — by where the file came from, not by what it is called, since how a device family is addressed is that family's business. A flow that declares a `button:` is a procedure somebody presses instead ([the format](ablaeufe/testfall-format.md)) |
| `symbol_dirs()` | `list[Path]` | Directories with the device's C headers, parsed into symbol tables. Copied into the workspace on every start, over whatever is there: a header belongs to its plugin the way its panels do, and the plugin is where an edit to one belongs. A header no plugin ships — the firmware actually under test, under a name of its own — is left where it was put |
| `eds_dirs()` | `list[Path]` | Directories with the family's own EDS files, copied into the workspace EDS folder like flows and headers. `seed_eds()` registers the rows; this brings the files those rows name |
| `testcase_dirs()` | `list[Path]` | Directories with the family's own system test cases (`*.yaml`, format v2), copied into the folder the catalog reads. Same rule as the headers: a plugin's own file is written over on every start, one nobody ships is left alone. A bench that has the plugin has the family's cases |
| `describe_object(index, sub, symbols)` | `str` | What the device's own firmware calls this object, from the symbol tables. This name wins wherever the object is shown — object table, favourites, signal plot, trace and the report's step line — and the EDS name stands in where a plugin gives none. An object dictionary is a historical document, right when it was written and carried forward ever since; the headers are what the firmware's authors call the thing today, and they are what somebody greps. Return `""` for an address the headers do not name |
| `object_fields(symbols)` | `dict[str, list[Field]]` | How to read an object's value symbolically — a whole-value enum, fields packed into one word, or a flag register |
| `object_units(symbols)` | `dict[str, Quantity]` | What an object's number means physically: `"0x2007:02" -> Quantity("cN", 0.1)`. The one thing about an object no EDS can answer — a file says UNSIGNED16 and stops there. Used wherever the value is shown: beside the raw number in the object table, in a report line, and as the default for a panel field that gives no unit of its own |
| `addressing_provider()` | `AddressingProvider \| None` | Session identity for (re-)addressing runs (`$session` in flows); first plugin wins. Its `flow` names the plugin flow a fresh workspace addresses with, when the plugin brings more than one |
| `demo_hooks()` | `list[DemoHook]` | Device-side protocol simulation on the demo bus, so vendor flows run hardware-free |
| `trace_decoders()` | `list[TraceDecoder]` | Decoding for vendor-specific frames in the trace monitor |
| `stats_providers()` | `list[StatsProvider]` | Blocks of measured numbers under the Stats view of the trace, assembled from the frames the bench records. A device family's own measurement telegram — task load, timings, reserves — is neither a CANopen object nor a frame count, and a single trace row is not where anybody reads it |
| `device_panels()` | `list[DevicePanel]` | Sidebar boxes for a device family — front-panel mirror, virtual buttons, status LEDs |
| `object_panels()` | `list[Path]` | Packaged `*.panel.yaml` files: the Objects page's panel view, where a device's values appear as named boxes with the unit and scaling no EDS carries ([panel-format.md](panel-format.md)). Read from the package, never copied into a workspace |
| `emcy_codes()` | `dict[int, str]` | Vendor-/profile-specific EMCY error-code texts, merged over the built-in CiA-301 table (plugin wins on conflict) |
| `emcy_mec_text(mec)` | `str` | What the device calls the manufacturer error code — the number in the five manufacturer bytes of an EMCY, which the standard leaves entirely to the device. The bench reads the frame, this names what it found. `""` for a code the plugin does not know; first plugin with an answer wins |
| `actions(bench)` | `dict[str, callable]` | Extra API actions, dispatched as `<plugin>.<action>` — collision-free with core actions |
| `step_types()` | `list[StepType]` | Extra flow/test-case step primitives, referenced in YAML as `<plugin>.<key>` |
| `swdl_strategy()` | `SwdlStrategy \| None` | Real firmware-download protocol replacing the core simulation — the transfer itself, the phase and the failure it reports per node, and what Stop does; first plugin wins |
| `mcp_tools()` | `list[McpTool]` | Extra tools on the bench's MCP endpoint, listed as `<plugin>_<name>` ([mcp.md](mcp.md)) |
| `mcp_instructions()` | `str` | What an AI assistant should know about the plugin's devices, appended to the MCP server's instructions |

A plugin's action is dispatched on the event loop with the browser
waiting for it to return, so anything that has to wait for the device
belongs in `bench.spawn(coro)` rather than in a sleep: a press that reads
the device again a second later must not stop the bench for that second.

The helper base classes (`AddressingProvider`, `DemoHook`,
`TraceDecoder`, `DevicePanel`, `StepType`, `SwdlStrategy`, `McpTool`) are defined
next to `BenchPlugin` in `canopen_bench/plugin.py`, each with docstrings
covering the exact contract.

### Symbol tables

Object indices, sub-indices and enum values are whatever the firmware
calls them. Keeping a second copy of those numbers in the tool is how a
bench ends up writing to the wrong object after a firmware change, so
`symbol_dirs()` points at the device's own C headers instead and the core
parses them (`canopen_bench/symbols.py`).

They are used in both directions: `$eObjIdx_LampControl` in a
test case or flow resolves **at load time**, so a typo makes the file
invalid in the catalog rather than failing mid-run; and a value read back
can be rendered as `Running (4)` rather than `0x04`.

Headers are copied into `<workspace>/symbols/<plugin>/` on every start,
over whatever is there: a header is part of its plugin the way its panels
are, and both are read from the package. The firmware actually under test
goes in beside them under a name of its own and is left alone — that is
what the folder is for besides looking at.

Only a small subset of C is accepted: enums (including implicit
successors and constant expressions over symbols already parsed, so
`(eLamp_Off << 8)` works) and `#define` constants. Anything else is
reported with file and line rather than guessed — a table that is subtly
wrong is worse than no table.

#### Two families in one bench

The per-plugin subdirectory is also what keeps two vendors' `eObjIdx`
apart, and that is what lets two device families share a bench. Everything
a plugin owns reads the tables *as its own headers read them*: its hooks
(`object_fields`, `object_units` and `describe_object` are handed that
view as their `symbols`), the test cases and flows it ships, and the
devices whose EDS its `seed_eds()` rows name. Where its own headers define
a name or a table, they win; what another family defines is visible only
where the own headers define neither that name nor that symbol's table.
So `$eObjIdx_LampControl` in one family's case means that family's, however
the other one's `eObjIdx` is written — and its cases keep loading when a
second family arrives, instead of turning ambiguous for want of a prefix
they were never written with.

What no plugin owns reads the bench-wide tables, which are every directory
merged: a test case in the TestCases folder that nobody ships, a device
whose EDS no plugin seeded. There a name that two directories define
differently stops resolving bare, and `$<origin>:NAME` — the directory's
name, as in `$acme:eObjIdx_LampControl` — is the way through. A plugin's
own code, such as an action, a device panel or an MCP tool, should ask
`bench.symbols_for("<plugin name>")` rather than `bench.symbols`, for the
same reason its hooks are handed that view.

A directory under `symbols/` that no installed plugin owns any more is
still read. The folder is somebody's, and the headers of a firmware under
test live there too, so nothing deletes what an uninstalled plugin left
behind. Where such a directory defines names differently from another one,
the state log says so. It does not disturb an installed plugin —
that reads its own headers first — but a file nobody ships needs
`$<that directory>:NAME` for those names, or the directory has to go.

### Object fields

`symbol_dirs()` gives the bench the device's names; `object_fields()`
says which name belongs to which value. The common case is one enum for
a whole object, but the same construct covers the awkward ones — two
fields packed into a byte, an enum living in bits 16..23 of a word, one
channel of several, a flag register — by adding a mask:

```python
def object_fields(self, symbols):
    return {"0x2007:09": [Field("eStatus", mask=0x0F, label="state"),
                          Field("eLamp", mask=0x30, label="lamp")],
            "0x2102:11": [Field("eFlags", flags=True)]}
```

`shift` defaults to the mask's lowest set bit. `flags=True` switches from
"the value names one thing" to "each set bit names one thing".

Deriving these from a naming convention is a plugin's business, not the
core's — the convention belongs to whoever writes the headers.

Which device an answer is for is decided by its EDS file. A plugin whose
`seed_eds()` names rows is a device family, and a device assigned one of
those files is its own: its fields, units, object names and EMCY texts come
from that plugin — and from the plugins that seed no EDS at all, which own
no devices, so what they know is about all of them. Another family's answers
are left out, since the same address regularly means something else there.
A device whose EDS no plugin seeded (one uploaded by hand, the generic base)
gets what every plugin says, as it always did.

The test list follows the same rule. The cases a family's plugin ships
(`testcase_dirs()`) are listed while one of that family's devices is
selected, or none at all, or one that no family owns; with only another
family's devices selected they are left out. Cases of one's own in the
TestCases folder, and those a plugin without devices ships, are always
listed.

Two things the renderer will not do. It never replaces the number with a
name: the value column keeps showing the number in the operator's chosen
base, with the reading beside it. And it never drops bits — a value no
symbol names shows as `?0x7`, bits outside every mask as `+0x80`. An
unexplained bit in a status word is exactly what someone needs to see.

A field whose bits are all clear reads as `none`, not as `?0x0`. Zero in
a lane is not an unreadable value, it is a lane the device has not set —
and on a register of four lanes, `?0x0` said "unreadable" three times
where nothing was there at all.

### Stats blocks

A `TraceDecoder` names one row from one frame. A measurement that arrives
as a *sequence* of frames — a report opened by one telegram and closed by
another, with a value per function code in between — cannot be put
together there, and its result is a table rather than a row. That is what
`stats_providers()` is for.

A `StatsProvider` has three moments and they are deliberately separate:

```python
class LoadStats(StatsProvider):
    key, title = "load", "Controller load"

    def observe(self, cob, data):     # every recorded frame, exactly once
        ...

    def render(self, bench):          # every snapshot; must not touch the bus
        return {"note": "12 reports",
                "fields": [{"label": "Heap free", "value": "12 480 B"}],
                "tables": [{"title": "Tasks",
                            "cols": [{"label": "Task"},
                                     {"label": "Load %", "align": "r"}],
                            "rows": [["worker", "12.34"]]}]}

    def reset(self):                  # connect, and trace clear
        ...
```

A block may also carry controls — `controls: [{id, label, title?}]`
together with `action` — drawn as small buttons beside its heading, each
dispatching that action with its own `id`. What a measurement is started
and stopped by belongs next to the measurement: somebody reading the
numbers should not have to know which object turns them on. The core
neither knows nor checks what a control does, exactly as with a panel's
buttons.

`observe()` sees live frames only, each exactly once and in bus order: it
sits in the drain, where the queue is emptied, not in the view — so a
pause does not hide frames from it. Frames can still be lost on the wire,
so a provider has to survive a gap in what it is assembling rather than
assume a complete sequence.

A capture that is opened is read by a **second** provider, asked for with
`fresh()` (the default builds another of the same class). The one the
bench holds goes on counting the bus and is never handed the file: a file
added to a session is a number nobody can see is wrong. A provider whose
`fresh()` gives back `self` is left out of captures entirely, and the
state log says so — a missing block is a gap, two measurements added
together is not. A capture's block carries no controls: those act on the
bus, and beside numbers read out of a file they would offer to change
something the reading is not about.

Every cell is a string the plugin has already formatted, unit included —
the core lays the block out and learns nothing about the device from it.
The only thing said about a column is whether it holds numbers
(`align: "r"`). `render()` runs on every snapshot, the same rule a panel's
does: format what is already counted, never read the bus. A provider that
raises is hidden for the rest of the session and logged once.

### Device panels

A plugin cannot ship frontend code — and should not be able to, since
code injected into the page can do everything the page can. Instead a
`DevicePanel` returns a *description* and the core renders it: a small
vector canvas, up to four buttons around it, a row of LEDs. None of that
vocabulary mentions any device; which devices a panel applies to is the
plugin's own `matches()`, and the core never learns a device name.

Every part is optional, because partial capability is normal: a family
whose display cannot be read contributes buttons and no canvas, one that
only signals state contributes LEDs alone. An LED's `on` is tri-state —
`True`, `False`, or `None` for "cannot be read", which renders as a
neutral ring rather than as dark. Showing an unreadable LED as off would
turn a missing capability into a wrong measurement. A canvas primitive
and an LED both take `blink` (`"slow"`/`"fast"`), for the case where the
device is flashing the element rather than merely showing it — an
element drawn statically because the description had no word for
"flashing" reads as a different device state than the real one.

`render()` runs on every snapshot and must not touch the bus. It formats
cached values — **`bench.device_value(key)`** for a picture of the device,
which is what was last read or written and not a value the operator has
typed or ticked and not sent yet (`bench.obj_vals` holds those too);
reads and writes belong in the
plugin's `actions()`, which the panel's buttons and its refresh control
dispatch. That is what keeps a visible panel from quietly becoming a
poll loop.

What such an action reads goes in through **`bench.remember(key, value)`**
(`key` as `"0x2007:01"`), never straight into `bench.obj_vals`. That one
call is what puts the value in the object table with its age *and* in
the workspace database under the device's serial number — which is what
brings it back when the device is selected again. A value written into
the table directly lasts until the next device switch and no longer;
that is how a display panel's whole reading used to vanish.

Pass the node that was read as well — **`bench.remember(key, value,
node)`** — whenever the answer can arrive after the selection may have
moved on: a read off the event loop, a re-read scheduled for later. The
value then goes to that device's record, and into the table only while
that device is still the one shown. Without it, it lands under whichever
device is selected by then.

**`shown(bench, dev)`** is called when a click in the device list makes
`dev` the device the panels show — picked, or next in line after the one
shown was let go. A panel that mirrors something the device changes by
itself, a display, may read it there, once, instead of drawing what was
last known of it: what comes back from the database is whatever was read
last, by anyone — a test case one block of it in a menu, days ago. It
runs on the event loop inside the click, so start the read with
`bench.spawn` rather than wait for it. Most panels leave it empty.

### Firmware download

A real download takes minutes, and a `SwdlStrategy` runs where the UI
does. So `start()` hands the work to `bench.spawn(coro)` and returns,
and `step()` — called every tick while `bench.swdl_run` — stays cheap
and only watches. A strategy that flashes inside `step()` stops the tick
loop, and with it the trace, the heartbeat watch and the page that was
meant to show the progress.

The page draws three things per node, all written by the strategy:
`bench.swdl_prog[node]` (0..100), `bench.swdl_phase[node]` — the phase
in words, "erasing", "flashing", "verifying" — and `bench.swdl_err[node]`,
which turns that node's row red and prints the reason. `swdl_done` means
the run is over, not that it went well; the errors say which nodes it
went badly for. **Stop** dispatches `swdl_stop`, which reaches
`SwdlStrategy.stop(bench)`: cooperative, so a transfer in flight finishes
its segment and the strategy leaves the device somewhere it can describe
— and gives whoever is left unfinished an `swdl_err`.

The bytes come out of a folder. The SWDL page lists
`paths["fw"]` — configurable on the Setup page, by default
`<workspace>/firmware`, and in practice often the build output of the
firmware project — and asks every plugin what each file in it is
(**`describe_firmware(path)`**). Return `{ver, tag?, meta?}` for a file
of your format and `None` for everything else; the first plugin with an
answer describes the file, and one nobody claims is listed greyed out
and cannot be selected. The answer is cached until that file changes on
disk, so reading the file here — a header, a magic number, a length — is
what the hook is for. The drop zone on the page writes into the same
folder, under the name the file was dropped with, and selects it if
something knows it; the ✕ beside a file deletes it from there again.

What the operator picked is then **`bench.fw_path()`**: the selected
file, or `None` when the selection is one of the entries `firmware()`
lists, which have no file behind them. A strategy reads the bytes there
and parses them itself — the format is the vendor's, and the core never
looks inside.

The image goes down through **`bus.sdo_download(node, index, sub, data,
progress=..., timeout=...)`** — a segmented CiA-301 domain download that
puts the bytes on the wire in the order they are given. `sdo_write` will
not do: it takes a hex *string* and reads it as one little-endian number,
which arrives at the device backwards. `progress(sent, total)` is called
after every chunk and returning False cancels the transfer, which is how
a strategy's `stop()` reaches the bytes; `timeout` lends this one
transfer a longer response timeout, for the steps that answer in seconds
rather than milliseconds (an erase).

A download that sends the image as PDOs instead — one frame for many
devices, no answer per frame — sends a block through
**`bus.send_frames(cob, payloads, stop=..., gap=...)`**, from a worker
thread (`asyncio.to_thread`). One call per block, not one per frame: a
frame per call from the event loop costs a thread hop and a timer tick
each, and `asyncio.sleep` between frames sleeps a Windows timer tick of up
to 15 ms however little it is asked for. The frames go out as fast as the
adapter takes them — a full transmit queue is waited out, not reported as
a lost adapter — `stop()` is asked before every frame, and `gap` is a
least time between two frames that the sending thread keeps exactly, for
a receiver that cannot take them back to back. It returns how many went
out.

Which of the two a run uses is `bench.swdl_mode`, "sdo" or "pdo". A
strategy names the one it would rather run in its class attribute
**`preferred_mode`** (default "sdo"). The MCP endpoint's `swdl` tool uses
it whenever the assistant names no mode; the page and the test-case step
keep their own default.

## Minimal example

A plugin that adds one trace decoder and one custom step type:

```python
# cob_acme/plugin.py
from canopen_bench.plugin import BenchPlugin, StepType, TraceDecoder


class AcmeStatusDecoder(TraceDecoder):
    name = "acme-status"

    def decode(self, cob, data):
        if cob == 0x7A0 and len(data) >= 2:
            return {"dec": "ACME status", "val": f"0x{data[1]:02X}"}
        return None  # not ours — let other decoders try


class BlinkStep(StepType):
    key = "blink"  # YAML: - acme.blink: {times: 3}

    def label(self, val):
        return f"blink x{val.get('times', 1)}"

    async def execute(self, bench, bus, node, val, regs, builtins):
        for _ in range(int(val.get("times", 1))):
            bus.send_raw(0x7A0, bytes([node, 0x01]))
        return "ok", ""


class AcmePlugin(BenchPlugin):
    name = "acme"

    def trace_decoders(self):
        return [AcmeStatusDecoder()]

    def step_types(self):
        return [BlinkStep()]
```

Install it (`pip install -e .`) and restart the bench — the decoder is
active in the trace, and flows can use `- acme.blink: {times: 3}`.

## Testing without hardware

Pair your protocol code with a `DemoHook` that simulates the device
side on the demo bus: `on_raw_frame` and `press_button` for the raw
telegrams, `on_sdo_read`, `on_sdo_write` and `on_sdo_download` for a
protocol that speaks SDO. Those three are asked before the EDS store is
and answer `None` for anything that is not theirs, so a hook can serve
objects no EDS describes — a bootloader's do not exist until it is
running — and leave every other object to the demo device. With one of
those a firmware download runs end to end without hardware. Every device
on the demo bus answers through the same hooks, so a hook asks
`bus.profile(node)` — the registry row the device was made from — and
acts on its own family's devices only. For a public,
worked example of a plugin package — python-can driver plus adapter
card, entry points, tests — see
[`plugins/cob-cpcusb/`](../plugins/cob-cpcusb/) (MIT) in this
repository.
Its driver also works without the bench: the package imports the
adapter card only through the entry point, so it can leave
`canopen-bench` out of its dependencies.
