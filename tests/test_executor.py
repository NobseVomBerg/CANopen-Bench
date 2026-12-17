"""Step executor: real YAML test cases running against the demo bus.

The demo DUTs come from the seed EDS written by conftest (0x2020:01 =
0x00260001, 0x2050 = 0x00), so expectations here exercise real SDO reads
through the BusInterface — no simulated verdicts involved.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import connect_and_scan, write_seed_eds_files

import canopen_bench.testcases as tclib
from canopen_bench import core, data
from canopen_bench import report as reportlib
from canopen_bench.core import Bench, _step_text
from canopen_bench.db import Db
from canopen_bench.plugin import BenchPlugin

PASS_TC = """\
id: "0001"
name: "identity readable"
steps:
  - nmt: start
  - wait_for: {heartbeat: operational, timeout: 2.0}
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0x260001"}
  - sdo_read: {index: "0x2050", sub: "0x00", mask: "0x04", expect: "0x00"}
"""

FAIL_TC = """\
id: "0002"
name: "wrong expectation"
steps:
  - sdo_read: {index: "0x2050", sub: "0x00", expect: "0x01"}
"""

SKIP_TC = """\
id: "0003"
name: "unmet precondition"
preconditions:
  - sdo_read: {index: "0x3000", sub: "0x00"}
steps:
  - log: "never reached"
"""

MANUAL_TC = """\
id: "0004"
name: "operator step"
steps:
  - manual: {text: "flip aux supply", timeout: 0.3}
  - sdo_read: {index: "0x1000", sub: "0x00"}
"""

ABORT_TC = """\
id: "0005"
name: "expected abort"
steps:
  - sdo_read: {index: "0x3000", sub: "0x00", expect_abort: "0x06020000"}
"""


@pytest.fixture()
def tc_bench(tmp_path):
    bench = Bench(Db(tmp_path / "t.db"))
    write_seed_eds_files(bench)
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    for name, text in (("TC0001_pass.yaml", PASS_TC), ("TC0002_fail.yaml", FAIL_TC),
                       ("TC0003_skip.yaml", SKIP_TC), ("TC0004_manual.yaml", MANUAL_TC),
                       ("TC0005_abort.yaml", ABORT_TC)):
        (tc_dir / name).write_text(text)
    bench.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})
    connect_and_scan(bench)
    bench.dispatch("dev_toggle", {"node": 1})
    return bench


def run_selected(bench: Bench, ids: set[str], during=None, timeout: float = 5.0) -> None:
    """Dispatch run_start inside an event loop and wait for the executor task."""
    bench.test_sel = set(ids)

    async def go():
        bench.dispatch("run_start", {})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while bench.running and loop.time() < deadline:
            if during:
                during(bench)  # must be idempotent — called every poll
            await asyncio.sleep(0.02)
        # in here, not after asyncio.run: on the way out that cancels the
        # run task, whose `finally` clears `running` — an overrun would look
        # like a finished run and fail later, on a result that is missing
        assert not bench.running, f"executor did not finish within {timeout:g} s"
    asyncio.run(go())


def test_catalog_comes_from_folder(tc_bench):
    snap = tc_bench.snapshot()
    ids = [row[0] for row in snap["tests"]["catalog"]]
    assert ids == ["0001", "0002", "0003", "0004", "0005"]
    assert snap["tests"]["lastRes"] == {}


def test_pass_and_expected_abort(tc_bench):
    run_selected(tc_bench, {"0001", "0005"})
    assert tc_bench.results == {"0001": "PASS", "0005": "PASS"}
    assert tc_bench.reports[0]["score"] == "2/2"
    assert tc_bench.reports[0]["ok"] is True


def test_fail_stops_run_when_stop_on_err(tc_bench):
    tc_bench.stop_on_err = True
    run_selected(tc_bench, {"0002", "0001"})  # order: 0001, 0002
    assert tc_bench.results["0002"] == "FAIL"
    assert any("stop on error" in ln["msg"] for ln in tc_bench.logs)


def test_precondition_failure_skips(tc_bench):
    tc_bench.stop_on_err = True
    run_selected(tc_bench, {"0003"})
    assert tc_bench.results == {"0003": "SKIP"}  # SKIP does not trip stop_on_err
    assert any("SKIPPED" in ln["msg"] and "precondition" in ln["msg"] for ln in tc_bench.logs)
    assert tc_bench.reports[0]["ok"] is False  # 0/1 passed


def test_manual_confirm_lets_test_pass(tc_bench):
    def confirm(bench):
        if bench.manual_prompt:
            bench.dispatch("manual_confirm", {})
    run_selected(tc_bench, {"0004"}, during=confirm)
    assert tc_bench.results == {"0004": "PASS"}


def test_manual_timeout_is_error(tc_bench):
    tc_bench.stop_on_err = False
    run_selected(tc_bench, {"0004"})  # nobody confirms; step timeout 0.3s
    assert tc_bench.results == {"0004": "ERROR"}
    assert any("manual step timed out" in ln["msg"] for ln in tc_bench.logs)


def test_run_without_selected_device_refuses(tc_bench):
    tc_bench.dispatch("dev_toggle", {"node": 1})  # deselect
    tc_bench.test_sel = {"0001"}
    tc_bench.dispatch("run_start", {})
    assert not tc_bench.running
    assert any("no target device" in ln["msg"] for ln in tc_bench.logs)


async def _thread_done_first(fn, /, *args, **kwargs):
    """`asyncio.to_thread` the way Python 3.13 and later can run it: the
    thread finished before anything waited for it, and the await returns
    without the loop getting a turn. Always so for the call that starts
    the pool's first worker; now and then for any other."""
    return fn(*args, **kwargs)


@pytest.mark.parametrize("threads", ["as-they-come", "done-first"])
def test_progress_is_published_during_run(tc_bench, monkeypatch, threads):
    """The panel must move while the run does, not jump to the end.

    Which steps reach a client is deliberately not fixed: `Bench._changed`
    coalesces, so a request arriving while a push is in flight becomes one
    trailing push rather than a queue of them (see its docstring — a run
    that pushes every step floods the socket and the page never repaints).
    So this asserts what the executor promises — progress that is about
    this case, that advances, and that is visible *before* the last step —
    and not which particular steps a given event loop let through.

    A push goes out only while the run lets go of the loop. That used to
    be left to the steps — each one on the bus awaits a thread, and up to
    3.12 that await always suspended. From 3.13 on it does not when the
    thread is done first: always for step 1 here, which starts the pool's
    first worker (so the first push stopped being step 1 on 3.13), and now
    and then for the reads after it — CI saw `[4, 4]` on 3.14, the first
    push inside the last step. `_run_program` now hands the loop over after
    every step that is not bookkeeping; `done-first` makes every thread
    finish first, which is the worst 3.13 does, so this is checked on every
    Python, every time.
    """
    if threads == "done-first":
        monkeypatch.setattr(asyncio, "to_thread", _thread_done_first)
    seen: list[dict] = []

    async def notify():  # the executor asks for a push after every step
        if tc_bench.run_prog:
            seen.append(dict(tc_bench.run_prog))
    tc_bench.set_notifier(notify)
    run_selected(tc_bench, {"0001"})

    assert seen, "no progress reached a client during the run"
    assert all(p["tid"] == "0001" and p["of"] == 4 for p in seen)
    steps = [p["step"] for p in seen]
    assert steps == sorted(steps), f"progress went backwards: {steps}"
    assert steps[0] < 4, f"nothing was published before the last step: {steps}"
    assert tc_bench.run_prog is None  # cleared after the run


# -- format v2 VM behaviour: registers, jumps, arithmetic (docs/ablaeufe/testfall-format.md) --

LOOP_TC = """\
id: "0006"
name: "count to 3 via a loop"
steps:
  - mov: {to: R1, value: 0}
  - label: loop
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 3, to: loop}
  - jump_eq: {a: R1, b: 3, to: ok}
  - fail: "count wrong"
  - label: ok
  - end:
"""

DATA_PATH_TC = """\
id: "0007"
name: "register data path through real SDO"
steps:
  - sdo_read: {index: "0x2020", sub: "0x01", into: R3}
  - sdo_write: {index: "0x2000", sub: "0x00", value: R3, size: 4}
  - sdo_read: {index: "0x2000", sub: "0x00", expect: "0x260001"}
"""

FAIL_REASON_TC = """\
id: "0008"
name: "explicit fail with reason"
steps:
  - fail: "deliberately failed for the reason-logging test"
"""

END_STOPS_TC = """\
id: "0009"
name: "end stops execution before later steps"
steps:
  - end:
  - fail: "not reached"
"""

ENDLESS_LOOP_TC = """\
id: "0010"
name: "endless loop hits the step guard"
steps:
  - label: spin
  - jump: spin
"""


def _add_tc(bench: Bench, filename: str, text: str) -> None:
    """Drop another test-case file into the already-configured TC folder and
    reload the catalog — same folder + dispatch pattern as tc_bench itself,
    without disturbing the fixture's own file set or its catalog-shape test."""
    Path(bench.paths["tc"]).joinpath(filename).write_text(text)
    bench.dispatch("tc_rescan", {})


def test_loop_with_registers_and_jumps(tc_bench):
    _add_tc(tc_bench, "TC0006_loop.yaml", LOOP_TC)
    run_selected(tc_bench, {"0006"})
    assert tc_bench.results == {"0006": "PASS"}


def test_register_data_path_through_real_sdo(tc_bench):
    _add_tc(tc_bench, "TC0007_data_path.yaml", DATA_PATH_TC)
    run_selected(tc_bench, {"0007"})
    assert tc_bench.results == {"0007": "PASS"}


def test_fail_reports_reason_in_log(tc_bench):
    _add_tc(tc_bench, "TC0008_fail_reason.yaml", FAIL_REASON_TC)
    run_selected(tc_bench, {"0008"})
    assert tc_bench.results == {"0008": "FAIL"}
    assert any("deliberately failed for the reason-logging test" in ln["msg"] for ln in tc_bench.logs)


def test_end_stops_execution_before_later_steps(tc_bench):
    _add_tc(tc_bench, "TC0009_end.yaml", END_STOPS_TC)
    run_selected(tc_bench, {"0009"})
    assert tc_bench.results == {"0009": "PASS"}  # the fail step after `end` never runs


def test_endless_loop_hits_step_limit_guard(tc_bench):
    _add_tc(tc_bench, "TC0010_endless.yaml", ENDLESS_LOOP_TC)
    run_selected(tc_bench, {"0010"})  # all-local steps (label/jump) — 10000 iterations, still fast
    assert tc_bench.results == {"0010": "ERROR"}
    assert any("step limit exceeded" in ln["msg"] for ln in tc_bench.logs)


# -- the step limit is per case: preconditions and steps share one count ----

#: 2500 turns of a three-step loop: 7501 executed steps in each part, so
#: either part alone stays under MAX_STEPS and the two together do not.
#: (Even if a label were not counted, 5001 + 5001 still passes the limit.)
PRE_AND_BODY_TC = """\
id: "0056"
name: "preconditions and steps share the step limit"
preconditions:
  - mov: {to: R1, value: 0}
  - label: pre
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 2500, to: pre}
steps:
  - mov: {to: R2, value: 0}
  - label: body
  - add: {to: R2, value: 1}
  - jump_lt: {a: R2, b: 2500, to: body}
"""

PRE_ALONE_TC = """\
id: "0057"
name: "a long precondition alone stays under the step limit"
preconditions:
  - mov: {to: R1, value: 0}
  - label: pre
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 2500, to: pre}
steps:
  - log: "body ran"
"""


def test_preconditions_and_steps_share_one_step_limit(tc_bench):
    """The format promises 10 000 executed steps per case. Each part used
    to count from zero, so a case with preconditions could run twice as
    long before the guard stopped it."""
    _add_tc(tc_bench, "TC0056_shared_limit.yaml", PRE_AND_BODY_TC)
    run_selected(tc_bench, {"0056"})
    assert tc_bench.results == {"0056": "ERROR"}
    assert any("step limit exceeded" in ln["msg"] for ln in tc_bench.logs)


def test_a_part_alone_under_the_limit_is_no_error(tc_bench):
    _add_tc(tc_bench, "TC0057_pre_alone.yaml", PRE_ALONE_TC)
    run_selected(tc_bench, {"0057"})
    assert tc_bench.results == {"0057": "PASS"}


LOOP_STEPS = [{"mov": {"to": "R1", "value": 0}}, {"label": "spin"},
              {"add": {"to": "R1", "value": 1}},
              {"jump_lt": {"a": "R1", "b": 2500, "to": "spin"}}]


def test_a_run_without_a_budget_gets_its_own_and_a_shared_one_adds_up(tmp_path):
    """A flow has no case around it: each run is held to the limit on its
    own. A budget handed in is what makes two parts one case."""
    bench = Bench(Db(tmp_path / "x.db"), plugins=[])
    bench.connected = True
    tc = tclib.TestCase(id="1", name="step budget", steps=LOOP_STEPS)

    def run(budget=None):
        regs = {name: 0 for name in tclib.REGISTERS}
        builtins = {"node": 1, "expected": 0, "session": None}
        return asyncio.run(bench._run_program(
            tc, LOOP_STEPS, 1, regs, builtins, 0, lambda step, text: None,
            lambda: False, budget=budget))

    # 7501 executed steps per run: one fits under the limit, two do not
    assert run() == ("ok", "")
    assert run() == ("ok", "")

    shared = core._StepBudget()
    assert run(budget=shared) == ("ok", "")
    assert run(budget=shared) == ("error", "step limit exceeded")


#: 4000 turns of a three-step loop: 12 001 executed steps, past MAX_STEPS.
#: The grade is all that tells these two cases apart.
PRODUCTION_SPIN_TC = """\
id: "0058"
name: "a production case may run past the step limit"
grade: production
steps:
  - mov: {to: R1, value: 0}
  - label: spin
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 4000, to: spin}
"""

AUTOMATED_SPIN_TC = """\
id: "0059"
name: "an automated case stops at the step limit"
grade: automated
steps:
  - mov: {to: R1, value: 0}
  - label: spin
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 4000, to: spin}
"""


def test_a_production_case_has_no_step_limit_but_an_automated_one_does(tc_bench):
    """The limit is there to stop a loop nobody meant. A case an operator
    runs by hand, standing beside the bench, is one somebody meant to let
    run as long as it takes — an endurance run ends with Stop, not at a
    step count — so the 12 001 steps that are an error in an automated
    case are none here."""
    _add_tc(tc_bench, "TC0058_production_spin.yaml", PRODUCTION_SPIN_TC)
    _add_tc(tc_bench, "TC0059_automated_spin.yaml", AUTOMATED_SPIN_TC)
    run_selected(tc_bench, {"0058", "0059"}, timeout=60)
    assert tc_bench.results == {"0058": "PASS", "0059": "ERROR"}
    assert any("step limit exceeded" in ln["msg"] for ln in tc_bench.logs)


ON_TIMEOUT_TC = """\
id: "0011"
name: "wait_for on_timeout jumps over a fail step"
steps:
  - wait_for: {heartbeat: operational, timeout: 0.2, on_timeout: skipped}
  - fail: "should have been jumped over"
  - label: skipped
  - end:
"""


def test_wait_for_on_timeout_jumps_instead_of_failing(tc_bench):
    # node 1 stays Pre-Operational (nobody sent NMT start), so the heartbeat
    # wait times out and on_timeout sends the VM to "skipped", past the fail.
    _add_tc(tc_bench, "TC0011_on_timeout.yaml", ON_TIMEOUT_TC)
    run_selected(tc_bench, {"0011"})
    assert tc_bench.results == {"0011": "PASS"}


LSS_ASSIGN_TC = """\
id: "0012"
name: "lss_assign renumbers and reports the assigned count into a register"
steps:
  - lss_assign: {count: 2, into: R1}
  - jump_eq: {a: R1, b: 2, to: ok}
  - fail: "lss_assign did not report the expected count"
  - label: ok
  - end:
"""


