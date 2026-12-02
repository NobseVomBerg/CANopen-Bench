"""Extension API: device-/vendor-specific packages plug into the bench.

A plugin is a pip package that registers a ``BenchPlugin`` subclass under
the ``canopen_bench.plugins`` entry-point group::

    [project.entry-points."canopen_bench.plugins"]
    myvendor = "cob_myvendor.plugin:MyVendorPlugin"

Installing the package activates it — there is no configuration step. The
core stays vendor-neutral; everything a specific device family or machine
builder needs (adapter cards, EDS registry seeds, addressing flows,
firmware catalogs) arrives through these hooks. See docs/extending.md
for the guide; the docstrings below are the authoritative reference for
each hook's contract.
"""
from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .bus.interface import SdoResult
from .values import Field, Quantity

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "canopen_bench.plugins"


class AddressingProvider:
    """Vendor-specific addressing support the core cannot supply
    generically: the session identity that (re-)addressing runs broadcast
    and that flows reference as ``$session``. The core without a provider
    still addresses via the shipped standard-LSS flow — it just has no
    session identity, and flows using ``$session`` fail with a clear
    message."""

    name = "unnamed"
    #: the flow file, one of the plugin's ``flow_dirs()``, a workspace
    #: addresses with until somebody picks another; "" leaves it to the
    #: core, which takes the plugin's flows in the order of their names
    flow = ""

    def new_session(self, db) -> bytes:
        """Return the session identity bytes for one addressing run.
        Called once per run; ``db`` is the workspace ``Db`` for persistent
        state (master serial, sequence counters, ...)."""
        raise NotImplementedError


class DemoHook:
    """Simulates the device side of a vendor protocol on the demo bus, so
    vendor flows can run hardware-free. Hooks receive the ``EdsDemoBus``
    instance and use its small simulation API (``queue_raw``, ``renumber``,
    ``device_nodes``, ``profile``, ``set_nmt``, ``emit_emcy``, ``session``)."""

    name = "unnamed"

    def on_raw_frame(self, bus, cob: int, data: bytes) -> bool:
        """A flow sent a raw frame (``can_send``). Return True when this
        hook handled it — remaining hooks are skipped."""
        return False

    def press_button(self, bus) -> bool:
        """The operator pressed a demo device button (Setup page, demo mode
        only). Return True when handled."""
        return False

    def on_sdo_read(self, bus, node: int, index: str, sub: str) -> SdoResult | None:
        """The device side of a vendor protocol that answers over SDO — a
        bootloader is the example: the objects it serves exist while it
        runs and nowhere in the EDS, and what it answers depends on what
        was written to it before.

        Return an ``SdoResult`` to answer this read, or None for "not
        mine" — then the next hook is asked and the EDS store answers
        last, exactly as without any hook.
        """
        return None

    def on_sdo_write(self, bus, node: int, index: str, sub: str,
                     value: str) -> SdoResult | None:
        """A write that the vendor protocol takes as a command rather than
        as a value (see ``on_sdo_read``). ``SdoResult`` or None."""
        return None

    def on_sdo_download(self, bus, node: int, index: str, sub: str,
                        data: bytes) -> SdoResult | None:
        """A block of bytes written to one object (``bus.sdo_download`` —
        a firmware image on its way into a bootloader). ``SdoResult`` or
        None."""
        return None


class TraceDecoder:
    """Interprets vendor-specific frames for the trace monitor — e.g. the
    button-teach telegrams 0x780/0x781/0x783 that generic CANopen decoding
    leaves blank."""

    name = "unnamed"

    def decode(self, cob: int, data: bytes) -> dict | None:
        """Return {dec?, obj?, val?} to fill the trace row's columns, or
        None when this decoder doesn't recognize the frame. Called for
        every frame that reaches the trace; keep it fast."""
        return None


