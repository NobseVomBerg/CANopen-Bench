"""Test-case catalog: YAML files describing declarative step sequences.

Format spec: docs/ablaeufe/testfall-format.md. Parsing is strict — unknown
keys anywhere are schema errors, so a typo like ``expekt`` surfaces in the
catalog instead of silently dropping an expectation mid-run.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .values import base_of

MANUAL_TIMEOUT_S = 120.0  # default confirmation window for `manual` steps
#: loop runaway guard (v2): executed steps per case, its preconditions and
#: steps counted together — a flow, which has no case around it, per run.
#: Not for UNGUARDED_GRADES.
MAX_STEPS = 10_000

#: grades an operator runs one case at a time, standing beside the bench:
#: no loop guard for these — an endurance run must not stop at a step
#: count, and Stop ends one that has to. Every other case, one without a
#: grade included, is held to MAX_STEPS.
UNGUARDED_GRADES = frozenset({"semi", "manual", "production"})

#: the predefined variables (v2), in the order a dump lists them — the
#: set is for membership tests and has no order to lend
REGISTER_ORDER = [f"R{i}" for i in range(16)]
REGISTERS = set(REGISTER_ORDER)
#: $session: only as can_send data. $line: the line the report prints for
#: the running step, for steps that put a marker on the bus
_BUILTINS = {"$node", "$expected", "$session", "$line"}
#: $eObjIdx_Foo / $acme:eObjIdx_Foo — a symbol from the device's
#: own headers (canopen_bench/symbols.py), substituted before validation
_SYMBOL_REF = re.compile(r"^\$([A-Za-z_]\w*(?::[A-Za-z_]\w*)?)$")

_HEAD_KEYS = {"id", "name", "desc", "grade", "tools", "est", "dut",
              "variants", "on_fail", "preconditions", "steps", "button", "inputs"}
#: a flow's `inputs:` names, used in its steps as `$name` — the builtins
#: keep theirs, and a name is a word, so `$fw` cannot be read as a number
_INPUT_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
#: what a failed expectation does to the rest of the case. "continue"
#: (the default) records the failure and keeps going; "stop" ends the
#: case there.
#:
#: Continuing is the default because stopping loses two things a bench
#: needs. A case whose last steps put the equipment back never reaches
#: them — a run that fails at 12 V leaves the device at 12 V. And a case
#: that would have told you about four broken things tells you about one,
#: so you fix it, run again, and find the next. Where the first failure
#: really does invalidate everything after it, the file says so.
_ON_FAIL = {"stop", "continue"}
#: how much of the case runs without a person at the bench — catalog and
#: report show it; "" when the file does not say
_GRADES = {"automated", "semi", "manual", "production"}
_NMT_COMMANDS = {"start", "preop", "stop", "reset", "resetcomm"}
_HB_STATES = {"boot", "stopped", "operational", "pre-operational"}
_ARITH = {"mov", "add", "sub", "mul", "div", "and", "or", "xor"}
_COND_JUMPS = {"jump_eq", "jump_ne", "jump_gt", "jump_lt", "jump_ge", "jump_le"}
#: every mapping-valued step may carry a `note`: the sentence somebody
#: wrote next to it, which the report shows under the step. The old tool's
#: cases carry one on most lines and they are half of what makes a report
#: readable a week later — "Reboot DUT" says why, where "write 0x1F51:0x02
#: = 2" only says what.
_NOTE = {"note"}

# mapping-valued primitives: required fields, optional fields
_STEP_FIELDS = {
    "sdo_read": ({"index", "sub"}, {"expect", "expect_abort", "mask", "into", "node"}),
    #: `value` or `text`, one of the two: a number, or the characters of
    #: a string object
    "sdo_write": ({"index", "sub"}, {"value", "text", "size", "expect_abort", "node"}),
    #: `code`/`mask` ask about the CiA-301 error code, `mec`/`mec_mask`
    #: about the manufacturer error code in the frame's fourth byte, `reg`
    #: about the error register. Every part a step names has to agree; a
    #: step naming none of them takes any EMCY. None is required, because
    #: "an EMCY arrived" is a real assertion on its own.
    "expect_emcy": (set(), {"code", "mask", "mec", "mec_mask", "reg",
                            "node", "timeout"}),
    #: the opposite assertion, and not expressible as expect_emcy with
    #: anything: "nothing arrived" cannot be written as a code to match
    "expect_no_emcy": (set(), {"code", "mask", "mec", "mec_mask", "reg", "node"}),
    "psu": (set(), {"ch", "volt", "curr", "output"}),
    "rand": ({"to"}, {"min", "max"}),
    "adjust": ({"index", "sub"}, {"text", "size", "node", "timeout"}),
    #: a firmware download to one device, by file name or `$input`
    "swdl": ({"file"}, {"node", "mode"}),
}


def _is_value(v: object) -> bool:
    """Literal int, hex string, register name, or builtin (format v2)."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    if not isinstance(v, str):
        return False
    if v in REGISTERS or v in _BUILTINS:
        return True
    try:
        # same rule as the executor: a value that looks like it names a
        # base has to name one that exists. "0d15" is valid hexadecimal
        # and would otherwise load fine and run as 3349.
        base = base_of(v)
        if base is None:
            return False
        int(v, base)
        return True
    except ValueError:
        return False