def test_lss_assign_reports_assigned_count_into_register(tc_bench):
    # tc_bench's demo bus scans 3 devices (dut_alpha_v2 x2, dut_gamma_v5 x1)
    # at nodes 1..3; lss_assign(2) renumbers the first two into 1..2 and
    # reports 2 assigned.
    _add_tc(tc_bench, "TC0012_lss_assign.yaml", LSS_ASSIGN_TC)
    run_selected(tc_bench, {"0012"})
    assert tc_bench.results == {"0012": "PASS"}


# -- wait_for list-form cob/data: races several (COB, prefix) pairs at once --

WAIT_FOR_LIST_TC = """\
id: "0013"
name: "wait_for races two cobs and reports the winning index"
steps:
  - wait_for: {cob: ["0x700", "0x783"], data: ["", "02"], timeout: 2.0, into: R5}
  - jump_eq: {a: R5, b: 1, to: ok}
  - fail: "wrong index reported"
  - label: ok
  - end:
"""


def test_wait_for_list_form_reports_index_of_matching_pair(tc_bench):
    # only the second pair's COB/prefix ever arrives — the first (0x700)
    # never does, proving the wait actually raced both, not just the first.
    _add_tc(tc_bench, "TC0013_wait_for_list.yaml", WAIT_FOR_LIST_TC)
    tc_bench.bus.queue_raw(0x783, b"\x02\x00")
    run_selected(tc_bench, {"0013"})
    assert tc_bench.results == {"0013": "PASS"}


WAIT_FOR_LIST_TIMEOUT_TC = """\
id: "0014"
name: "wait_for list-form on_timeout fires when neither cob matches"
steps:
  - wait_for: {cob: ["0x700", "0x783"], data: ["", "02"], timeout: 0.2, on_timeout: skipped}
  - fail: "should have been jumped over"
  - label: skipped
  - end:
"""


def test_wait_for_list_form_on_timeout_fires_when_neither_cob_matches(tc_bench):
    _add_tc(tc_bench, "TC0014_wait_for_list_timeout.yaml", WAIT_FOR_LIST_TIMEOUT_TC)
    run_selected(tc_bench, {"0014"})
    assert tc_bench.results == {"0014": "PASS"}


# -- wait_for value_into: the frame's payload, as the number it carries -----

WAIT_FOR_VALUE_TC = """\
id: "0054"
name: "wait_for hands the matched frame's payload to a register"
steps:
  - wait_for: {cob: "0x1A1", timeout: 2.0, into: R5, value_into: R1}
  - jump_ne: {a: R5, b: 0, to: bad}
  - jump_eq: {a: R1, b: "0x12345678", to: ok}
  - label: bad
  - fail: "the payload did not arrive as the number it carries"
  - label: ok
  - end:
"""


def test_wait_for_value_into_takes_the_payload_low_byte_first(tc_bench):
    # 78 56 34 12 on the wire is the U32 0x12345678 — the same reading an
    # SDO of that object would give, so a case can compare the two
    _add_tc(tc_bench, "TC0054_wait_for_value.yaml", WAIT_FOR_VALUE_TC)
    tc_bench.bus.queue_raw(0x1A1, b"\x78\x56\x34\x12")
    run_selected(tc_bench, {"0054"})
    assert tc_bench.results == {"0054": "PASS"}


WAIT_FOR_WIDE_VALUE_TC = """\
id: "0055"
name: "wait_for value_into spans every byte of the frame, not a fixed width"
steps:
  - wait_for: {cob: "0x1A1", timeout: 2.0, value_into: R1}
  - jump_eq: {a: R1, b: "0x0200000001", to: ok}
  - fail: "a fifth byte was cut off"
  - label: ok
  - end:
"""


def test_wait_for_value_into_is_as_wide_as_the_frame(tc_bench):
    # a 5-byte PDO is a 40-bit number; a register has no width, so nothing
    # decides for the case which four of the five bytes it meant
    _add_tc(tc_bench, "TC0055_wait_for_wide_value.yaml", WAIT_FOR_WIDE_VALUE_TC)
    tc_bench.bus.queue_raw(0x1A1, b"\x01\x00\x00\x00\x02")
    run_selected(tc_bench, {"0055"})
    assert tc_bench.results == {"0055": "PASS"}


# -- wait_for with a text: a dialog while it waits, gone with the answer ---

WAIT_TEXT_TC = """\
id: "0405"
name: "the device answers what the operator did"
steps:
  - wait_for: {cob: "0x705", data: "00", timeout: 2.0, text: "Press the key on the device"}
  - log: "answered"
"""

WAIT_TEXT_SHORT_TC = """\
id: "0406"
name: "nobody presses the key"
steps:
  - wait_for: {cob: "0x705", data: "00", timeout: 0.3, text: "Press the key on the device"}
"""


def test_wait_for_with_text_shows_it_and_closes_when_the_frame_comes(tc_bench):
    _add_tc(tc_bench, "TC0405_wait_text.yaml", WAIT_TEXT_TC)
    shown = []

    def device_answers(bench):
        # the frame comes only once the dialog is up, as it does when
        # somebody reads it and presses the key
        if bench.manual_prompt and not shown:
            shown.append(dict(bench.manual_prompt))
            bench.bus.queue_raw(0x705, b"\x00")
    run_selected(tc_bench, {"0405"}, during=device_answers)
    assert tc_bench.results == {"0405": "PASS"}
    assert shown == [{"tid": "0405", "text": "Press the key on the device", "kind": "wait"}]
    assert tc_bench.manual_prompt is None


def test_wait_for_with_text_aborted_at_the_bench_is_an_error(tc_bench):
    _add_tc(tc_bench, "TC0405_wait_text.yaml", WAIT_TEXT_TC)
    tc_bench.stop_on_err = False
    run_selected(tc_bench, {"0405"},
                 during=lambda b: b.manual_prompt and b.dispatch("manual_abort", {}))
    assert tc_bench.results == {"0405": "ERROR"}
    assert any("wait_for aborted at the bench" in ln["msg"] for ln in tc_bench.logs)


def test_an_ok_does_not_end_a_wait_for_with_text(tc_bench):
    # only the device ends it: an OK from a page or a tool would say that
    # somebody did what nobody saw happen
    _add_tc(tc_bench, "TC0406_wait_text_short.yaml", WAIT_TEXT_SHORT_TC)

    def say_ok(bench):
        if bench.manual_prompt:
            bench.dispatch("manual_confirm", {})
            bench.dispatch("manual_answer", {"choice": "ok"})
    run_selected(tc_bench, {"0406"}, during=say_ok)
    assert tc_bench.results == {"0406": "FAIL"}
    assert tc_bench.manual_prompt is None


def test_the_line_of_a_wait_for_with_text_carries_the_text():
    line = _step_text("wait_for", {"cob": "0x705", "data": "00", "timeout": 1, "text": "Press it"})
    assert line.startswith("wait for frame 0x705") and line.endswith(" — Press it")


# -- a wait that times out has to say what the bus did carry ---------------

WAIT_FOR_PREFIX_TC = """\
id: "0016"
name: "the frame arrives, one byte of it is not the one waited for"
steps:
  - wait_for: {cob: "0x181", data: "00 32 04 00 0B", timeout: 0.3}
  - end:
"""


def _tpdo1(bench: Bench) -> None:
    """The TPDO1 the device really sends — last byte 0C, not the 0B waited
    for. Every other byte agrees."""
    bench.bus.queue_raw(0x181, bytes.fromhex("003204000C"))


