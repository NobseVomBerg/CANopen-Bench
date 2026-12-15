"""CanopenBus tests — a real canopen.Network master talking to a real
canopen.LocalNode slave, both on python-can's in-process ``virtual`` bus.

No hardware and no shortcuts: this exercises the actual SDO/NMT wire
protocol end to end, just with a loopback transport instead of a CAN
adapter.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import can
import canopen
import pytest
from canopen.objectdictionary import (
    UNSIGNED8,
    UNSIGNED32,
    VISIBLE_STRING,
    ObjectDictionary,
    ODRecord,
    ODVariable,
)

from canopen_bench.bus import canopen_bus as cb
from canopen_bench.bus.canopen_bus import CanopenBus, _TraceListener

SLAVE_NODE_ID = 5


def _build_slave_od() -> ObjectDictionary:
    od = ObjectDictionary()

    identity = ODRecord("Identity", 0x1018)
    sub0 = ODVariable("highest sub-index supported", 0x1018, 0)
    sub0.data_type = UNSIGNED8
    sub0.access_type = "ro"
    identity.add_member(sub0)
    for i, name in enumerate(
        ["Vendor-ID", "Product code", "Revision number", "Serial number"], start=1
    ):
        v = ODVariable(name, 0x1018, i)
        v.data_type = UNSIGNED32
        v.access_type = "ro"
        identity.add_member(v)
    od.add_object(identity)

    device_name = ODVariable("Device name", 0x1008, 0)
    device_name.data_type = VISIBLE_STRING
    device_name.access_type = "ro"
    od.add_object(device_name)

    sw_version = ODVariable("Software version", 0x100A, 0)
    sw_version.data_type = VISIBLE_STRING
    sw_version.access_type = "ro"
    od.add_object(sw_version)

    counter = ODVariable("Test counter", 0x2000, 0)
    counter.data_type = UNSIGNED32
    counter.access_type = "rw"
    od.add_object(counter)

    return od


@pytest.fixture()
def channel(request):
    return f"test-{request.node.name}"


@pytest.fixture()
def slave(channel):
    net = canopen.Network()
    net.connect(interface="virtual", channel=channel)
    node = canopen.LocalNode(SLAVE_NODE_ID, _build_slave_od())
    net.create_node(node)
    node.sdo[0x1018][1].raw = 0xABCD
    node.sdo[0x1018][2].raw = 0x1234
    node.sdo[0x1018][4].raw = 0xDEADBEEF
    node.sdo[0x1008].raw = "TestDevice"
    node.sdo[0x100A].raw = "1.2.3"
    node.sdo[0x2000].raw = 42
    yield net, node
    net.disconnect()


@pytest.fixture()
def master(channel, slave):
    bus = CanopenBus()
    net = canopen.Network()
    bus._install_listeners(net)  # mirrors ALL listener wiring of connect(): trace + error listener
    net.connect(interface="virtual", channel=channel)
    bus.network = net
    bus.adapter = "cpc"
    bus.bitrate = 500
    yield bus
    bus.disconnect()


@pytest.fixture()
def unplugged():
    """A bus with a trace queue and no interface behind it.

    Everything about mapping a frame's timestamp happens in `poll_frames`
    and `_rx_time`, out of a queue a test can fill by hand — no adapter, no
    Notifier, no protocol. Borrowing `master` for those cost a virtual network per test
    and, worse, its teardown: `Network.disconnect()` joins the reader
    thread, and python-can's Notifier only looks at its stop flag between
    one-second receive timeouts. Two seconds per test, twelve of them, for
    a connection five of them never touch.
    """
    bus = CanopenBus()
    bus._trace = _TraceListener()
    return bus


def test_sdo_read_scalar(master):
    res = master.sdo_read(SLAVE_NODE_ID, "0x2000", "00")
    assert res.ok
    assert res.value == "0x0000002A"  # 42


def test_sdo_write_then_read_round_trip(master):
    written = master.sdo_write(SLAVE_NODE_ID, "0x2000", "00", "0x00000063")  # 99
    assert written.ok
    res = master.sdo_read(SLAVE_NODE_ID, "0x2000", "00")
    assert res.ok
    assert res.value == "0x00000063"


def test_sdo_read_identity_serial(master):
    res = master.sdo_read(SLAVE_NODE_ID, "0x1018", "04")
    assert res.ok
    assert res.value == "0xDEADBEEF"


def test_sdo_read_missing_object_returns_abort(master):
    res = master.sdo_read(SLAVE_NODE_ID, "0x3000", "00")
    assert not res.ok
    assert res.abort.startswith("0x0602")  # Object does not exist


def test_sdo_read_unknown_node_times_out(master):
    res = master.sdo_read(99, "0x1018", "01")
    assert not res.ok


def test_nmt_start_reaches_slave(master, slave):
    _, node = slave
    master.nmt("start", node=SLAVE_NODE_ID)
    time.sleep(0.2)
    assert node.nmt.state == "OPERATIONAL"


def test_nmt_broadcast_reaches_slave(master, slave):
    _, node = slave
    master.nmt("preop", node=None)
    time.sleep(0.2)
    assert node.nmt.state == "PRE-OPERATIONAL"


def test_scan_finds_slave_and_reads_identity(master, monkeypatch):
    monkeypatch.setattr(cb, "_SCAN_SETTLE_S", 0.1)
    found = master.scan(node_from=1, node_to=20)
    assert [d.node for d in found] == [SLAVE_NODE_ID]
    dev = found[0]
    assert dev.name == "TestDevice"
    assert dev.fw == "1.2.3"
    assert dev.sn == "0xDEADBEEF"
    assert dev.identity == "0xABCD·0x1234"  # canonical minimal-width format
    # the device list's label, as the demo bus gives it — not canopen's "INITIALISING"
    # for a node whose heartbeat has not been seen yet
    assert dev.nmt == "Pre-Operational"


def test_scan_respects_node_range(master, monkeypatch):
    monkeypatch.setattr(cb, "_SCAN_SETTLE_S", 0.1)
    found = master.scan(node_from=SLAVE_NODE_ID + 1, node_to=20)
    assert found == []


def _refusing_server(bus, node, after_segments, code, stop):
    """A segmented-download server that takes the initiate and a few segments and then aborts —
    a bootloader refusing an image header — and answers whatever comes after that with
    0x05040001, the way a server done with the transfer does. ``bus`` is opened by the caller,
    before the client sends anything: a virtual bus delivers only to those already on it."""

    def reply(data):
        bus.send(can.Message(arbitration_id=0x580 + node, data=bytes(data).ljust(8, b"\0"),
                             is_extended_id=False))
    segments, over = 0, False
    try:
        while not stop.is_set():
            msg = bus.recv(timeout=0.05)
            if msg is None or msg.arbitration_id != 0x600 + node:
                continue
            command = msg.data[0] >> 5
            if over or command not in (0, 1):
                reply(b"\x80" + bytes(msg.data[1:4]) + (0x05040001).to_bytes(4, "little"))
            elif command == 1:                       # initiate download
                reply(b"\x60" + bytes(msg.data[1:4]))
            else:                                    # a segment
                segments += 1
                if segments >= after_segments:
                    over = True
                    reply(b"\x80\x50\x1f\x01" + code.to_bytes(4, "little"))
                else:
                    reply(bytes([0x20 | msg.data[0] & 0x10]))
    finally:
        bus.shutdown()


def test_a_download_reports_the_abort_the_server_ended_it_with(channel):
    """Not the one python-canopen raises last: leaving the stream sends one more segment,
    and the server answers that with an abort of its own."""
    stop = threading.Event()
    wire = can.Bus(interface="virtual", channel=channel, receive_own_messages=False)
    server = threading.Thread(target=_refusing_server, args=(wire, 7, 3, 0x08000020, stop),
                              daemon=True)
    server.start()
    bus = CanopenBus(extra_backends={"sim": ("virtual", channel)})
    bus.connect("sim", 500)
    try:
        res = bus.sdo_download(7, "0x1F50", "01", bytes(range(256)) * 8)
    finally:
        bus.disconnect()
        stop.set()
        server.join(timeout=2)
    assert not res.ok and res.abort.startswith("0x08000020"), res.abort


def test_identify_reads_one_node_the_way_the_scan_does(master):
    found = master.identify(SLAVE_NODE_ID)
    assert (found.node, found.name, found.fw, found.sn, found.identity) == \
        (SLAVE_NODE_ID, "TestDevice", "1.2.3", "0xDEADBEEF", "0xABCD·0x1234")


def test_identify_reads_what_the_device_answers_now(master, slave):
    _, node = slave
    node.sdo[0x1018][2].raw = 0x1235          # its bootloader, under a product code of its own
    node.sdo[0x100A].raw = "0.4.0"
    found = master.identify(SLAVE_NODE_ID)
    assert (found.identity, found.fw) == ("0xABCD·0x1235", "0.4.0")


def test_identify_asks_a_silent_node_for_its_identity_and_nothing_else(master, monkeypatch):
    asked = []
    real = master._try_upload
    monkeypatch.setattr(master, "_try_upload",
                        lambda node, index, sub: asked.append((index, sub)) or real(node, index, sub))
    master.sdo_timeout = 0.05
    assert master.identify(SLAVE_NODE_ID + 1) is None
    assert asked == [(0x1018, 1)]


def test_poll_frames_observes_sdo_traffic(master):
    # RX comes from the Notifier listener; our own TX (which no adapter
    # echoes back) is mirrored into the trace by the send hook.
    master.sdo_read(SLAVE_NODE_ID, "0x2000", "00")
    frames = master.poll_frames(max_frames=16)
    by_dir = {(f.direction, f.cob_id) for f in frames}
    assert ("TX", f"0x{0x600 + SLAVE_NODE_ID:03X}") in by_dir  # our request
    assert ("RX", f"0x{0x580 + SLAVE_NODE_ID:03X}") in by_dir  # slave's response
    assert all(f.time for f in frames)  # bus timestamps, not poll time


def test_a_frame_read_late_does_not_shift_every_frame_after_it(unplugged):
    """The adapter's clock is mapped onto wall time by the smallest gap
    seen between a hardware stamp and our reading it, not by the first one.

    The first frame is the worst one to ask: the adapter's FIFO can already
    hold traffic when we connect, so it may have been stamped long before
    our thread reached it. Anchoring there put every later RX that far
    behind the TX it answered — a trace in which every request appears to
    go out before its answer comes back, which reads as a tool that does
    not wait for one.
    """
    now = time.time()
    unplugged._trace = _TraceListener()
    unplugged._ts_offset = None
    hw = 50644.0

    # waiting in the adapter since before we connected: stamped 130 ms
    # before our thread got to it
    unplugged._trace.queue.append(
        ("RX", can.Message(arbitration_id=0x701, data=[0], timestamp=hw), now))
    # our own request 10 ms later, stamped by us as it goes out
    unplugged._trace.queue.append(
        ("TX", can.Message(arbitration_id=0x601, data=[0], timestamp=now + 0.010),
         now + 0.010))
    # its answer 1 ms after that, read with no backlog in the way
    unplugged._trace.queue.append(
        ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=hw + 0.141),
         now + 0.011))

    frames = unplugged.poll_frames(max_frames=16)
    fmt = "%H:%M:%S.%f"
    request = datetime.strptime(frames[1].time, fmt)
    answer = datetime.strptime(frames[2].time, fmt)
    assert answer > request, \
        f"answer at {frames[2].time} before request at {frames[1].time}"
    assert (answer - request).total_seconds() == pytest.approx(0.001, abs=0.0005)


def test_poll_frames_maps_relative_driver_clock_to_wall_time(unplugged):
    now = time.time()
    unplugged._trace = _TraceListener()

    # First relative frame anchors the offset: renders exactly at arrival.
    first_relative = can.Message(arbitration_id=0x580 + SLAVE_NODE_ID, data=[0], timestamp=50644.609)
    unplugged._trace.queue.append(("RX", first_relative, now))

    # Second relative frame, 150us later on the hardware clock but with 3ms
    # of Notifier scheduling jitter on arrival — the mapped time must track
    # the hardware delta, not the jittery arrival delta.
    second_relative = can.Message(
        arbitration_id=0x580 + SLAVE_NODE_ID, data=[0], timestamp=50644.609150
    )
    unplugged._trace.queue.append(("RX", second_relative, now + 0.003))

    # Epoch-based stamp, close to arrival: kept as-is.
    epoch_msg = can.Message(arbitration_id=0x600 + SLAVE_NODE_ID, data=[0], timestamp=now - 0.0005)
    unplugged._trace.queue.append(("TX", epoch_msg, now))

    # No usable timestamp: falls back to arrival.
    zero_msg = can.Message(arbitration_id=0x700 + SLAVE_NODE_ID, data=[0], timestamp=0)
    unplugged._trace.queue.append(("RX", zero_msg, now))

    frames = unplugged.poll_frames(max_frames=16)
    assert len(frames) == 4

    fmt = "%H:%M:%S.%f"
    arrival_str = datetime.fromtimestamp(now).strftime(fmt)
    epoch_str = datetime.fromtimestamp(now - 0.0005).strftime(fmt)

    assert frames[0].time == arrival_str  # first relative frame anchors at arrival

    t0 = datetime.strptime(frames[0].time, fmt)
    t1 = datetime.strptime(frames[1].time, fmt)
    delta_us = (t1 - t0).total_seconds() * 1_000_000
    assert delta_us == pytest.approx(150, abs=1)  # hardware-precise delta, arrival jitter absent

    assert frames[2].time == epoch_str  # plausible epoch stamp trusted
    assert frames[3].time == arrival_str  # zero stamp discarded


def test_no_connection_is_inert_not_raising():
    bus = CanopenBus()
    assert bus.scan() == []
    assert bus.poll_frames() == []
    res = bus.sdo_read(1, "0x1018", "01")
    assert not res.ok
    bus.nmt("start")  # must not raise
    bus.disconnect()  # must not raise when never connected


def test_rx_error_auto_disconnects_and_reports(master):
    lost = threading.Event()
    reasons: list[str] = []

    def on_lost(reason: str) -> None:
        reasons.append(reason)
        lost.set()

    master.on_lost = on_lost

    def broken_recv(timeout=None):
        raise can.CanOperationError("recv: port disconnected")

    master.network.bus.recv = broken_recv

    assert lost.wait(5), "on_lost callback did not fire within 5s"
    assert "port disconnected" in reasons[0]
    assert master.network is None
    master.disconnect()  # must not raise


def test_an_error_warning_while_frames_come_in_keeps_the_bus(master):
    """Every other node restarting at once leaves our frames unacknowledged,
    and the IXXAT backend raises "Error warning limit exceeded" from recv,
    once per frame it repeats. While frames still come in that is said once,
    and the bus stays."""
    lost = threading.Event()
    warned: list[str] = []
    master.on_lost = lambda reason: lost.set()
    master.on_warning = warned.append
    real_recv = master.network.bus.recv
    calls = {"n": 0}

    def warning_three_times(timeout=None):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise can.CanOperationError("Error warning limit exceeded")
        return real_recv(timeout)
    master.network.bus.recv = warning_three_times

    deadline = time.monotonic() + 5
    while calls["n"] <= 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls["n"] > 3, "the rx thread stopped at the warning"
    assert not lost.is_set() and master.network is not None
    assert warned == ["Error warning limit exceeded"]
    assert master.sdo_read(SLAVE_NODE_ID, "0x1018", "01").ok


def test_an_error_warning_on_a_quiet_bus_is_a_lost_bus(master, monkeypatch):
    import canopen_bench.bus.canopen_bus as canopen_bus
    monkeypatch.setattr(canopen_bus, "WARNING_GRACE_S", 0.0)
    lost = threading.Event()
    master.on_lost = lambda reason: lost.set()

    def warning(timeout=None):
        raise can.CanOperationError("Error warning limit exceeded")
    master.network.bus.recv = warning
    assert lost.wait(5), "on_lost callback did not fire within 5s"
    assert master.network is None


def test_sdo_send_error_returns_connection_lost(master, monkeypatch):
    monkeypatch.setattr(cb, "_TX_GIVE_UP_S", 0.05)  # refused for good, not full
    lost = threading.Event()
    master.on_lost = lambda reason: lost.set()

    def broken_send(msg, timeout=None):
        raise can.CanOperationError("send: port gone")

    master.network.bus.send = broken_send

    res = master.sdo_read(SLAVE_NODE_ID, "0x2000", "00")
    assert not res.ok
    assert res.abort == "connection lost"
    assert master.network is None
    assert lost.wait(5), "on_lost callback did not fire within 5s"


# -- a burst waits for the adapter's transmit queue ---------------------------

def _tx_frames(bus: CanopenBus) -> list:
    return [f for f in bus.poll_frames(4096) if f.direction == "TX"]


def test_a_burst_goes_out_in_order_and_into_the_trace(master):
    payloads = [i.to_bytes(2, "little") + bytes(6) for i in range(40)]

    assert master.send_frames(0x500, payloads) == 40

    sent = _tx_frames(master)
    assert [f.cob_id for f in sent] == ["0x500"] * 40
    assert [int(f.data.split()[0], 16) for f in sent] == [i & 0xFF for i in range(40)]


def test_a_full_transmit_queue_is_waited_out_not_taken_for_a_lost_adapter(master):
    """IXXAT posts into a queue of 16 frames and fails when it is full, and
    a burst gets there at once. A send carries a timeout (IXXAT waits for
    room then), and a refusal is retried — the queue empties, the adapter
    is still there, and nothing may call it lost."""
    lost = threading.Event()
    master.on_lost = lambda reason: lost.set()
    real_send, timeouts, refusals = master.network.bus.send, [], [0]

    def sometimes_full(msg, timeout=None):
        timeouts.append(timeout)
        if refusals[0] < 5 and len(timeouts) % 2:
            refusals[0] += 1
            raise can.CanOperationError("transmit queue full")
        return real_send(msg, timeout)

    master.network.bus.send = sometimes_full

    assert master.send_frames(0x500, [bytes(8)] * 20) == 20
    assert refusals[0] == 5
    assert all(t for t in timeouts), "every frame waits for room, none is posted"
    assert master.network is not None and not lost.is_set()
    assert len(_tx_frames(master)) == 20, "a refused try is not a frame on the bus"


def test_an_adapter_that_keeps_refusing_is_a_lost_connection(master, monkeypatch):
    monkeypatch.setattr(cb, "_TX_GIVE_UP_S", 0.05)
    lost = threading.Event()
    master.on_lost = lambda reason: lost.set()

    def gone(msg, timeout=None):
        raise can.CanOperationError("send: port gone")

    master.network.bus.send = gone

    assert master.send_frames(0x500, [bytes(8)] * 5) == 0
    assert master.network is None
    assert lost.wait(5), "on_lost callback did not fire within 5s"
    assert master.send_frames(0x500, [bytes(8)]) == 0, "and nothing after it"


def test_stop_ends_a_burst_between_two_frames(master):
    asked: list[int] = []

    def stop() -> bool:
        asked.append(1)
        return len(asked) > 7

    assert master.send_frames(0x500, [bytes(8)] * 20, stop=stop) == 7
    assert len(_tx_frames(master)) == 7


def test_a_gap_is_kept_between_the_frames():
    """Kept by the sending thread, measured from when the previous frame
    went out: asyncio.sleep cannot do it, its resolution on Windows is a
    timer tick of up to 15 ms."""
    from canopen_bench.bus.interface import pace_frames

    stamps: list[float] = []

    def one(data: bytes) -> bool:
        stamps.append(time.perf_counter())
        return True

    assert pace_frames([b"x"] * 6, one, gap=0.003) == 6
    assert min(b - a for a, b in zip(stamps, stamps[1:])) >= 0.003
    stamps.clear()
    assert pace_frames([b"x"] * 3, lambda d: False) == 0, "a lost interface ends it"


def test_an_sdo_request_behind_a_full_queue_waits_for_it(master):
    """What broke a firmware download a few blocks in: a burst returns
    when its last frame is *queued*, the SDO write that closes the block
    goes out right then — and posted into the still-full queue, IXXAT
    refused it and the bench took that for the adapter gone. Every send
    waits for room now, SDO and NMT as much as a burst."""
    lost = threading.Event()
    master.on_lost = lambda reason: lost.set()
    real_send, timeouts, refusals = master.network.bus.send, [], [0]

    def full_for_a_moment(msg, timeout=None):
        timeouts.append(timeout)
        if refusals[0] < 3:
            refusals[0] += 1
            raise can.CanOperationError("function canChannelPostMessage failed "
                                        "(Transmit queue full.)")
        return real_send(msg, timeout)

    master.network.bus.send = full_for_a_moment

    res = master.sdo_read(SLAVE_NODE_ID, "0x2000", "00")
    master.nmt("start", SLAVE_NODE_ID)
    master.send_raw(0x181, b"\x01")

    assert res.ok and res.value == "0x0000002A"
    assert refusals[0] == 3
    assert all(t for t in timeouts), "no frame is posted without waiting for room"
    assert master.network is not None and not lost.is_set()


def test_nmt_send_error_does_not_raise_and_tears_down(master, monkeypatch):
    monkeypatch.setattr(cb, "_TX_GIVE_UP_S", 0.05)  # refused for good, not full
    def broken_send(msg, timeout=None):
        raise can.CanOperationError("send: port gone")

    master.network.bus.send = broken_send

    master.nmt("start", node=SLAVE_NODE_ID)  # must not raise
    assert master.network is None


def test_disconnect_survives_stored_notifier_exception(master):
    master.network.notifier.exception = can.CanOperationError("stale rx error")
    master.disconnect()  # must not raise
    assert master.network is None


# -- adapter backend mapping ------------------------------------------------
#
# Everything below is wiring, not protocol: which python-can backend a card
# resolves to, and what reaches it. For adapters without hardware here that
# is the whole of what can honestly be tested — it proves the arguments are
# handed over, not that a device answers.

def _connect_kwargs(monkeypatch, adapter: str, bitrate: int = 500) -> dict:
    """Call `connect` with canopen's own connect stubbed out, and report the
    keyword arguments python-can would have been handed."""
    seen: dict = {}

    def spy(self, *args, **kwargs):
        seen.update(kwargs)
        self.bus = object()  # enough for the teardown path

    monkeypatch.setattr(canopen.Network, "connect", spy)
    monkeypatch.setattr(cb, "_shutdown_network", lambda network: None)
    bus = CanopenBus()
    bus.connect(adapter, bitrate)
    return seen


def test_vector_card_resolves_to_the_python_can_vector_backend(monkeypatch):
    kwargs = _connect_kwargs(monkeypatch, "vector", 250)
    assert kwargs["interface"] == "vector"
    assert kwargs["bitrate"] == 250_000
    assert kwargs["channel"] == 0


def test_vector_addresses_the_hardware_channel_directly(monkeypatch):
    """python-can defaults to app_name="CANalyzer", which resolves the
    channel through an application entry in Vector's Hardware Config. A
    bench that only has the free XL driver has no such entry, so the
    channel must be addressed by its global index instead."""
    assert _connect_kwargs(monkeypatch, "vector")["app_name"] is None


def _refuse(message: str):
    def connect(self, *args, **kwargs):
        raise can.CanInterfaceNotImplementedError(message)
    return connect


def test_vector_without_its_dll_says_what_to_install(monkeypatch):
    """python-can's own message names neither the file nor where it goes."""
    monkeypatch.setattr(canopen.Network, "connect", _refuse("The Vector API has not been loaded"))
    monkeypatch.setattr(cb, "_WINDOWS", True)
    with pytest.raises(ConnectionError, match="vxlapi64.dll .* on PATH"):
        CanopenBus().connect("vector", 500)