def _is_number(v: object) -> bool:
    """A value, or a plain decimal number — volts and amps are not
    integers, and "26.5" is an ordinary thing to ask a supply for."""
    if isinstance(v, float):
        return True
    return _is_value(v)


@dataclass
class TestCase:
    id: str = ""
    name: str = ""
    desc: str = ""
    grade: str = ""
    tools: list[str] = field(default_factory=list)
    est: str = ""
    dut: object = "selected"  # "selected" | {"code": "<DUT code>"}
    on_fail: str = "continue"  # "continue" | "stop" — see _ON_FAIL
    #: hardware variants this case applies to, as the device reports them
    #: ("820", "920"). Empty means every variant. Declared rather than
    #: checked in preconditions so the catalog can filter on it without
    #: running anything, and so a case states its scope in one place.
    variants: list[str] = field(default_factory=list)
    #: flows only: the words on a button that runs this procedure once,
    #: beside the addressing controls. A procedure a bench needs at the
    #: press of a key — force a single device onto a known node-ID, put a
    #: family into a service mode — is a sequence of frames like any
    #: other, and the only thing the tool cannot work out for itself is
    #: what to call it. Empty means no button, which is every ordinary
    #: flow and every test case.
    button: str = ""
    #: flows only: what the person starting it chooses first, name -> label.
    #: Each one is a firmware file from the library and reaches the steps
    #: as `$name` (e.g. `swdl: {file: $fw}`). A production procedure that
    #: flashes "the" firmware would otherwise carry a file name that is
    #: out of date with the next build.
    inputs: dict[str, str] = field(default_factory=dict)
    preconditions: list[dict] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    #: the line each of those steps stands on in the file, 1-based and
    #: index-aligned with the list beside it. The report shows it, so a
    #: step there and a step in the editor are the same thing to find.
    precondition_lines: list[int] = field(default_factory=list)
    step_lines: list[int] = field(default_factory=list)
    file: str = ""
    error: str | None = None  # parse/schema problem; entry is not runnable


