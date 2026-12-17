"""The MCP endpoint (canopen_bench/mcp.py): the protocol, and its tools acting on a demo bench."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import connect_and_scan, write_seed_eds_files
from starlette.testclient import TestClient

from canopen_bench import mcp
from canopen_bench.app import create_app
from canopen_bench.bus.interface import SdoResult
from canopen_bench.core import Bench
from canopen_bench.db import Db
from canopen_bench.eds_od import ObjectInfo
from canopen_bench.plugin import BenchPlugin, McpTool, SwdlStrategy

PASS_TC = """\
id: "0001"
name: "identity readable"
steps:
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0x260001"}
"""


class _ToolPlugin(BenchPlugin):
    name = "acme"

    def mcp_tools(self):
        return [McpTool("hello", "says hello", lambda b, a: {"hello": a.get("who", "bench")},
                        {"who": {"type": "string"}}, read_only=True)]

    def mcp_instructions(self):
        return "ACME devices need a key."


@pytest.fixture
def bench(tmp_path):
    b = Bench(Db(tmp_path / "t.db"), plugins=[_ToolPlugin()])
    write_seed_eds_files(b)
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    (tc_dir / "TC0001_pass.yaml").write_text(PASS_TC)
    b.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})
    connect_and_scan(b)
    return b


def rpc(b, method, params=None, mid=1):
    return asyncio.run(mcp.handle(b, {"jsonrpc": "2.0", "id": mid, "method": method,
                                      "params": params or {}}))


def call(b, name, **args):
    """A tool's answer: (parsed JSON or text, isError)."""
    res = rpc(b, "tools/call", {"name": name, "arguments": args})["result"]
    text = res["content"][0]["text"]
    try:
        return json.loads(text), res["isError"]
    except ValueError:
        return text, res["isError"]


