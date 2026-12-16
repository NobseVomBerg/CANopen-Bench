"""Real ``BusInterface`` implementation backed by the ``canopen`` library.

Adapter-agnostic: which python-can backend actually moves the bytes is
selected purely by the ``interface`` string passed to ``connect()`` — the
built-in ``virtual`` bus (used in tests, no hardware) or any python-can
interface (``ixxat``, ``pcan``, ``socketcan``, or one registered by a
separately installed driver package such as ``cob-cpcusb``). This class
contains no adapter-specific logic beyond asking a SocketCAN interface for
its bitrate before opening it (``socketcan.py``); bench plugins extend the
adapter-key mapping via the ``extra_backends`` constructor argument.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime

import can
import canopen

from .interface import NO_SERIAL, BusInterface, FoundDevice, Frame, SdoResult, pace_frames
from .socketcan import link_problem

#: what python-can's IXXAT backend raises from recv() while the controller is
#: past its error warning limit: frames of ours went unacknowledged — every
#: other node restarting at once, say. The controller keeps working
_WARNING_LIMIT = "warning limit"
#: such a warning counts as a lost bus only once nothing has been received
#: for this long; frames still coming in say the bus is alive
WARNING_GRACE_S = 5.0
#: and it is said at most this often: alone on the bus the controller repeats
#: an unacknowledged frame thousands of times a second, and every repetition
#: can come back as one more warning
WARNING_REPEAT_S = 60.0
# python-can logs each of those error frames at WARNING, which is that many
# lines on the console; the bench says the warning itself (on_warning)
logging.getLogger("can.ixxat").setLevel(logging.ERROR)

# app adapter key (canopen_bench.data.ADAPTERS) -> python-can interface name,
# default channel, and any further keyword arguments that backend needs
_ADAPTER_BACKENDS: dict[str, tuple[str, str | int | None, dict]] = {
    "ixxat": ("ixxat", 0, {}),  # VCI channel index — python-can expects an int here
    "pcan": ("pcan", "PCAN_USBBUS1", {}),
    # Vector VN1600 family. ``app_name=None`` addresses the hardware channel
    # by its global index; python-can's default ("CANalyzer") would instead
    # look the channel up through an application entry in Vector's Hardware
    # Config, which need not exist on a machine carrying only the free XL
    # driver — and that free driver is the whole point of supporting these.
    "vector": ("vector", 0, {"app_name": None}),
    # whatever the Linux kernel drives as a network interface (bus/socketcan.py)
    "socketcan": ("socketcan", "can0", {}),
}

_WINDOWS = sys.platform == "win32"
#: python-can loads vxlapi64.dll from PATH once, when it first imports its
#: Vector backend, and then says only that it could not
VECTOR_DLL_HINT = ("needs Vector's device driver and vxlapi64.dll (XL Driver Library) in a "
                   "folder on PATH, e.g. C:\\Windows\\System32 — restart the bench after adding it")


def _channel_kwargs(chosen: str | int | None, default: str | int | None) -> dict:
    """How to address the channel the operator picked, as keyword
    arguments for ``Network.connect`` — ``{}`` for "use the default".

    Three forms, because the question has three honest answers. A device
    identity is what ``channels()`` offers and what survives
    re-enumeration: ``"<serial>:<port>"``, or ``"serial=<serial>"`` for an
    adapter with a single port that only its serial number tells from a
    second one (CPC-USB) — kept as text there, because a serial number
    need not be a number. Anything else is a plain channel, typed
    after the backend's default, because the backends disagree about what
    a channel even is — IXXAT and Vector count with integers, PCAN names
    them ("PCAN_USBBUS1"), and a string where an int belongs fails inside
    the driver with a message about neither.
    """
    if chosen is None or str(chosen).strip() == "":
        return {}
    text = str(chosen).strip()
    if text.startswith("serial="):
        rest = text[len("serial="):].strip()
        return {"serial": rest} if rest else {}
    serial, sep, port = text.partition(":")
    if sep and serial.isdigit() and port.isdigit():
        return {"serial": int(serial), "channel": int(port)}
    if isinstance(default, int):
        try:
            return {"channel": int(text, 0)}
        except ValueError:
            return {}  # not a number where one is required: keep the default
    return {"channel": text}


def _backend_entry(value: tuple) -> tuple[str, str | int | None, dict]:
    """Normalise one backend mapping entry.

    Plugins have always returned ``(interface, channel)`` pairs from
    ``adapter_backends`` and keep working unchanged; the third element
    carrying extra keyword arguments is optional, and was added because
    Vector needs one (``app_name``) that the pair had no room for.
    """
    interface, channel, *rest = value
    return interface, channel, dict(rest[0]) if rest else {}


_NMT_COMMAND_BY_KEY = {
    "start": "OPERATIONAL",
    "preop": "PRE-OPERATIONAL",
    "stop": "STOPPED",
    "reset": "RESET",
    "resetcomm": "RESET COMMUNICATION",
}

_SCAN_SETTLE_S = 0.5  # time to let SDO responses to a broadcast scan trickle in

#: How long an estimate of the driver-clock offset is used before it has to
#: be earned again (see ``CanopenBus.poll_frames``).
#:
#: The offset is the smallest gap seen between a frame's hardware stamp and
#: our reading it, because everything else in that gap is queueing. Taken
#: over all time, though, that minimum can only ever fall — and the adapter's
#: crystal is not the PC's. A hundred ppm apart is ordinary for the part and
#: comes to a third of a second an hour, all of it in one direction, so RX
#: frames slid steadily earlier until a response was stamped before the
#: request that caused it. Five minutes of that is ~30 ms, which is exactly
#: what it looked like on the bench.
#:
#: So the minimum is taken over a window and re-earned in the next one. It
#: still drops the moment a better sample arrives; it can now also rise, by
#: at most a window's worth of drift at a time — half a millisecond at
#: 100 ppm, far below anything the panel shows.
_TS_WINDOW_S = 5.0

# canopen's state names -> the device list's labels (core.NMT_STATE), which the demo bus
# reports too. INITIALISING is also canopen's "no heartbeat seen yet"; a device that has
# just answered the scan's SDOs is past it, and the next heartbeat corrects the guess.
_NMT_STATE_LABELS = {
    "OPERATIONAL": "Operational",
    "PRE-OPERATIONAL": "Pre-Operational",
    "STOPPED": "Stopped",
    "INITIALISING": "Pre-Operational",
}

# canopen heartbeat states -> the tokens used by the test-step format
_NMT_STATE_TOKENS = {
    "OPERATIONAL": "operational",
    "PRE-OPERATIONAL": "pre-operational",
    "STOPPED": "stopped",
    "INITIALISING": "boot",
}


def _hex_to_bytes(value: str) -> bytes:
    """"0x00260001" -> b'\\x01\\x00\\x26\\x00' (little-endian, width from digit count)."""
    digits = value.strip().removeprefix("0x").removeprefix("0X") or "0"
    if len(digits) % 2:
        digits = "0" + digits
    return int(digits, 16).to_bytes(len(digits) // 2, "little")


def _bytes_to_hex(data: bytes) -> str:
    if not data:
        return "0x00"
    return "0x" + format(int.from_bytes(data, "little"), f"0{len(data) * 2}X")


def _first_abort(exc: canopen.SdoAbortedError) -> canopen.SdoAbortedError:
    """The abort a download really ended with.

    A server that aborts halfway — a bootloader refusing an image header — leaves the stream
    unfinished, and leaving it closes it: the buffer is flushed and an unfinished segmented
    download gets one more segment. The server, done with the transfer, answers that with an
    abort of its own (0x05040001, unknown command), and python-canopen raises that one in
    place of the first. The first is still on the chain, and it is the one that says why."""
    first, seen = exc, exc.__context__
    while seen is not None:
        if isinstance(seen, canopen.SdoAbortedError):
            first = seen
        seen = seen.__context__
    return first


def _abort_text(exc: canopen.SdoAbortedError) -> str:
    text = canopen.SdoAbortedError.CODES.get(exc.code, "")
    return f"0x{exc.code:08X}" + (f" {text}" if text else "")


#: How much of a domain download is handed to the SDO stream at once. The
#: wire carries 7 bytes per segment whatever this is — the chunk only
#: decides how often the caller's ``progress`` hears about it.
_DOWNLOAD_CHUNK = 4096

#: How long one send waits for room in the adapter's transmit queue.
#: IXXAT waits for it when a send carries a timeout and fails at once when
#: it does not (post instead of send), and its queue holds 16 frames — a
#: burst fills that within microseconds, and keeps it full while it runs.
_TX_WAIT_S = 0.1
#: How long a send keeps retrying a frame the adapter refuses before that
#: counts as the adapter gone. PCAN refuses a full queue outright and has
#: no timeout to wait with; a full queue empties within a few frame times
#: even at 10 kbit/s, an adapter that was unplugged does not.
_TX_GIVE_UP_S = 1.0
#: pause between two such retries
_TX_RETRY_S = 0.0005


def _send_waiting(net: canopen.Network, msg: can.Message) -> None:
    """Put one frame into the adapter's transmit queue, waiting for room
    in it rather than failing on a full one — for *every* frame this bench
    sends, not only a burst's.

    A full queue is not a moment a sender can count on missing. A burst
    keeps it full for as long as it runs, and it is still full when the
    burst returns: returning means the last frame is *queued*, not on the
    wire. The SDO write that closes a firmware block goes out right then,
    and posted without a timeout it met the full queue and took the whole
    connection down with it, a few blocks into a download.

    Raises the adapter's error once it has refused for ``_TX_GIVE_UP_S`` —
    that is an adapter gone, and the caller's to report.
    """
    give_up = None
    while True:
        bus = net.bus
        if bus is None:
            raise RuntimeError("Not connected to CAN bus")
        try:
            with net.send_lock:
                bus.send(msg, timeout=_TX_WAIT_S)
            return
        except can.CanError:
            now = time.monotonic()
            give_up = give_up or now + _TX_GIVE_UP_S
            if now >= give_up:
                raise
            time.sleep(_TX_RETRY_S)


@contextmanager
def _response_timeout(node: canopen.RemoteNode, timeout: float | None) -> Iterator[None]:
    """Lend one transfer its own SDO response timeout.

    ``RESPONSE_TIMEOUT`` is a property of the client, so the old value has
    to come back even when the transfer raised: the next caller is asking
    about an ordinary object and would otherwise wait out an erase's
    patience for it.
    """
    if timeout is None:
        yield
        return
    previous = node.sdo.RESPONSE_TIMEOUT
    node.sdo.RESPONSE_TIMEOUT = timeout
    try:
        yield
    finally:
        node.sdo.RESPONSE_TIMEOUT = previous


class _TraceListener(can.Listener):
    """Feeds the trace monitor independently of canopen's own Notifier.

    ``network.bus.recv()`` would race canopen's internal ``can.Notifier``
    thread for the same messages (it already drains the bus to dispatch
    SDO/NMT/heartbeat handling) and would starve most of the time. Being a
    second listener on the same Notifier gets every frame without
    interfering with protocol handling.

    The queue holds ``(direction, message, arrival)`` tuples: the Notifier
    delivers RX only, our own TX frames are injected by the send hook
    installed in ``CanopenBus.connect``. ``arrival`` is wall-clock
    ``time.time()`` at reception — driver timestamps are not trusted to be
    epoch-based (see ``poll_frames``).
    """

    def __init__(self, maxlen: int = 16384,
                 deliver: Callable[[int, bytes], None] | None = None) -> None:
        # sized to the tick-loop drain (4096 frames / 0.8 s): absorbs full-bus
        # bursts between polls instead of silently dropping the oldest frames
        self.queue: deque[tuple[str, can.Message, float]] = deque(maxlen=maxlen)
        self.deliver = deliver  # BusInterface._deliver: a frame for someone listening

    def on_message_received(self, msg: can.Message) -> None:
        self.queue.append(("RX", msg, time.time()))
        if self.deliver is not None and not (msg.is_error_frame or msg.is_remote_frame):
            self.deliver(msg.arbitration_id, bytes(msg.data))

    def stop(self) -> None:
        pass


def _check_but_warnings(network: canopen.Network) -> Callable[[], None]:
    """``Network.check`` that lets a tolerated warning pass. canopen raises
    the rx thread's last exception again before every send, handled or not,
    so the next SDO after a warning ``_ErrorListener`` let pass would fail
    as a lost bus. Anything else still raises."""
    check = network.check

    def check_but_warnings() -> None:
        notifier = network.notifier
        exc = notifier.exception if notifier is not None else None
        if exc is None or _WARNING_LIMIT not in str(exc).lower():
            check()
    return check_but_warnings


class _ErrorListener(can.Listener):
    """Turns a dying Notifier rx thread into an automatic disconnect.

    python-can calls ``on_error`` when ``bus.recv()`` raised (adapter
    unplugged, driver gone — e.g. IXXAT ``VCIError: … disconnected
    communication port``). Without a handler the rx thread just dies with a
    traceback on stderr and the app keeps believing it is connected; with
    one, the exception counts as handled and ``report`` (→
    ``CanopenBus._connection_lost``) tears the bus down and tells the
    service layer.

    An error warning is no lost bus. While frames still come in (the last
    one less than ``WARNING_GRACE_S`` ago) it goes to ``warn``, at most once
    per ``WARNING_REPEAT_S``, and the bus stays: a download that sends every
    device into its bootloader at once leaves our frames unacknowledged for
    a second or two. On a bus that has gone quiet it is reported as lost.
    """

    def __init__(self, report: Callable[[Exception], None],
                 warn: Callable[[Exception], None] | None = None) -> None:
        self._report = report
        self._warn = warn
        self._last_rx = time.monotonic()
        self._warned_at = -WARNING_REPEAT_S

    def on_message_received(self, msg: can.Message) -> None:
        self._last_rx = time.monotonic()

    def on_error(self, exc: Exception) -> None:
        now = time.monotonic()
        if (self._warn is not None and _WARNING_LIMIT in str(exc).lower()
                and now - self._last_rx < WARNING_GRACE_S):
            if now - self._warned_at >= WARNING_REPEAT_S:
                self._warned_at = now
                self._warn(exc)
            return
        self._report(exc)
        # recv() on a dead port raises instantly, so until the teardown
        # thread stops the Notifier its rx loop would spin at full CPU
        time.sleep(0.05)

    def stop(self) -> None:
        pass


def _shutdown_network(network: canopen.Network) -> None:
    """Best-effort ``Network.disconnect()`` that a dead interface can't derail.

    Once the adapter is gone, every teardown step may raise (PDO/periodic
    stops try to send, ``bus.shutdown()`` talks to the driver), and
    ``Network.check()`` at the end re-raises the rx thread's stored
    exception even after an otherwise clean teardown. Fall back to stopping
    Notifier and bus individually so no rx thread is left running.
    """
    try:
        network.disconnect()
        return
    except Exception:
        pass
    try:
        if network.notifier is not None:
            network.notifier.stop(1.0)
    except Exception:
        pass
    try:
        if network.bus is not None:
            network.bus.shutdown()
    except Exception:
        pass
    network.bus = None


class CanopenBus(BusInterface):
    """One instance per attached adapter, real CANopen protocol via ``canopen.Network``."""

    def __init__(self, extra_backends: dict[str, tuple] | None = None) -> None:
        self.network: canopen.Network | None = None
        self._trace: _TraceListener | None = None
        self._ts_offset: float | None = None  # relative driver clock → epoch, per connection
        self._ts_win_min: float | None = None  # smallest gap in the window running now
        self._ts_win_start = 0.0
        self._ts_bias = 0.0  # what causality had to add on top of the estimate
        self._sdo_sent: dict[int, float] = {}  # node-id → host time of our last SDO request
        #: how long an SDO transfer waits for each answer, in seconds — the
        #: setup page's SDO timeout. A transfer that needs longer (an erase
        #: holds its answer for seconds) lends itself its own
        #: (_response_timeout); everything else gets this one
        self.sdo_timeout = 0.5
        self.adapter = ""
        self.bitrate = 500
        self.channel: str | int | None = None  # what the last connect actually opened
        self.serial: int | str | None = None   # ... and on which device, where one was named
        self._detach_lock = threading.Lock()  # one winner detaches the network
        # built-in mapping plus adapter keys contributed by bench plugins
        self._backends = {key: _backend_entry(value) for key, value
                          in (_ADAPTER_BACKENDS | (extra_backends or {})).items()}

    # -- lifecycle --------------------------------------------------------
    def channels(self, adapter: str) -> list[dict]:
        """What this adapter's driver says is there:
        ``[{value, label, open}]``, empty when the backend cannot
        enumerate (or nothing is attached). ``open`` is what it takes to
        open that entry — merged into the connect call as it is.

        Worth asking, because the number in a channel field means
        something different per backend and the wrong one does not fail:
        it opens something quiet.

        ``value`` names the *device*, not its place in a list. On Vector
        the obvious number — the global channel index — is a position in
        the driver's enumeration, and that position moves: a VN1630A that
        was 0 and 1 came back as 7 and 8 after the bench was powered down
        and up. A setting stored as 7 then points at whatever is seventh
        next week, which is the same silent failure one level up. Serial
        number and the port printed on the housing do not move, and
        python-can resolves the pair itself.
        """
        interface = self._backends.get(adapter, ("", None, {}))[0]
        if not interface:
            return []
        try:
            found = can.detect_available_configs(interface)
        except Exception:  # a driver that is not installed, or does not enumerate
            return []
        out: list[dict] = []
        for cfg in found:
            name = str(getattr(cfg.get("vector_channel_config"), "name", "") or "").strip()
            hw, serial = cfg.get("hw_channel"), cfg.get("serial")
            channel = cfg.get("channel")
            if serial and isinstance(hw, int):
                value, open_with = f"{serial}:{hw}", {"serial": int(serial), "channel": hw}
            elif channel is not None:
                value, open_with = str(channel), {"channel": channel}
            elif serial:
                value, open_with = f"serial={serial}", {"serial": str(serial)}
            else:
                continue
            parts = [name or (f"channel {channel}" if channel is not None else ""),
                     # the number printed on the housing, which is the one
                     # the cable goes into and counts from one
                     f"port {hw + 1}" if isinstance(hw, int) else "",
                     f"SN {serial}" if serial else ""]
            out.append({"value": value, "label": " · ".join(p for p in parts if p),
                        "open": open_with})
        return out

    def connect(self, adapter: str, bitrate: int, channel: str | int | None = None) -> None:
        if adapter not in self._backends:
            raise ValueError(f"unknown adapter: {adapter}")
        if self.network is not None:
            self.disconnect()

        interface, default_channel, extra = self._backends[adapter]
        kwargs: dict = {"interface": interface, "bitrate": bitrate * 1000, **extra}
        if default_channel is not None:
            kwargs["channel"] = default_channel
        # after the default, so a chosen device identity replaces it whole
        # (serial + port, rather than a position in the driver's list)
        kwargs |= _channel_kwargs(channel, default_channel)
        # SocketCAN takes its bitrate from the OS and python-can drops ours
        # silently — a mismatch would open fine and hear nothing
        problem = (link_problem(str(kwargs.get("channel", "")), bitrate)
                   if interface == "socketcan" else "")
        if problem:
            raise ConnectionError(problem)
        network = canopen.Network()
        self._install_listeners(network)
        try:
            network.connect(**kwargs)
        except can.CanInterfaceNotImplementedError as exc:
            if interface == "vector" and _WINDOWS:
                raise ConnectionError(f"{exc} — {VECTOR_DLL_HINT}") from exc
            raise

        self.network = network
        self.adapter = adapter
        self.bitrate = bitrate
        self.channel = kwargs.get("channel")
        self.serial = kwargs.get("serial")
        self._ts_offset = self._ts_win_min = None
        self._ts_bias = 0.0
        self._sdo_sent.clear()

    def _install_listeners(self, network: canopen.Network) -> None:
        """All listener wiring, before ``network.connect()`` starts the
        Notifier: the trace feed plus the error listener that turns a dead
        interface into an automatic disconnect."""
        self._install_trace(network)
        network.listeners.append(_ErrorListener(self._connection_lost, self._warning))
        network.check = _check_but_warnings(network)

    def _install_trace(self, network: canopen.Network) -> None:
        """Wire the trace monitor into a network: the RX listener (must be
        appended before ``network.connect()`` starts the Notifier) and the
        TX send hook — the Notifier only sees received frames, so our own
        outgoing traffic (SDO requests, NMT commands, ...) is mirrored into
        the trace queue at send time."""
        self._trace = _TraceListener(deliver=self._deliver)
        network.listeners.append(self._trace)
        trace = self._trace

        # canopen's own send_message, with the one change that matters:
        # the frame waits for room in the transmit queue (_send_waiting)
        # instead of being posted into it. Every SDO, NMT and raw frame
        # goes through here.
        def send_and_trace(can_id: int, data, remote: bool = False):
            now = time.time()
            trace.queue.append(("TX", can.Message(
                arbitration_id=can_id, data=bytes(data),
                is_extended_id=can_id > 0x7FF, is_remote_frame=remote,
                timestamp=now), now))
            _send_waiting(network, can.Message(
                arbitration_id=can_id, data=bytes(data),
                is_extended_id=can_id > 0x7FF, is_remote_frame=remote))
            network.check()

        network.send_message = send_and_trace

    def _detach(self) -> canopen.Network | None:
        """Atomically take ownership of the network for teardown; every
        other caller (deliberate disconnect vs. connection-lost, possibly
        racing from different threads) then sees ``None`` and backs off."""
        with self._detach_lock:
            network, self.network = self.network, None
            self._trace = None
        return network

    def disconnect(self) -> None:
        network = self._detach()
        if network is not None:
            _shutdown_network(network)

    def _warning(self, exc: Exception) -> None:
        """Past the error warning limit while frames still come in: said,
        and the bus stays (``_ErrorListener``). From the rx thread."""
        on_warning = self.on_warning
        if on_warning is not None:
            on_warning(str(exc).strip() or type(exc).__name__)

    def _connection_lost(self, exc: Exception) -> None:
        """The interface vanished mid-session (adapter unplugged, driver
        gone). Called from the Notifier's rx thread (via ``_ErrorListener``)
        or from a failing send path; safe to call repeatedly — only the
        first caller acts.

        The teardown runs on its own thread: ``Notifier.stop()`` joins the
        rx thread, so it must never run *on* that thread — and the send
        paths get their (failed) result back without waiting on driver
        timeouts. ``on_lost`` fires first so the UI flips immediately.
        """
        network = self._detach()
        if network is None:  # never connected, already lost, or a deliberate disconnect won
            return
        reason = str(exc).strip() or type(exc).__name__
        on_lost = self.on_lost

        def teardown() -> None:
            try:
                if on_lost is not None:
                    on_lost(reason)
            finally:
                _shutdown_network(network)

        threading.Thread(target=teardown, name="can-teardown", daemon=True).start()

    def bus_state(self) -> str:
        net = self.network
        if net is None or net.bus is None:
            return ""
        try:
            return net.bus.state.name.lower()  # can.BusState: ACTIVE/PASSIVE/ERROR
        except Exception:  # not every python-can backend implements .state
            return ""

    # -- discovery --------------------------------------------------------
    def scan(self, node_from: int = 1, node_to: int = 127) -> list[FoundDevice]:
        net = self.network
        if net is None:
            return []
        try:
            net.scanner.reset()
            net.scanner.search(limit=node_to)
            time.sleep(_SCAN_SETTLE_S)

            found: list[FoundDevice] = []
            for node_id in sorted(net.scanner.nodes):
                if not (node_from <= node_id <= node_to):
                    continue
                found.append(self._describe(self._node(net, node_id), node_id))
            return found
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            raise ConnectionError("CAN interface lost") from exc

    def identify(self, node: int) -> FoundDevice | None:
        net = self.network
        if net is None:
            return None
        try:
            target = self._node(net, node)
            # the identity first: a device that does not answer it is asked
            # nothing else — one timeout rather than five
            vendor = self._try_upload(target, 0x1018, 1)
            product = self._try_upload(target, 0x1018, 2) if vendor else None
            if not (vendor and product):
                return None
            return self._describe(target, node, (vendor, product))
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            return None

    def _describe(self, node: canopen.RemoteNode, node_id: int,
                  ident: tuple[bytes | None, bytes | None] | None = None) -> FoundDevice:
        """What the scan reads from one device (A-02, phase 3), in the
        scan's order. ``ident`` is the (vendor, product) pair where the
        caller has read it already."""
        name = self._read_string(node, 0x1008, 0) or f"node {node_id:02d}"
        fw = self._read_string(node, 0x100A, 0) or "?"
        sn_bytes = self._try_upload(node, 0x1018, 4)
        sn = _bytes_to_hex(sn_bytes) if sn_bytes else NO_SERIAL
        vendor, product = ident if ident is not None else (
            self._try_upload(node, 0x1018, 1), self._try_upload(node, 0x1018, 2))
        # canonical identity format: minimal hex width (core.normalize_identity),
        # NOT _bytes_to_hex — its fixed width would never match the EDS registry
        identity = (
            f"0x{int.from_bytes(vendor, 'little'):X}"
            f"·0x{int.from_bytes(product, 'little'):X}"
            if vendor and product else "?"
        )
        state = node.nmt.state
        return FoundDevice(node=node_id, name=name,
                           nmt=_NMT_STATE_LABELS.get(state, state.title()),
                           fw=fw, sn=sn, identity=identity)

    def _node(self, net: canopen.Network, node_id: int) -> canopen.RemoteNode:
        """Get (or lazily register) the RemoteNode for a node ID.

        sdo_read/sdo_write/nmt can address any node the UI knows about —
        e.g. from a saved setup — without requiring a scan() to have run
        first in this session. Takes the network as a parameter so callers
        keep using the same instance they null-checked, even if the bus is
        detached concurrently by ``_connection_lost``.
        """
        if node_id not in net:
            net.add_node(node_id)
        node = net[node_id]
        node.sdo.RESPONSE_TIMEOUT = self.sdo_timeout
        return node

    def _try_upload(self, node, index: int, sub: int) -> bytes | None:
        try:
            return node.sdo.upload(index, sub)
        except (canopen.SdoAbortedError, canopen.SdoCommunicationError):
            return None

    def _read_string(self, node, index: int, sub: int) -> str:
        data = self._try_upload(node, index, sub)
        if not data:
            return ""
        return data.decode("ascii", errors="replace").rstrip("\x00")

    # -- commands ----------------------------------------------------------
    def nmt(self, command: str, node: int | None = None) -> None:
        net = self.network
        if net is None:
            return
        state = _NMT_COMMAND_BY_KEY[command]
        try:
            target = net.nmt if node is None else self._node(net, node).nmt
            target.state = state
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)

    def nmt_state(self, node: int) -> str:
        net = self.network
        if net is None:
            return "?"
        try:
            return _NMT_STATE_TOKENS.get(self._node(net, node).nmt.state, "?")
        except Exception:  # unknown node / no heartbeat seen yet
            return "?"

    def send_raw(self, cob: int, data: bytes) -> None:
        net = self.network
        if net is None:
            return
        try:
            net.send_message(cob, data)  # runs through the TX trace hook
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)

    def send_frames(self, cob: int, payloads, stop=None, gap: float = 0.0) -> int:
        """A burst that waits for the adapter instead of failing on it —
        every frame through ``_send_waiting``, which waits out a full
        transmit queue and gives up only on an adapter that keeps refusing.
        A frame per ``send_raw`` would do the same now, one thread hop and
        one trace-hook call per frame slower.

        Mirrored into the trace like every frame this bus sends, once it
        went out.
        """
        net = self.network
        if net is None:
            return 0
        trace = self._trace
        extended = cob > 0x7FF

        def one(data: bytes) -> bool:
            msg = can.Message(arbitration_id=cob, data=bytes(data), is_extended_id=extended)
            try:
                _send_waiting(net, msg)
            except (can.CanError, OSError, RuntimeError) as exc:
                self._connection_lost(exc)
                return False
            if trace is not None:
                now = time.time()
                msg.timestamp = now
                trace.queue.append(("TX", msg, now))
            return True

        return pace_frames(payloads, one, stop, gap)

    def sdo_read(self, node: int, index: str, sub: str,
                 timeout: float | None = None) -> SdoResult:
        net = self.network
        if net is None:
            return SdoResult(ok=False, abort="0x05030000 not connected")
        try:
            target = self._node(net, node)
            with _response_timeout(target, timeout):
                data = target.sdo.upload(int(index, 16), int(sub, 16))
        except canopen.SdoAbortedError as exc:
            return SdoResult(ok=False, abort=_abort_text(exc))
        except canopen.SdoCommunicationError:
            return SdoResult(ok=False, abort="0x05040000 timeout")
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            return SdoResult(ok=False, abort="connection lost")
        return SdoResult(ok=True, value=_bytes_to_hex(data))

    def sdo_write(self, node: int, index: str, sub: str, value: str,
                  timeout: float | None = None) -> SdoResult:
        net = self.network
        if net is None:
            return SdoResult(ok=False, abort="0x05030000 not connected")
        try:
            target = self._node(net, node)
            with _response_timeout(target, timeout):
                target.sdo.download(int(index, 16), int(sub, 16), _hex_to_bytes(value))
        except canopen.SdoAbortedError as exc:
            return SdoResult(ok=False, abort=_abort_text(exc))
        except canopen.SdoCommunicationError:
            return SdoResult(ok=False, abort="0x05040000 timeout")
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            return SdoResult(ok=False, abort="connection lost")
        return SdoResult(ok=True, value=value)

    def sdo_download(self, node: int, index: str, sub: str, data: bytes,
                     progress: Callable[[int, int], bool] | None = None,
                     timeout: float | None = None) -> SdoResult:
        net = self.network
        if net is None:
            return SdoResult(ok=False, abort="0x05030000 not connected")
        total = len(data)
        cancelled = False

        def failed(abort: str) -> SdoResult:
            # after a cancellation the server is complaining about the
            # transfer we just walked out of — that is an answer to the
            # stop, not to what the caller asked for
            return SdoResult(ok=False, abort="cancelled" if cancelled else abort)

        try:
            target = self._node(net, node)
            with _response_timeout(target, timeout):
                # size up front (the server can refuse an image that does not
                # fit before a byte of it is sent) and segmented even when the
                # data would fit an expedited transfer, so one code path serves
                # a 70-byte header and a 300 kB image
                with target.sdo.open(int(index, 16), int(sub, 16), "wb",
                                     size=total, force_segment=True) as stream:
                    for pos in range(0, total, _DOWNLOAD_CHUNK):
                        stream.write(data[pos:pos + _DOWNLOAD_CHUNK])
                        sent = min(pos + _DOWNLOAD_CHUNK, total)
                        if progress is not None and not progress(sent, total):
                            cancelled = True
                            break
        except canopen.SdoAbortedError as exc:
            return failed(_abort_text(_first_abort(exc)))
        except canopen.SdoCommunicationError:
            return failed("0x05040000 timeout")
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            return SdoResult(ok=False, abort="connection lost")
        if cancelled:
            return SdoResult(ok=False, abort="cancelled")
        return SdoResult(ok=True, value=str(total))

    def lss_assign(self, count: int) -> int:
        """Assign node-IDs 1..count via standard LSS (CiA 305).

        Unconfigured slaves (node-ID 0xFF — factory state) are identified
        one at a time via LSS fastscan, configured and stored. If nothing
        answers the fastscan and exactly one device is expected, the single
        device is re-addressed via global state switching instead — the
        global path is only unambiguous with one LSS slave on the bus.
        Returns the number of nodes assigned; a partial count means slaves
        stopped answering mid-run.

        UNTESTED against real LSS hardware — written to CiA 305 and the
        canopen library API, exercised only against the demo bus so far
        (see docs/ablaeufe/A-03-scan-verify.md).
        """
        net = self.network
        if net is None or count < 1:
            return 0
        assigned = 0
        try:
            lss = net.lss
            for node_id in range(1, count + 1):
                found, _identity = lss.fast_scan()
                if not found:
                    break
                lss.configure_node_id(node_id)
                lss.store_configuration()
                lss.send_switch_state_global(lss.WAITING_STATE)
                assigned += 1
            if assigned == 0 and count == 1:
                lss.send_switch_state_global(lss.CONFIGURATION_STATE)
                lss.configure_node_id(1)
                lss.store_configuration()
                lss.send_switch_state_global(lss.WAITING_STATE)
                assigned = 1
        except canopen.lss.LssError:
            return assigned  # slave stopped answering — report what we got
        except (can.CanError, OSError, RuntimeError) as exc:
            self._connection_lost(exc)
            raise ConnectionError("CAN interface lost") from exc
        return assigned

    def poll_frames(self, max_frames: int = 8) -> list[Frame]:
        trace = self._trace
        if trace is None:
            return []
        out: list[Frame] = []
        for _ in range(max_frames):
            try:
                direction, msg, arrival = trace.queue.popleft()
            except IndexError:
                break
            if direction == "TX":
                # Our own frame, stamped as it went out: the host clock
                # itself, and — for a request — the ruler every answer below
                # is held against.
                ts = msg.timestamp or arrival
                if msg.arbitration_id & 0x780 == 0x600:
                    self._sdo_sent[msg.arbitration_id & 0x7F] = ts
            else:
                ts = self._rx_time(msg, arrival)
            out.append(Frame(
                direction=direction,
                cob_id=f"0x{msg.arbitration_id:03X}",
                length=str(msg.dlc),
                data=" ".join(f"{b:02X}" for b in msg.data),
                decoded=_decode_cob(msg.arbitration_id),
                flag="red" if msg.is_error_frame else "",
                time=datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f"),
            ))
        return out

    def _rx_time(self, msg: can.Message, arrival: float) -> float:
        """Wall-clock time for a received frame, from the hardware stamp.

        Driver timestamps are epoch-based only for some backends —
        IXXAT/PCAN/CPC deliver time since adapter or driver start, which
        ``fromtimestamp()`` would render as a bogus 1970-relative clock.
        Relative clocks are mapped onto wall time by an offset, so
        inter-frame deltas keep the hardware's µs precision instead of the
        Notifier's scheduling jitter.

        The offset is the *smallest* gap seen between a frame's hardware
        stamp and our reading it: that gap is the offset plus however long
        the frame waited for our thread, so the smallest one is the closest
        we get to the offset by itself. Anchoring on the first frame instead
        baked that frame's wait into every frame after it, and the first
        frame is the worst one to ask — the adapter's FIFO can already hold
        traffic when we connect.

        Smallest *within a window* (``_TS_WINDOW_S``), not smallest ever: the
        two clocks drift apart, always in the same direction, and a minimum
        kept for the whole session can only follow that drift downwards.
        Re-anchored outright on a large jump — adapter reset, or a PC clock
        that stepped.

        All of which is still only an estimate off a statistic, and on the
        bench it came out a fifth of a second low: every SDO response stamped
        ~212 ms *before* the request it answered, steady for hours, unmoved
        by drift or window. So the estimate is bracketed by two things that
        cannot be wrong, and both bounds correct it rather than the one frame
        they catch:

        * A frame cannot have happened after we read it — ``arrival`` is a
          hard ceiling.
        * An answer cannot precede the question. We stamp our own SDO
          requests off the host clock as they go out, so a response landing
          before its request is not a fast device, it is the offset being
          wrong, by exactly the amount we can see. That amount is carried
          forward in ``_ts_bias`` — correcting one frame would leave the next
          one just as wrong.

        The correction needs no calibration and does not care what the
        machine was busy with; it re-earns itself from the next request that
        gets answered. A bus we only listen on has no such pair to offer, and
        there the estimate stands on its own — as does the ceiling.
        """
        ts = msg.timestamp
        if not ts:
            return arrival  # no hardware stamp: when we read it is all we know
        if abs(ts - arrival) > 300:
            gap = arrival - ts
            if self._ts_offset is None or abs(gap - self._ts_offset) > 0.5:
                self._ts_offset = self._ts_win_min = gap
                self._ts_win_start = arrival
                self._ts_bias = 0.0  # a stepped clock owes nothing to the old one
            elif gap < self._ts_offset:
                self._ts_offset = self._ts_win_min = gap   # better sample, at once
            else:
                self._ts_win_min = gap if self._ts_win_min is None \
                    else min(self._ts_win_min, gap)
                if arrival - self._ts_win_start >= _TS_WINDOW_S:
                    self._ts_offset, self._ts_win_min = self._ts_win_min, None
                    self._ts_win_start = arrival
            ts += self._ts_offset
        ts = min(ts + self._ts_bias, arrival)
        if msg.arbitration_id & 0x780 == 0x580:
            sent = self._sdo_sent.get(msg.arbitration_id & 0x7F)
            if sent is not None and ts < sent:
                self._ts_bias += sent - ts
                ts = sent
        return ts


def _decode_cob(cob_id: int) -> str:
    if cob_id in (0x7E4, 0x7E5):  # LSS (CiA 305), not node 100/101 of 0x780
        return "LSS resp" if cob_id == 0x7E4 else "LSS req"
    function = cob_id & 0x780
    node_id = cob_id & 0x7F
    if function == 0x080:  # 0x080 itself is SYNC, 0x081..0x0FF are EMCYs
        return "SYNC" if node_id == 0 else f"EMCY node {node_id:02d}"
    labels = {
        0x000: "NMT", 0x180: "TxPDO1", 0x200: "RxPDO1",
        0x280: "TxPDO2", 0x300: "RxPDO2", 0x380: "TxPDO3", 0x400: "RxPDO3",
        # "resp"/"req" rather than CiA's "tx"/"rx": those are named from the
        # *node's* side, so a response read "SDO tx" while the DIR column two
        # columns to its left said RX — two direction words per row, appearing
        # to contradict each other. Which end sent it is what DIR is for; what
        # this frame *is* holds whoever sent it, including another master's
        # request arriving as RX.
        0x480: "TxPDO4", 0x500: "RxPDO4", 0x580: "SDO resp", 0x600: "SDO req",
        0x700: "Heartbeat",
    }
    label = labels.get(function, f"0x{function:03X}")
    return f"{label} node {node_id:02d}" if function else label