def _check_step(step: object, extensions: dict | None = None) -> str | None:
    if not isinstance(step, dict) or len(step) != 1:
        return f"step must be a single-key mapping: {step!r}"
    key, val = next(iter(step.items()))
    if isinstance(val, dict) and "note" in val \
            and not (isinstance(val["note"], str) and val["note"]):
        return f"{key}: note must be a text"
    if extensions and key in extensions:  # plugin step "<plugin>.<key>"
        return extensions[key].validate(val)
    if key == "nmt":
        if isinstance(val, dict):
            if unknown := set(val) - {"cmd", "node"} - _NOTE:
                return f"nmt: unknown field(s) {sorted(unknown)}"
            if val.get("cmd") not in _NMT_COMMANDS:
                return f"nmt: unknown command {val.get('cmd')!r}"
            n = val.get("node")
            if n is not None and n != "all" and not _is_value(n):
                return f"nmt: node must be 'all' or a value, got {n!r}"
            return None
        return None if val in _NMT_COMMANDS else f"nmt: unknown command {val!r}"
    if key == "wait":
        # the mapping form exists so a wait can carry its `note`: "wait
        # 4 s" in a report says nothing, "waiting for the reset and the
        # lifter cycle" says why four.
        #
        # And so it can take its length from a register. `ms` is a value
        # like any other — a number, a hex string, Rn — resolved when the
        # step runs: a case reads how long the device holds off (a delay
        # it reports in ms) and waits exactly that. `s` stays a plain
        # number; a register holds whole numbers, and whole seconds are
        # too coarse.
        if isinstance(val, dict):
            if unknown := set(val) - {"s", "ms"} - _NOTE:
                return f"wait: unknown field(s) {sorted(unknown)}"
            if "s" in val and "ms" in val:
                return "wait: s or ms, not both"
            if "ms" in val:
                ms = val["ms"]
                return None if _is_value(ms) and not (isinstance(ms, int) and ms < 0) \
                    else "wait: ms needs a number of milliseconds or a register holding one"
            val = val.get("s")
        return None if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0 \
            else "wait: needs a duration in seconds"
    if key == "log":
        return None if isinstance(val, str) and val else "log: needs a text"
    if key in ("fail", "skip"):
        return None if isinstance(val, str) and val else f"{key}: needs a reason text"
    if key == "end":
        return None  # value is ignored ("- end:")
    if key == "emcy_clear":
        return None  # value is ignored ("- emcy_clear:")
    if key == "scan":
        # "- scan:" on its own, or {expect: n} for the number of devices
        # the bus has to have afterwards
        if val is None:
            return None
        if not isinstance(val, dict):
            return "scan: takes nothing, or {expect: <number of devices>}"
        if unknown := set(val) - {"expect"} - _NOTE:
            return f"scan: unknown field(s) {sorted(unknown)}"
        if "expect" in val and not (isinstance(val["expect"], int)
                                    and not isinstance(val["expect"], bool)
                                    and val["expect"] >= 0):
            return "scan: expect must be a number of devices"
        return None
    if key == "dump_registers":
        # "- dump_registers:" on its own, or with a note saying why here
        if isinstance(val, dict) and (unknown := set(val) - _NOTE):
            return f"dump_registers: unknown field(s) {sorted(unknown)}"
        return None
    if key == "loop":
        # The count may be a register, because a case does not always know
        # it when it is written: "as often as this variant has parameters"
        # is read from the device first. The executor still owns the
        # counter — it takes the register's value once, when the loop
        # opens — so a case cannot lose track of its own loop by writing
        # to that Rn afterwards, and the report can still say how many
        # turns are left without reading state something else may have
        # moved in between.
        if isinstance(val, dict):
            if unknown := set(val) - {"n"} - _NOTE:
                return f"loop: unknown field(s) {sorted(unknown)}"
            val = val.get("n")
        if isinstance(val, int) and not isinstance(val, bool):
            return None if val >= 0 else "loop: a count cannot be negative"
        return None if _is_value(val) \
            else "loop: needs a count or a register holding one (0 skips the body)"
    if key in ("loop_end", "loop_break"):
        if isinstance(val, dict) and (unknown := set(val) - _NOTE):
            return f"{key}: unknown field(s) {sorted(unknown)}"
        return None
    if key in ("label", "jump", "jump_on_error"):
        return None if isinstance(val, str) and val else f"{key}: needs a name"
    if key == "ask":
        # a three-way question to the person at the bench: yes carries on,
        # no is a FAIL with the question as the reason, cancel is a SKIP.
        # Two-way `manual` cannot express "the operator looked and it was
        # wrong", which is a verdict, not an aborted run.
        if isinstance(val, str):
            return None if val else "ask: needs a text"
        if not isinstance(val, dict):
            return "ask: needs a text"
        if unknown := set(val) - {"text", "title", "timeout"} - _NOTE:
            return f"ask: unknown field(s) {sorted(unknown)}"
        if "timeout" in val and not isinstance(val["timeout"], (int, float)):
            return "ask: timeout must be a duration in seconds"
        return None if val.get("text") else "ask: needs a text"
    if key in _ARITH:
        if not isinstance(val, dict) or set(val) - _NOTE != {"to", "value"}:
            return f"{key}: needs {{to, value}}"
        if val["to"] not in REGISTERS:
            return f"{key}: to must be a register R0–R15, got {val['to']!r}"
        return None if _is_value(val["value"]) else f"{key}: invalid value {val['value']!r}"
    if key in _COND_JUMPS:
        if not isinstance(val, dict) or set(val) - _NOTE != {"a", "b", "to"}:
            return f"{key}: needs {{a, b, to}}"
        for operand in ("a", "b"):
            if not _is_value(val[operand]):
                return f"{key}: invalid operand {val[operand]!r}"
        return None if isinstance(val["to"], str) and val["to"] else f"{key}: needs a target label"
    if key == "lss_assign":
        if not isinstance(val, dict) or not {"count"} <= set(val) - _NOTE <= {"count", "into"}:
            return "lss_assign: needs {count, into?}"
        if not _is_value(val["count"]):
            return f"lss_assign: invalid count {val['count']!r}"
        if "into" in val and val["into"] not in REGISTERS:
            return f"lss_assign: into must be a register R0–R15, got {val['into']!r}"
        return None
    if key == "lss_fastscan":
        # a part of the LSS address every device shares (vendor, product)
        # is confirmed with one question instead of 32
        if not isinstance(val, dict):
            return "lss_fastscan: needs a mapping, e.g. {vendor: \"0x4D2\", first: 1, last: 32}"
        if unknown := set(val) - {"vendor", "product", "revision", "serial", "first", "last",
                                  "timeout", "bootup", "into", "expect", "others",
                                  "switch"} - _NOTE:
            return f"lss_fastscan: unknown field(s) {sorted(unknown)}"
        if not isinstance(val.get("switch", True), bool):
            return f"lss_fastscan: switch is true or false, got {val['switch']!r}"
        if val.get("others", "leave") != "leave":
            return f"lss_fastscan: others can only be \"leave\", got {val['others']!r}"
        for name in ("vendor", "product", "revision", "serial", "first", "last", "expect"):
            if name in val and not _is_value(val[name]):
                return f"lss_fastscan: invalid {name} {val[name]!r}"
        for name in ("timeout", "bootup"):
            if name in val and (isinstance(val[name], bool) or not isinstance(val[name], (int, float))
                                or val[name] <= 0):
                return f"lss_fastscan: {name} must be a duration in seconds"
        if "into" in val and val["into"] not in REGISTERS:
            return f"lss_fastscan: into must be a register R0–R15, got {val['into']!r}"
        return None
    if key == "can_send":
        if not isinstance(val, dict) or set(val) - _NOTE != {"cob", "data"}:
            return "can_send: needs {cob, data}"
        if not _is_value(val["cob"]):
            return f"can_send: invalid cob {val['cob']!r}"
        data = val["data"]
        if data == "$session":
            return None
        # an empty list is a frame with no data, which is a real thing to
        # send: a CiA-301 SYNC carries none unless a counter is configured
        if not isinstance(data, list):
            return "can_send: data must be a byte list or $session"
        for b in data:
            if b != "$session" and not _is_value(b):  # "$session" expands in place
                return f"can_send: invalid data byte {b!r}"
        return None
    if key == "manual":
        if isinstance(val, str) and val:
            return None
        if isinstance(val, dict):
            unknown = set(val) - {"text", "timeout"} - _NOTE
            if unknown:
                return f"manual: unknown field(s) {sorted(unknown)}"
            return None if val.get("text") else "manual: needs a text"
        return "manual: needs a text"
    if key == "wait_for":
        if not isinstance(val, dict):
            return "wait_for: needs a mapping"
        if "on_timeout" in val and not (isinstance(val["on_timeout"], str) and val["on_timeout"]):
            return "wait_for: on_timeout needs a target label"
        if "text" in val and not (isinstance(val["text"], str) and val["text"].strip()):
            return "wait_for: text needs the words for the person at the bench"
        if "cob" in val:  # frame form (v2)
            if unknown := (set(val) - {"cob", "timeout", "data", "on_timeout", "into", "value_into",
                                       "text"} - _NOTE):
                return f"wait_for: unknown field(s) {sorted(unknown)}"
            if "timeout" not in val:
                return "wait_for: missing timeout"
            # `into` takes the index of the pair that matched, `value_into`
            # the payload of the frame that did — two registers, because a
            # case racing two COB-IDs may need to know both which one
            # answered and what it said
            for key in ("into", "value_into"):
                if key in val and not (isinstance(val[key], str) and val[key] in REGISTERS):
                    return f"wait_for: invalid {key} {val[key]!r}"
            # cob (and, in lockstep, data) may be a single value or a list —
            # a list races every (cob, prefix) pair in the same wait
            cobs = val["cob"] if isinstance(val["cob"], list) else [val["cob"]]
            if not cobs or not all(_is_value(c) for c in cobs):
                return f"wait_for: invalid cob {val['cob']!r}"
            data = val.get("data")
            if isinstance(data, list) and len(data) != len(cobs):
                return "wait_for: cob and data lists must be the same length"
            return None
        if unknown := set(val) - {"heartbeat", "timeout", "node", "on_timeout", "text"} - _NOTE:
            return f"wait_for: unknown field(s) {sorted(unknown)}"
        if "timeout" not in val:
            return "wait_for: missing timeout"
        if val.get("heartbeat") not in _HB_STATES:
            return f"wait_for: heartbeat must be one of {sorted(_HB_STATES)}"
        return None
    if key == "expect_no_frame":
        # silence on one COB-ID: a heartbeat that has to stop, a device
        # that must not answer. Not writable as a wait_for that times out
        # into a pass — that one looks back before the step, see core.
        if not isinstance(val, dict) or set(val) - _NOTE != {"cob", "timeout"}:
            return "expect_no_frame: needs {cob, timeout}"
        if not _is_value(val["cob"]):
            return f"expect_no_frame: invalid cob {val['cob']!r}"
        if isinstance(val["timeout"], bool) or not isinstance(val["timeout"], (int, float)) \
                or val["timeout"] <= 0:
            return "expect_no_frame: timeout must be a duration in seconds"
        return None
    if key in _STEP_FIELDS:
        required, optional = _STEP_FIELDS[key]
        if not isinstance(val, dict):
            return f"{key}: needs a mapping"
        if unknown := set(val) - required - optional - _NOTE:
            return f"{key}: unknown field(s) {sorted(unknown)}"
        if missing := required - set(val):
            return f"{key}: missing field(s) {sorted(missing)}"
        if key == "sdo_read":
            if "expect" in val and "expect_abort" in val:
                return "sdo_read: expect and expect_abort are mutually exclusive"
            if "mask" in val and "expect" not in val:
                return "sdo_read: mask requires expect"
            if "into" in val and val["into"] not in REGISTERS:
                return f"sdo_read: into must be a register R0–R15, got {val['into']!r}"
        if key == "sdo_write":
            if ("value" in val) == ("text" in val):
                return "sdo_write: needs a value or a text, one of the two"
            if "text" in val:
                # a string and nothing else: YAML reads an unquoted 0x10
                # as sixteen, and "16" is not what was written
                text = val["text"]
                if not isinstance(text, str):
                    return f"sdo_write: text {text!r} needs quotes — it is characters, not a number"
                if not text.isascii():
                    return (f"sdo_write: text {text!r} has a character that is not ASCII — "
                            "a string object takes one byte a character")
                size = val.get("size", 1)
                if isinstance(size, bool) or not isinstance(size, int) or size < 1:
                    return "sdo_write: size of a text is the number of bytes it is filled up to"
                return None
            if not _is_value(val["value"]):
                return f"sdo_write: invalid value {val['value']!r}"
            if "size" in val and val["size"] not in (1, 2, 4):
                return "sdo_write: size must be 1, 2 or 4"
        if key == "rand":
            for name in ("min", "max"):
                if name in val and not _is_value(val[name]):
                    return f"rand: {name} must be a value or a register"
            if val["to"] not in REGISTERS:
                return f"rand: to must be a register R0–R15, got {val['to']!r}"
        if key == "swdl" and val.get("mode", "sdo") not in ("sdo", "pdo"):
            return "swdl: mode must be sdo or pdo"
        if key == "adjust":
            if "size" in val and val["size"] not in (1, 2, 4):
                return "adjust: size must be 1, 2 or 4"
            if "timeout" in val and not isinstance(val["timeout"], (int, float)):
                return "adjust: timeout must be a duration in seconds"
            if "text" in val and not (isinstance(val["text"], str) and val["text"]):
                return "adjust: text must say what the operator is adjusting"
        if key == "psu":
            if not set(val) & {"volt", "curr", "output"}:
                return "psu: needs at least one of volt, curr, output"
            for name in ("volt", "curr"):
                if name in val and not _is_number(val[name]):
                    return f"psu: {name} must be a number or a register"
            if "ch" in val and not isinstance(val["ch"], int):
                return f"psu: ch must be a channel number, got {val['ch']!r}"
            # YAML reads bare on/off as booleans, which is exactly how a
            # file wants to spell this — both spellings are the same thing
            if "output" in val and val["output"] not in (True, False, "on", "off"):
                return "psu: output must be on or off"
        if key in ("expect_emcy", "expect_no_emcy"):
            # at least one part of the frame, or the step says nothing. Only
            # expect_emcy: "no EMCY at all" is the whole point of the other
            # one, and it is written by naming nothing.
            if key == "expect_emcy" and not (val.keys() & {"code", "mec", "reg"}):
                return "expect_emcy: needs one of code, mec or reg"
            for name in ("code", "mask", "mec", "mec_mask", "reg", "node"):
                if name in val and not _is_value(val[name]):
                    return f"expect_emcy: invalid {name} {val[name]!r}"
            if "timeout" in val and not isinstance(val["timeout"], (int, float)):
                return f"{key}: timeout must be a duration in seconds"
        if "node" in val and not _is_value(val["node"]):
            return f"{key}: invalid node {val['node']!r}"
        return None
    return f"unknown step primitive {key!r}"