class StatsProvider:
    """A block of numbers in the Stats view of the trace, assembled from
    the frames the bench records. A device family's own measurement
    telegram carries figures that are neither a CANopen object nor a frame
    count — and one row of the trace is not where anybody reads them.

    The core lays the block out and learns nothing else: the plugin
    formats every value, unit included, and hands over strings. What the
    numbers mean, and which frames they were assembled from, stays with
    whoever knows the device.

    The three moments are deliberately separate. ``observe()`` sees the
    bus, ``render()`` shows what was counted, ``reset()`` says when the
    counting starts over. A ``TraceDecoder`` is none of these: it names
    one row from one frame, and a measurement spread over a sequence of
    frames cannot be put together there.
    """

    #: namespaced as "<plugin name>.<key>" in the snapshot
    key = "unnamed"
    #: block heading
    title = "Statistics"

    def observe(self, cob: int, data: bytes) -> None:
        """One recorded frame, exactly once, in the order the bus carried
        it.

        Live frames only. A loaded or imported capture is a view, not a
        recording: it leaves the live record untouched and never reaches
        the frame counters beside this block, so it does not reach this
        either. Called for every frame while connected — keep it fast, and
        return rather than raise on a frame that is not yours.
        """

    def render(self, bench) -> dict | None:
        """The block for the current snapshot, or None to show nothing.

        Runs on every snapshot and must not touch the bus — it formats
        what ``observe()`` has already counted. Keys, all optional:

        ``note``    one line under the heading.
        ``fields``  [{label, value, hint?}] — single numbers, drawn as a
                    wrapping row above the tables.
        ``tables``  [{title?, cols: [{label, align?}], rows: [[cell, ...]]}]
                    — ``align`` is "r" for a column of numbers. Cells are
                    strings the plugin has formatted; a row shorter than
                    ``cols`` leaves the remaining cells blank.
        ``controls`` [{id, label, title?}] with ``action`` — small buttons
                    beside the heading. Clicking dispatches ``action``
                    (normally one of this plugin's own namespaced actions)
                    with {id}. What a measurement is started and stopped
                    by belongs next to the measurement: an operator who
                    can read the numbers here should not have to know
                    which object turns them on. The core neither knows
                    nor checks what a control does — the action does the
                    talking to the device, and must not block (see
                    ``bench.spawn``).

        A provider that raises is dropped for the rest of the session and
        logged once; it can never take a snapshot (and with it the whole
        UI) down.
        """
        return None

    def reset(self) -> None:
        """Start over: on connect, and when the trace is cleared — the two
        moments the frame counters beside this block are cleared too. A
        block that kept counting through them would report a span the
        numbers next to it no longer cover."""

    def fresh(self) -> StatsProvider:
        """A second provider of this kind, for reading an opened capture.

        The one the bench holds is counting the live bus and must never be
        handed a file's frames on top of that, so a capture gets its own.
        The default builds another of the same class; override it when
        construction needs arguments. Returning ``self`` is refused — the
        capture is then simply not analysed, which is a missing block
        rather than two measurements added together.
        """
        return type(self)()