def test_vector_off_windows_keeps_python_cans_message(monkeypatch):
    monkeypatch.setattr(canopen.Network, "connect", _refuse("only supported on Windows"))
    monkeypatch.setattr(cb, "_WINDOWS", False)
    with pytest.raises(can.CanInterfaceNotImplementedError, match="only supported on Windows"):
        CanopenBus().connect("vector", 500)


def test_adapters_without_extra_arguments_pass_none(monkeypatch):
    kwargs = _connect_kwargs(monkeypatch, "ixxat")
    assert kwargs == {"interface": "ixxat", "bitrate": 500_000, "channel": 0}


def test_plugin_backend_pairs_still_work(monkeypatch):
    """`adapter_backends` has always returned (interface, channel) pairs.
    The third element is optional; a plugin written before it existed must
    not need touching."""
    seen: dict = {}
    monkeypatch.setattr(canopen.Network, "connect",
                        lambda self, *a, **kw: (seen.update(kw), setattr(self, "bus", object())))
    monkeypatch.setattr(cb, "_shutdown_network", lambda network: None)
    bus = CanopenBus(extra_backends={"legacy": ("virtual", None)})
    bus.connect("legacy", 500)
    assert seen == {"interface": "virtual", "bitrate": 500_000}


def test_plugin_backend_may_carry_extra_arguments(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(canopen.Network, "connect",
                        lambda self, *a, **kw: (seen.update(kw), setattr(self, "bus", object())))
    monkeypatch.setattr(cb, "_shutdown_network", lambda network: None)
    bus = CanopenBus(extra_backends={"fancy": ("virtual", 2, {"receive_own_messages": True})})
    bus.connect("fancy", 500)
    assert seen["receive_own_messages"] is True
    assert seen["channel"] == 2


def test_poll_frames_offset_follows_a_drifting_driver_clock(unplugged, monkeypatch):
    """The adapter's crystal is not the PC's. A hundred ppm apart is
    ordinary, and it is a third of a second an hour — all in one
    direction. An offset taken as the smallest gap ever seen can only
    follow that downwards, so RX frames slid steadily earlier until a
    response was stamped before the request that caused it. The window
    lets the estimate rise again.
    """
    monkeypatch.setattr(cb, "_TS_WINDOW_S", 1.0)
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()          # relative driver clock, wall clock

    def rx(hw_at: float, arrival_at: float) -> None:
        unplugged._trace.queue.append(
            ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=hw_at), arrival_at))

    rx(hw, host)                              # anchors: offset == true_offset
    # a minute of the driver clock running 200 ppm slow: the gap grows by
    # 12 ms, and every frame is stamped correctly only if the offset follows
    for i in range(1, 7):
        t = 10.0 * i
        rx(hw + t - t * 200e-6, host + t)
    frames = unplugged.poll_frames(max_frames=16)

    fmt = "%H:%M:%S.%f"
    late = datetime.strptime(frames[-1].time, fmt)
    want = datetime.strptime(datetime.fromtimestamp(host + 60.0).strftime(fmt), fmt)
    drift_ms = abs((late - want).total_seconds()) * 1000
    assert drift_ms < 1.0, f"stamp drifted {drift_ms:.1f} ms behind the frame's arrival"


