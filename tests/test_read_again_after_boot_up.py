"""A device that boots up is read again the way the scan read it, and its
entry follows what it answers now. Its bootloader may answer under a
product code of its own and then gets the EDS of that identity; after a
download the same device runs another firmware; across a power cycle
another unit can take the node-ID."""
from __future__ import annotations

import pytest
from conftest import connect_and_scan, write_seed_eds_files

import canopen_bench.core as core
from canopen_bench.bus.interface import NO_SERIAL, FoundDevice, SdoResult
from canopen_bench.core import Bench
from canopen_bench.db import Db
from canopen_bench.plugin import DemoHook

#: the bootloader's own product code, beside the firmware's 0x1150
BOOT_PRODUCT = 0x9150


class _Bootloader(DemoHook):
    """A device that goes into a bootloader of its own identity when
    0x1F51:01 is written 0 and back into its firmware when it is written 1,
    announcing each switch with a boot-up — the way such a device does."""

    name = "boot"

    def __init__(self):
        self.in_boot: set[int] = set()

    def on_sdo_write(self, bus, node, index, sub, value):
        if (int(index, 16), int(sub, 16)) != (0x1F51, 1):
            return None
        (self.in_boot.add if int(value, 16) == 0 else self.in_boot.discard)(node)
        bus.queue_raw(0x700 + node, b"\x00")
        return SdoResult(ok=True, value=value)

    def on_sdo_read(self, bus, node, index, sub):
        if node not in self.in_boot:
            return None
        value = {(0x1018, 2): f"0x{BOOT_PRODUCT:08X}", (0x1008, 0): "Bootloader",
                 (0x100A, 0): "0.4.0"}.get((int(index, 16), int(sub, 16)))
        return SdoResult(ok=True, value=value) if value is not None else None


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """A scanned demo bench whose devices can go into that bootloader, with
    an EDS registered for the bootloader's identity — and no wait for a
    device to settle after its boot-up."""
    monkeypatch.setattr(core, "EDS_RECHECK_S", 0.0)
    b = Bench(Db(tmp_path / "r.db"))
    write_seed_eds_files(b)
    connect_and_scan(b)
    first = b.devices[0]
    vendor = first["ident"].split("·")[0]
    b.db.eds_write_file("Boot.eds", (b.db.eds_dir / first["eds"]).read_text())
    b.db.eds_add("Boot.eds", "Bootloader", f"{vendor}·0x{BOOT_PRODUCT:X}", "BL")
    b.boot = _Bootloader()
    b._demo_bus.install_hooks([b.boot])
    return b


def _dev(b, node):
    return next(d for d in b.devices if d["node"] == node)


def _tick(b):
    """What the tick loop does about it: drain the frames, which follows
    the boot-ups among them, then read again whatever is due."""
    b._drain_frames()
    b._recheck_eds()


def _logged(b, text):
    return any(text in log["msg"] for log in b.logs)


def _found(dev, **change):
    """What ``identify`` would answer for ``dev``, with ``change`` applied."""
    return FoundDevice(**{"node": dev["node"], "name": dev["name"], "nmt": dev["nmt"],
                          "fw": dev["fw"], "sn": dev["sn"], "identity": dev["ident"],
                          **change})


def test_a_bootloader_with_a_product_code_of_its_own_gets_its_own_eds(bench):
    node, twin = bench.devices[0]["node"], bench.devices[1]["node"]
    firmware, ident = _dev(bench, node)["eds"], _dev(bench, node)["ident"]
    assert bench.bus.sdo_write(node, "0x1F51", "01", "0x00").ok
    _tick(bench)
    dev = _dev(bench, node)
    assert dev["ident"] == f"{ident.split('·')[0]}·0x{BOOT_PRODUCT:X}"
    assert (dev["eds"], dev["name"], dev["fw"]) == ("Boot.eds", "Bootloader", "0.4.0")
    assert _logged(bench, f"node {node:02d} ⇒ Boot.eds (identity {dev['ident']}, after its boot-up)")
    assert _dev(bench, twin)["eds"] == firmware          # the same firmware next to it stays

    assert bench.bus.sdo_write(node, "0x1F51", "01", "0x01").ok    # and back into its firmware
    _tick(bench)
    dev = _dev(bench, node)
    assert (dev["ident"], dev["eds"], dev["fw"]) == (ident, firmware, "1.0.0-demo")