class DevicePanel:
    """A panel for the sidebar, below the Devices box, for device families
    the core cannot know anything about: a front-panel mirror, virtual
    buttons, status LEDs. The core renders a declarative description and
    holds no device knowledge — which devices a panel applies to is
    entirely ``matches()``.

    Everything in the description is optional, because partial capability
    is the norm: a family whose display cannot be read over CAN
    contributes buttons and no canvas, one that only signals state
    contributes LEDs alone. A panel describing none of the three is not
    rendered.

    A panel that mirrors a physical device belongs to the real bus. On the
    demo adapter (``bench.demo``) there is no device behind the values, so
    such a panel should render nothing and leave the field to the core's
    own generic stand-in — a picture of a front panel assembled from
    made-up numbers is not a demo of anything. Panels that invent no
    measurement of their own are free to show up in demo mode.

    ``render()`` is called on every snapshot and must not touch the bus —
    it reads cached values (``bench.obj_vals``) and formats them. Bus
    access belongs in the plugin's own ``actions()``, triggered by the
    panel's buttons or its refresh action, so that showing a panel never
    turns into polling a device. A panel that raises is dropped for the
    rest of the session and logged once; it can never take a snapshot
    (and with it the whole UI) down.
    """

    #: namespaced as "<plugin name>.<key>" in the snapshot
    key = "unnamed"
    #: box heading, e.g. "Display"
    title = "Panel"

    def matches(self, dev: dict, eds: dict | None) -> bool:
        """True if this panel applies to ``dev`` — a row of ``bench.devices``
        ({node, name, sn, fw, eds, variant, nmt, ...}). ``eds`` is that
        device's registry row (``db.eds_list()``) or None when it has no
        EDS assigned."""
        return False

    def shown(self, bench, dev: dict) -> None:
        """``dev`` has just become the device the panels show: a click in
        the device list picked it, or let go of the one shown before it. A
        panel that mirrors something the device changes by itself (a
        display, say) may read it here, once, rather than draw what was
        last known of it. Most panels do nothing. Called on the event loop,
        inside the click: start a read with ``bench.spawn``, do not wait
        for it here."""

    def render(self, bench, dev: dict) -> dict | None:
        """The panel contents for the current snapshot, or None to show
        nothing this tick. Keys, all optional:

        ``canvas``  {w, h, fg?, bg?, draw: [...]} — a small vector display.
                    Primitives: {t: "line", p: [x1,y1,x2,y2], w?, c?},
                    {t: "poly", p: [x1,y1,x2,y2,...], fill?, w?, c?},
                    {t: "text", x, y, s, size?, tl?, c?}. ``tl`` squeezes
                    the glyphs into exactly that width, for a display whose
                    legends are printed into fixed cells — without it a
                    plugin laying out a row has to guess font metrics that
                    are the browser's to pick, and lands differently
                    elsewhere. ``c`` is "fg", "dim"
                    (fg at reduced opacity) or a literal CSS colour;
                    ``fg``/``bg`` are literal colours, since a physical
                    display's own colours do not follow the page theme.
                    Any primitive may carry ``blink``: "slow" or "fast" —
                    an element the device itself is flashing, the same
                    vocabulary as an LED's.
        ``buttons`` [{id, slot, label, title?}] — ``slot`` is "tl", "bl",
                    "tr" or "br", placing the button left or right of the
                    canvas. Clicking dispatches ``buttonAction`` with
                    {node, btn: id}; shift-click adds long: true.
        ``buttonAction`` the action name for the above, normally one of
                    this plugin's own namespaced actions.
        ``leds``    [{c, on, blink?, title?}] — ``c`` is a CSS colour,
                    ``on`` is True (lit), False (dark) or None (**not
                    readable**, rendered as a neutral ring, never as
                    dark). ``blink`` is "slow" or "fast".
        ``caption`` one line under the canvas — a mode, a screen name,
                    whatever the device says about itself that is not part
                    of the picture. Keep it out of the canvas: that one
                    mirrors the device, and text the device is not showing
                    has no business in it.
        ``refresh`` action name for the box's refresh control; omitted
                    means no refresh control.
        """
        return None


@dataclass
class McpTool:
    """A tool on the bench's MCP endpoint (``/mcp``, canopen_bench/mcp.py)
    for an AI assistant driving the bench. ``run(bench, args)`` gets the
    arguments the client sent and returns anything JSON can carry, or an
    awaitable of it; an exception becomes an error result whose message
    the assistant reads, so say what to do differently. A plugin's tools
    are listed as ``<plugin name>_<name>``."""

    name: str
    description: str
    run: Callable[[Any, dict], Any]
    #: JSON-Schema ``properties`` of the arguments
    params: dict = field(default_factory=dict)
    required: tuple[str, ...] = ()
    #: only looks — nothing on the bus, the devices or the instruments changes
    read_only: bool = False


class StepType:
    """A flow/test-case step primitive contributed by a plugin, referenced
    in YAML as ``<plugin name>.<key>`` (e.g. ``- acme.block_download:
    {...}``). This is how vendor protocols that exceed the built-in
    primitives (block/segmented transfers, checksums, >8-byte sequences)
    become available to flows without core changes."""

    key = "unnamed"

    def validate(self, val) -> str | None:
        """Schema check at parse time; return an error text or None.
        Default: accept anything."""
        return None

    def label(self, val) -> str:
        """Progress line for the run display ("step 3/9 <label>")."""
        return self.key

    async def execute(self, bench, bus, node, val, regs, builtins) -> tuple[str, str]:
        """Run the step inside the shared VM. Return ("ok" | "fail" |
        "error" | "jump", reason/target) like the built-in primitives;
        resolve values via ``canopen_bench.core._resolve(value, regs,
        builtins)``. Exceptions are caught and turn into ERROR.

        ``builtins`` also answers ``$line``: the number the report prints
        for this step, which is the file's own line. A step that puts a
        marker on the bus sends that, and a trace and a report then meet
        on one number instead of on a count of steps."""
        raise NotImplementedError