#: steps that go to the case's own device unless they name a node
_DUT_STEPS = {"sdo_read", "sdo_write", "adjust", "nmt"}


def _mentions(val: object, word: str) -> bool:
    if isinstance(val, dict):
        return any(_mentions(v, word) for v in val.values())
    if isinstance(val, list):
        return any(_mentions(v, word) for v in val)
    return val == word


def _needs_dut(step: dict) -> str | None:
    """Why this step cannot stand in a case without a device (``dut:
    none``), or None. Said when the file is read: in the run it would be
    an SDO to node 0 somewhere in the middle of a demonstration."""
    key, val = next(iter(step.items()))
    if _mentions(val, "$node"):
        return f"{key}: $node is the case's device, and dut: none has none"
    own_node = isinstance(val, dict) and "node" in val
    to_dut = key in _DUT_STEPS or (key == "wait_for" and isinstance(val, dict)
                                   and "heartbeat" in val)
    if to_dut and not own_node:
        return f"{key}: needs a node of its own, the case has no device (dut: none)"
    return None


def _check_loops(steps: list) -> str | None:
    """Loops balanced and flat — within one step list.

    Checked at load rather than found mid-run: a ``loop`` whose ``loop_end``
    is missing would run its body once and read in the report exactly like a
    loop that finished, which is the kind of pass nobody questions.

    Flat on purpose. A nested loop needs a counter per level and a break that
    says which level it leaves; neither is written down in a CSV that only
    ever had LoopBegin and LoopEnd, so allowing it here would invent a
    meaning for a file that never carried one.
    """
    open_at = None
    for i, step in enumerate(steps):
        if not (isinstance(step, dict) and len(step) == 1):
            continue
        key = next(iter(step))
        if key == "loop":
            if open_at is not None:
                return f"nested loop at step {i + 1} — a loop must close before the next opens"
            open_at = i
        elif key == "loop_end":
            if open_at is None:
                return f"loop_end at step {i + 1} without a loop"
            open_at = None
        elif key == "loop_break" and open_at is None:
            return f"loop_break at step {i + 1} outside a loop"
    return f"loop at step {open_at + 1} without a loop_end" if open_at is not None else None