def test_poll_frames_offset_still_drops_at_once_on_a_better_sample(unplugged, monkeypatch):
    """Downwards it must not wait for a window: a smaller gap is a closer
    reading of the offset itself, and everything above it was queueing."""
    monkeypatch.setattr(cb, "_TS_WINDOW_S", 60.0)
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()
    unplugged._trace.queue.append(
        ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=hw), host + 0.100))
    unplugged._trace.queue.append(   # same hardware instant, read 100 ms sooner
        ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=hw + 1.0), host + 1.0))
    frames = unplugged.poll_frames(max_frames=8)

    fmt = "%H:%M:%S.%f"
    assert frames[1].time == datetime.fromtimestamp(host + 1.0).strftime(fmt)


def test_poll_frames_reanchors_when_the_clock_steps(unplugged):
    """An adapter reset or a stepped PC clock is not drift — the whole
    mapping is wrong and waiting out a window would stamp every frame in
    it against the old anchor."""
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()
    unplugged._trace.queue.append(
        ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=hw), host))
    unplugged._trace.queue.append(     # driver clock restarted near zero
        ("RX", can.Message(arbitration_id=0x581, data=[0], timestamp=12.5), host + 0.5))
    frames = unplugged.poll_frames(max_frames=8)

    fmt = "%H:%M:%S.%f"
    assert frames[1].time == datetime.fromtimestamp(host + 0.5).strftime(fmt)