class SwdlStrategy:
    """Firmware-download implementation behind the SWDL page. The core
    ships a simulation (``core.SimSwdlStrategy``); a real vendor download
    protocol replaces it via ``BenchPlugin.swdl_strategy()``. All state
    lives on the bench (``swdl_run``/``swdl_done``/``swdl_prog``/
    ``swdl_phase``/``swdl_err``/``fw_sel``/``swdl_mode``), so the UI stays
    snapshot-driven.

    A real download takes minutes, and everything here runs on the event
    loop: ``start()`` hands the work to ``bench.spawn(coro)`` and returns,
    and ``step()`` — which keeps being called every tick while
    ``swdl_run`` — stays cheap, watching the task rather than doing the
    transfer. A strategy that flashes inside ``step()`` stops the tick
    loop, and with it the trace, the heartbeat watch and the page that is
    meant to show the progress.

    What the page shows per node: ``swdl_prog[node]`` 0..100,
    ``swdl_phase[node]`` the phase in words ("erasing", "flashing"), and
    ``swdl_err[node]`` the reason a node did not make it — a node with an
    entry there is drawn as failed. ``swdl_done`` means the run is over,
    not that it went well; ``swdl_err`` says which nodes it went badly
    for.
    """

    name = "unnamed"
    #: the transfer to use when nobody names one: "sdo" (device after
    #: device) or "pdo" (all at once). What an AI assistant gets from the
    #: MCP endpoint's ``swdl`` tool; the page and the test-case step keep
    #: their own default.
    preferred_mode = "sdo"

    def start(self, bench) -> None:
        """Begin a download to ``bench.sel_devices`` — set ``swdl_run``,
        reset progress, log. Guards (already running, empty selection)
        happen before this is called."""
        raise NotImplementedError

    def step(self, bench) -> None:
        """Called once per tick (~0.8 s) while ``bench.swdl_run`` — drive
        ``bench.swdl_prog`` per node (0..100) and clear ``swdl_run`` /
        set ``swdl_done`` when finished."""
        raise NotImplementedError

    def stop(self, bench) -> None:
        """The operator pressed Stop. Cooperative: this asks, it does not
        kill — a transfer in flight finishes its segment, the strategy
        leaves the device in a state it can say something about, and
        whoever is left unfinished gets an ``swdl_err``. Default: nothing,
        which is what a strategy that cannot be interrupted should do."""