def test_a_wait_that_times_out_names_the_frame_that_did_arrive(tc_bench):
    """"timeout after 0.3s" about a COB-ID reads as "nothing came", and
    that is what it was taken for: a report said `wait_for 0x181 — timeout`
    four times over while the trace, open in the next tab, showed frames on
    0x181 throughout. A wait is on a COB-ID *and* a payload prefix, and the
    line named only the first half — so the half that actually failed, one
    byte in five, was the half nobody could see.

    Both halves are in the line now: what was waited for, and what the bus
    carried on that COB-ID inside the same window the match looked at.
    """
    _add_tc(tc_bench, "TC0016_wait_prefix.yaml", WAIT_FOR_PREFIX_TC)
    run_selected(tc_bench, {"0016"}, during=_once(_tpdo1))
    assert tc_bench.results == {"0016": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "00 32 04 00 0B" in said, f"what it waited for is missing: {said}"
    assert "saw 0x181 00 32 04 00 0C" in said, f"what arrived is missing: {said}"


def test_a_wait_on_a_silent_cob_id_still_says_so(tc_bench):
    """The other half of the same line: nothing arrived, and it says that
    rather than listing an empty "saw"."""
    _add_tc(tc_bench, "TC0016_wait_prefix.yaml",
            WAIT_FOR_PREFIX_TC.replace('"0x181"', '"0x182"'))
    run_selected(tc_bench, {"0016"}, during=_once(_tpdo1))
    assert tc_bench.results == {"0016": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "nothing arrived on it at all" in said, said


def test_the_step_line_shows_the_payload_it_waits_for(tc_bench):
    """The report's own line, not just the failure: a step that waits on a
    prefix has to show it, or the reader is comparing the trace against a
    condition the page does not state."""
    assert _step_text("wait_for", {"cob": "R14", "data": "00 32 04 00 0B"}) \
        == "wait for frame R14 = 00 32 04 00 0B"
    assert _step_text("wait_for", {"cob": "0x181"}) == "wait for frame 0x181"
    # and in one spelling, whatever the file writes: a payload the report
    # prints three ways is a payload the reader has to transcribe
    assert _step_text("wait_for", {"cob": "R14", "data": "0B00043200"}) \
        == "wait for frame R14 = 0B 00 04 32 00"


# -- sdo_write expect_abort: mirrors sdo_read's expect_abort handling --

SDO_WRITE_EXPECT_ABORT_MATCH_TC = """\
id: "0015"
name: "sdo_write expected abort matches"
steps:
  - sdo_write: {index: "0x2020", sub: "0x01", value: "0x01", expect_abort: "0x06010002"}
"""

SDO_WRITE_EXPECT_ABORT_BUT_WROTE_OK_TC = """\
id: "0016"
name: "sdo_write expected abort but write succeeded"
steps:
  - sdo_write: {index: "0x2000", sub: "0x00", value: "0x01", expect_abort: "0x06010002"}
"""

SDO_WRITE_EXPECT_ABORT_WRONG_CODE_TC = """\
id: "0017"
name: "sdo_write expected abort but got a different code"
steps:
  - sdo_write: {index: "0x2020", sub: "0x01", value: "0x01", expect_abort: "0x06020000"}
"""


def test_sdo_write_expected_abort_matches_is_pass(tc_bench):
    # 0x2020:01 is read-only per the seed EDS, so the write aborts with
    # 0x06010002 — exactly the expected code.
    _add_tc(tc_bench, "TC0015_sdo_write_expect_abort.yaml", SDO_WRITE_EXPECT_ABORT_MATCH_TC)
    run_selected(tc_bench, {"0015"})
    assert tc_bench.results == {"0015": "PASS"}


def test_sdo_write_expected_abort_but_write_succeeds_is_fail(tc_bench):
    # 0x2000 is writable, so the write actually succeeds despite expect_abort.
    _add_tc(tc_bench, "TC0016_sdo_write_expect_abort_wrote_ok.yaml",
            SDO_WRITE_EXPECT_ABORT_BUT_WROTE_OK_TC)
    run_selected(tc_bench, {"0016"})
    assert tc_bench.results == {"0016": "FAIL"}
    assert any("expected abort" in ln["msg"] and "wrote ok" in ln["msg"] for ln in tc_bench.logs)


def test_sdo_write_expected_abort_wrong_code_is_fail(tc_bench):
    # 0x2020:01 aborts with 0x06010002 (read-only), not the 0x06020000 expected.
    _add_tc(tc_bench, "TC0017_sdo_write_expect_abort_wrong_code.yaml",
            SDO_WRITE_EXPECT_ABORT_WRONG_CODE_TC)
    run_selected(tc_bench, {"0017"})
    assert tc_bench.results == {"0017": "FAIL"}


SDO_WRITE_PLAIN_ABORT_TC = """\
id: "0018"
name: "sdo_write without expect_abort still fails unconditionally on abort"
steps:
  - sdo_write: {index: "0x2020", sub: "0x01", value: "0x01"}
"""


def test_sdo_write_without_expect_abort_still_fails_on_abort(tc_bench):
    # Regression: adding expect_abort support must not change the plain,
    # no-expect_abort behaviour — any abort is still an unconditional FAIL.
    _add_tc(tc_bench, "TC0018_sdo_write_plain_abort.yaml", SDO_WRITE_PLAIN_ABORT_TC)
    run_selected(tc_bench, {"0018"})
    assert tc_bench.results == {"0018": "FAIL"}


# -- primitives that exist so foreign test suites can be translated ----------
# A test bench is not the only tool a device family has ever had. These
# steps come from what such a suite needs to say — a second device on the
# bus, an EMCY that arrived a moment ago, "not applicable to this variant"
# — and each is here because a case could not be expressed without it.

MULTI_NODE_TC = """\
id: "0010"
name: "a second device on the bus"
steps:
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0x260001"}
  - sdo_read: {index: "0x2020", sub: "0x01", node: 2, into: R5}
  - jump_ne: {a: R5, b: 0, to: other_answered}
  - fail: "node 2 answered nothing"
  - label: other_answered
"""

SKIP_TC_MID = """\
id: "0011"
name: "not applicable to this device"
steps:
  - sdo_read: {index: "0x2050", sub: "0x00", into: R0}
  - jump_eq: {a: R0, b: "0x99", to: applicable}
  - skip: "variant not covered by this case"
  - label: applicable
  - fail: "should not get here"
"""

MATH_TC = """\
id: "0012"
name: "the arithmetic a translated case needs"
steps:
  - mov: {to: R0, value: 5}
  - mul: {to: R0, value: "0x100"}
  - add: {to: R0, value: 3}
  - xor: {to: R0, value: 1}
  - div: {to: R0, value: 2}
  - jump_ge: {a: R0, b: "0x281", to: big_enough}
  - fail: "arithmetic went wrong"
  - label: big_enough
  - jump_le: {a: R0, b: "0x281", to: exact}
  - fail: "arithmetic went wrong the other way"
  - label: exact
"""

DIV0_TC = """\
id: "0013"
name: "division by a value the device supplied"
steps:
  - mov: {to: R1, value: 0}
  - div: {to: R0, value: R1}
"""


def test_a_step_can_target_another_node(tc_bench):
    """The case is about one DUT, but the bus has more devices on it — a
    second drive, a gateway. Without a per-step node such a
    case cannot be written down at all."""
    _add_tc(tc_bench, "TC0010_multi.yaml", MULTI_NODE_TC)
    run_selected(tc_bench, {"0010"})
    assert tc_bench.results == {"0010": "PASS"}


def test_skip_ends_the_case_as_skipped_not_failed(tc_bench):
    """"Does not apply here" is not a failure. A case that says so must not
    turn a full test run red."""
    _add_tc(tc_bench, "TC0011_skip.yaml", SKIP_TC_MID)
    run_selected(tc_bench, {"0011"})
    assert tc_bench.results == {"0011": "SKIP"}


def test_the_full_arithmetic_set(tc_bench):
    _add_tc(tc_bench, "TC0012_math.yaml", MATH_TC)
    run_selected(tc_bench, {"0012"})
    assert tc_bench.results == {"0012": "PASS"}


def test_division_by_zero_is_an_error_not_a_crash(tc_bench):
    """The divisor can come from a register the device filled, so this is a
    run-time outcome, not a broken file — ERROR, with the register named."""
    _add_tc(tc_bench, "TC0013_div0.yaml", DIV0_TC)
    run_selected(tc_bench, {"0013"})
    assert tc_bench.results == {"0013": "ERROR"}


# -- EMCY -------------------------------------------------------------------

EMCY_TC = """\
id: "0014"
name: "an emergency arrived"
steps:
  - expect_emcy: {code: "0x7100", timeout: 0.2}
"""

EMCY_MASK_TC = """\
id: "0015"
name: "only the manufacturer part is known"
steps:
  - expect_emcy: {code: "0x0071", mask: "0x00FF", timeout: 0.2}
"""

EMCY_CLEAR_TC = """\
id: "0016"
name: "cleared, so it must not count any more"
steps:
  - emcy_clear:
  - expect_emcy: {code: "0x7100", timeout: 0.2}
"""


def _emcy(bench: Bench, node: int = 1, code: int = 0x7100) -> None:
    """Feed one EMCY frame through the same path the bus takes."""
    row = {"cls": "EMCY", "node": node, "data": f"{code & 0xFF:02X} {code >> 8:02X} 00",
           "obj": "", "val": ""}
    bench._annotate_emcy(row)


def _once(send, *args, **kw):
    """A `during` hook that fires `send` once, after the case has begun.

    After, not before: a case does not inherit what the bus said before it
    started, so a frame fed in beforehand is a frame about whatever ran
    last. `_sequence_started_at` is what the runner sets when a case takes
    over, which makes it the moment to send."""
    fired: list[bool] = []

    def hook(bench: Bench) -> None:
        if not fired and bench._sequence_started_at:
            fired.append(True)
            send(bench, *args, **kw)
    return hook


def test_an_emcy_that_already_arrived_counts(tc_bench):
    """The device sends when it is ready, not when a step happens to be
    waiting. A check that only looks forward turns timing into a failure."""
    _add_tc(tc_bench, "TC0014_emcy.yaml", EMCY_TC)
    run_selected(tc_bench, {"0014"}, during=_once(_emcy))
    assert tc_bench.results == {"0014": "PASS"}


def test_an_emcy_from_before_the_case_is_not_this_case_s(tc_bench):
    """The record outlives the case. A repeat would otherwise inherit the
    errors of its own previous pass and pass on them."""
    _emcy(tc_bench)                      # before the run: whatever ran last
    _add_tc(tc_bench, "TC0014_emcy.yaml", EMCY_TC)
    run_selected(tc_bench, {"0014"})
    assert tc_bench.results == {"0014": "FAIL"}


def test_every_error_reported_counts_not_only_the_last(tc_bench):
    """Unlike a PDO, an EMCY is a report and not a state: a device with
    three things wrong with it says so three times, and a case may ask
    about any of them."""
    _add_tc(tc_bench, "TC0014_emcy.yaml", EMCY_TC)

    def two(bench):
        _emcy(bench, code=0x7100)        # the one the case asks about…
        _emcy(bench, code=0x5000)        # …and a later one on top of it
    run_selected(tc_bench, {"0014"}, during=_once(two))
    assert tc_bench.results == {"0014": "PASS"}


def test_an_error_reset_ends_the_look_back(tc_bench):
    """Code 0x0000 is the device saying every error has been accepted or
    cleared. Nothing before it is still true, whatever the clock says —
    which is the device's own word and beats any duration.

    Reported and cleared *before* the step, that is: the wait in front
    puts both frames there. What arrives while the step is waiting is
    another matter (test_an_emcy_that_is_cleared_at_once_was_still_said)."""
    _add_tc(tc_bench, "TC0014_emcy.yaml",
            EMCY_TC.replace("steps:", "steps:" + chr(10) + "  - wait: {s: 0.3}"))

    def then_cleared(bench):
        _emcy(bench, code=0x7100)
        _emcy(bench, code=0x0000)        # "…and it is dealt with"
    run_selected(tc_bench, {"0014"}, during=_once(then_cleared))
    assert tc_bench.results == {"0014": "FAIL"}


def test_no_emcy_fails_after_the_timeout(tc_bench):
    _add_tc(tc_bench, "TC0014_emcy.yaml", EMCY_TC)
    run_selected(tc_bench, {"0014"})
    assert tc_bench.results == {"0014": "FAIL"}


def test_a_mask_matches_the_manufacturer_part_only(tc_bench):
    """Which class byte a device puts in front of its own error number is
    not always documented — the mask is how a case says "this part I know"."""
    _add_tc(tc_bench, "TC0015_emcy_mask.yaml", EMCY_MASK_TC)
    run_selected(tc_bench, {"0015"}, during=_once(_emcy, code=0x7100 | 0x71))
    assert tc_bench.results == {"0015": "PASS"}


def test_emcy_clear_forgets_what_came_before(tc_bench):
    _emcy(tc_bench)
    _add_tc(tc_bench, "TC0016_emcy_clear.yaml", EMCY_CLEAR_TC)
    run_selected(tc_bench, {"0016"})
    assert tc_bench.results == {"0016": "FAIL"}


# -- the bench's own equipment ----------------------------------------------

PSU_TC = """\
id: "0017"
name: "walk the supply down and back"
tools: [PSU]
steps:
  - psu: {ch: 2, volt: 26}
  - psu: {output: on}
  - sdo_read: {index: "0x2020", sub: "0x01"}
  - psu: {ch: 2, volt: 57.5, curr: 2}
  - psu: {output: off}
"""


def test_a_case_can_drive_the_power_supply(tc_bench):
    """The reason this exists: an under-voltage case that has to ask an
    operator to turn a knob is not an automated case any more."""
    from conftest import FakeSupplyPort  # noqa: PLC0415  (test-only helper)
    port = FakeSupplyPort()
    tc_bench._psu_opener = lambda device, baud, timeout: port
    assert tc_bench._psu_connect("COM99")
    _add_tc(tc_bench, "TC0017_psu.yaml", PSU_TC)
    run_selected(tc_bench, {"0017"})
    assert tc_bench.results == {"0017": "PASS"}
    # what the case asked for, without the driver's own housekeeping
    # (identity, settings readback, the one-off measurement probe)
    commands = [w for w in port.written
                if ";V " in w or ";C " in w or w.startswith("EX")]
    assert commands == ["SEL 2;V 26.00", "EX 1", "SEL 2;V 57.50",
                        "SEL 2;C 2.000", "EX 0"]


def test_what_a_case_sets_arrives_in_the_supply_box(tc_bench):
    """The box follows a run without anybody pressing Read: every step
    that changes the supply reads it back (``_psu_read``), exactly as a
    click on the page does, and the tick loop pushes the snapshot.

    Which is also the whole of it — that read is the only one there is.
    A voltage the case never touched, or a current the device started
    drawing, stands still until somebody asks. Nothing polls.
    """
    from conftest import FakeSupplyPort  # noqa: PLC0415  (test-only helper)
    tc_bench._psu_opener = lambda device, baud, timeout: FakeSupplyPort()
    assert tc_bench._psu_connect("COM99")
    before = tc_bench.snapshot()["psu"]
    assert before["channels"][1]["volt"] == 57.0 and before["output"] is True

    _add_tc(tc_bench, "TC0017_psu.yaml", PSU_TC)
    run_selected(tc_bench, {"0017"})
    assert tc_bench.results == {"0017": "PASS"}

    # the case ends on `psu: {ch: 2, volt: 57.5, curr: 2}` then `output: off`
    after = tc_bench.snapshot()["psu"]
    assert after["channels"][1]["volt"] == 57.5
    assert after["channels"][1]["curr"] == 2.0
    assert after["output"] is False


def test_without_a_supply_the_case_errors_rather_than_blaming_the_device(tc_bench):
    """No instrument is a bench problem. FAIL would read as "the DUT did
    the wrong thing", which is a different message entirely.

    Reaching this at all takes turning the tool filter on, because a bench
    with no supply does not offer these cases by itself. That is the
    filter's whole job — and running one anyway has to say what happened
    rather than nothing."""
    tc_bench.dispatch("tool_filter_toggle", {})
    assert tc_bench.tool_filter, "no supply, so the filter starts off"
    _add_tc(tc_bench, "TC0017_psu.yaml", PSU_TC)
    run_selected(tc_bench, {"0017"})
    assert tc_bench.results == {"0017": "ERROR"}


# -- sdo_read expect/mask as a register reference (docs/ablaeufe/testfall-format.md:49) --
# A case that derives what it expects — read the variant, work out the
# screen code, then compare — writes `expect: R<n>` / `mask: R<n>`. Before
# the fix `_judge_read` got the literal string "R1", which could never equal
# a numeric SDO value, so such a case could only ever FAIL.

EXPECT_FROM_REGISTER_PASS_TC = """\
id: "0020"
name: "expect resolves from a computed register"
steps:
  - mov: {to: R1, value: "0x26"}
  - mul: {to: R1, value: "0x10000"}
  - add: {to: R1, value: 1}
  - sdo_read: {index: "0x2020", sub: "0x01", expect: R1}
"""

EXPECT_FROM_REGISTER_FAIL_TC = """\
id: "0021"
name: "expect resolves from a computed register but the arithmetic is wrong"
steps:
  - mov: {to: R1, value: "0x26"}
  - mul: {to: R1, value: "0x10000"}
  - add: {to: R1, value: 2}
  - sdo_read: {index: "0x2020", sub: "0x01", expect: R1}
"""

MASK_FROM_REGISTER_TC = """\
id: "0022"
name: "mask resolves from a register too"
steps:
  - mov: {to: R2, value: "0xFF"}
  - sdo_read: {index: "0x2020", sub: "0x01", mask: R2, expect: "0x01"}
"""

EXPECT_R0_SELF_COMPARE_TC = """\
id: "0023"
name: "expect R0 compares against what the device answers, not against itself"
steps:
  - mov: {to: R0, value: "0x99"}
  - sdo_read: {index: "0x2020", sub: "0x01", into: R0, expect: R0}
"""

READ_STORES_ONLY_INTO_TC = """\
id: "0025"
name: "a read without into leaves the registers alone"
steps:
  - mov: {to: R0, value: "0x99"}
  - sdo_read: {index: "0x2020", sub: "0x01"}
  - jump_ne: {a: R0, b: "0x99", to: overwritten}
  - sdo_read: {index: "0x2020", sub: "0x01", into: R0}
  - jump_ne: {a: R0, b: "0x260001", to: not_stored}
  - lss_assign: {count: 2}
  - jump_ne: {a: R0, b: "0x260001", to: overwritten}
  - end:
  - label: overwritten
  - fail: "a step without into wrote R0"
  - label: not_stored
  - fail: "sdo_read into R0 did not store"
"""

LITERAL_EXPECT_REGRESSION_TC = """\
id: "0024"
name: "plain literal expect and non-numeric literal expect are unaffected"
steps:
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0x260001"}
  - sdo_read: {index: "0x1008", sub: "0x00", expect: "DUT_ALPHA"}
"""


def test_sdo_read_expect_resolves_from_a_computed_register(tc_bench):
    # R1 is computed to exactly 0x00260001 — the value 0x2020:01 actually
    # holds — so this only PASSes if `expect: R1` was resolved to that
    # number before the comparison, not left as the literal string "R1".
    _add_tc(tc_bench, "TC0020_expect_register.yaml", EXPECT_FROM_REGISTER_PASS_TC)
    run_selected(tc_bench, {"0020"})
    assert tc_bench.results == {"0020": "PASS"}


def test_sdo_read_expect_from_register_fails_on_wrong_arithmetic(tc_bench):
    # Same shape, but R1 comes out to 0x260002 — one off from the device's
    # real 0x260001 — so the step must FAIL, and the message must show the
    # resolved number (proving the register was actually read), not the
    # bare register name "R1".
    _add_tc(tc_bench, "TC0021_expect_register_wrong.yaml", EXPECT_FROM_REGISTER_FAIL_TC)
    run_selected(tc_bench, {"0021"})
    assert tc_bench.results == {"0021": "FAIL"}
    fail_lines = [ln["msg"] for ln in tc_bench.logs if "0x260002" in ln["msg"]]
    assert fail_lines, tc_bench.logs
    assert not any("R1" in ln for ln in fail_lines)


def test_sdo_read_mask_resolves_from_a_register(tc_bench):
    # 0x2020:01 is 0x00260001, so "expect 0x01" only holds under a mask
    # that keeps the low byte. An unresolved "0xFF" would leave the mask
    # None and compare the whole word, which does not match — so this
    # PASSes only if the register really became 0xFF.
    _add_tc(tc_bench, "TC0022_mask_register.yaml", MASK_FROM_REGISTER_TC)
    run_selected(tc_bench, {"0022"})
    assert tc_bench.results == {"0022": "PASS"}


def test_expect_r0_compares_against_the_device_not_against_itself(tc_bench):
    """Regression for the ordering bug: R0 is preloaded to 0x99 before the
    read, and the read stores `into: R0` too. Resolving `expect: R0` *after*
    storing the read result would compare the value against itself and
    PASS unconditionally; resolving it first (against the preloaded 0x99)
    correctly FAILs since the device answers 0x260001."""
    _add_tc(tc_bench, "TC0023_expect_r0_self_compare.yaml", EXPECT_R0_SELF_COMPARE_TC)
    run_selected(tc_bench, {"0023"})
    assert tc_bench.results == {"0023": "FAIL"}


def test_only_a_step_with_into_writes_a_register(tc_bench):
    """A case keeps a value in R0 across later plain reads: neither an
    sdo_read nor an lss_assign without `into` may overwrite it."""
    _add_tc(tc_bench, "TC0025_read_stores_only_into.yaml", READ_STORES_ONLY_INTO_TC)
    run_selected(tc_bench, {"0025"})
    assert tc_bench.results == {"0025": "PASS"}


def test_literal_expect_is_unaffected_by_register_resolution(tc_bench):
    """Regression: a plain hex literal (numeric compare path) and a
    non-numeric literal like a device name (string compare path in
    `_judge_read`) must behave exactly as before — neither one is a
    register name, so `_with_registers` must leave them untouched."""
    _add_tc(tc_bench, "TC0024_literal_expect.yaml", LITERAL_EXPECT_REGRESSION_TC)
    run_selected(tc_bench, {"0024"})
    assert tc_bench.results == {"0024": "PASS"}


# -- `variants:` header enforcement (docs/ablaeufe/testfall-format.md) -------
# A case can declare which hardware variants it applies to. _exec_case skips
# it against a device reporting a different one, runs it against a matching
# one, and — because an unread variant is not a mismatch — still runs it
# against a device that never reported a variant at all: refusing to run
# over a number the bench could not read is how coverage disappears without
# a trace.

class _VariantSeedPlugin(BenchPlugin):
    """Seeds one EDS row carrying a variant config, so a scan fills the
    device's variant field — same plugin-seeded-variant approach as
    tests/test_plugins.py."""
    name = "variantseed"

    def __init__(self, row: dict):
        self._row = row

    def seed_eds(self) -> list[dict]:
        return [self._row]


VARIANT_MATCH_TC = """\
id: "0030"
name: "runs for its declared variant"
variants: ["820"]
steps:
  - log: "ran"
"""

VARIANT_MISMATCH_TC = """\
id: "0031"
name: "skipped for a variant it does not cover"
variants: ["920"]
steps:
  - fail: "should not run"
"""


@pytest.fixture()
def variant_bench(tmp_path):
    """A single DUT whose scanned variant is "820" — the seed EDS's 0x2050
    object defaults to 0, which reads back as "0x00" and is mapped to "820"
    here, same as the seeded-variant tests in tests/test_plugins.py."""
    row = {"file": "variant_dev.eds", "dev": "VARIANT_DEV", "ident": "0x4D2·0x1150",
           "code": "VAR", "enabled": True,
           "variant": {"index": "0x2050", "sub": "00", "map": {"0x00": "820"}}}
    bench = Bench(Db(tmp_path / "v.db"), plugins=[_VariantSeedPlugin(row)])
    write_seed_eds_files(bench)
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    bench.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})
    connect_and_scan(bench)
    bench.dispatch("dev_toggle", {"node": 1})
    return bench