def test_initialize_answers_the_asked_version_and_says_what_the_bench_is(bench):
    res = rpc(bench, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}})["result"]
    assert res["protocolVersion"] == "2025-06-18"
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    assert "bench_status" in res["instructions"]
    assert res["instructions"].endswith("ACME devices need a key.")
    unknown = rpc(bench, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert unknown["protocolVersion"] == mcp.PROTOCOL_VERSIONS[0]


def test_tools_list_has_the_core_tools_and_a_plugins_under_its_name(bench):
    tools = {t["name"]: t for t in rpc(bench, "tools/list")["result"]["tools"]}
    assert {"bench_status", "sdo_read", "psu", "tests_run", "swdl", "trace_timing"} <= set(tools)
    assert tools["sdo_read"]["inputSchema"]["required"] == ["node", "index"]
    assert tools["acme_hello"]["annotations"]["readOnlyHint"] is True
    assert call(bench, "acme_hello", who="you") == ({"hello": "you"}, False)


def test_status_lists_the_scanned_devices(bench):
    status, failed = call(bench, "bench_status")
    assert not failed and status["connected"]
    assert [d["node"] for d in status["devices"]] == [d["node"] for d in bench.devices]


def test_sdo_read_returns_the_value_and_says_so_in_the_log(bench):
    got, failed = call(bench, "sdo_read", node=1, index="0x2020", sub=1)
    assert not failed and got["ok"] and int(got["value"], 16) == 0x260001
    assert "MCP" in bench.logs[-1]["msg"]


def test_a_read_says_what_the_eds_makes_of_the_value(bench, monkeypatch):
    """A real bus hands a string over as one little-endian number and a signed value as its
    two's complement; the answer carries both as somebody reads them."""
    types = {0x1008: (0x0009, 64), 0x2001: (0x0004, 32)}  # VISIBLE_STRING, INTEGER32
    monkeypatch.setattr(bench, "_object_info", lambda node, idx, sub: ObjectInfo(
        int(idx, 16), int(sub, 16), "x", *types[int(idx, 16)], "ro"))
    answers = {"0x1008": "0x0000003332315F4F4D4544", "0x2001": "0xFFFFFFFB"}
    monkeypatch.setattr(bench.bus, "sdo_read",
                        lambda node, idx, sub, timeout=None: SdoResult(True, answers[idx]))
    got, _ = call(bench, "sdo_read", node=1, index="0x1008")
    assert got["text"] == "DEMO_123" and "decimal" not in got
    got, _ = call(bench, "sdo_read", node=1, index="0x2001")
    assert got["value"] == "0xFFFFFFFB" and got["decimal"] == -5


def test_sdo_write_is_sized_from_the_eds_and_reads_back(bench):
    wrote, failed = call(bench, "sdo_write", node=1, index="0x2000", sub=0, value=500)
    assert not failed and wrote == {"ok": True, "written": "0x000001F4"}  # U32 in the seed EDS
    got, _ = call(bench, "sdo_read", node=1, index="0x2000")
    assert got["decimal"] == 500


def test_a_usage_error_comes_back_as_a_tool_error_the_assistant_can_read(bench):
    text, failed = call(bench, "sdo_read", node=99, index="0x1000")
    assert failed and "no device on node 99" in text
    text, failed = call(bench, "sdo_read", node=1)
    assert failed and "index" in text
    err = rpc(bench, "tools/call", {"name": "no_such_tool"})["error"]
    assert err["code"] == -32602


def test_tests_run_waits_for_the_result_and_leaves_the_pages_selection_alone(bench):
    bench.test_sel = {"something"}
    got, failed = call(bench, "tests_run", ids=["0001"], node=1, wait_s=10)
    assert not failed and got["running"] is False and got["results"] == {"0001": "PASS"}
    assert bench.test_sel == {"something"}


WAIT_TC = """\
id: "0002"
name: "the device answers what the operator did"
steps:
  - wait_for: {cob: "0x705", data: "00", timeout: 5.0, text: "Press the key"}
"""


def test_tests_list_reads_a_catalog_that_is_still_loading(tmp_path):
    folder = tmp_path / "testcases"
    folder.mkdir()
    (folder / "TC0001_pass.yaml").write_text(PASS_TC)
    b = Bench(Db(tmp_path / "t.db"), plugins=[], defer_testcases=True)
    assert b.tc_loading
    got, failed = call(b, "tests_list")
    assert not failed and [c["id"] for c in got["cases"]] == ["0001"]
    assert b.tc_loading is False


def test_tests_status_waits_through_a_wait_prompt_it_has_already_reported(bench):
    Path(bench.paths["tc"], "TC0002_wait.yaml").write_text(WAIT_TC)
    bench.dispatch("tc_rescan", {})

    async def go():
        # the first call comes back when the dialog appears, so that the
        # assistant can say what it asks for ...
        got = await mcp.tests_run(bench, {"ids": ["0002"], "node": 1, "wait_s": 5})
        assert got["running"] and got["prompt"]["kind"] == "wait"
        # ... and the next one waits until the device has answered
        asyncio.get_running_loop().call_later(0.5, bench.bus.queue_raw, 0x705, b"\x00")
        return await mcp.tests_status(bench, {"wait_s": 5})
    got = asyncio.run(go())
    assert got["running"] is False and got["results"] == {"0002": "PASS"}


def test_psu_sets_and_reports_back_and_says_when_there_is_none(tmp_path):
    from conftest import FakeSupplyPort
    b = Bench(Db(tmp_path / "psu.db"), plugins=[])
    text, failed = call(b, "psu", volt=24)
    assert failed and "no power supply" in text
    port = FakeSupplyPort()
    b._psu_opener = lambda device, baud, timeout: port
    assert b._psu_connect("COM99")
    got, failed = call(b, "psu", ch=1, volt=24, output=True)
    assert not failed and got["psu"]["channels"][0]["volt"] == 24.0 and got["psu"]["output"]


def test_tests_answer_leaves_a_wait_to_the_device(bench):
    # a wait_for with a text ends when the device answers; an ok from here
    # would say the person at the bench did what nobody saw happen
    bench.manual_prompt = {"tid": "0001", "text": "Press the key", "kind": "wait"}
    out, err = call(bench, "tests_answer", choice="ok")
    assert err and "closes by itself" in str(out)
    out, err = call(bench, "tests_answer", choice="cancel")
    assert not err


def test_testcase_check_uses_the_bench_parser(bench):
    ok, _ = call(bench, "testcase_check", text=PASS_TC, filename="TC0001_x.yaml")
    assert ok["ok"] and ok["steps"] == 1
    bad, _ = call(bench, "testcase_check", text=PASS_TC.replace("sdo_read", "sdo_raed"))
    assert bad["ok"] is False and "sdo_raed" in bad["error"]


def _hb(t: str, node: int = 1) -> dict:
    return {"time": t, "dir": "RX", "cob": f"0x{0x700 + node:03X}", "len": "1", "data": "05",
            "dec": "HB", "flag": "", "cls": "HB", "node": node, "obj": "", "val": ""}


def test_trace_timing_measures_a_heartbeat_and_names_the_late_one(bench):
    bench.trace = [_hb("12:00:00.000000"), _hb("12:00:01.000000"), _hb("12:00:02.000000", 2),
                   _hb("12:00:02.000000"), _hb("12:00:03.900000"), _hb("12:00:04.900000")]
    timing, _ = call(bench, "trace_timing", cob="0x701")
    assert timing["frames"] == 5 and timing["interval_ms"]["median"] == 1000.0
    assert timing["longer_than_1.5x_median"] == [{"after_ms": 1900.0, "at": "12:00:03.900000"}]
    rows, _ = call(bench, "trace", node=2)
    assert rows["matched"] == 1 and rows["rows"][0]["cob"] == "0x702"


def test_http_answers_json_and_turns_away_a_foreign_origin(tmp_path):
    app = create_app(db_path=str(tmp_path / "x.db"))
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"}}
    with TestClient(app) as client:
        res = client.post("/mcp", json=init)
        assert res.status_code == 200 and res.json()["result"]["serverInfo"]["name"] == "canopen-bench"
        assert client.post("/mcp", json={"jsonrpc": "2.0",
                                         "method": "notifications/initialized"}).status_code == 202
        assert client.get("/mcp").status_code == 405
        assert client.post("/mcp", json=init, headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post("/mcp", json=init, headers={"Origin": "http://localhost:8000"}).status_code == 200


# -- firmware download: several devices in one run, the strategy's own transfer --------

class _InstantSwdl(SwdlStrategy):
    """Done one loop turn after the start; ``fail`` names nodes that end with an error."""

    name = "instant"
    preferred_mode = "pdo"

    def __init__(self):
        self.runs, self.fail = [], {}

    def start(self, b) -> None:
        b.swdl_run, b.swdl_done, b.swdl_prog, b.swdl_phase, b.swdl_err = True, False, {}, {}, {}
        nodes = [d["node"] for d in b.sel_devices]
        self.runs.append((b.fw_sel, nodes, b.swdl_mode))

        async def run():
            await asyncio.sleep(0.05)
            for n in nodes:
                if n in self.fail:
                    b.swdl_err[n] = self.fail[n]
                else:
                    b.swdl_prog[n], b.swdl_phase[n] = 100, "done"
            b.swdl_run, b.swdl_done = False, True
        b.spawn(run())


class _Firmware(BenchPlugin):
    name = "fw"

    def __init__(self):
        self.strategy = _InstantSwdl()

    def describe_firmware(self, path):
        return {"ver": path.stem} if path.suffix == ".bin" else None

    def swdl_strategy(self):
        return self.strategy


@pytest.fixture
def fw_bench(tmp_path):
    b = Bench(Db(tmp_path / "fw.db"), plugins=[_Firmware()])
    write_seed_eds_files(b)
    connect_and_scan(b)
    folder = tmp_path / "fw"
    folder.mkdir()
    (folder / "board_2.bin").write_bytes(b"image")
    b.dispatch("set_path", {"which": "fw", "value": str(folder)})
    return b


def test_swdl_takes_several_devices_in_one_run_by_the_strategys_own_transfer(fw_bench):
    strategy = fw_bench.plugins[0].strategy
    nodes = [d["node"] for d in fw_bench.devices][:2]
    fw_bench.devices[-1]["sel"], page_mode = True, fw_bench.swdl_mode
    got, failed = call(fw_bench, "swdl", nodes=nodes, file="board_2.bin", wait_s=5)
    assert not failed and got["status"] == "ok" and got["mode"] == "pdo"
    assert strategy.runs == [("board_2.bin", nodes, "pdo")]       # one run, both devices
    assert [d["sel"] for d in fw_bench.devices] == [False] * (len(fw_bench.devices) - 1) + [True]
    assert fw_bench.swdl_mode == page_mode
    status, _ = call(fw_bench, "bench_status")
    assert status["swdl"]["preferred_mode"] == "pdo"


def test_swdl_runs_sdo_when_asked_and_names_the_device_that_failed(fw_bench):
    strategy = fw_bench.plugins[0].strategy
    n1, n2 = (d["node"] for d in fw_bench.devices[:2])
    strategy.fail = {n2: "header rejected"}
    got, failed = call(fw_bench, "swdl", nodes=[n1, n2], file="board_2.bin", mode="sdo", wait_s=5)
    assert strategy.runs[-1][2] == "sdo"
    assert got["status"] == "fail" and f"node {n2:02d}: header rejected" in got["detail"]
    assert f"node {n1:02d}" not in got["detail"]
    assert got["nodes"][str(n2)]["error"] == "header rejected"
    one, _ = call(fw_bench, "swdl", node=n1, file="board_2.bin", wait_s=5)
    assert one["status"] == "ok" and strategy.runs[-1][1] == [n1]


def test_firmware_upload_copies_a_known_file_into_the_library(fw_bench, tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "board_3.bin").write_bytes(b"new image")
    got, failed = call(fw_bench, "firmware_upload", path=str(build / "board_3.bin"))
    assert not failed and got["file"] == "board_3.bin" and got["known"] and not got["replaced"]
    assert (tmp_path / "fw" / "board_3.bin").read_bytes() == b"new image"
    listed, _ = call(fw_bench, "firmware_list")
    assert {"file": "board_3.bin", "version": "board_3", "tag": "", "known": True} in listed
    assert '"board_3.bin" added from' in fw_bench.logs[-1]["msg"]
    renamed, _ = call(fw_bench, "firmware_upload", path=str(build / "board_3.bin"), file="board_3_r2.bin")
    assert renamed["file"] == "board_3_r2.bin" and (tmp_path / "fw" / "board_3_r2.bin").is_file()


def test_firmware_upload_refuses_what_no_extension_knows_and_paths_it_cannot_use(fw_bench, tmp_path):
    (tmp_path / "notes.txt").write_text("not firmware")
    msg, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "notes.txt"))
    assert failed and "no installed extension knows" in msg
    assert not (tmp_path / "fw" / "notes.txt").exists()
    msg, failed = call(fw_bench, "firmware_upload", path="board_2.bin")
    assert failed and "absolute path" in msg
    msg, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "missing.bin"))
    assert failed and "not a file" in msg
    (tmp_path / "x.bin").write_bytes(b"x")
    msg, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "x.bin"), file="../x.bin")
    assert failed and "not a path" in msg