class BenchPlugin:
    """Base class for extension packages. Every hook is optional and
    defaults to "contributes nothing" — subclasses override only what
    they provide. Hooks are read once at ``Bench`` construction."""

    #: short identifier, used in logs
    name = "unnamed"

    def adapters(self) -> list[dict]:
        """Extra adapter cards (same dict shape as ``data.ADAPTERS``).
        Plugin cards are listed before the built-in ones."""
        return []

    def adapter_backends(self) -> dict[str, tuple]:
        """Adapter key -> (python-can interface name, default channel) for
        the cards this plugin adds; merged into ``CanopenBus``'s mapping.
        The python-can backend itself ships separately via python-can's own
        ``can.interface`` entry-point group.

        A third element may carry a dict of further keyword arguments for
        the backend, for adapters the pair cannot describe (the built-in
        Vector entry needs ``app_name``). Pairs stay valid — nothing that
        worked before has to change."""
        return {}

    def seed_eds(self) -> list[dict]:
        """EDS registry rows ({file, dev, ident, code, enabled}), added to
        the workspace registry on every start where no row names the file
        yet — a row the operator disabled or edited stays as it is. The
        files themselves come with ``eds_dirs()``, or are uploaded/copied
        by the user as usual.

        The rows also say whose devices are whose. A plugin that names rows
        is a device family, and a device assigned one of its EDS files is
        its own: what the object table, the panels, a report line and the
        trace say about it — fields, units, object names, EMCY texts — comes
        from this plugin, and from the plugins that name no rows (they have
        no devices of their own, so what they know is about all of them),
        never from another family's. The two families may well use the same
        address for different things. The same goes for the symbol tables:
        a device reads them as this plugin's own headers read them
        (``Bench.symbols_for``). A device whose EDS no plugin names — one
        uploaded by hand, the generic base — has no owner, and every plugin
        answers for it, as it always did.

        Two optional keys carry what the EDS panel would otherwise have to
        be told by hand, row by row:

        ``commands``
            The SDO commands offered for this device. One marked
            ``development: true`` is left out of the Production view.
        ``variant``
            ``{index, sub, map?}`` — where the device keeps its variant
            number, so a scan reads it and the run report says which
            variant it ran against. Without ``map`` the value the device
            answers is the variant; with it, the answer is looked up
            there first. Every manufacturer puts this somewhere else,
            which is why it is per-row config and not an app-wide idea.
        """
        return []

    def firmware(self) -> list[dict]:
        """Firmware library entries with no file behind them
        (``{ver, tag?, meta?}``) — listed after the firmware folder,
        which is where files live (``describe_firmware``). Having no
        file, they answer to their version: that is the name the page
        selects them by, and ``bench.fw_path()`` is None while one of
        them is selected."""
        return []

    def describe_firmware(self, path: Path) -> dict | None:
        """What one file in the firmware folder is. The format of a
        firmware file is the vendor's — magic bytes, a header, a version
        somewhere inside it — and the core knows none of that: it knows
        the folder, lists what is in it and asks here.

        Return ``{"ver": str, "tag"?: str, "meta"?: str}`` for a file of
        this vendor's format — ``ver`` is what the page calls it, ``tag``
        a short marker beside it ("latest"), ``meta`` a line of detail
        (size, build date, what the header says it is). Return None for
        anything else, including a file of this format that is damaged:
        a file nobody claims is listed as unknown and cannot be selected,
        which is the honest answer. First plugin with an answer wins.

        Called per file, and again whenever that file changed on disk —
        reading it here is fine, the result is cached until it does.
        """
        return None

    def object_fields(self, symbols) -> dict[str, list[Field]]:
        """How to read an object's value symbolically: "0x2007:09" -> the
        fields packed into it (``canopen_bench/values.py``). A whole-value
        enum needs only a table name; anything nested — two fields in a
        byte, a byte lane, a flag register — is the same construct with a
        mask.

        ``symbols`` is the parsed symbol table, so a plugin can derive
        these from its headers instead of writing them out: a naming
        convention that ties a table to an object, a mask that the header
        itself names. That derivation is the plugin's business, not the
        core's — the convention belongs to whoever writes the headers.

        It is the table as this plugin's own headers read it: what they
        define wins, and a name another plugin defines differently does not
        become ambiguous for it. Two families that both have an ``eObjIdx``
        each get their own here. The answer is used for the devices this
        plugin owns (see ``seed_eds``) and for those nobody owns — another
        family's devices are described by that family.
        """
        return {}

    def object_units(self, symbols) -> dict[str, Quantity]:
        """What an object's number *means* physically: "0x2007:02" ->
        ``Quantity("cN", 0.1)`` — the unit it is read in and the factor
        between the stored number and that reading.

        The one thing about an object that no EDS can answer. A file says
        UNSIGNED16 and stops there; that the sixteen bits are tenths of a
        centinewton is in the device's documentation, and this is where
        that reaches the bench. (CiA profiles do define SI-unit objects
        here and there, but a manufacturer area never has them, and that
        is where the values somebody watches actually live.)

        Declared once per address and used wherever the value is shown:
        the object table prints the reading beside the raw number, a
        report line says what a step's answer means, and a panel field
        that gives no unit of its own takes this one — so a panel need
        not repeat what is already written down here.

        ``symbols`` is the parsed symbol table, for a plugin whose
        headers name the scaling factors (``object_fields`` gets it for
        the same reason) — as this plugin's own headers read it, and the
        answer is used for the same devices (see ``object_fields``).
        """
        return {}

    def describe_object(self, index: str, sub: str, symbols) -> str:
        """What the device's own firmware calls this object, or "".

        The bench already names an object from the EDS, which is what the
        operator sees on the device. This is the other name: the identifier
        in the headers, which is what somebody reading the firmware searches
        for. Where a plugin can supply it, the report step line carries it
        instead of the EDS name, because a test case is written against the
        firmware and its author is the person the line has to serve.

        Deriving it from a symbol table means knowing that vendor's naming
        convention (``eObj<index>_<sub>`` and the like), which is exactly
        what the neutral core must not assume — hence a hook rather than a
        rule. ``index`` and ``sub`` arrive as hex strings ("0x2345", "0x01").

        ``symbols`` is the parsed table the bench is actually working from —
        the workspace copy, which is the firmware under test rather than
        whatever the plugin was packaged with. Same argument as
        ``object_fields``, and for the same reason: an operator who dropped
        in newer headers expects the names to follow. It is the table as
        this plugin's own headers read it, too (see ``object_fields``), and
        the name is asked for only on the devices this plugin owns and those
        nobody owns: another family's device is named by that family.
        """
        return ""

    def symbol_dirs(self) -> list[Path]:
        """Directories with the device's own C headers, parsed into symbol
        tables (indices, sub-indices, enum values — see
        ``canopen_bench/symbols.py``).

        Copied into the workspace on every start, over whatever is there:
        a header belongs to its plugin the way its panels do, and the
        plugin is where an edit to one belongs. A header no plugin ships —
        the firmware actually under test, under a name of its own — is
        left where it was put.
        """
        return []

    def emcy_mec_text(self, mec: int) -> str:
        """What the device calls this manufacturer error code, or ``""``.

        The five manufacturer bytes of an EMCY are the device's own and
        the standard says nothing about what is in them, so the bench
        reads the frame and the plugin names what it found — the same
        split as an object's address and its name. First plugin with an
        answer wins.
        """
        return ""

    def testcase_dirs(self) -> list[Path]:
        """Directories with the family's own system test cases (``*.yaml``,
        format v2, ``docs/ablaeufe/testfall-format.md``).

        Copied into the folder the test-case catalog reads, by the same
        rule as the headers: a plugin's own file is written over on every
        start, one nobody ships is left alone. A bench that has the plugin
        has the family's cases, without copying a folder around.
        """
        return []

    def flow_dirs(self) -> list[Path]:
        """Directories with packaged flow files (*.yaml, format v2).
        Copied into the workspace flows dir on every start, over the copy
        there where it differs, so an update arrives; a flow of one's own
        goes in under another name."""
        return []

    def addressing_provider(self) -> AddressingProvider | None:
        """The session-identity provider for addressing runs, or None.
        With several plugins the first provider (entry-point order) wins."""
        return None

    def demo_hooks(self) -> list[DemoHook]:
        """Device-side protocol simulations to install on the demo bus."""
        return []

    def trace_decoders(self) -> list[TraceDecoder]:
        """Decoders for vendor-specific frames in the trace monitor."""
        return []

    def stats_providers(self) -> list[StatsProvider]:
        """Blocks of measured numbers for the Stats view of the trace,
        assembled from the frames the bench records."""
        return []

    def device_panels(self) -> list[DevicePanel]:
        """Sidebar panels for device families this plugin recognizes —
        front-panel mirrors, virtual buttons, status LEDs."""
        return []

    def eds_dirs(self) -> list[Path]:
        """Directories with the device family's own EDS files, copied into
        the workspace EDS folder like flows and headers — and like those,
        over the copy there on every start; an EDS of one's own goes in
        under another name.

        ``seed_eds()`` registers the rows; this brings the files those rows
        name. Without it a fresh bench has a registry pointing at nothing
        and somebody has to carry the files from one machine to the next,
        which is the thing a plugin exists to stop.

        A copy, not a read-through: the file in the workspace is the EDS
        the devices on this bench actually answer to, and it regularly
        moves ahead of the packaged one. Editing it there has to stick.
        """
        return []

    def object_panels(self) -> list[Path]:
        """Packaged panel files (``*.panel.yaml``, or the directories
        holding them): the Objects page's panel view, where a device's
        values appear as named boxes instead of a numeric table — with the
        unit and the scaling an EDS does not carry
        (``canopen_bench/panelspec.py``).

        Read out of the package, never copied into the workspace. A panel
        describes the device the plugin was built for, so it belongs to
        the plugin's version the way its flows belong to the firmware they
        address — and a file seeded into every workspace is a file someone
        has to carry from bench to bench once it changes.

        The panel that matches the selected device wins; plugin panels are
        asked before the core's own, so a vendor panel replaces the
        general-purpose one for its own devices rather than competing
        with it.
        """
        return []

    def emcy_codes(self) -> dict[int, str]:
        """Vendor-/profile-specific EMCY error-code texts, merged over the
        CiA-301 table (``data.EMCY_CODES``); on conflict the plugin text
        wins. Keys are 16-bit error codes — exact values or 0xXX00 class
        entries that catch every unlisted code of that class (lookup:
        exact, then ``code & 0xFF00``, then ``code & 0xF000``)."""
        return {}

    def actions(self, bench) -> dict[str, callable]:
        """Extra API actions, name -> handler(params). Dispatched as
        "<plugin name>.<action name>" so plugin actions can never collide
        with core act_* handlers. ``bench`` is the Bench instance the
        handlers may operate on."""
        return {}

    def step_types(self) -> list[StepType]:
        """Extra flow/test-case step primitives, referenced in YAML as
        "<plugin name>.<key>"."""
        return []

    def swdl_strategy(self) -> SwdlStrategy | None:
        """Replacement firmware-download implementation, or None to keep
        the core simulation. With several plugins the first one wins."""
        return None

    def mcp_tools(self) -> list[McpTool]:
        """Extra tools on the bench's MCP endpoint, listed as
        "<plugin name>_<tool name>"."""
        return []

    def mcp_instructions(self) -> str:
        """What an assistant should know about this extension's devices
        before it uses the tools — added to the endpoint's instructions,
        which a client reads once when it connects."""
        return ""


