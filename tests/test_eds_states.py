"""Two states of one device under one identity: a bootloader and the firmware
it starts answer with the same vendor and product code but need different
object dictionaries. A registry row may name an object value besides the
identity (``when``); the scan reads it, and a boot-up has it read again."""
from __future__ import annotations

import time

import pytest
from conftest import connect_and_scan, write_seed_eds_files

from canopen_bench.bus.interface import SdoResult
from canopen_bench.core import Bench, normalize_identity
from canopen_bench.db import Db
from canopen_bench.plugin import BenchPlugin

BOOTLOADER = {"index": "0x1F51", "sub": "02", "value": "0"}


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """A demo bench with a bootloader row beside the first device's EDS, and
    0x1F51:02 answering what ``state`` says for each node (missing: no answer)."""
    b = Bench(Db(tmp_path / "s.db"))
    write_seed_eds_files(b)
    connect_and_scan(b)
    first = b.devices[0]
    b.db.eds_write_file("Boot.eds", (b.db.eds_dir / first["eds"]).read_text())
    b.db.eds_add("Boot.eds", "Bootloader", first["ident"], "BL")
    b.db.eds_set_when("Boot.eds", BOOTLOADER)
    b.state = {}
    real = b._demo_bus.sdo_read

    def sdo_read(node, index, sub, timeout=None):
        if int(str(index), 16) == 0x1F51:
            value = b.state.get(node)
            return (SdoResult(ok=True, value=f"0x{value:02X}") if value is not None
                    else SdoResult(ok=False, abort="0x06020000"))
        return real(node, index, sub, timeout)
    monkeypatch.setattr(b._demo_bus, "sdo_read", sdo_read)
    return b


def _eds_of(b, node):
    return next(d["eds"] for d in b.devices if d["node"] == node)


def test_a_scan_gives_a_device_in_its_bootloader_the_bootloaders_eds(bench):
    node, other = bench.devices[0]["node"], bench.devices[1]["node"]
    firmware = _eds_of(bench, node)
    bench.state = {node: 0, other: 1}
    connect_and_scan(bench)
    assert _eds_of(bench, node) == "Boot.eds"
    assert _eds_of(bench, other) == firmware          # same identity, running its firmware


def test_without_an_answer_the_identity_alone_decides(bench):
    node = bench.devices[0]["node"]
    firmware = _eds_of(bench, node)
    connect_and_scan(bench)                           # 0x1F51:02 answers nothing
    assert _eds_of(bench, node) == firmware


def test_a_state_row_is_no_conflict_and_no_device_of_its_own(bench):
    count = len(bench.devices)
    connect_and_scan(bench)
    assert len(bench.devices) == count
    assert not bench._eds_conflicts()
    assert "Boot.eds" not in {e["file"] for e in bench._eds_by_identity().values()}


#: an object the older product does not have: that it answers is the state
ANSWERS = {"index": "0x2102", "sub": "10"}


def _answering(bench, monkeypatch, nodes):
    """0x2102:10 answers on ``nodes`` and is not there on the others."""
    real = bench._demo_bus.sdo_read

    def sdo_read(node, index, sub, timeout=None):
        if int(str(index), 16) == 0x2102:
            return (SdoResult(ok=True, value="0x0324") if node in nodes
                    else SdoResult(ok=False, abort="0x06020000"))
        return real(node, index, sub, timeout)
    monkeypatch.setattr(bench._demo_bus, "sdo_read", sdo_read)


def test_a_row_takes_another_identity_where_its_object_answers(bench, monkeypatch):
    """A device that answers as an older product it stands in for, and is
    still this one: the row names that identity and an object the older
    product does not have (``also``). Where that object does not answer,
    the device is the older product, and its own row decides."""
    node, other = bench.devices[0]["node"], bench.devices[1]["node"]
    older = _eds_of(bench, node)
    bench.db.eds_write_file("zz_newer.eds", (bench.db.eds_dir / older).read_text())
    bench.db.eds_add("zz_newer.eds", "Newer", "0x1·0x2", "NEW")
    bench.db.eds_set_also("zz_newer.eds", [{"ident": bench.devices[0]["ident"], "when": ANSWERS}])
    _answering(bench, monkeypatch, {node})
    connect_and_scan(bench)
    assert _eds_of(bench, node) == "zz_newer.eds"
    assert _eds_of(bench, other) == older              # same identity, no such object