def _rx(bus, cob: int, hw_at: float, arrival_at: float) -> None:
    bus._trace.queue.append(
        ("RX", can.Message(arbitration_id=cob, data=[0], timestamp=hw_at), arrival_at))


def _tx(bus, cob: int, host_at: float) -> None:
    bus._trace.queue.append(
        ("TX", can.Message(arbitration_id=cob, data=[0], timestamp=host_at), host_at))


def test_a_response_stamped_before_its_request_corrects_the_clock(unplugged):
    """The estimate is a statistic, and on the bench it came out a fifth of
    a second low: every SDO response stamped ~212 ms before the request it
    answered, hour after hour, while drift and window were doing their job.

    Whatever the adapter's clock was up to, one thing about it is knowable
    without measuring anything: the answer came after the question, because
    we asked. The deficit is the error, and it is carried forward — pulling
    up only the frame that gave it away would leave the next one just as
    wrong, which is what makes this different from a clamp.
    """
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()

    _rx(unplugged, 0x701, hw, host)                    # anchors the offset
    # a sample 212 ms "too good" — the gap it reports is impossible, and the
    # estimator has no way to know: it drops the offset there and then
    _rx(unplugged, 0x701, hw + 0.213, host + 0.001)
    _tx(unplugged, 0x601, host + 0.010)                # our request
    _rx(unplugged, 0x581, hw + 0.011, host + 0.012)    # its answer, 1 ms later
    _rx(unplugged, 0x181, hw + 0.015, host + 0.016)    # an unrelated frame after
    frames = unplugged.poll_frames(max_frames=16)

    fmt = "%H:%M:%S.%f"
    request = datetime.strptime(frames[2].time, fmt)
    answer = datetime.strptime(frames[3].time, fmt)
    assert answer >= request, \
        f"answer at {frames[3].time} before request at {frames[2].time}"

    later = datetime.strptime(frames[4].time, fmt)
    want = datetime.strptime(datetime.fromtimestamp(host + 0.015).strftime(fmt), fmt)
    off_ms = abs((later - want).total_seconds()) * 1000
    assert off_ms < 2.0, \
        f"the frame after the correction is still {off_ms:.0f} ms out"