def _installed_at(ep) -> str:
    """Where an entry point's package sits, in enough detail to tell two
    installations of the same package apart. Best effort: the message this
    feeds is a diagnostic, so a metadata backend that cannot answer costs
    a vaguer sentence, not the startup."""
    try:
        dist = ep.dist
        return f"{dist.name} {dist.version} in {dist.locate_file('')}"
    except Exception:
        return str(ep.value)


def _loaded_from(plugin: BenchPlugin) -> str:
    """The file the code actually came from — which is the question, once
    the same package is installed in two places. Import resolution follows
    ``sys.path``, not the entry-point list, so this can name a different
    installation than the one whose version the UI shows."""
    module = sys.modules.get(type(plugin).__module__)
    return str(getattr(module, "__file__", "?"))


def unmet_requirements(requires) -> list[tuple[str, str | None]]:
    """Which of a distribution's ``Requires-Dist`` lines this Python does not
    meet, as ``(requirement, version found or None)`` — the requirement in
    the form pip takes, e.g. ``pyusb>=1.2``.

    A wheel uploaded under Setup > Extensions is unpacked, not installed, so
    nothing fetched what it needs; this is how the bench can say so instead
    of a traceback. An optional extra is not asked (nobody asked for it),
    nor is a line whose environment marker does not hold here (a package
    for another platform). A line that cannot be parsed is skipped rather
    than reported: this feeds a diagnostic, and a wrong one is worse than
    none.
    """
    out: list[tuple[str, str | None]] = []
    for text in requires or ():
        try:
            req = Requirement(text)
        except InvalidRequirement:
            continue
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        # the extras stay: pip installs what they pull in only when asked
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        want = f"{req.name}{extras}{req.specifier}"
        have = _installed_version(req.name)
        if have is None:
            out.append((want, None))
            continue
        # read here rather than inside the comparison: one packaging release
        # raises on a version it cannot parse, the next answers "not in
        # range" — which would call a package too old for having an odd name
        try:
            version = Version(have)
        except InvalidVersion:
            continue      # a version packaging cannot read: nothing said beats a guess
        if req.specifier and not req.specifier.contains(version, prereleases=True):
            out.append((want, have))
    return out