def test_firmware_upload_replaces_a_file_only_when_asked(fw_bench, tmp_path):
    (tmp_path / "board_2.bin").write_bytes(b"image")
    same, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "board_2.bin"))
    assert not failed and same == {"file": "board_2.bin", "unchanged": True}
    (tmp_path / "board_2.bin").write_bytes(b"rebuilt image")
    msg, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "board_2.bin"))
    assert failed and "replace: true" in msg
    assert (tmp_path / "fw" / "board_2.bin").read_bytes() == b"image"
    fw_bench.swdl_run, fw_bench.fw_sel = True, "board_2.bin"
    msg, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "board_2.bin"), replace=True)
    assert failed and "being downloaded" in msg
    fw_bench.swdl_run = False
    got, failed = call(fw_bench, "firmware_upload", path=str(tmp_path / "board_2.bin"), replace=True)
    assert not failed and got["replaced"]
    assert (tmp_path / "fw" / "board_2.bin").read_bytes() == b"rebuilt image"


def test_the_405_on_a_get_is_followed_by_a_line_saying_it_is_expected(tmp_path, caplog):
    """An MCP client's GET is answered 405 by design, and on the console
    uvicorn's access line for it reads like an error. The line after it
    says otherwise, on the logger a console started by hand shows."""
    app = create_app(db_path=str(tmp_path / "x.db"))
    with TestClient(app) as client, caplog.at_level("INFO", logger="uvicorn.error"):
        assert client.get("/mcp").status_code == 405
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 200
    notes = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error"]
    assert len(notes) == 1 and "405 on /mcp" in notes[0] and "expected" in notes[0]