def test_a_late_answer_is_left_where_it_is(unplugged):
    """Only the impossible direction is corrected. A device that takes its
    time is the normal case and carries no information about the clock —
    reading a slow answer as an offset error would drag the whole trace.
    """
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()

    _rx(unplugged, 0x701, hw, host)
    _tx(unplugged, 0x601, host + 0.010)
    _rx(unplugged, 0x581, hw + 0.060, host + 0.061)   # answered after 50 ms
    frames = unplugged.poll_frames(max_frames=16)

    fmt = "%H:%M:%S.%f"
    assert frames[2].time == datetime.fromtimestamp(host + 0.060).strftime(fmt)
    assert unplugged._ts_bias == 0.0


def test_a_frame_is_never_stamped_after_we_read_it(unplugged):
    """The other bound needs no protocol at all: a frame happened before we
    got it. A driver clock running ahead of the PC's would otherwise put
    receptions in the future, where they sort above frames that really are
    newer.
    """
    unplugged._trace = _TraceListener()
    host = time.time()
    # epoch-based stamp (close enough to arrival that no offset is applied),
    # 50 ms ahead of the wall clock
    _rx(unplugged, 0x181, host + 0.050, host)
    frames = unplugged.poll_frames(max_frames=8)

    assert frames[0].time == datetime.fromtimestamp(host).strftime("%H:%M:%S.%f")