def _installed_version(name: str) -> str | None:
    """The version of ``name`` this Python runs, None where it is not
    installed. The bench's own is the version it runs as: started from a
    checkout without being installed it has no metadata, and is no less
    present for that."""
    if canonicalize_name(name) == "canopen-bench":
        from . import __version__
        return __version__
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def pip_command(wanted: list[str]) -> str:
    """The command that installs ``wanted`` into the Python running the
    bench — named by its path, because the ``python`` a console finds first
    need not be this one. Quoted where the path has a space; each
    requirement quoted, since ``>`` is a redirection in every Windows shell."""
    exe = sys.executable or "python"
    head = f'"{exe}"' if " " in exe else exe
    return f"{head} -m pip install " + " ".join(f'"{w}"' for w in wanted)


def describe_unmet(unmet: list[tuple[str, str | None]]) -> str:
    """One sentence: what is missing or too old, and how to add it."""
    what = ", ".join(f"{want} ({'found ' + have if have else 'not installed'})"
                     for want, have in unmet)
    return (f"needs {what} — {pip_command([want for want, _ in unmet])}, "
            f"then restart the bench")


def _unmet_of(ep) -> list[tuple[str, str | None]]:
    """``unmet_requirements`` of an entry point's distribution; nothing where
    the metadata cannot be asked (a diagnostic must not fail the startup)."""
    try:
        return unmet_requirements(ep.dist.requires)
    except Exception:
        return []