def _check_labels(steps: list) -> str | None:
    """Labels unique, jump targets resolvable — within one step list."""
    labels: set[str] = set()
    for step in steps:
        if isinstance(step, dict) and len(step) == 1 and "label" in step:
            name = step["label"]
            if name in labels:
                return f"duplicate label {name!r}"
            labels.add(name)
    for step in steps:
        if not (isinstance(step, dict) and len(step) == 1):
            continue
        key, val = next(iter(step.items()))
        if key in ("jump", "jump_on_error"):
            target = val
        elif key in _COND_JUMPS and isinstance(val, dict):
            target = val.get("to")
        elif key == "wait_for" and isinstance(val, dict):
            target = val.get("on_timeout")
        else:
            target = None
        if target is not None and target not in labels:
            return f"jump to unknown label {target!r}"
    return None


def _check_inputs(raw: object, groups: list) -> tuple[dict[str, str], list[str]]:
    """The `inputs:` header as name -> label, and what is wrong with it or
    with the `$name` the steps use: an undeclared one would reach the
    device as the literal text."""
    problems: list[str] = []
    inputs: dict[str, str] = {}
    if raw is not None and not isinstance(raw, dict):
        return {}, ["inputs must be a mapping of name: label"]
    for name, label in (raw or {}).items():
        if not (isinstance(name, str) and _INPUT_NAME.match(name))                 or f"${name}" in _BUILTINS:
            problems.append(f"input name {name!r} must be a lowercase word, not a builtin")
            continue
        inputs[name] = str(label or name)
    for group in groups:
        for step in group if isinstance(group, list) else []:
            if not (isinstance(step, dict) and len(step) == 1):
                continue
            key, val = next(iter(step.items()))
            if key != "swdl" or not isinstance(val, dict):
                continue
            file = val.get("file")
            if not (isinstance(file, str) and file.strip()):
                problems.append("swdl: file must be a file name or $input")
            elif file.startswith("$") and file[1:] not in inputs:
                problems.append(f"swdl: {file} is not one of the inputs this file declares")
    return inputs, problems