def test_a_hook_tells_its_devices_by_the_row_they_were_made_from(bench):
    first, last = bench.devices[0], bench.devices[-1]
    assert bench._demo_bus.profile(first["node"])["file"] == first["eds"]
    assert bench._demo_bus.profile(last["node"])["ident"] == last["ident"]
    assert bench._demo_bus.profile(99) is None


def test_a_new_identity_without_a_row_has_no_eds(bench):
    bench.db.eds_set_enabled("Boot.eds", False)
    node = bench.devices[0]["node"]
    bench.bus.sdo_write(node, "0x1F51", "01", "0x00")
    _tick(bench)
    assert _dev(bench, node)["eds"] == "—"
    assert _logged(bench, f"node {node:02d} answers as {_dev(bench, node)['ident']} after its boot-up"
                          " — no active EDS match")


def test_every_boot_up_of_a_known_device_has_it_read_again(bench):
    node = bench.devices[0]["node"]
    bench._follow_heartbeat(node, "00")
    assert node in bench._eds_recheck                    # no state row needed for it
    bench._follow_heartbeat(99, "00")
    assert 99 not in bench._eds_recheck                  # a node the scan did not find: that is a scan's job


def test_the_same_device_on_another_firmware_shows_it(bench, monkeypatch):
    node = bench.devices[0]["node"]
    monkeypatch.setattr(bench._demo_bus, "identify", lambda n: _found(_dev(bench, n), fw="2.0.0"))
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert _dev(bench, node)["fw"] == "2.0.0"
    assert _logged(bench, f"DEV  node {node:02d} runs 2.0.0 now, was 1.0.0-demo (after its boot-up)")


def test_what_does_not_answer_this_time_keeps_what_the_scan_read(bench, monkeypatch):
    node = bench.devices[0]["node"]
    before = dict(_dev(bench, node))
    monkeypatch.setattr(bench._demo_bus, "identify", lambda n: _found(
        _dev(bench, n), name=f"node {n:02d}", fw="?", sn=NO_SERIAL))
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert _dev(bench, node) == before


def test_a_device_that_does_not_answer_its_identity_keeps_its_entry(bench, monkeypatch):
    node = bench.devices[0]["node"]
    before = dict(_dev(bench, node))
    monkeypatch.setattr(bench._demo_bus, "identify", lambda n: None)
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert _dev(bench, node) == before and node not in bench._eds_recheck


def test_another_unit_on_the_node_brings_its_own_values(bench, monkeypatch):
    node = bench.devices[0]["node"]
    dev = _dev(bench, node)
    for d in bench.devices:
        d["sel"] = d is dev
    bench.obj_vals = {"0x2000:00": "0x2A"}               # read from the unit that was there
    old = dev["sn"]
    monkeypatch.setattr(bench._demo_bus, "identify", lambda n: _found(_dev(bench, n), sn="990001"))
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert dev["sn"] == "990001" and bench.obj_vals == {}
    assert _logged(bench, f"node {node:02d} is another device after its boot-up — serial 990001, was {old}")


def test_one_device_per_tick(bench, monkeypatch):
    asked = []
    real = bench._demo_bus.identify
    monkeypatch.setattr(bench._demo_bus, "identify", lambda n: asked.append(n) or real(n))
    first, second = bench.devices[0]["node"], bench.devices[1]["node"]
    bench._follow_heartbeat(first, "00")
    bench._follow_heartbeat(second, "00")
    bench._recheck_eds()
    assert asked == [first] and second in bench._eds_recheck
    bench._recheck_eds()
    assert asked == [first, second] and not bench._eds_recheck


def test_not_while_an_addressing_run_talks_to_the_devices(bench):
    node = bench.devices[0]["node"]
    bench.bus.sdo_write(node, "0x1F51", "01", "0x00")
    bench.teach = {"step": 1, "of": 3, "text": "teaching"}
    _tick(bench)
    assert _dev(bench, node)["eds"] != "Boot.eds" and node in bench._eds_recheck
    bench.teach = None
    _tick(bench)
    assert _dev(bench, node)["eds"] == "Boot.eds"