def test_a_stepped_clock_drops_the_correction_with_the_offset(unplugged):
    """A re-anchor says the mapping itself is gone — adapter reset, or a PC
    clock that stepped. What causality proved about the old mapping says
    nothing about the new one, and keeping it would bend every frame after
    the step by that much.
    """
    unplugged._trace = _TraceListener()
    hw, host = 50644.0, time.time()

    _rx(unplugged, 0x701, hw, host)
    _rx(unplugged, 0x701, hw + 0.213, host + 0.001)    # the impossible sample again
    _tx(unplugged, 0x601, host + 0.010)
    _rx(unplugged, 0x581, hw + 0.011, host + 0.012)    # corrects: bias ~0.21
    assert unplugged.poll_frames(max_frames=16)
    assert unplugged._ts_bias > 0.1

    _rx(unplugged, 0x181, 12.5, host + 0.5)            # driver clock restarted
    frames = unplugged.poll_frames(max_frames=8)

    assert unplugged._ts_bias == 0.0
    assert frames[0].time == datetime.fromtimestamp(host + 0.5).strftime("%H:%M:%S.%f")


# -- domain download / per-call timeout --------------------------------------
# A canopen node stands in for the real one here. What these cover is how the
# bytes are handed to the SDO client and what the caller is told about it —
# the wire below that is the library's, and the tests above already run it.