def _substitute_symbols(doc: object, symbols, keep: frozenset = frozenset()) -> object:
    """Replace every ``$Symbol`` with its hex value, before validation.

    Resolving here rather than at run time is the whole point: an unknown
    symbol makes the file fail to load, with the name in the message, instead
    of failing twenty minutes into a run against real hardware. Raises
    SymbolError, which the caller turns into the file's .error.
    """
    if isinstance(doc, dict):
        return {k: _substitute_symbols(v, symbols, keep) for k, v in doc.items()}
    if isinstance(doc, list):
        return [_substitute_symbols(v, symbols, keep) for v in doc]
    if isinstance(doc, str) and doc not in _BUILTINS and doc not in keep:
        ref = _SYMBOL_REF.match(doc)
        if ref:
            return f"0x{symbols.value(ref.group(1)):X}"
    return doc


def _load_with_lines(text: str) -> tuple[object, dict[str, list[int]]]:
    """The document, and where each step stands in the file: 1-based line,
    per group.

    One pass for both: the marks live on the nodes, not on the constructed
    objects, so the lines have to come from the same parse that builds the
    data. Parsing twice cost 3 s instead of 1.5 s over 121 files, which
    is time the server start used to wait for. The numbering is the file's,
    for a report somebody reads with the file open next to it — not a
    count of what ran. Raises ``yaml.YAMLError`` like ``yaml.safe_load``.
    """
    loader = yaml.SafeLoader(text)
    try:
        node = loader.get_single_node()
        doc = loader.construct_document(node) if node is not None else None
    finally:
        loader.dispose()
    if not isinstance(node, yaml.MappingNode):
        return doc, {}
    return doc, {key.value: [item.start_mark.line + 1 for item in value.value]
                 for key, value in node.value
                 if key.value in ("preconditions", "steps")
                 and isinstance(value, yaml.SequenceNode)}