def test_variants_header_skips_a_device_reporting_a_different_variant(variant_bench):
    dev = next(d for d in variant_bench.devices if d["node"] == 1)
    assert dev["variant"] == "820"
    _add_tc(variant_bench, "TC0031_mismatch.yaml", VARIANT_MISMATCH_TC)
    run_selected(variant_bench, {"0031"})
    assert variant_bench.results == {"0031": "SKIP"}
    assert any("920" in ln["msg"] and "820" in ln["msg"] for ln in variant_bench.logs)


def test_variants_header_runs_a_matching_device(variant_bench):
    _add_tc(variant_bench, "TC0030_match.yaml", VARIANT_MATCH_TC)
    run_selected(variant_bench, {"0030"})
    assert variant_bench.results == {"0030": "PASS"}


def test_variants_header_still_runs_against_an_unreported_variant(tc_bench):
    # tc_bench's DUTs never scan a variant (no variant config seeded), so
    # rec.variant stays "". This must still RUN, not SKIP.
    dev = next(d for d in tc_bench.devices if d["node"] == 1)
    assert dev["variant"] == ""
    _add_tc(tc_bench, "TC0030_match.yaml", VARIANT_MATCH_TC)
    run_selected(tc_bench, {"0030"})
    assert tc_bench.results == {"0030": "PASS"}


def test_a_variant_matches_however_the_two_sides_spell_the_number(tmp_path):
    """The device's variant is whatever the SDO read produced — a hex
    string like "0x00260001". A case names it the way a person writes it,
    "2490369". Comparing those as text skipped every case that declared a
    variant against real hardware, while passing any test that happened to
    spell the value byte for byte.
    """
    # no value map: the device already answers a usable number, which is
    # the shape a vendor plugin ships
    row = {"file": "variant_dev.eds", "dev": "VARIANT_DEV", "ident": "0x4D2·0x1150",
           "code": "VAR", "enabled": True, "variant": {"index": "0x2020", "sub": "01"}}
    bench = Bench(Db(tmp_path / "v.db"), plugins=[_VariantSeedPlugin(row)])
    write_seed_eds_files(bench)
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    bench.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})
    connect_and_scan(bench)
    bench.dispatch("dev_toggle", {"node": 1})
    assert next(d for d in bench.devices if d["node"] == 1)["variant"] == "0x00260001"

    # the same number three ways, then one that really is another variant
    for tid, declared, expected in (("0040", "2490369", "PASS"),
                                    ("0041", '"0x260001"', "PASS"),
                                    ("0042", '"0x00260001"', "PASS"),
                                    ("0043", "2490370", "SKIP")):
        _add_tc(bench, f"TC{tid}_v.yaml",
                f'id: "{tid}"\nname: "v"\nvariants: [{declared}]\n'
                'steps:\n  - log: "ran"\n')
        bench.results = {}
        run_selected(bench, {tid})
        assert bench.results[tid] == expected, f"variants: [{declared}]"


# -- on_fail: continue -------------------------------------------------------

FAIL_STEP_UNDER_CONTINUE_TC = """\
id: "0050"
name: "a fail: step is a failure, not an exit"
on_fail: continue
steps:
  - fail: "first reason"
  - log: "the cleanup after it still runs"
"""

FAIL_THEN_END_TC = """\
id: "0051"
name: "fail: then end: is how a case does stop there"
on_fail: continue
steps:
  - fail: "first reason"
  - end:
  - log: "should not run"
"""


def test_a_fail_step_still_reaches_the_cleanup_after_it(tc_bench):
    """A `fail:` used to end the case, on the grounds that somebody had
    written it deliberately. What they write it into is an error branch,
    and cutting the case off there leaves the device wherever the failure
    found it: observed on real hardware, a case failed while the device was
    still booting, its closing wait never ran, and the *next* case failed
    on a device that had never left startup.

    So it records the failure and carries on, like any other one. The
    verdict is unchanged — a case that says fail: has failed."""
    _add_tc(tc_bench, "TC0050_fail_continue.yaml", FAIL_STEP_UNDER_CONTINUE_TC)
    run_selected(tc_bench, {"0050"})
    assert tc_bench.results == {"0050": "FAIL"}
    assert any("first reason" in ln["msg"] for ln in tc_bench.logs)
    assert any("cleanup after it still runs" in ln["msg"] for ln in tc_bench.logs)


def test_a_case_that_really_must_stop_there_says_so(tc_bench):
    """`end:` after the `fail:` — or `on_fail: stop` in the header. Both
    are the case saying it, rather than every fail: meaning it."""
    _add_tc(tc_bench, "TC0051_fail_end.yaml", FAIL_THEN_END_TC)
    run_selected(tc_bench, {"0051"})
    assert tc_bench.results == {"0051": "FAIL"}
    assert not any("should not run" in ln["msg"] for ln in tc_bench.logs)


SKIP_AFTER_RECORDED_FAILURE_TC = """\
id: "0051"
name: "a skip after a recorded failure does not throw the failure away"
on_fail: continue
steps:
  - sdo_read: {index: "0x2050", sub: "0x00", expect: "0x99"}
  - skip: "cleanup, not applicable further"
"""


def test_skip_after_a_recorded_failure_still_reports_fail(tc_bench):
    """Under on_fail: continue, a case that fails an expectation and then
    hits `skip:` on its way out must still report FAIL with the original
    failure's reason — reporting SKIP here says the run "did not apply",
    which is not what happened: the device failed the check."""
    _add_tc(tc_bench, "TC0051_skip_after_fail.yaml", SKIP_AFTER_RECORDED_FAILURE_TC)
    run_selected(tc_bench, {"0051"})
    assert tc_bench.results == {"0051": "FAIL"}
    assert any("0x2050" in ln["msg"] and "0x99" in ln["msg"] for ln in tc_bench.logs)


# -- rand masks its result to 32 bits, like every other register write ------

RAND_MASKS_TO_32_BITS_TC = """\
id: "0052"
name: "rand masks its result to 32 bits"
steps:
  - rand: {to: R1, min: "0x100000001", max: "0x100000001"}
  - jump_eq: {a: R1, b: 1, to: ok}
  - fail: "rand did not mask to 32 bits"
  - label: ok
  - end:
"""


def test_rand_masks_its_result_to_32_bits(tc_bench):
    # min == max forces a deterministic draw: 0x100000001 masked to 32 bits
    # is 1 — every other register write (mov/add/.../sdo_read into) masks
    # the same way, so rand leaving its own result unmasked was the odd one
    # out, and it is where a case's arithmetic afterwards would go wrong.
    _add_tc(tc_bench, "TC0052_rand_mask.yaml", RAND_MASKS_TO_32_BITS_TC)
    run_selected(tc_bench, {"0052"})
    assert tc_bench.results == {"0052": "PASS"}


# -- adjust: the operator value is sized from the object just read, and a
# value that does not fit is a schema-visible ERROR, not a silent truncation

ADJUST_TOO_WIDE_TC = """\
id: "0053"
name: "adjust rejects an operator value that does not fit the read object's width"
steps:
  - adjust: {index: "0x2050", sub: "0x00"}
  - fail: "should not be reached"
"""


def test_adjust_value_that_does_not_fit_is_an_error_not_a_truncation(tc_bench):
    """0x2050 answers "0x00" — a 1-byte object per _hexstr_width. Typing 300
    (needs 9 bits) must not silently mask down to a different number and
    write it — the report would then disagree with what the operator saw
    on the meter. It has to be an ERROR that names the size, and the step
    after `adjust` must never run."""
    _add_tc(tc_bench, "TC0053_adjust_too_wide.yaml", ADJUST_TOO_WIDE_TC)

    def answer_adjust(bench):
        if bench.manual_prompt and bench.manual_prompt.get("kind") == "adjust":
            bench.dispatch("manual_answer", {"choice": "ok", "value": "300"})
    run_selected(tc_bench, {"0053"}, during=answer_adjust)
    assert tc_bench.results == {"0053": "ERROR"}
    assert any("does not fit" in ln["msg"] and "1 byte" in ln["msg"] for ln in tc_bench.logs)
    assert not any("should not be reached" in ln["msg"] for ln in tc_bench.logs)


# -- "no EMCY expected", which expect_emcy cannot express at all ------------

NO_EMCY_TC = """\
id: "0050"
name: "nothing may have gone wrong"
steps:
  - emcy_clear:
  - expect_no_emcy: {}
"""

NO_EMCY_VIOLATED_TC = """\
id: "0051"
name: "something did go wrong"
steps:
  - wait: 0.1
  - expect_no_emcy: {}
"""

NO_EMCY_FILTERED_TC = """\
id: "0052"
name: "that particular error may not have happened"
steps:
  - expect_no_emcy: {code: "0x99", mask: "0x00FF"}
"""


def test_expect_no_emcy_passes_on_a_quiet_bus(tc_bench):
    """The opposite assertion to expect_emcy, and not expressible as one:
    "nothing arrived" cannot be written as a code to match."""
    _add_tc(tc_bench, "TC0050_no_emcy.yaml", NO_EMCY_TC)
    run_selected(tc_bench, {"0050"})
    assert tc_bench.results == {"0050": "PASS"}


def test_expect_no_emcy_fails_and_names_what_it_saw(tc_bench):
    _add_tc(tc_bench, "TC0051_no_emcy_violated.yaml", NO_EMCY_VIOLATED_TC)
    run_selected(tc_bench, {"0051"}, during=_once(_emcy, code=0x1234))
    assert tc_bench.results == {"0051": "FAIL"}
    # naming the code is the difference between "something happened" and a
    # line somebody can act on
    assert any("expected no EMCY, saw 0x1234" in ln["msg"] for ln in tc_bench.logs), \
        [ln["msg"] for ln in tc_bench.logs]


def test_expect_no_emcy_with_a_code_ignores_a_different_one(tc_bench):
    """"this error did not happen" is a narrower claim than "nothing
    happened", and an EMCY with another code must not fail it."""
    _add_tc(tc_bench, "TC0052_no_emcy_filtered.yaml",
            NO_EMCY_FILTERED_TC.replace("steps:\n", "steps:\n  - wait: 0.1\n"))
    # a real EMCY, but not the one asked about
    run_selected(tc_bench, {"0052"}, during=_once(_emcy, code=0x7100))
    assert tc_bench.results == {"0052": "PASS"}


DUP_A = """id: "7700"
name: "First claimant"
steps:
  - log: "a"
"""

DUP_B = """id: "7700"
name: "Second claimant"
steps:
  - log: "b"
"""


def test_two_files_claiming_one_id_are_reported_not_silently_dropped(tc_bench):
    """The catalog is keyed by case id, so the loser of a collision is not
    in it. That used to happen in silence: a folder of 85 files produced a
    list of 81 and nothing said which four were gone."""
    _add_tc(tc_bench, "TC7700_first.yaml", DUP_A)
    _add_tc(tc_bench, "TC7700_second.yaml", DUP_B)

    kept = tc_bench.testcases["7700"]
    assert "duplicate id 7700" in kept.error
    # the file that lost is named, so it can be found and fixed
    other = "TC7700_second.yaml" if kept.file.endswith("first.yaml") else "TC7700_first.yaml"
    assert other in kept.error
    assert any("claimed by 2 files" in ln["msg"] and ln["type"] == "emcy0"
               for ln in tc_bench.logs)


def test_a_unique_id_carries_no_duplicate_error(tc_bench):
    _add_tc(tc_bench, "TC7701_alone.yaml", DUP_A.replace("7700", "7701"))
    assert "duplicate" not in (tc_bench.testcases["7701"].error or "")


def test_a_real_testcases_folder_starts_with_nothing_selected(tmp_path):
    """The demo catalog ships with a few cases ticked so the demo shows what
    a selection looks like. Those ids are ordinary numbers and collide with
    real ones, so a bench pointed at a real folder used to start with cases
    nobody had chosen already ticked — one press of Start away from running
    them against the hardware on the bench."""
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    for tid in ("0010", "0020", "0070"):        # three of the demo defaults
        (tc_dir / f"TC{tid}_real.yaml").write_text(
            f'id: "{tid}"\nname: "Real case"\nsteps:\n  - log: "x"\n')
    first = Bench(Db(tmp_path / "t.db"))
    first.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})

    reopened = Bench(Db(tmp_path / "t.db"))     # the folder is remembered
    assert set(reopened.testcases) == {"0010", "0020", "0070"}
    assert reopened.test_sel == set()


def test_the_demo_catalog_still_comes_with_its_selection(tmp_path):
    """Without a TestCases folder the demo catalog is what is on screen, and
    an empty list there shows nothing about how a run is put together."""
    bench = Bench(Db(tmp_path / "t.db"))
    assert bench.adapter == "demo" and not bench.testcases
    assert bench.test_sel == set(data.DEFAULT_TEST_SEL)


MEC_TC = """\
id: "0017"
name: "the code the device family uses"
steps:
  - expect_emcy: {mec: "0x72", timeout: 0.2}
"""

MEC_AND_REG_TC = """\
id: "0018"
name: "manufacturer code together with the error register"
steps:
  - expect_emcy: {mec: "0x6D", reg: "0x01", timeout: 0.2}
"""


def _bus_frame(cob: str, payload: str):
    """A frame as the interface hands one over — what the drain turns into
    a trace row and an EMCY record."""
    from canopen_bench.bus.interface import Frame
    return Frame(direction="RX", cob_id=cob, length="8", data=payload, decoded="EMCY")


def _emcy_frame(bench: Bench, payload: str, node: int = 1) -> None:
    """Feed one whole EMCY frame in, bytes as they are on the wire."""
    row = {"cls": "EMCY", "node": node, "data": payload, "obj": "", "val": ""}
    bench._annotate_emcy(row)


def test_the_manufacturer_error_code_is_what_a_case_can_ask_about(tc_bench):
    """A real frame off the bus: 00 10 01 72 00 00 00 00 — CiA code 0x1000,
    error register 0x01, and 0x72 in the manufacturer bytes, which is the
    code the device's own test case is written against. Only the CiA code
    used to be recorded, so `expect_emcy 0x72` compared 0x1000 against 0x72
    and reported "none seen" about an EMCY that was sitting right there.
    """
    _add_tc(tc_bench, "TC0017_mec.yaml", MEC_TC)
    run_selected(tc_bench, {"0017"},
                 during=_once(_emcy_frame, "00 10 01 72 00 00 00 00"))
    assert tc_bench.results == {"0017": "PASS"}


def test_the_error_register_is_asked_about_separately(tc_bench):
    _add_tc(tc_bench, "TC0018_mec_reg.yaml", MEC_AND_REG_TC)
    run_selected(tc_bench, {"0018"},
                 during=_once(_emcy_frame, "00 10 01 6D 00 00 00 00"))
    assert tc_bench.results == {"0018": "PASS"}


WIDE_MEC_TC = """\
id: "0019"
name: "a manufacturer code that does not fit in a byte"
steps:
  - expect_emcy: {mec: "0x0134", timeout: 0.2}
"""


def test_the_manufacturer_code_is_two_bytes_little_endian(tc_bench):
    """The frame carries it in bytes 3 and 4, the same way round as every
    other multi-byte field. Reading only byte 3 works until the first code
    above 0xFF and then compares a low byte against a whole number: here
    0x34 against 0x0134, which is "nothing arrived" about a frame that is
    right there."""
    _add_tc(tc_bench, "TC0019_wide.yaml", WIDE_MEC_TC)
    run_selected(tc_bench, {"0019"},
                 during=_once(_emcy_frame, "00 10 01 34 01 00 00 00"))
    assert tc_bench.results == {"0019": "PASS"}


def test_a_narrow_expectation_does_not_match_a_wide_code(tc_bench):
    """0x34 and 0x0134 are different codes, and the high byte is part of
    the number rather than something to ignore."""
    _add_tc(tc_bench, "TC0017_mec.yaml", MEC_TC.replace('"0x72"', '"0x34"'))
    run_selected(tc_bench, {"0017"},
                 during=_once(_emcy_frame, "00 10 01 34 01 00 00 00"))
    assert tc_bench.results == {"0017": "FAIL"}