def test_sdo_write_takes_a_text_for_a_string_object(bench, monkeypatch):
    """As many bytes as the text has, or filled up to size; the answer names both the bytes and the
    text, and a read gives the text back."""
    sent = []

    def write(node, idx, sub, value, timeout=None):
        sent.append(value)
        return SdoResult(True, value)

    monkeypatch.setattr(bench.bus, "sdo_write", write)
    wrote, failed = call(bench, "sdo_write", node=1, index="0x2004", text="Hello")
    assert not failed and wrote == {"ok": True, "written": "0x6F6C6C6548", "text": "Hello"}
    assert '"Hello"' in bench.logs[-1]["msg"] and "MCP" in bench.logs[-1]["msg"]
    wrote, _ = call(bench, "sdo_write", node=1, index="0x2004", text="Hi", size=4)
    assert wrote["written"] == "0x00006948"
    assert sent == ["0x6F6C6C6548", "0x00006948"]


def test_sdo_write_wants_a_value_or_a_text_and_not_both(bench):
    text, failed = call(bench, "sdo_write", node=1, index="0x2004")
    assert failed and "a value or a text" in text
    text, failed = call(bench, "sdo_write", node=1, index="0x2004", value=1, text="1")
    assert failed and "a value or a text" in text
    text, failed = call(bench, "sdo_write", node=1, index="0x2004", text="Grün")
    assert failed and "ASCII" in text


def test_an_empty_string_object_reads_as_an_empty_text(bench, monkeypatch):
    monkeypatch.setattr(bench, "_object_info", lambda node, idx, sub: ObjectInfo(
        int(idx, 16), int(sub, 16), "x", 0x0009, 8, "rw"))
    monkeypatch.setattr(bench.bus, "sdo_read",
                        lambda node, idx, sub, timeout=None: SdoResult(True, "0x00"))
    got, _ = call(bench, "sdo_read", node=1, index="0x2004")
    assert got["text"] == ""