def load_plugins(note=None) -> list[BenchPlugin]:
    """Discover and instantiate all installed plugins, sorted by entry-point
    name for a stable order. A broken plugin is logged and skipped — it must
    never take the bench down. A plugin that cannot load is said in the
    state log too (``note``), with what it lacks where a missing dependency
    is the reason.

    A name that appears twice is loaded once, and ``note`` is told about
    it. Two installations of the same package both register their entry
    point — a wheel uploaded under Setup > Extensions and the same package
    installed into the environment is the way this happens — and loading
    both would give one bench two of every hook: two sidebar panels, every
    seeded EDS row twice, every trace frame decoded twice.

    Which of the two the import then resolves to is decided by ``sys.path``
    and not by this list, so the message names both places and the file the
    code came from. That last one is the point: the version shown under
    Extensions belongs to one installation and the running code may be the
    other, which looks exactly like a change that did not arrive.
    """
    plugins: list[BenchPlugin] = []
    try:
        entry_points = sorted(metadata.entry_points(group=ENTRY_POINT_GROUP),
                              key=lambda ep: ep.name)
    except Exception:  # metadata backends misbehaving — run without plugins
        log.exception("plugin discovery failed — continuing without plugins")
        return plugins
    seen: dict[str, str] = {}
    for ep in entry_points:
        where = _installed_at(ep)
        if ep.name in seen:
            message = (f"PLUGIN {ep.name!r} is installed twice — {where} is "
                       f"ignored, {seen[ep.name]} is used. Which one runs is "
                       f"decided by sys.path, so the version shown may belong "
                       f"to the other; remove one of the two")
            log.warning("%s", message)
            if note:
                note(message)
            continue
        seen[ep.name] = where
        try:
            plugin = ep.load()()
        except Exception as exc:
            # Said in the bench's own log, not only on a console nobody
            # watches. A missing dependency is the usual cause — a wheel
            # uploaded under Setup > Extensions brings none — and then the
            # traceback is noise: what is missing, and how to add it, is
            # the whole message.
            unmet = _unmet_of(ep)
            if unmet:
                message = f"PLUGIN {ep.name!r} cannot load: it {describe_unmet(unmet)}"
                log.error("%s", message)
            else:
                message = f"PLUGIN {ep.name!r} failed to load — {type(exc).__name__}: {exc}"
                log.exception("plugin %r failed to load — skipped", ep.name)
            if note:
                note(message)
            continue
        plugins.append(plugin)
        log.info("loaded plugin %r (%s) from %s",
                 ep.name, ep.value, _loaded_from(plugin))
    return plugins