class _FakeStream:
    """The writable end of ``SdoClient.open(..., "wb")``: takes bytes and
    keeps them in the order they arrived."""

    def __init__(self, raises: Exception | None = None, after: int = 0):
        self.written = bytearray()
        self.closed = False
        self._raises = raises
        self._after = after

    def write(self, chunk) -> int:
        if self._raises is not None and len(self.written) >= self._after:
            raise self._raises
        self.written += chunk
        return len(chunk)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        self.closed = True
        return False


class _FakeSdo:
    RESPONSE_TIMEOUT = 0.3

    def __init__(self, stream: _FakeStream | None = None, raises: Exception | None = None):
        self.stream = stream or _FakeStream()
        self.opened: dict | None = None
        self.downloaded: list[tuple] = []
        self.patience: list[float] = []  # RESPONSE_TIMEOUT as each transfer saw it
        self._raises = raises

    def open(self, index, subindex, mode, size=None, force_segment=False, **kw):
        self.opened = {"index": index, "subindex": subindex, "mode": mode,
                       "size": size, "force_segment": force_segment}
        self.patience.append(self.RESPONSE_TIMEOUT)
        return self.stream

    def download(self, index, subindex, data):
        self.patience.append(self.RESPONSE_TIMEOUT)
        if self._raises is not None:
            raise self._raises
        self.downloaded.append((index, subindex, data))

    def upload(self, index, subindex):
        self.patience.append(self.RESPONSE_TIMEOUT)
        return b"\x2a"