def test_a_row_that_takes_another_identity_is_no_conflict(bench, monkeypatch):
    first = bench.devices[0]
    bench.db.eds_write_file("zz_newer.eds", (bench.db.eds_dir / first["eds"]).read_text())
    bench.db.eds_add("zz_newer.eds", "Newer", "0x1·0x2", "NEW")
    bench.db.eds_set_also("zz_newer.eds", [{"ident": first["ident"], "when": ANSWERS}])
    assert not bench._eds_conflicts()
    assert bench._eds_by_identity()[normalize_identity(first["ident"])]["file"] == first["eds"]


def test_a_boot_up_has_the_eds_looked_at_again_once_nothing_else_talks_to_the_device(bench, monkeypatch):
    import canopen_bench.core as core
    monkeypatch.setattr(core, "EDS_RECHECK_S", 0.0)
    node = bench.devices[0]["node"]
    firmware = _eds_of(bench, node)
    bench.state = {node: 0}
    bench.swdl_run = True                             # a download is going on
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert _eds_of(bench, node) == firmware and node in bench._eds_recheck
    bench.swdl_run = False
    bench._recheck_eds()
    assert _eds_of(bench, node) == "Boot.eds" and not bench._eds_recheck
    assert any("Boot.eds (0x1F51:02 = 0, after its boot-up)" in log["msg"] for log in bench.logs)
    bench.state = {node: 1}                           # and back into its firmware
    bench._follow_heartbeat(node, "00")
    bench._recheck_eds()
    assert _eds_of(bench, node) == firmware


def test_a_boot_up_waits_for_the_device_to_settle(bench):
    node = bench.devices[0]["node"]
    bench.state = {node: 0}
    bench._follow_heartbeat(node, "00")
    assert bench._eds_recheck[node] > time.monotonic()
    bench._recheck_eds()
    assert _eds_of(bench, node) != "Boot.eds"


class _Family(BenchPlugin):
    name = "fam"

    def __init__(self, when):
        self.when = when

    def seed_eds(self):
        return [{"file": "Fam.eds", "dev": "Fam", "ident": "0x1·0x2", "code": "FAM", "enabled": True},
                {"file": "FamBoot.eds", "dev": "Fam boot", "ident": "0x1·0x2", "code": "FAM",
                 "enabled": True, "when": self.when}]


class _Newer(BenchPlugin):
    name = "newer"

    def __init__(self, also):
        self.also = also

    def seed_eds(self):
        return [{"file": "Newer.eds", "dev": "Newer", "ident": "0x1·0x2", "code": "NEW",
                 "enabled": True, "also": self.also}]


def test_a_plugin_says_which_other_identities_a_row_takes_and_keeps_saying_it(tmp_path):
    db = Db(tmp_path / "a.db")
    also = [{"ident": "0x1·0x1", "when": ANSWERS}]
    Bench(db, plugins=[_Newer(also)])
    assert {e["file"]: e for e in db.eds_list()}["Newer.eds"]["also"] == also
    Bench(db, plugins=[_Newer([])])                    # the next start, a plugin without it
    assert {e["file"]: e for e in db.eds_list()}["Newer.eds"]["also"] == []


def test_a_plugin_says_which_state_a_row_is_for_and_keeps_saying_it(tmp_path):
    db = Db(tmp_path / "p.db")
    Bench(db, plugins=[_Family(BOOTLOADER)])
    rows = {e["file"]: e for e in db.eds_list()}
    assert rows["FamBoot.eds"]["when"] == BOOTLOADER and rows["Fam.eds"]["when"] == {}
    other = dict(BOOTLOADER, value="0x00")
    Bench(db, plugins=[_Family(other)])               # the next start, a newer plugin
    assert {e["file"]: e for e in db.eds_list()}["FamBoot.eds"]["when"] == other