def flow_header(text: str) -> dict:
    """What a flow declares about itself, read from the header alone:
    ``name``, ``desc``, ``button``, ``production`` (``grade: production``),
    ``on_fail`` as written ("" when it does not say) and ``inputs``
    (name -> label).

    Nothing else in the file has to be sound for this: a flow whose steps
    do not parse still has a name on its button, and pressing it is where
    that is worth saying — not in a list that quietly dropped it.
    """
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        doc = None
    if not isinstance(doc, dict):
        doc = {}
    raw = doc.get("inputs")
    return {"name": str(doc.get("name") or "").strip(),
            "desc": str(doc.get("desc") or "").strip(),
            "button": str(doc.get("button") or "").strip(),
            "production": str(doc.get("grade") or "") == "production",
            "on_fail": str(doc.get("on_fail") or ""),
            "inputs": {str(k): str(v or k) for k, v in raw.items()} if isinstance(raw, dict) else {}}


def parse_testcase(text: str, filename: str, require_prefix: bool = True,
                   extensions: dict | None = None, symbols=None) -> TestCase:
    """``extensions`` maps plugin step names ("<plugin>.<key>") to their
    StepType — without it, files using plugin steps are schema errors.
    ``symbols`` resolves ``$Symbol`` references (canopen_bench/symbols.py);
    without it a file using them is a schema error too, for the same reason:
    silently leaving them unresolved would send the literal text to a
    device."""
    tc = TestCase(file=filename)
    try:
        doc, lines = _load_with_lines(text)
    except yaml.YAMLError as exc:
        tc.error = f"invalid YAML: {exc}"
        return tc
    if not isinstance(doc, dict):
        tc.error = "not a mapping"
        return tc
    # a flow's own `$name`s are its inputs, not symbols from the headers
    raw_inputs = doc.get("inputs")
    keep = frozenset(f"${k}" for k in raw_inputs) if isinstance(raw_inputs, dict) else frozenset()
    if symbols is not None:
        try:
            doc = _substitute_symbols(doc, symbols, keep)
        except Exception as exc:
            tc.error = str(exc)
            return tc
    if unknown := set(doc) - _HEAD_KEYS:
        tc.error = f"unknown key(s) {sorted(unknown)}"
        return tc

    tc.id = str(doc.get("id") or "")
    tc.name = str(doc.get("name") or "")
    tc.desc = str(doc.get("desc") or "")
    tc.grade = str(doc.get("grade") or "")
    tc.tools = [str(t) for t in doc.get("tools") or []]
    tc.est = str(doc.get("est") or "")
    tc.dut = doc.get("dut") or "selected"
    tc.on_fail = str(doc.get("on_fail") or "continue")
    tc.button = str(doc.get("button") or "").strip()
    raw_variants = doc.get("variants") or []
    tc.variants = ([str(v) for v in raw_variants]
                   if isinstance(raw_variants, list) else [])
    tc.preconditions = doc.get("preconditions") or []
    tc.steps = doc.get("steps") or []
    tc.precondition_lines = lines.get("preconditions", [])
    tc.step_lines = lines.get("steps", [])

    problems: list[str] = []
    if not tc.id:
        problems.append("missing id")
    if not tc.name:
        problems.append("missing name")
    if not tc.steps:
        problems.append("missing steps")
    if require_prefix and tc.id and not filename.startswith(f"TC{tc.id}_"):
        problems.append(f'id "{tc.id}" does not match filename prefix TC{tc.id}_')
    if not (tc.dut in ("selected", "none")
            or (isinstance(tc.dut, dict) and set(tc.dut) == {"code"})):
        problems.append('dut must be "selected", "none" or {code: ...}')
    if tc.grade and tc.grade not in _GRADES:
        problems.append(f'grade must be one of {sorted(_GRADES)}, got "{tc.grade}"')
    if not isinstance(doc.get("variants") or [], list):
        problems.append("variants must be a list of variant names")
    if tc.on_fail not in _ON_FAIL:
        problems.append(f'on_fail must be one of {sorted(_ON_FAIL)}, got "{tc.on_fail}"')
    for group_name, group in (("preconditions", tc.preconditions), ("steps", tc.steps)):
        if not isinstance(group, list):
            problems.append(f"{group_name} must be a list")
            continue
        for step in group:
            if err := _check_step(step, extensions):
                problems.append(err)
            elif tc.dut == "none" and (err := _needs_dut(step)):
                problems.append(err)
        if err := _check_labels(group):
            problems.append(f"{group_name}: {err}")
        if err := _check_loops(group):
            problems.append(f"{group_name}: {err}")
    tc.inputs, input_problems = _check_inputs(doc.get("inputs"), [tc.preconditions, tc.steps])
    problems += input_problems
    if tc.inputs and (require_prefix or tc.grade != "production"):
        # only the Production view asks for a file; a case from the catalog
        # or a button would run with `$name` meaning nothing
        problems.append("inputs: only a production flow (grade: production) takes inputs")
    tc.error = "; ".join(problems) or None
    return tc