class _FakeNode:
    def __init__(self, sdo: _FakeSdo):
        self.sdo = sdo


def _bus_with(node: _FakeNode) -> CanopenBus:
    bus = CanopenBus()
    bus.network = object()  # only ever null-checked: _node is the way to the node
    bus._node = lambda net, node_id: node
    return bus


def test_a_domain_download_hands_over_every_byte_in_order():
    sdo = _FakeSdo()
    data = bytes(range(256)) * 41  # 10496 bytes: three chunks, the last a part one
    res = _bus_with(_FakeNode(sdo)).sdo_download(5, "0x1F50", "02", data)

    assert bytes(sdo.stream.written) == data
    assert (res.ok, res.value) == (True, str(len(data)))
    assert sdo.opened == {"index": 0x1F50, "subindex": 2, "mode": "wb",
                          "size": len(data), "force_segment": True}


def test_a_domain_download_says_how_far_it_has_got():
    sdo = _FakeSdo()
    seen: list[tuple[int, int]] = []
    data = bytes(9000)

    def note(sent: int, total: int) -> bool:
        seen.append((sent, total))
        return True

    _bus_with(_FakeNode(sdo)).sdo_download(5, "0x1F50", "02", data, progress=note)

    assert [s for s, _ in seen] == [4096, 8192, 9000]
    assert {t for _, t in seen} == {len(data)}


def test_a_download_the_caller_stops_stops_writing():
    """``progress`` returning False is the Stop button. What the operator
    asked for is that nothing more goes to the device, so the answer is
    the cancellation and not whatever the half-written transfer ends as."""
    sdo = _FakeSdo()
    res = _bus_with(_FakeNode(sdo)).sdo_download(
        5, "0x1F50", "02", bytes(9000), progress=lambda sent, total: False)

    assert (res.ok, res.abort) == (False, "cancelled")
    assert len(sdo.stream.written) == 4096  # the chunk that was already out, no more


def test_an_aborted_domain_download_reports_what_the_server_said():
    sdo = _FakeSdo(_FakeStream(raises=canopen.SdoAbortedError(0x08000022), after=4096))
    res = _bus_with(_FakeNode(sdo)).sdo_download(5, "0x1F50", "02", bytes(9000))

    assert not res.ok
    assert res.abort.startswith("0x08000022")


def test_a_domain_download_without_a_connection_is_inert():
    assert CanopenBus().sdo_download(5, "0x1F50", "02", b"x").abort == "0x05030000 not connected"


def test_a_transfer_may_wait_longer_than_the_bus_default():
    """An erase answers after seconds. The patience is lent to that one
    transfer and handed back, because the read after it is an ordinary
    object again and a bench that waits 15 s for it looks hung."""
    sdo = _FakeSdo()
    bus = _bus_with(_FakeNode(sdo))

    bus.sdo_write(5, "0x1F51", "02", "0x03", timeout=15.0)
    bus.sdo_read(5, "0x1018", "01")

    assert sdo.patience == [15.0, 0.3]
    assert sdo.RESPONSE_TIMEOUT == 0.3


def test_a_transfer_that_failed_hands_the_patience_back_too():
    sdo = _FakeSdo(raises=canopen.SdoCommunicationError("no response"))
    bus = _bus_with(_FakeNode(sdo))

    res = bus.sdo_write(5, "0x1F51", "02", "0x03", timeout=15.0)

    assert res.abort == "0x05040000 timeout"
    assert sdo.RESPONSE_TIMEOUT == 0.3