def test_a_wrong_manufacturer_code_says_what_did_arrive(tc_bench):
    """"none seen" about a frame that arrived is the report that cost an
    evening: what is missing is not the EMCY, it is the match."""
    _add_tc(tc_bench, "TC0017_mec.yaml", MEC_TC)
    run_selected(tc_bench, {"0017"},
                 during=_once(_emcy_frame, "00 10 01 65 00 00 00 00"))
    assert tc_bench.results == {"0017": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "mec 0x0065" in said, said


def test_the_error_register_alone_does_not_make_a_match(tc_bench):
    _add_tc(tc_bench, "TC0018_mec_reg.yaml", MEC_AND_REG_TC)
    _emcy_frame(tc_bench, "00 10 01 72 00 00 00 00")   # right reg, wrong mec
    run_selected(tc_bench, {"0018"})
    assert tc_bench.results == {"0018": "FAIL"}


RESET_TC = """\
id: "001A"
name: "the reset is a report the case waits for"
steps:
  - expect_emcy: {mec: "0x0", timeout: 0.2}
"""


def test_a_case_can_wait_for_the_error_reset_itself(tc_bench):
    """Error code 0x0000 — "everything has been accepted or cleared" — is
    the frame a case waits for after it acknowledges an error, and half of
    a device family's cases end on it.

    It is also what ends the EMCY window, and the window used to cut in
    *front* of it: the boundary frame was never inside. So the one step
    written to see it was the one step that could not, and it reported
    "nothing arrived at all" about a frame sitting two rows up in the
    trace. Whether the reset is inside the window or only ends it is now
    the caller's question, because the two callers want opposite answers.
    """
    _add_tc(tc_bench, "TC001A_reset.yaml", RESET_TC)
    run_selected(tc_bench, {"001A"},
                 during=_once(_emcy_frame, "00 00 00 00 00 00 00 00"))
    assert tc_bench.results == {"001A": "PASS"}, \
        " ".join(ln["msg"] for ln in tc_bench.logs)


def test_the_reset_still_does_not_count_as_something_being_wrong(tc_bench):
    """The other half of the same rule. `expect_no_emcy` asks whether the
    device is reporting a fault, and a device that has just cleared one is
    not — reading the reset as an EMCY would fail every case that ends by
    acknowledging an error, which is the opposite mistake."""
    _add_tc(tc_bench, "TC0051_no_emcy_violated.yaml", NO_EMCY_VIOLATED_TC)
    _emcy_frame(tc_bench, "00 10 01 72 00 00 00 00")   # a real error…
    _emcy_frame(tc_bench, "00 00 00 00 00 00 00 00")   # …then acknowledged
    run_selected(tc_bench, {"0051"})
    assert tc_bench.results == {"0051": "PASS"}, \
        " ".join(ln["msg"] for ln in tc_bench.logs)


WRITE_SHAPES_TC = """\
id: "0020"
name: "what a write puts in the report"
steps:
  - sdo_write: {index: "0x2000", sub: "0x00", value: "0x00000001", note: "a literal"}
  - sdo_read: {index: "0x2020", sub: "0x01", into: R3}
  - sdo_write: {index: "0x2000", sub: "0x00", value: R3, size: 4, note: "a register"}
"""


def test_a_write_that_worked_says_it_once(tc_bench):
    """"write 0x220C:0x00 = 0x00000001" followed by "Response: wrote
    0x00000001" is the same number twice. A write that succeeded answers
    with nothing, so there is nothing to fill a line with — and the value
    is already on the step line.

    Where it is *not* — a register, a builtin — the resolved value joins
    the step line instead, because otherwise what went on the wire appears
    nowhere at all.
    """
    _add_tc(tc_bench, "TC0020_shapes.yaml", WRITE_SHAPES_TC)
    run_selected(tc_bench, {"0020"})
    assert tc_bench.results == {"0020": "PASS"}
    steps = tc_bench._run_cases[0].steps

    literal = steps[0]
    assert literal.text.endswith("= 0x00000001  (Writable counter)"), literal.text
    assert literal.detail == "", f"still a second line: {literal.detail!r}"

    from_register = steps[2]
    assert "= R3 = 0x00260001" in from_register.text, from_register.text
    assert from_register.detail == ""


FRAME_TC = """\
id: "0023"
name: "what a raw frame puts in the report"
steps:
  - mov: {to: R1, value: "0x40"}
  - can_send: {cob: "0x3FF", data: ["0x01", 0, 0, 0, 0, R1, "0x01"], note: "a PDO"}
  - can_send: {cob: "0x80", data: [], note: "SYNC"}
"""


def test_a_raw_frame_says_which_bytes_went_out(tc_bench):
    """"send frame 0x3FF" names a COB-ID and nothing else — the payload is
    the entire content of the step, and it appeared nowhere in the report.
    Reading it back against the trace was the only way to tell what the
    device was actually told, which is the wrong amount of work for the
    question "what did we send".

    Spelled the way the trace spells it, so the two lines can be compared
    without transcribing either. A frame with no payload (SYNC) has
    nothing to add, and adds nothing.
    """
    _add_tc(tc_bench, "TC0023_frame.yaml", FRAME_TC)
    run_selected(tc_bench, {"0023"})
    assert tc_bench.results == {"0023": "PASS"}
    steps = tc_bench._run_cases[0].steps

    assert steps[1].text == "send frame 0x3FF = 01 00 00 00 00 40 01", steps[1].text
    assert steps[2].text == "send frame 0x80", steps[2].text


def test_the_frame_in_the_report_is_the_frame_on_the_bus(tc_bench):
    """One source for both, so the report cannot name a frame the device
    never saw. The register in the payload is resolved once."""
    _add_tc(tc_bench, "TC0023_frame.yaml", FRAME_TC)
    run_selected(tc_bench, {"0023"})
    # straight off the bus, not out of the snapshot: the tick loop that
    # normally drains it does not run in a test
    sent = [f for f in tc_bench.bus.poll_frames(4096)
            if f.cob_id == "0x3FF" and f.direction == "TX"]
    assert sent, "the frame never reached the bus"
    line = tc_bench._run_cases[0].steps[1].text
    assert line.endswith(sent[-1].data), (line, sent[-1].data)


LINE_TC = """\
id: "0024"
name: "the line a step is on"
steps:
  - wait: 0.01
  - can_send: {cob: "0x3FE", data: ["$line"], note: "where are we"}
"""


def test_a_step_can_send_the_line_the_report_will_print(tc_bench):
    """One number for three places: the row in the report, the line an
    editor jumps to, and what a marker step puts on the bus. A trace and
    a report are read side by side — matching them by counting steps is
    what this is instead of.

    The file's own line, not the step's ordinal: the report prints that
    one, and an inserted step moves both together."""
    _add_tc(tc_bench, "TC0024_line.yaml", LINE_TC)
    run_selected(tc_bench, {"0024"})
    assert tc_bench.results == {"0024": "PASS"}

    marker = tc_bench._run_cases[0].steps[1]
    assert marker.line == 5, "the can_send is line 5 of the file"
    sent = [f for f in tc_bench.bus.poll_frames(4096)
            if f.cob_id == "0x3FE" and f.direction == "TX"]
    assert sent and sent[-1].data == "05", sent


def test_outside_a_run_the_line_is_no_line(tc_bench):
    """A value rather than an exception: a step type asking where it is
    can say "nowhere" — a case rendered for the catalog is not running."""
    from canopen_bench.core import _resolve  # noqa: PLC0415  (private on purpose)
    assert _resolve("$line", {}, {}) == 0


def test_a_write_that_failed_still_says_why(tc_bench):
    """The line is dropped because it was empty of news, not because a
    failing write should go unexplained."""
    _add_tc(tc_bench, "TC0021_bad.yaml",
            'id: "0021"\nname: x\nsteps:\n'
            '  - sdo_write: {index: "0x3000", sub: "0x00", value: 1, size: 4}\n')
    run_selected(tc_bench, {"0021"})
    assert tc_bench.results == {"0021": "FAIL"}
    assert "abort" in tc_bench._run_cases[0].steps[0].detail


BINARY_TC = """\
id: "0022"
name: "values written in bits"
steps:
  - mov: {to: R1, value: "0b1100"}
  - jump_eq: {a: R1, b: 12, to: ok}
  - fail: "0b1100 is not twelve"
  - label: ok
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0b00000000001001100000000000000001"}
"""


def test_a_binary_literal_is_read_as_binary(tc_bench):
    """"0b1100" is *valid hexadecimal* — 0, B, 1, 1, 0, 0 — so reading it
    with int(s, 16) gives 725248 instead of 12 and raises nothing. Every
    number in such a case is then wrong the same way, which is how it
    passes its own comparisons and tells nobody.
    """
    _add_tc(tc_bench, "TC0022_bits.yaml", BINARY_TC)
    run_selected(tc_bench, {"0022"})
    assert tc_bench.results == {"0022": "PASS"}


def test_a_bit_level_expectation_is_not_a_nibble_one(tc_bench):
    """A "#" in a hex filter is four bits at once, so a single-bit check
    cannot be written that way — 0x2020:01 is 0x00260001, and asserting
    bit 0 alone has to leave the other three bits of that nibble free."""
    _add_tc(tc_bench, "TC0023_bit.yaml",
            'id: "0023"\nname: x\nsteps:\n'
            '  - sdo_read: {index: "0x2020", sub: "0x01", '
            'expect: "0x00000001", mask: "0x00000001"}\n')
    run_selected(tc_bench, {"0023"})
    assert tc_bench.results == {"0023": "PASS"}


def _order_for(bench: Bench, visible: list[str], timeout: float = 5.0) -> list[str]:
    """What a run would execute, given those ids on screen. Started and
    stopped inside a loop, because run_start hands the case list to a task."""
    bench.test_sel = {"0001", "0002", "0005"}

    async def go():
        bench.dispatch("run_start", {"ids": visible})
        order = list(bench.run_order)
        bench.dispatch("run_stop", {})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while bench.running and loop.time() < deadline:
            await asyncio.sleep(0.02)
        # bounded, so a stop that is not honoured fails instead of hanging
        # the suite, and checked in here: on the way out asyncio.run cancels
        # the run task, whose `finally` clears `running`
        assert not bench.running, f"executor did not finish within {timeout:g} s"
        return order
    return asyncio.run(go())


def test_a_case_that_is_filtered_off_the_screen_does_not_run(tc_bench):
    """A filter narrows the list, not the selection. So a case selected
    before the filter was set stays selected while being invisible — and
    ran: the category said `automated`, the screen showed 47 of 85, and the
    run was 74 long, stopping at a question from a semi-automated case
    nobody could see.

    The Start button has always counted "selected among shown". This is the
    number it was already promising.
    """
    assert _order_for(tc_bench, ["0001", "0005"]) == ["0001", "0005"]


def test_the_run_order_follows_the_catalog_not_the_client(tc_bench):
    """The ids say which, never in what order — a list arriving shuffled
    must not shuffle the run."""
    assert _order_for(tc_bench, ["0005", "0002", "0001"]) == ["0001", "0002", "0005"]


DUMP_TC = """\
id: "0024"
name: "the register state, written down"
steps:
  - mov: {to: R1, value: 12}
  - sdo_read: {index: "0x2020", sub: "0x01", into: R3}
  - dump_registers: {note: "state before the write"}
"""


def test_dump_registers_puts_every_register_in_the_report(tc_bench):
    """53 lines across 26 of the real cases ask for this. What they are
    asking for is the register state at that point, in the report somebody
    reads afterwards — so it goes in the step's own detail, all sixteen of
    them whether the case has touched one or not. "R7 is missing" would be
    a fact about the list rather than about the run."""
    _add_tc(tc_bench, "TC0024_dump.yaml", DUMP_TC)
    run_selected(tc_bench, {"0024"})
    assert tc_bench.results == {"0024": "PASS"}

    step = tc_bench._run_cases[0].steps[-1]
    assert step.text == "dump registers"
    assert step.note == "state before the write"
    # the case looking at its own registers is bookkeeping, not traffic —
    # same kind as the jumps and arithmetic around it
    assert step.state == "flow"
    for name in (f"R{i}" for i in range(16)):
        assert f"{name} = 0x" in step.detail, f"{name} missing from the dump"
    # both bases, because a case mixes them: a screen id reads in hex, a
    # count does not
    assert "R1 = 0x0000000C (12)" in step.detail
    assert "R3 = 0x00260001 (2490369)" in step.detail


def test_dump_registers_needs_no_value_and_takes_no_stray_field():
    from canopen_bench.testcases import parse_testcase

    bare = 'id: "1"\nname: x\nsteps:\n  - dump_registers:\n'
    assert parse_testcase(bare, "TC1_x.yaml").error is None
    stray = 'id: "1"\nname: x\nsteps:\n  - dump_registers: {to: R1}\n'
    assert "unknown field" in parse_testcase(stray, "TC1_x.yaml").error


BASE_TC = """\
id: "0025"
name: "the answer in the base it was asked in"
steps:
  - sdo_read: {index: "0x2020", sub: "0x01", expect: 2490369, note: "decimal"}
  - sdo_read: {index: "0x2020", sub: "0x01", expect: "0x260001", note: "hex"}
  - sdo_read: {index: "0x2020", sub: "0x01", note: "no expectation"}
"""


def test_the_answer_comes_back_in_the_base_it_was_asked_in(tc_bench):
    """A case asks in the base it wants to read: a tension in counts is
    unreadable as hex, a screen id is unreadable as anything else. The old
    tool worked that way and the cases were written against it — the
    expectation's own spelling says which, and the converter keeps it
    (decimal becomes a YAML integer, hex stays a "0x…" string)."""
    _add_tc(tc_bench, "TC0025_base.yaml", BASE_TC)
    run_selected(tc_bench, {"0025"})
    assert tc_bench.results == {"0025": "PASS"}

    decimal, hexed, plain = tc_bench._run_cases[0].steps[:3]
    assert decimal.detail == "Response: 2490369", decimal.detail
    assert hexed.detail == "Response: 0x00260001", hexed.detail
    # nothing to go on, so it stays as the device sent it
    assert plain.detail == "Response: 0x00260001", plain.detail


# -- the folder is re-read when a run starts ---------------------------------

EDIT_TC_FIRST = """\
id: "0031"
name: "edited between runs"
steps:
  - log: "the first version"
  - end:
"""

EDIT_TC_SECOND = """\
id: "0031"
name: "edited between runs"
steps:
  - fail: "the edited version ran"
  - end:
"""

EDIT_TC_BROKEN = """\
id: "0031"
name: "edited between runs"
steps:
  - not_a_step: {}
  - end:
"""


def test_a_case_edited_on_disk_runs_as_edited(tc_bench):
    """Editing a YAML used to need the whole tool restarted: the catalog was
    read at startup and at nothing else the UI could reach. A run now reads
    the folder first, so what runs is what is on disk."""
    _add_tc(tc_bench, "TC0031_edit.yaml", EDIT_TC_FIRST)
    run_selected(tc_bench, {"0031"})
    assert tc_bench.results == {"0031": "PASS"}

    Path(tc_bench.paths["tc"]).joinpath("TC0031_edit.yaml").write_text(EDIT_TC_SECOND)
    run_selected(tc_bench, {"0031"})          # no rescan, no restart
    assert tc_bench.results == {"0031": "FAIL"}


def test_a_case_broken_since_the_last_scan_is_named_rather_than_dropped(tc_bench):
    """A case that a fresh typo made unreadable falls out of the catalog, and
    the start narrows the selection to what is runnable. Silently, that is a
    run that did less than the button promised — so it says which."""
    _add_tc(tc_bench, "TC0031_edit.yaml", EDIT_TC_FIRST)
    Path(tc_bench.paths["tc"]).joinpath("TC0031_edit.yaml").write_text(EDIT_TC_BROKEN)
    tc_bench.logs = []

    run_selected(tc_bench, {"0031"})

    assert any(ln["type"] == "emcy0" and "no longer readable" in ln["msg"]
               and "0031" in ln["msg"] for ln in tc_bench.logs), tc_bench.logs
    assert tc_bench.results == {}             # and it did not run


def test_a_case_hidden_by_the_tool_filter_is_not_reported_as_broken(tc_bench):
    """The filter hiding a case is not the folder losing it. Only what the
    re-read actually cost gets named, or the message cries wolf every time
    somebody runs with a filter set."""
    _add_tc(tc_bench, "TC0031_edit.yaml", EDIT_TC_FIRST)
    tc_bench.logs = []

    run_selected(tc_bench, {"0031"})

    assert not [ln for ln in tc_bench.logs if "no longer readable" in ln["msg"]]


def test_a_sub_index_is_two_digits_wide_in_read_and_write_alike():
    """A sub-index is a byte however the file wrote it — 1, "1" and "0x01"
    are one address, and three renderings of it in one report invite the
    reader to wonder whether they are."""
    assert _step_text("sdo_read", {"index": "0x2345", "sub": 1}) == "read 0x2345:0x01"
    assert _step_text("sdo_write", {"index": "0x2345", "sub": "0x1", "value": "0x0C"}) \
        == "write 0x2345:0x01 = 0x0C"
    assert _step_text("sdo_read", {"index": "0x2345", "sub": "0x10"}) == "read 0x2345:0x10"


# -- loops: LoopBegin / LoopEnd, as the CSV always wrote them ----------------

LOOP_COUNT_TC = """\
id: "0040"
name: "a loop reads as a loop"
steps:
  - mov: {to: R1, value: 0}
  - loop: 3
  - add: {to: R1, value: 1}
  - loop_end:
  - jump_eq: {a: R1, b: 3, to: ok}
  - fail: "the body did not run three times"
  - label: ok
  - end:
"""


def test_a_loop_runs_its_body_n_times_and_counts_down_in_the_report(tc_bench):
    """The counter is the executor's: a case cannot lose track of its own
    loop by writing to the wrong Rn."""
    _add_tc(tc_bench, "TC0040_loop.yaml", LOOP_COUNT_TC)
    run_selected(tc_bench, {"0040"})
    assert tc_bench.results == {"0040": "PASS"}

    lines = [s.text for s in tc_bench._run_cases[0].steps]
    assert "LoopBegin 3" in lines
    # counting down the turns still to come, which is what says "three of
    # these rows are one loop" rather than three unrelated passes
    assert [ln for ln in lines if ln.startswith("LoopEnd")] == [
        "LoopEnd, loopsLeft: 2", "LoopEnd, loopsLeft: 1", "LoopEnd, loopsLeft: 0"]


LOOP_FROM_REGISTER_TC = """\
id: "0043"
name: "a count the case works out first"
steps:
  - mov: {to: R11, value: 0}
  - add: {to: R11, value: 6}
  - add: {to: R11, value: 11}
  - mov: {to: R1, value: 0}
  - loop: {n: R11}
  - add: {to: R1, value: 1}
  - mov: {to: R11, value: 1}
  - loop_end:
  - jump_eq: {a: R1, b: 17, to: ok}
  - fail: "the body did not run seventeen times"
  - label: ok
  - end:
"""


def test_a_loop_may_count_what_the_case_worked_out(tc_bench):
    """A case does not always know the count when it is written: one asks
    the device which variant it is and then loops over as many parameters
    as that variant has. The body writes to that register while the loop
    is turning, which must not move it — the executor took the number when
    the loop opened."""
    _add_tc(tc_bench, "TC0043_from_register.yaml", LOOP_FROM_REGISTER_TC)
    run_selected(tc_bench, {"0043"})
    assert tc_bench.results == {"0043": "PASS"}
    lines = [s.text for s in tc_bench._run_cases[0].steps]
    assert "LoopBegin R11 = 17" in lines   # the register, and what it held
    assert lines.count("LoopEnd, loopsLeft: 0") == 1


LOOP_BREAK_TC = """\
id: "0041"
name: "a loop can be left early"
steps:
  - mov: {to: R1, value: 0}
  - loop: 10
  - add: {to: R1, value: 1}
  - jump_eq: {a: R1, b: 2, to: enough}
  - jump: carry_on
  - label: enough
  - loop_break:
  - label: carry_on
  - loop_end:
  - jump_eq: {a: R1, b: 2, to: ok}
  - fail: "the break did not leave the loop"
  - label: ok
  - end:
"""


def test_loop_break_continues_after_the_loop_end(tc_bench):
    """Out of the loop, not out of the case: the steps after loop_end are
    where a case puts the bench back, and a break that skipped them would
    leave the device wherever the loop stopped."""
    _add_tc(tc_bench, "TC0041_break.yaml", LOOP_BREAK_TC)
    run_selected(tc_bench, {"0041"})
    assert tc_bench.results == {"0041": "PASS"}

    lines = [s.text for s in tc_bench._run_cases[0].steps]
    assert lines.count("LoopBreak") == 1
    # the first turn reached loop_end normally; the break happened on the
    # second, so the loop stopped six turns short of its ten
    assert [ln for ln in lines if ln.startswith("LoopEnd")] == ["LoopEnd, loopsLeft: 9"]
    # and the case carried on past the loop rather than ending there
    assert lines[-1] == "end"


LOOP_ZERO_TC = """\
id: "0042"
name: "a loop of nothing"
steps:
  - mov: {to: R1, value: 0}
  - loop: 0
  - add: {to: R1, value: 1}
  - loop_end:
  - jump_eq: {a: R1, b: 0, to: ok}
  - fail: "the body ran"
  - label: ok
  - end:
"""


def test_a_loop_of_zero_skips_its_body(tc_bench):
    """So a converter that computes the count has no zero to special-case."""
    _add_tc(tc_bench, "TC0042_zero.yaml", LOOP_ZERO_TC)
    run_selected(tc_bench, {"0042"})
    assert tc_bench.results == {"0042": "PASS"}


def test_loop_steps_read_as_flow_not_as_traffic(tc_bench):
    """Same kind as the jumps and arithmetic around them — nothing about a
    loop reaches the bus."""
    _add_tc(tc_bench, "TC0040_loop.yaml", LOOP_COUNT_TC)
    run_selected(tc_bench, {"0040"})
    for step in tc_bench._run_cases[0].steps:
        if step.text.startswith(("LoopBegin", "LoopEnd")):
            assert step.state == "flow", step.text


# -- a wait as long as a register says ----------------------------------------

WAIT_FROM_REGISTER_TC = """\
id: "0044"
name: "a wait the case worked out first"
steps:
  - mov: {to: R3, value: 300}
  - wait: {ms: R3, note: "as long as the device holds off"}
"""


def test_a_wait_may_last_as_long_as_a_register_says(tc_bench):
    """A case reads how long the device holds off and waits exactly that
    before it goes on — the device ignores what comes sooner. Written down
    as a number when the case was converted, that wait came out as 0 s,
    and the case failed whenever the delay had not run out yet."""
    _add_tc(tc_bench, "TC0044_wait_register.yaml", WAIT_FROM_REGISTER_TC)
    run_selected(tc_bench, {"0044"})
    assert tc_bench.results == {"0044": "PASS"}
    case = tc_bench._run_cases[0]
    assert case.seconds >= 0.3
    wait = case.steps[-1]
    assert wait.text == "wait R3 = 300 ms"      # the register, and what it held
    assert wait.note == "as long as the device holds off"
    assert _step_text("wait", {"ms": "R3"}) == "wait R3 ms"   # the file alone


LONG_WAIT_TC = """\
id: "0045"
name: "a wait nobody meant"
steps:
  - mov: {to: R0, value: 0}
  - sub: {to: R0, value: 1}
  - wait: {ms: R0}
"""


def test_a_stop_ends_a_wait_rather_than_sitting_it_out(tc_bench):
    """A length worked out at run time is in no file to check: a register
    that wrapped below zero is 49 days. The stop has to end the wait."""
    _add_tc(tc_bench, "TC0045_long_wait.yaml", LONG_WAIT_TC)

    def stop_while_waiting(bench: Bench) -> None:
        if (bench.run_prog or {}).get("text", "").startswith("wait"):
            bench.dispatch("run_stop", {})

    run_selected(tc_bench, {"0045"}, during=stop_while_waiting, timeout=2.0)
    assert tc_bench.results == {"0045": "ERROR"}
    wait = tc_bench._run_cases[0].steps[-1]
    assert wait.text == "wait R0 = 4294967295 ms"
    assert (wait.state, wait.detail) == ("error", "aborted")


OVERRUN_TC = """\
id: "0046"
name: "longer than run_selected waits"
steps:
  - wait: 10
"""


def test_a_run_that_outlasts_run_selected_fails_on_that(tc_bench):
    """An overrun has to say so. Checked after asyncio.run, the guard never
    could: that cancels the run task on the way out, the task's `finally`
    clears `running`, and the overrun surfaced as whatever was asserted
    next — `{} == {'0301': 'PASS'}` for a fastscan run on Windows."""
    _add_tc(tc_bench, "TC0046_overrun.yaml", OVERRUN_TC)
    with pytest.raises(AssertionError, match=r"did not finish within 0\.2 s"):
        run_selected(tc_bench, {"0046"}, timeout=0.2)


# -- how far back an EMCY check may look -------------------------------------

GAP_TC = """\
id: "0031"
name: "the notification arrives before the step that asks about it"
steps:
  - wait: {s: 0.5}
  - expect_emcy: {mec: "0x6C", timeout: 0.2}
"""

REARM_TC = """\
id: "0032"
name: "enter, leave, enter again"
steps:
  - expect_emcy: {mec: "0x6C", timeout: 0.5}
  - expect_emcy: {mec: 0, timeout: 0.5}
  - expect_emcy: {mec: "0x6C", timeout: 0.5}
"""


def test_an_emcy_from_earlier_in_the_case_still_answers(tc_bench):
    """The device sends an EMCY when the event happens; the case then
    checks the consequences — a screen, an error code, an LED — before
    asking about the frame. A settle and three SDO reads are a normal gap,
    and a window measured in fractions of a second said "none seen within
    1s" about a frame it listed in the same message, because only the
    message was unbounded."""
    _add_tc(tc_bench, "TC0031_gap.yaml", GAP_TC)
    run_selected(tc_bench, {"0031"},
                 during=_once(_emcy_frame, "00 10 01 6C 00 00 00 00"))
    assert tc_bench.results == {"0031": "PASS"}


def test_a_cleared_error_stops_answering_for_the_next_one(tc_bench):
    """What keeps the window strict, and what such a case is written for:
    enter a state, leave it, enter it again. The device clears with an
    EMCY 0, the reset ends the window, and the second `mec 0x6C` is
    therefore asking about the *fresh* report — a bench that let the first
    one through would pass the exact regression the case exists to
    catch."""
    _add_tc(tc_bench, "TC0032_rearm.yaml", REARM_TC)
    frames = ["00 10 01 6C 00 00 00 00",     # entered
              "00 00 00 00 00 00 00 00",     # left: error reset
              "00 10 01 6C 00 00 00 00"]     # entered again, freshly
    sent = {"upto": -1}

    def feed(bench: Bench) -> None:
        # one frame per step, keyed off which step is waiting: each
        # expectation is answered by its own report and by no other, with
        # no sleeps to get the order right
        at = (bench.run_prog or {}).get("step")
        if at is not None and at - 1 > sent["upto"] and at - 1 < len(frames):
            sent["upto"] = at - 1
            _emcy_frame(bench, frames[at - 1])

    run_selected(tc_bench, {"0032"}, during=feed)
    assert tc_bench.results == {"0032": "PASS"}


def test_the_step_that_fails_lists_what_it_actually_looked_at(tc_bench):
    """The message and the matching share a window now. They did not, and
    "none seen within 1s; saw 0x1000 ... mec 0x006C" is what that reads
    like from the outside: the bench naming the frame it was asked about
    while saying it never arrived."""
    _add_tc(tc_bench, "TC0033_other.yaml", GAP_TC.replace('"0x6C"', '"0x99"')
            .replace('id: "0031"', 'id: "0033"'))
    run_selected(tc_bench, {"0033"},
                 during=_once(_emcy_frame, "00 10 01 6C 00 00 00 00"))
    assert tc_bench.results == {"0033": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "mec 0x006C" in said, said


# -- the Result filter's data ------------------------------------------------

def _write_summary(folder: Path, name: str, started: str, cases: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps({"started": started, "cases": cases}),
                               encoding="utf-8")


def test_the_result_filter_asks_the_folder_for_a_window(tc_bench):
    """The one thing that remembers a run after a restart is the results
    folder, and only the server can read it. On request, not in every
    snapshot: a page that is not filtering by result has no use for it,
    and folding the whole folder every tick to serve a filter nobody has
    turned on is the same folder, every tick."""
    bench = tc_bench
    today = datetime.now().isoformat(timespec="seconds")
    _write_summary(Path(bench.paths["res"]), "run_a__summary.json", today,
                   [{"id": "0001", "verdict": "FAIL"},
                    {"id": "0002", "verdict": "PASS"},
                    {"id": "0003", "verdict": "SKIP"}])

    assert bench.snapshot()["tests"]["history"] is None, "not until asked"
    bench.dispatch("tests_history", {"window": "7"})
    hist = bench.snapshot()["tests"]["history"]
    assert hist["window"] == "7" and hist["runs"] == 1
    assert hist["verdicts"] == {"0001": "FAIL", "0002": "PASS", "0003": "SKIP"}
    # the other side of the window, for "not run · 30 d": a SKIP is not a
    # run, so 0003 is due although it has a verdict
    assert hist["ran"] == ["0001", "0002"]


def test_a_window_outside_the_range_is_pulled_back_in(tc_bench):
    """90 days is as far as the overview looks and as far as this does."""
    tc_bench.dispatch("tests_history", {"window": "900"})
    assert tc_bench.snapshot()["tests"]["history"]["window"] == "90"
    tc_bench.dispatch("tests_history", {"window": ""})
    assert tc_bench.snapshot()["tests"]["history"]["window"] == "7"  # unset


def test_a_run_older_than_the_window_does_not_answer(tc_bench):
    bench = tc_bench
    old = (datetime.now() - timedelta(days=40)).isoformat(timespec="seconds")
    _write_summary(Path(bench.paths["res"]), "run_old__summary.json", old,
                   [{"id": "0001", "verdict": "FAIL"}])
    bench.dispatch("tests_history", {"window": "7"})
    assert bench.snapshot()["tests"]["history"]["verdicts"] == {}
    assert bench.snapshot()["tests"]["history"]["ran"] == []      # due
    bench.dispatch("tests_history", {"window": "90"})
    assert bench.snapshot()["tests"]["history"]["verdicts"] == {"0001": "FAIL"}
    assert bench.snapshot()["tests"]["history"]["ran"] == ["0001"]


def test_the_window_follows_the_run_that_just_wrote_into_it(tc_bench):
    """A filter on "failed · 1 d" is a filter on the folder this run adds
    to. Left as it was, the case that went red a second ago stayed out of
    the list until somebody picked the window again — the list saying
    "nothing failed" about the run they are looking at."""
    bench = tc_bench
    _add_tc(bench, "TC0041_red.yaml", FAIL_TC.replace('id: "0002"', 'id: "0041"'))
    bench.dispatch("tests_history", {"window": "1"})
    assert bench.snapshot()["tests"]["history"]["verdicts"] == {}

    run_selected(bench, {"0041"})

    hist = bench.snapshot()["tests"]["history"]
    assert hist["window"] == "1", "the window the operator picked, not another"
    assert hist["verdicts"].get("0041") == "FAIL"


def test_the_last_run_is_the_last_run_that_finished(tc_bench):
    """Not this session's verdicts. Those are what the page had before —
    and they are cleared the moment a run starts, so the filter emptied
    the list at the press of Start and let the rows back in one at a time
    as they failed again. Out of the folder it is a fact that holds
    still: the run that finished, whenever that was."""
    bench = tc_bench
    old = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
    new = datetime.now().isoformat(timespec="seconds")
    _write_summary(Path(bench.paths["res"]), "run_old__summary.json", old,
                   [{"id": "0001", "verdict": "FAIL"}])
    _write_summary(Path(bench.paths["res"]), "run_new__summary.json", new,
                   [{"id": "0002", "verdict": "FAIL"}])

    bench.dispatch("tests_history", {"window": "run"})
    hist = bench.snapshot()["tests"]["history"]
    assert hist["window"] == "run" and hist["runs"] == 1
    assert hist["verdicts"] == {"0002": "FAIL"}, "only the newest run's cases"


def test_the_list_holds_still_while_the_run_it_selected_is_running(tc_bench):
    """The complaint this answers: filter on the failures, select them,
    press Start — and every row disappeared until it failed again, which
    is the one moment the list has a job to do.

    During the run the folder has not changed, so the filter stands on
    the same verdicts and the rows stay where they are; the Result column
    fills in beside them. The report the run writes at the end is what
    moves the window on."""
    bench = tc_bench
    _write_summary(Path(bench.paths["res"]), "run_before__summary.json",
                   datetime.now().isoformat(timespec="seconds"),
                   [{"id": "0001", "verdict": "FAIL"}])
    bench.dispatch("tests_history", {"window": "run"})
    assert bench.snapshot()["tests"]["history"]["verdicts"] == {"0001": "FAIL"}

    seen = []

    def while_running(b):
        seen.append(dict(b.snapshot()["tests"]["history"]["verdicts"]))

    run_selected(bench, {"0001"}, during=while_running)

    assert seen, "the run finished before anything could be looked at"
    assert all(v == {"0001": "FAIL"} for v in seen), \
        "the filter's ground moved while the run was going"
    # …and once it is over, the window is the run that just finished
    assert bench.snapshot()["tests"]["history"]["verdicts"] == {"0001": "PASS"}


# -- the report is written while the run goes --------------------------------

SLOW_TC = """\
id: "0050"
name: "long enough to look at"
steps:
  - log: "first"
  - wait: 0.25
  - log: "second"
  - wait: 0.25
  - log: "third"
"""


def _report_files(bench) -> list[Path]:
    return sorted(Path(bench.paths["res"]).glob("*.html"))


def test_the_case_page_fills_in_while_the_case_runs(tc_bench):
    """The old tool wrote every step as it happened and patched the result
    into the header at the end, so a long case could be watched from the
    page. Worth keeping: the alternative is a file that appears, finished,
    at a moment nobody can predict.

    A row per step, appended — not the page rewritten. A page of ten
    thousand steps written whole per step is gigabytes of the same
    document, and an endurance run does that all night."""
    bench = tc_bench
    _add_tc(bench, "TC0050_slow.yaml", SLOW_TC)
    seen: list[str] = []

    def while_running(b):
        pages = [p for p in _report_files(b) if "summary" not in p.name]
        if pages:
            seen.append(pages[-1].read_text(encoding="utf-8"))

    run_selected(bench, {"0050"}, during=while_running)

    assert seen, "no page was on disk while the case ran"
    assert "RUNNING" in seen[0], "a page of a case that has not ended says so"
    assert any("first" in text for text in seen), "the steps were not written as they went"
    # …and the last thing written is the finished document
    final = [p for p in _report_files(bench) if "summary" not in p.name][-1]
    done = final.read_text(encoding="utf-8")
    assert "RUNNING" not in done and "PASS" in done
    assert "first" in done and "third" in done
    assert done.rstrip().endswith("</html>"), "the page was never closed off"


def test_a_step_costs_one_row_not_one_page(tc_bench):
    """The whole reason for appending. What reaches the disk for a step is
    that step's row — not the document it lands in, which is what makes a
    long run expensive rather than the run itself."""
    bench = tc_bench
    rec = reportlib.CaseRecord(id="0051", name="appended", started="now")
    bench._run_cases = [rec]
    bench._live_case_begin(rec)
    page = Path(bench.paths["res"]) / rec.file
    before = page.stat().st_size

    rec.steps.append(reportlib.StepRecord(line=1, text="one step", state="ok"))
    bench._live_steps(rec)
    grew = page.stat().st_size - before

    assert "one step" in page.read_text(encoding="utf-8")
    assert grew == len(reportlib.step_row(rec.steps[0]).encode()), \
        "a step wrote more than its own row"
    # …and writing again without a new step writes nothing at all
    bench._live_steps(rec)
    assert page.stat().st_size == before + grew


def test_the_end_of_a_case_writes_two_rows_and_a_tail(tc_bench):
    """Not the page. The result and the duration are known only at the
    end and sit at the top, so they are laid down at a fixed width when
    the case starts and written over where they lie — a file cannot
    change the length of anything in its middle, which is the whole
    reason for the padding."""
    bench = tc_bench
    rec = reportlib.CaseRecord(id="0053", name="patched", started="now")
    bench._run_cases = [rec]
    bench._live_case_begin(rec)
    for i in range(5):
        rec.steps.append(reportlib.StepRecord(line=i, text=f"step {i}", state="ok"))
    bench._live_steps(rec)
    page = Path(bench.paths["res"]) / rec.file
    before = page.stat().st_size

    rec.verdict, rec.reason, rec.seconds = "FAIL", "expected 0x0E", 12.75
    bench._live_case_end(rec)

    grew = page.stat().st_size - before
    assert grew == len(reportlib.page_tail().encode()), \
        "the end of a case moved more than the closing tags"
    text = page.read_text(encoding="utf-8")
    assert "FAIL — expected 0x0E" in text and "12.8 s" in text
    assert "RUNNING" not in text


def test_a_reason_longer_than_the_reserve_is_cut_in_the_header(tc_bench):
    """The row has to keep its width, so a long reason is cut there. It
    stands in full on the step that failed, which is where somebody
    reading the page is looking anyway."""
    bench = tc_bench
    rec = reportlib.CaseRecord(id="0054", name="wordy", started="now")
    bench._run_cases = [rec]
    bench._live_case_begin(rec)
    page = Path(bench.paths["res"]) / rec.file
    before = page.stat().st_size

    rec.verdict, rec.reason = "FAIL", "x" * 400
    bench._live_case_end(rec)

    assert page.stat().st_size - before == len(reportlib.page_tail().encode())
    assert page.read_text(encoding="utf-8") == reportlib.case_html(rec)


def test_a_page_that_is_not_what_the_run_left_is_written_whole(tc_bench):
    """The offsets are only good for the file this run wrote. If the page
    on disk is something else — edited, replaced, written by an older
    version — the rows are not overwritten at an offset that means
    nothing; the page is rendered whole instead."""
    bench = tc_bench
    rec = reportlib.CaseRecord(id="0055", name="meddled", started="now")
    bench._run_cases = [rec]
    bench._live_case_begin(rec)
    page = Path(bench.paths["res"]) / rec.file
    page.write_text("<html>somebody else was here</html>\n", encoding="utf-8")

    rec.verdict, rec.seconds = "PASS", 1.0
    bench._live_case_end(rec)

    assert page.read_text(encoding="utf-8") == reportlib.case_html(rec)


def test_the_page_left_behind_is_the_one_the_renderer_would_write(tc_bench):
    """Two ways to produce the same page — appended while the case runs,
    rendered whole when it ends — and only the second is the definition.
    The first is held to it here, because a divergence between them is a
    report that reads differently depending on when it was written."""
    bench = tc_bench
    rec = reportlib.CaseRecord(id="0052", name="either way", started="now",
                               verdict="PASS")
    bench._run_cases = [rec]
    bench._live_case_begin(rec)
    for i in range(3):
        rec.steps.append(reportlib.StepRecord(line=i, text=f"step {i}", state="ok"))
        bench._live_steps(rec)
    bench._live_case_end(rec)

    page = (Path(bench.paths["res"]) / rec.file).read_text(encoding="utf-8")
    assert page == reportlib.case_html(rec)


def test_the_summary_lists_the_case_that_is_running(tc_bench):
    """The summary is the way into the pages, so a case missing from it
    until it ends is the one somebody is looking for. The run's own result
    stays RUNNING while any case has none — a summary that called it PASS
    on the strength of what is already in would be saying the run went
    well before it went."""
    bench = tc_bench
    _add_tc(bench, "TC0050_slow.yaml", SLOW_TC)
    seen: list[str] = []

    def while_running(b):
        pages = [p for p in _report_files(b) if "summary" in p.name]
        if pages:
            seen.append(pages[-1].read_text(encoding="utf-8"))

    run_selected(bench, {"0050"}, during=while_running)

    assert seen, "no summary was on disk while the run went"
    assert "0050" in seen[0] and "RUNNING" in seen[0]
    assert "(running)" in seen[0], "…and it says it is not finished"
    summary = [p for p in _report_files(bench) if "summary" in p.name][-1]
    done = summary.read_text(encoding="utf-8")
    assert "RUNNING" not in done and "(running)" not in done


def test_the_live_files_are_the_files_the_run_leaves_behind(tc_bench):
    """One stamp for the whole run: the pages written while it went are
    the pages it ends with, at the same names. A run that stamped again at
    the end would write everything twice and leave the half-finished set
    beside it."""
    bench = tc_bench
    _add_tc(bench, "TC0050_slow.yaml", SLOW_TC)
    during: list[set[str]] = []

    run_selected(bench, {"0050"},
                 during=lambda b: during.append({p.name for p in _report_files(b)}))

    after = {p.name for p in _report_files(bench)}
    assert during and during[-1] <= after, "the live files are not the final ones"
    assert len(after) == 2, after          # one case page, one summary


# -- a long case: a page that stays small, a log with every step ------------

SEMI_SPIN_TC = """\
id: "0060"
name: "a long case keeps its page small"
grade: semi
steps:
  - mov: {to: R1, value: 0}
  - label: spin
  - add: {to: R1, value: 1}
  - jump_lt: {a: R1, b: 1000, to: spin}
"""


def test_a_long_cases_page_is_bounded_and_the_step_log_has_every_step(tc_bench, monkeypatch):
    """An endurance run goes on all night, and a page with a row per step
    would be millions of them — more than any browser opens. The page keeps
    the start, the end and one row that counts what lies between; the step
    log keeps all of it, and that row says where.

    The window is sized down to 50 + 5 + 20 so that 3 001 steps stand for
    the night. Every one of them is the case's own bookkeeping, so none
    stands out: 50 and 20 are listed and 2 931 are between."""
    monkeypatch.setattr(reportlib, "PAGE_HEAD_STEPS", 50)
    monkeypatch.setattr(reportlib, "PAGE_NOTABLE_STEPS", 5)
    monkeypatch.setattr(reportlib, "PAGE_TAIL_STEPS", 20)
    _add_tc(tc_bench, "TC0060_semi_spin.yaml", SEMI_SPIN_TC)
    run_selected(tc_bench, {"0060"}, timeout=60)
    assert tc_bench.results == {"0060": "PASS"}

    rec = tc_bench._run_cases[0]
    assert len(rec.steps) == 50 + 1 + 20
    assert rec.steps[50].line == 0
    assert rec.steps[50].text.startswith("… 2931 steps not listed")
    folder = Path(tc_bench.paths["res"])
    page = (folder / rec.file).read_text(encoding="utf-8")
    assert "2931 steps not listed" in page
    assert "every step is in testSteps.log" in page

    lines = (folder / "testSteps.log").read_text(encoding="utf-8").splitlines()
    ours = [ln for ln in lines if "  0060  " in ln]
    assert len([ln for ln in ours if "-----" not in ln]) == 3001
    assert sum("----- start:" in ln for ln in ours) == 1
    assert sum("----- PASS after" in ln for ln in ours) == 1
    # the run's own two lines: that it began and that it is over. The second
    # is a "===== run" line too, which is why the first is told apart by
    # not ending that way
    assert sum("===== run " in ln and not ln.endswith(" over") for ln in lines) == 1
    assert sum(ln.endswith(" over") for ln in lines) == 1


def test_the_step_log_is_one_file_across_runs(tc_bench):
    """Appended to a file of a fixed name, not started anew: a week of runs
    is one file to search, and the run before is still above the one that
    follows it."""
    run_selected(tc_bench, {"0001"})
    run_selected(tc_bench, {"0001"})

    lines = (Path(tc_bench.paths["res"]) / "testSteps.log").read_text(encoding="utf-8").splitlines()
    began = [i for i, ln in enumerate(lines) if "===== run " in ln and not ln.endswith(" over")]
    started = [i for i, ln in enumerate(lines) if "  0001  ----- start:" in ln]
    over = [i for i, ln in enumerate(lines) if ln.endswith(" over")]
    assert len(began) == len(started) == len(over) == 2
    # the first run's lines all come before the second's
    assert began[0] < started[0] < over[0] < began[1] < started[1] < over[1]


# -- which cases a bench without the supply offers ---------------------------

def test_without_a_supply_the_cases_that_need_one_are_not_offered(tc_bench):
    """They can only fail on the step that reaches for the instrument, and
    a list of tests that cannot run is not one to read a verdict off."""
    assert tc_bench.psu is None and tc_bench.tool_filter is False
    _add_tc(tc_bench, "TC0017_psu.yaml", PSU_TC)
    assert "0017" not in [t[0] for t in tc_bench._shown_tests()]


def test_a_supply_that_answers_brings_those_cases_back(tc_bench):
    """The chip points at the hardware that is there. A search that finds
    a supply makes its cases runnable without a second click somewhere
    else — the operator plugged it in, which is the click."""
    from conftest import FakeSupplyPort  # noqa: PLC0415  (test-only helper)
    tc_bench._psu_opener = lambda device, baud, timeout: FakeSupplyPort()
    _add_tc(tc_bench, "TC0017_psu.yaml", PSU_TC)

    assert tc_bench._psu_connect("COM99")
    assert tc_bench.tool_filter is True
    assert "0017" in [t[0] for t in tc_bench._shown_tests()]

    tc_bench.dispatch("psu_release", {})
    assert tc_bench.tool_filter is False


def test_a_click_on_the_chip_outlasts_the_supply(tc_bench):
    """Following the hardware is what it does until somebody says
    otherwise. After that the chip is theirs: an operator who turned the
    cases on to look at them must not have them taken away again by the
    next thing that happens to the serial port."""
    from conftest import FakeSupplyPort  # noqa: PLC0415  (test-only helper)
    tc_bench._psu_opener = lambda device, baud, timeout: FakeSupplyPort()
    tc_bench.dispatch("tool_filter_toggle", {})       # on, with no supply
    assert tc_bench.tool_filter is True

    assert tc_bench._psu_connect("COM99")
    tc_bench.dispatch("psu_release", {})
    assert tc_bench.tool_filter is True, "the click stands"


def test_an_emcy_still_in_the_queue_counts_as_arrived(tc_bench):
    """What fills the EMCY record is the trace drain, and the tick does
    that every TICK_S. So an EMCY that reached the bus half a second ago
    is on the wire, in the trace the operator is looking at, and not yet
    in the record a waiting step reads — which then times out and lists
    everything except the frame it was waiting for.

    That is a device raising an under-voltage 0.8s into a 1s wait: seen in
    the trace, reported as never sent. `expect_frame` drains in its own
    loop for exactly this reason; the EMCY window does it too now.
    """
    bench = tc_bench
    _add_tc(bench, "TC0034_queued.yaml", """\
id: "0034"
name: "the frame is on the bus, not yet in the record"
steps:
  - expect_emcy: {mec: "0x71", timeout: 0.5}
""")

    def queue_only(bench: Bench) -> None:
        # straight onto the interface, the way a real frame arrives: no
        # annotation, no record — until somebody drains
        if not bench.bus._sdo_frames:
            bench.bus._sdo_frames.append(_bus_frame("0x081", "00 30 01 71 00 00 00 00"))

    run_selected(bench, {"0034"}, during=_once(queue_only))
    assert bench.results == {"0034": "PASS"}
    assert any(e.code == 0x3000 for e in bench.emcy_seen), "never made it into the record"


# -- the variant a run checks against is read when the run starts ------------

VARIANT_TC = """\
id: "0201"
name: "for variant 0 only"
variants: [0]
steps:
  - log: "ran"
"""


@pytest.fixture()
def stale_variant_bench(tmp_path):
    """A device whose EDS names a variant object — the seed EDS's own
    read-only 0x2050 — and a case written for variant 0, which is what the
    demo device answers there. No plugins: what runs is the core alone."""
    bench = Bench(Db(tmp_path / "v.db"), plugins=[])
    write_seed_eds_files(bench)
    for e in bench.db.eds_list(devices_only=True):
        bench.db.eds_set_variant(e["file"], "0x2050", "00", {})
    tc_dir = tmp_path / "tcs"
    tc_dir.mkdir()
    (tc_dir / "TC0201_for_variant_0.yaml").write_text(VARIANT_TC)
    bench.dispatch("set_path", {"which": "tc", "value": str(tc_dir)})
    connect_and_scan(bench)
    bench.dispatch("dev_toggle", {"node": 1})
    return bench


def test_a_run_checks_the_variant_the_device_answers_when_it_starts(stale_variant_bench):
    """The variant was read at the scan and nowhere else. Two units scanned
    while their bootloader was running answered 0 at the variant object;
    an hour later, back in their application and answering their real
    variant to every case that asked, a run skipped every case written for
    a variant — on the number from the scan. The run reads it again."""
    bench = stale_variant_bench
    dev = next(d for d in bench.devices if d["node"] == 1)
    dev["variant"] = "0x05"                   # what a scan in another state found
    run_selected(bench, {"0201"})
    assert bench.results["0201"] == "PASS"
    assert dev["variant"] == "0x00"
    assert any("node 01" in r["msg"] and "0x05 → 0x00" in r["msg"] for r in bench.logs)


def test_a_variant_that_cannot_be_read_now_keeps_the_scanned_one(stale_variant_bench):
    """A read that fails says nothing about the device's variant — and a
    device that does not answer now fails its cases on that, not on this."""
    bench = stale_variant_bench
    dev = next(d for d in bench.devices if d["node"] == 1)
    bench.db.eds_set_variant(dev["eds"], "0x2FFF", "00", {})   # an object the device does not have
    run_selected(bench, {"0201"})
    assert dev["variant"] == "0x00"
    assert not any("read again" in r["msg"] for r in bench.logs)


def test_an_unchanged_variant_is_not_logged_at_every_run(stale_variant_bench):
    bench = stale_variant_bench
    run_selected(bench, {"0201"})
    assert bench.results["0201"] == "PASS"
    assert not any("read again" in r["msg"] for r in bench.logs)


# -- expect_no_frame: silence on one COB-ID, counted from the step on -----------

QUIET_TC = """\
id: "0402"
name: "no heartbeat on 0x70B"
steps:
  - wait: 0.15
  - expect_no_frame: {cob: "0x70B", timeout: 0.4}
"""


def _heartbeat(bench: Bench) -> None:
    bench.bus.queue_raw(0x70B, b"\x05")


def _after(send, seconds: float):
    """`_once`, but `seconds` into the case — inside a step, not before it."""
    fired: list[bool] = []

    def hook(bench: Bench) -> None:
        if not fired and bench._sequence_started_at \
                and time.monotonic() - bench._sequence_started_at > seconds:
            fired.append(True)
            send(bench)
    return hook


def test_no_frame_passes_on_a_silent_cob_id(tc_bench):
    _add_tc(tc_bench, "TC0402_quiet.yaml", QUIET_TC)
    run_selected(tc_bench, {"0402"})
    assert tc_bench.results == {"0402": "PASS"}


def test_no_frame_does_not_look_back_before_its_step(tc_bench):
    """The last heartbeat before AddrControl 02 silenced the device is what
    the step before was about. wait_for's look-back would see it and fail
    the step on a device that went quiet exactly when it should."""
    _add_tc(tc_bench, "TC0402_quiet.yaml", QUIET_TC)
    run_selected(tc_bench, {"0402"}, during=_once(_heartbeat))     # during the wait
    assert tc_bench.results == {"0402": "PASS"}


def test_no_frame_fails_on_one_inside_its_window_and_names_it(tc_bench):
    _add_tc(tc_bench, "TC0402_quiet.yaml", QUIET_TC)
    run_selected(tc_bench, {"0402"}, during=_after(_heartbeat, 0.3))
    assert tc_bench.results == {"0402": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "saw 0x70B 05" in said, said


@pytest.mark.parametrize("val, error", [
    ({"cob": "0x701", "timeout": 2.5}, None),
    ({"cob": "R14", "timeout": 1, "note": "kein Heartbeat"}, None),
    ({"cob": "0x701"}, "needs {cob, timeout}"),
    ({"cob": "0x701", "timeout": 1, "data": "05"}, "needs {cob, timeout}"),
    ({"cob": "0x701", "timeout": 0}, "timeout must be a duration"),
    ({"cob": [1], "timeout": 1}, "invalid cob"),
])
def test_no_frame_is_checked_when_the_file_loads(val, error):
    got = tclib._check_step({"expect_no_frame": val})
    assert (got is None) if error is None else (error in got), got



def test_nmt_to_node_0_goes_to_all(tc_bench, monkeypatch):
    """Node-ID 0 is how CiA 301 writes "all", and how a case may write it.
    Handed on as a node, python-canopen raised instead of sending."""
    sent: list = []
    monkeypatch.setattr(tc_bench.bus, "nmt", lambda cmd, node=None: sent.append((cmd, node)))
    _add_tc(tc_bench, "TC0403_nmt_all.yaml",
            'id: "0403"\nname: "reset all"\nsteps:\n  - nmt: {cmd: resetcomm, node: 0}\n')
    run_selected(tc_bench, {"0403"})
    assert tc_bench.results == {"0403": "PASS"}
    assert sent == [("resetcomm", None)]


# -- whose EMCY: the DUT's, one node's, or any device's -------------------------

NO_EMCY_FROM_DUT_TC = """\
id: "0404"
name: "the DUT reported nothing"
steps:
  - wait: 0.1
  - expect_no_emcy: {node: $node}
"""


def test_a_neighbours_emcy_does_not_count_for_the_dut(tc_bench):
    _add_tc(tc_bench, "TC0404_no_emcy_dut.yaml", NO_EMCY_FROM_DUT_TC)
    run_selected(tc_bench, {"0404"}, during=_once(_emcy, node=2, code=0x1234))
    assert tc_bench.results == {"0404": "PASS"}


def test_the_duts_own_emcy_fails_it_and_the_line_says_whose(tc_bench):
    _add_tc(tc_bench, "TC0404_no_emcy_dut.yaml", NO_EMCY_FROM_DUT_TC)
    run_selected(tc_bench, {"0404"}, during=_once(_emcy, node=1, code=0x1234))
    assert tc_bench.results == {"0404": "FAIL"}
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert "expected no EMCY from the DUT, saw 0x1234" in said, said


@pytest.mark.parametrize("key, val, text", [
    ("expect_emcy", {"mec": "0x71", "node": "$node"}, "from the DUT"),
    ("expect_emcy", {"mec": "0x71", "node": 2}, "from node 2"),
    ("expect_emcy", {"code": "0x00", "mask": "0x00", "node": 1}, "expect any EMCY from node 1"),
    ("expect_no_emcy", {"node": "$node"}, "expect no EMCY from the DUT"),
    ("expect_no_emcy", {"mec": "0x71", "node": 3}, "from node 3"),
])
def test_an_emcy_line_names_whose_emcy_it_is_about(key, val, text):
    """With three devices on the bus, "expect EMCY mec 0x0071" passing on a
    neighbour's reads exactly like passing on the DUT's."""
    assert _step_text(key, val).endswith(text), _step_text(key, val)


def test_an_emcy_line_without_a_node_reads_as_it_always_did():
    assert _step_text("expect_no_emcy", {}) == "expect no EMCY"
    assert "from" not in _step_text("expect_emcy", {"mec": "0x71"})


# -- a boot-up answers one wait ------------------------------------------------

BOOTUP_TWICE_TC = """\
id: "0060"
name: "restart twice, wait for the boot-up twice"
steps:
  - wait_for: {cob: "0x710", data: "00", timeout: 1.0}
  - wait_for: {cob: "0x710", data: "00", timeout: 0.3}
"""


def _boot_up(bench: Bench) -> None:
    bench.bus.queue_raw(0x710, bytes(1))


def test_the_second_wait_is_not_answered_by_the_first_boot_up(tc_bench):
    """From a run on a real bus: program control sent a node into its
    bootloader and back, the second wait took the bootloader's boot-up,
    94 ms old, and the case read the identity of the program it had just
    told to leave. One boot-up, two waits: the second one times out."""
    _add_tc(tc_bench, "TC0060_bootup_twice.yaml", BOOTUP_TWICE_TC)
    run_selected(tc_bench, {"0060"}, during=_once(_boot_up))
    assert tc_bench.results == {"0060": "FAIL"}
    assert any("wait_for 0x710" in ln["msg"] and "timeout" in ln["msg"]
               for ln in tc_bench.logs)


def test_the_second_boot_up_answers_the_second_wait(tc_bench):
    _add_tc(tc_bench, "TC0060_bootup_twice.yaml", BOOTUP_TWICE_TC)
    sent: list[int] = []

    def feed(bench: Bench) -> None:
        # one boot-up per wait, when that wait has become the step running
        at = (bench.run_prog or {}).get("step")
        if at is not None and at not in sent:
            sent.append(at)
            _boot_up(bench)

    run_selected(tc_bench, {"0060"}, during=feed)
    assert tc_bench.results == {"0060": "PASS"}, \
        " ".join(ln["msg"] for ln in tc_bench.logs)


# -- an EMCY said while the step listened ------------------------------------

RAISED_AND_CLEARED_TC = """\
id: "0061"
name: "the device reports an error and clears it at once"
steps:
  - expect_emcy: {code: "0x8140", timeout: 1.0}
"""

BUS_OFF = "40 81 10 12 00 00 00 00"
ERROR_RESET = "00 00 00 12 00 00 00 00"


def test_an_emcy_that_is_cleared_at_once_was_still_said(tc_bench):
    """A node back from bus-off sends 0x8140 and its error reset 3 ms
    apart. The step looks every 50 ms, so it nearly always looked after
    both, found the reset in front of the report and said "none seen"
    about a frame that had arrived while it was waiting for it."""
    _add_tc(tc_bench, "TC0061_raised_and_cleared.yaml", RAISED_AND_CLEARED_TC)
    seen: list[float] = []

    def feed(bench: Bench) -> None:
        # both frames in one go, once the step has been waiting a moment
        if (bench.run_prog or {}).get("step") is None or len(seen) > 1:
            return
        seen.append(time.monotonic())
        if len(seen) == 1 or seen[-1] - seen[0] < 0.1:
            seen[1:] = []
            return
        _emcy_frame(bench, BUS_OFF)
        _emcy_frame(bench, ERROR_RESET)

    run_selected(tc_bench, {"0061"}, during=feed)
    assert tc_bench.results == {"0061": "PASS"}, \
        " ".join(ln["msg"] for ln in tc_bench.logs)


# -- sdo_read asks the EDS whether the object is text ------------------------

DIGIT_STRING_TC = """\
id: "0063"
name: "a string of one digit"
steps:
  - sdo_read: {index: "0x1008", sub: "0x00", expect: "1"}
"""


def test_a_string_object_holding_a_digit_reads_as_that_digit(tc_bench, monkeypatch):
    """The EDS of the node being read calls the object a string, and the
    device answers the one character "1". Compared as numbers that is
    0x31 against 1."""
    from types import SimpleNamespace

    from canopen_bench.bus.interface import SdoResult
    monkeypatch.setattr(tc_bench.bus, "sdo_read",
                        lambda node, index, sub: SdoResult(ok=True, value="0x31"))
    asked: list[tuple] = []

    def a_string(node, idx, sub):
        asked.append((node, idx, sub))
        return SimpleNamespace(is_text=True)

    monkeypatch.setattr(tc_bench, "_object_info", a_string)
    _add_tc(tc_bench, "TC0063_digit_string.yaml", DIGIT_STRING_TC)
    run_selected(tc_bench, {"0063"})
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert tc_bench.results == {"0063": "PASS"}, said
    assert (tc_bench.sel_devices[0]["node"], "0x1008", "0x00") in asked


NO_DEVICE_TC = """\
id: "0064"
name: "a demonstration"
dut: none
steps:
  - stand.go: {speed: 3}
  - wait: 0.01
  - sdo_read: {index: "0x1000", sub: "0x00", node: 1}
"""


def test_a_case_without_a_device_runs_with_none_selected(tc_bench):
    """It is made of a plugin's own steps and waits. The run still wants a
    connected bench, and nothing ticked in the Devices box."""
    from canopen_bench.plugin import StepType
    got: list[int] = []

    class Go(StepType):
        key = "go"

        async def execute(self, bench, bus, node, val, regs, builtins):
            got.append(node)
            return "ok", ""

    tc_bench._step_types = {**tc_bench._step_types, "stand.go": Go()}
    _add_tc(tc_bench, "TC0064_demo.yaml", NO_DEVICE_TC)
    tc_bench.dispatch("dev_toggle", {"node": 1})  # deselect
    assert not tc_bench.sel_devices
    row = next(r for r in tc_bench.snapshot()["tests"]["catalog"] if r[0] == "0064")
    assert row[9] is False, "the page would grey the Start button out"
    run_selected(tc_bench, {"0064"})
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert tc_bench.results == {"0064": "PASS"}, said
    assert got == [0], "a plugin step is handed node 0, as in a flow"


def test_a_case_for_the_selected_device_still_wants_one(tc_bench):
    _add_tc(tc_bench, "TC0064_demo.yaml", NO_DEVICE_TC.replace("  - stand.go: {speed: 3}\n", ""))
    assert not tc_bench.testcases["0064"].error
    tc_bench.dispatch("dev_toggle", {"node": 1})  # deselect
    tc_bench.test_sel = {"0064", "0001"}
    tc_bench.dispatch("run_start", {})
    assert not tc_bench.running
    assert any("no target device" in ln["msg"] for ln in tc_bench.logs)


# -- sdo_write puts a text into a string object -------------------------------

TEXT_WRITE_TC = """\
id: "0065"
name: "a text into a string object"
steps:
  - sdo_write: {index: "0x2004", sub: "0x00", text: "Hello"}
  - sdo_read: {index: "0x2004", sub: "0x00", expect: "Hello"}
  - sdo_write: {index: "0x2004", sub: "0x00", text: "Hi", size: 4}
  - sdo_read: {index: "0x2004", sub: "0x00", expect: "Hi"}
"""


def test_a_case_writes_a_text_and_reads_it_back(tc_bench, monkeypatch):
    """What the bus is handed is the bytes of the text, as long as the
    text is or filled up to the size; the report shows the text."""
    from canopen_bench.bus.canopen_bus import _hex_to_bytes
    from canopen_bench.bus.interface import SdoResult

    sent: list[bytes] = []

    def write(node, index, sub, value, timeout=None):
        sent.append(_hex_to_bytes(value))
        tc_bench.bus._store_value(node, int(index, 16), int(sub, 16), value)
        return SdoResult(ok=True, value=value)

    # the seed EDS makes its only string read-only; the store behind it
    # takes the bytes all the same
    monkeypatch.setattr(tc_bench.bus, "sdo_write", write)
    _add_tc(tc_bench, "TC0065_text.yaml", TEXT_WRITE_TC)
    run_selected(tc_bench, {"0065"})
    said = " ".join(ln["msg"] for ln in tc_bench.logs)
    assert tc_bench.results == {"0065": "PASS"}, said
    assert sent == [b"Hello", b"Hi\x00\x00"]
    steps = tc_bench._run_cases[0].steps
    assert steps[0].text.startswith('write 0x2004:0x00 = "Hello"'), steps[0].text
    assert '= "Hi" (4 bytes)' in steps[2].text, steps[2].text