def load_catalog(folder: str | Path, extensions: dict | None = None,
                 symbols=None, symbols_for=None) -> list[TestCase]:
    """All TC*.yaml files in the folder, sorted by filename. Unreadable or
    invalid files come back as entries with .error set (shown in the
    catalog, not runnable) instead of vanishing silently.

    ``symbols`` resolves every file's ``$Symbol`` references.
    ``symbols_for``, when given, takes its place per file: it is called
    with the file's name and answers with the tables that file is read
    against. A case shipped by a device family's plugin is written against
    that family's headers, and has to keep loading when another family
    defines the same names — one set of tables for the whole folder cannot
    say that."""
    out: list[TestCase] = []
    try:
        files = sorted(p for p in Path(folder).iterdir()
                       if p.name.startswith("TC") and p.suffix in (".yaml", ".yml"))
    except OSError:
        return out  # folder missing/unreadable -> empty catalog, caller falls back
    for p in files:
        try:
            tc = parse_testcase(p.read_text(encoding="utf-8"), p.name,
                                symbols=symbols_for(p.name) if symbols_for else symbols,
                                extensions=extensions)
        except OSError as exc:
            tc = TestCase(file=p.name, error=str(exc))
        if not tc.id:
            tc.id = p.name  # keep broken files addressable in the catalog
        out.append(tc)
    return out
