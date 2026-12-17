"""Bench service: authoritative application state and all command handling.

The frontend is a thin renderer — every mutation happens here and the full
state snapshot is pushed to connected browsers over a WebSocket.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import csv
import email.parser
import importlib
import io
import json
import random
import re
import shutil
import sys
import time
import zipfile
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, TextIO

from canopen.objectdictionary import ODVariable

from . import __version__, data, instruments, usersettings
from . import lss as lsslib
from . import report as reportlib
from . import testcases as tclib
from .bus.canopen_bus import CanopenBus, _decode_cob
from .bus.demo import EdsDemoBus
from .bus.interface import NO_SERIAL, BusInterface, SdoResult

# by name, because _annotate_sdo's own `data` is the frame's bytes
from .data import ABORT_CODES
from .db import Db
from .eds_od import (
    ObjectInfo,
    OdCache,
    eds_text,
    find_var,
    info_of,
    load_eds,
    object_info,
    pdo_mapping,
)
from .panelspec import load_panels
from .plugin import BenchPlugin, SwdlStrategy, describe_unmet, load_plugins, unmet_requirements
from .symbols import SymbolTables, load_symbols
from .values import (
    BASES,
    Field,
    Quantity,
    ValueError_,
    alternatives,
    base_of,
    describe,
    format_number,
    parse_value,
)

VERSION = __version__  # single source: canopen_bench/__init__.py

# Inside the package on purpose, not at the repository root. Anything the
# running tool reads has to ship in the wheel, and only package data does:
# this file used to live in examples/, which pip does not install, so
# `pip install canopen-bench` produced a demo mode that scanned and found
# nothing at all. Keep it here, and keep seed/*.eds in package-data.
SEED_EDS = Path(__file__).resolve().parent / "seed" / "DemoDevice.eds"

#: The panels the core itself ships (canopen_bench/panelspec.py). Only for
#: devices the core can honestly describe — the demo device it also ships
#: the EDS for. Everything else arrives through a plugin, which is where
#: the knowledge of a real device lives.
PANEL_DIR = Path(__file__).resolve().parent / "panels"

#: Communication objects only, for a device whose own EDS is not to hand —
#: the machine's own controllers, a foreign node that happens to sit on the
#: same bus. Registered *without* an identity, so a scan can never assign it:
#: what it describes is the standard, not this device, and a catalog that
#: claims to know a device nobody has described is worse than an empty one
#: with a reason (see _object_catalog, "no invented placeholder objects").
#: Assigned by hand through the device's ⋮ menu, where the name says what it
#: is. An object the device does not implement answers with an SDO abort,
#: which the bench shows — so the guess corrects itself at the first read.
BASE_EDS = Path(__file__).resolve().parent / "seed" / "CiA301Base.eds"

TICK_S = 0.8
SCAN_DELAY_S = 1.1
#: how long after a device's boot-up it is read again and its EDS looked
#: at (``_recheck_eds``): a D3 sends a second boot-up 0.6 s after the first,
#: once its controller has restarted, and answers nothing in between
EDS_RECHECK_S = 1.0
#: how often what the bus carried past is written to the workspace
#: database. Often enough that a bench closed with Ctrl-C loses seconds,
#: not a session; rare enough that a busy bus is not a busy disk.
SEEN_FLUSH_S = 10.0

#: What the drivers call a bus that is disturbed rather than gone: a loose
#: contact, a missing terminator, a device that flooded it. The adapter is
#: still there, so the bench connects again by itself (see
#: ``_schedule_reconnect``). Anything else — the adapter unplugged, the
#: driver gone — stays disconnected until somebody connects by hand.
TRANSIENT_BUS_ERRORS = ("warning limit", "bus off", "bus-off", "busoff", "overrun",
                        "bus coupling")
#: how long to wait before each attempt in a row; one more failure than
#: there are entries and the bench stops trying
RECONNECT_DELAYS_S = (1.0, 2.0, 5.0, 10.0, 20.0)
#: a connection that held this long ends a row of attempts: the next loss
#: is a new disturbance and starts at the first delay again
RECONNECT_SETTLED_S = 60.0
#: the addressing procedure this package ships — vendor-neutral LSS. The
#: procedure a real device family uses is that family's and arrives as a
#: plugin's flow file, which is what a fresh workspace prefers.
DEFAULT_FLOW = "lss_standard.yaml"
#: how far back a `wait_for` on a COB-ID looks in the trace. It looks back
#: at all because a device answers when it is ready, not when a step
#: happens to start listening, and the answer to the step before this one
#: can land while that step is still finishing.
#:
#: Deliberately not the step's timeout: a timeout says how long the case
#: will wait, which is a patience, while this says how old a frame may be
#: and still describe now, which is a property of the traffic. Tying the
#: two together made a `timeout: 0.5` look half a second back, far enough
#: to reach the run before it.
#:
#: Long enough to bridge a device that goes quiet for a moment — a
#: calibration can hold its threads for 150 to 180 ms, and what the PDOs
#: carry stops being updated for that long, so nothing triggers them and
#: the newest frame is simply old without being wrong.
#:
#: It can afford to be generous because it is not what keeps an old frame
#: from answering the wrong question. Two other things do: of a PDO only
#: the newest frame is asked, so a stale one counts exactly when nothing
#: has changed since — which is what "the state is still X" means — and
#: the window never reaches past the start of the case doing the waiting.
#:
#: A third thing does for the one frame those two leave open, the boot-up:
#: it is an event, so an older one keeps its say, and a case that restarts
#: a device twice has two of them inside this window. A boot-up answers
#: one `wait_for` and no later one (`_match_traced_frame`).
FRAME_LOOKBACK_S = 0.4
TRACE_CAP = 200_000  # ring buffer bound: ~120 MB of row dicts, ≈1 h at 55 frames/s
#: Autosave (`_autosave_write`) writes the record to disk as it arrives,
#: because TRACE_CAP is a ring: after an hour the beginning is gone, and an
#: hour is shorter than the runs where something odd happens once.
#:
#: A segment rolls over at this size so no single file grows past what an
#: editor — or this tool's own capture loader — will open, and each one is a
#: complete capture on its own.
AUTOSAVE_SEGMENT_BYTES = 64 * 1024 * 1024
#: How far back the autosaved record reaches. Two weeks, because that is
#: the length of an endurance run — the whole case for autosaving is the
#: fault that shows up once, days in, and a window shorter than the test
#: throws away the part nobody knew to keep. A connected bench writes
#: roughly 40 MB an hour, so a fortnight of one is on the order of 13 GB.
AUTOSAVE_KEEP_DAYS = 14
#: …unless the disk says otherwise. This is the free space autosave will
#: not eat into: below it the oldest segments give way early, before the
#: two weeks are up. A bench tool filling the volume it runs on is a worse
#: outcome than a shorter record. Every removal is logged — a gap in the
#: record must not be silent — and captures saved by hand are never
#: candidates: those are a decision, not a by-product.
AUTOSAVE_FREE_BYTES = 2 * 1024 * 1024 * 1024
#: How much gets written between two looks at the free space. Cheap enough
#: to be frequent, fine enough that the reserve cannot be overshot by more
#: than this before a segment is rolled early.
AUTOSAVE_SPACE_EVERY_BYTES = 4 * 1024 * 1024
#: How long autosave waits before trying again after it could not write.
#:
#: It waits rather than switches off, and this is the whole reason the
#: retry exists. An endurance run can go on for months; a recorder that
#: turned itself off the one night the disk was tight would be off for
#: every week after it, and the fault it was there to catch would arrive
#: to an empty folder. So a full disk, a read-only mount or a reserve that
#: cannot be met is a pause: the chip goes red with the reason, one line
#: goes to the state log, and the moment there is room again it writes on
#: and says so. Nothing here ever clears the switch the operator set.
AUTOSAVE_RETRY_S = 30.0
TRACE_VIEW = 400     # rows per snapshot to the browser — enough scrollback to
                     # follow a multi-step sequence (e.g. addressing) end to end
PLOT_SEL_MAX = 4     # concurrently plotted signals — keeps the chart legible
PLOT_POINTS = 600    # samples retained per plotted signal
TRACE_CLASSES = ("NMT", "SDO", "PDO", "EMCY", "HB")
NMT_LABEL = {"start": "start", "preop": "pre-op", "stop": "stop", "reset": "reset node"}
NMT_STATE = {"start": "Operational", "preop": "Pre-Operational", "stop": "Stopped",
             "reset": "Pre-Operational"}
# what a device reports in its heartbeat (0x700+node, one byte, as the trace writes it), in
# the labels above; a boot-up is the step from initialisation into Pre-Operational (CiA 301)
HB_STATE = {"00": "Pre-Operational", "04": "Stopped", "05": "Operational",
            "7F": "Pre-Operational"}


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def now_us_str() -> str:
    """Full µs resolution — trace rows carry 6 decimals, the UI decides
    whether to show ms or µs."""
    return datetime.now().strftime("%H:%M:%S.%f")


def _gb(n: int) -> str:
    """Bytes as GB, for the log lines about disk space. One decimal: the
    reserve is a round number of gigabytes and the reader is comparing
    against it, not counting bytes."""
    return f"{n / (1024 * 1024 * 1024):.1f} GB"


def _tod_seconds(stamp: str) -> float | None:
    """Trace timestamp "HH:MM:SS.ffffff" -> seconds since midnight, None if
    it does not parse. Rows carry a time of day rather than a date, so age
    is compared within the day and the caller handles the wrap."""
    try:
        h, m, s = stamp.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except (ValueError, AttributeError):
        return None


def trace_node(cob: str) -> int | None:
    """Node-id a COB-ID addresses; None for broadcast/unknown functions
    (NMT, SYNC, teach frames) — those always stay visible under the
    device filter."""
    try:
        cid = int(cob, 16)
    except (TypeError, ValueError):
        return None
    node = cid & 0x7F
    if node == 0 or (cid & 0x780) not in (0x080, 0x180, 0x200, 0x280, 0x300, 0x380,
                                          0x400, 0x480, 0x500, 0x580, 0x600, 0x700):
        return None
    return node


def _annotate_lss(row: dict) -> None:
    """LSS (CiA 305) for the trace: the service in `obj`, its argument or
    the answer in `val`. The COB-IDs are fixed, 0x7E5 asks, 0x7E4 answers."""
    try:
        cob = int(row["cob"], 16)
        data = bytes.fromhex(row["data"].replace(" ", ""))
    except ValueError:
        return
    if cob not in (lsslib.REQUEST, lsslib.ANSWER) or not data:
        return
    data = data.ljust(8, b"\x00")
    cs = data[0]
    if cob == lsslib.ANSWER and cs in (lsslib.CONFIGURE_NODE_ID, lsslib.STORE):
        row["val"] = "ok" if not data[1] else f"error 0x{data[1]:02X}" + (
            f", device error 0x{data[2]:02X}" if data[1] == 0xFF else "")
    elif cs == lsslib.SWITCH_GLOBAL:
        row["val"] = "configuration" if data[1] else "waiting"
    elif cs == lsslib.CONFIGURE_NODE_ID:
        row["val"] = f"node-ID {data[1]}"
    elif cs == lsslib.FASTSCAN:
        value, bit, sub, nxt = int.from_bytes(data[1:5], "little"), data[5], data[6], data[7]
        part = lsslib.PARTS[sub] if sub < 4 else f"sub {sub}"
        if bit == lsslib.RESET_SCAN:
            row["val"] = "start"
        elif bit == 0 and nxt != sub:
            row["val"] = f"{part} = 0x{value:08X}"
        else:
            row["val"] = f"{part} 0x{value:08X} from bit {bit}"
    row["obj"] = {lsslib.SWITCH_GLOBAL: "switch state global", lsslib.CONFIGURE_NODE_ID: "configure node-ID",
                  lsslib.STORE: "store configuration", lsslib.FASTSCAN: "fastscan",
                  lsslib.IDENTIFIED: "fastscan answer"}.get(cs, f"command 0x{cs:02X}")


def trace_class(dec: str) -> str:
    """Filter class of a decoded frame; "" = unclassified, never hidden."""
    if dec.startswith("NMT"):
        return "NMT"
    if dec.startswith("SDO"):
        return "SDO"
    if "PDO" in dec:
        return "PDO"
    if dec.startswith("EMCY"):
        return "EMCY"
    if dec.startswith(("HB", "Heartbeat")):
        return "HB"
    return ""


def _trace_time_to_seconds(t: str) -> float | None:
    """Parse a trace row's "HH:MM:SS.ffffff" timestamp into seconds-of-day."""
    try:
        h, m, s = t.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except (ValueError, AttributeError):
        return None


def _seconds_to_trace_time(sec: float) -> str:
    """Inverse of `_trace_time_to_seconds` — used to give imported frames
    (which only carry a relative offset, not a real time-of-day) a
    timestamp string in the same "HH:MM:SS.ffffff" shape the rest of the
    UI expects, anchored at 00:00:00."""
    sec %= 86400
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:09.6f}"


# SocketCAN `candump -l` logfile format: "(seconds) interface ID#DATA".
# The live-display format (candump without -l) has no per-frame timestamp
# and isn't recognized; neither are remote frames (id#R) or CAN-FD frames
# (id##flags-data) — this tool doesn't speak CAN-FD.
_CANDUMP_RE = re.compile(
    r"^\(\s*(?P<ts>-?[\d.]+)\s*\)\s+\S+\s+(?P<id>[0-9A-Fa-f]{3,8})\s*#\s*(?P<data>[0-9A-Fa-f]*)\s*$")


def parse_candump(text: str) -> tuple[list[tuple[float, int, bytes]], int]:
    """Parse a SocketCAN `candump -l` log into (seconds-since-first-frame,
    COB-ID, data) tuples, skipping lines that don't match the recognized
    format. Returns (frames, skipped-line-count) — the caller decides how
    to report a partially- or wholly-unrecognized file."""
    frames: list[tuple[float, int, bytes]] = []
    skipped = 0
    t0: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _CANDUMP_RE.match(line)
        if not m:
            skipped += 1
            continue
        try:
            ts = float(m["ts"])
            cob_id = int(m["id"], 16)
            frame_data = bytes.fromhex(m["data"])
        except ValueError:
            skipped += 1
            continue
        if t0 is None:
            t0 = ts
        frames.append((ts - t0, cob_id, frame_data))
    return frames, skipped


def normalize_identity(ident: str) -> str:
    """Canonical identity signature: minimal-width hex, e.g. "0x4D2·0x1150".

    Historic entries carry fixed widths (EDS upload "0x00AF", hardware scan
    "0x000000AF"), so every comparison normalizes both sides — stored
    registry rows keep matching without a migration. Unparsable values
    (e.g. "?") pass through unchanged.
    """
    try:
        vendor, product = ident.split("·")
        return f"0x{int(vendor, 16):X}·0x{int(product, 16):X}"
    except ValueError:
        return ident


def _hexstr(value) -> str:
    """Step-file values reach us as str or — because YAML parses bare 0x
    literals — as int; the bus primitives want hex strings."""
    return f"0x{value:X}" if isinstance(value, int) else str(value)




def _subhex(value) -> str:
    """A sub-index, always two digits: 0x01, not 0x1.

    The width is what makes a column of them line up, and a sub-index is a
    byte whichever way the file wrote it — "1", 1 and "0x01" are the same
    address, and a report that renders them three ways invites the reader
    to wonder whether they are."""
    number = _as_int(value)
    return f"0x{number:02X}" if number is not None else str(value)


def _as_int(value) -> int | None:
    if isinstance(value, int):
        return value
    text = str(value).strip()
    base = base_of(text)
    if base is None:
        return None
    try:
        return int(text, base)
    except (ValueError, IndexError):
        return None


def _addr_int(value) -> int | None:
    """An object address — an index or a sub-index — as a number.

    Hexadecimal without asking, because that is the only way CANopen
    writes one: every EDS section, every catalog row and every test case
    spells sub-index eleven "0B".

    `_as_int` cannot answer this and should not try. It reads *values*,
    where a leading zero followed by a letter names a base — "0b1100" is
    binary and has to be, or a written value quietly means something
    else. Addresses have no such notation, and that rule swallowed 0A
    through 0F whole: none of the six names a base, so each came back as
    None, and a lookup comparing None against None matched the first row
    that also failed to parse. Every favourite past sub-index nine
    answered to the name of 0x0A.
    """
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 16)
    except (ValueError, TypeError):
        return None


def _hexstr_width(value: object) -> int:
    """Byte width of a "0x001E"-style answer, or 0 when it is not one.

    The device already told us how wide the object is by how many digits
    it sent back; that is a better default than a constant."""
    text = str(value).strip()
    if not text.lower().startswith("0x"):
        return 0
    digits = len(text) - 2
    return (digits + 1) // 2 if digits else 0


def _variant_matches(declared: list[str], actual: str) -> bool:
    """Does the device's variant satisfy the ones the case names?

    Compared as numbers wherever both sides are numbers, because they
    reach here written differently: a case says ``820``, and the device's
    answer is whatever the SDO read produced — a hex string like
    ``"0x0334"``. Plain string equality meant every case naming a variant
    skipped against real hardware while passing any test that happened to
    spell the value byte for byte.

    A variant that is not a number — an EDS row can map the raw answer to
    a label — falls back to comparing text, case-insensitively.
    """
    got = _typed_number(actual)
    for want in declared:
        number = _typed_number(want)
        if number is not None and got is not None:
            if number == got:
                return True
        elif str(want).strip().lower() == str(actual).strip().lower():
            return True
    return False


def _open_in_editor(path: Path) -> None:
    """Hand a file to whatever the machine opens it with.

    Three platforms, three commands, none of them a shell: the path is
    passed as an argument, so a file name with a space or a quote in it
    is a file name and not a second command.
    """
    import subprocess
    if sys.platform == "win32":
        import os
        os.startfile(str(path))          # noqa: S606 — the platform's own opener
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)  # never share this server's stdin


def _typed_number(text: str) -> int | None:
    """A number the way a person types it: hex only when it says ``0x``.

    Everywhere a *file* supplies a value, a bare string is hex — it was
    written against a datasheet and the format says so. Everywhere a
    person types one, it is not: "30" is thirty. Guessing hex from the
    digits means somebody watching a meter types 30 and the device gets
    forty-eight, and nothing on screen admits it.

    So the rule for typed input is one rule, in one place, and it is the
    explicit one: write 0x or it is decimal.
    """
    text = str(text).strip()
    try:
        return int(text, 16) if text.lower().startswith(("0x", "-0x")) else int(text, 10)
    except ValueError:
        return None


def _judge_read(spec: dict, res: SdoResult, is_text: bool = False) -> tuple[str, str]:
    """Verdict for an sdo_read step: values compare numerically (with
    optional mask) so "0x2A" matches "0x0000002A". An expectation that is
    not a number is text: the answer is decoded back into characters and
    the two are compared as such.

    ``is_text`` says the EDS calls the object a string. Then the
    characters are compared first, whatever the expectation looks like: a
    hardware variant "1" comes back as the one byte 0x31, and read as
    numbers 0x31 is not 1. Only where the characters differ is the
    expectation tried as a number, which is how a case written against
    the byte (``expect: "0x31"``) keeps passing."""
    where = f"sdo_read {_hexstr(spec['index'])}:{_hexstr(spec['sub'])}"
    if "expect_abort" in spec:
        if res.ok:
            return "fail", f"{where} expected abort {_hexstr(spec['expect_abort'])}, got {res.value}"
        code = _as_int(res.abort.split()[0]) if res.abort else None
        if code is not None and code == _as_int(spec["expect_abort"]):
            return "ok", f"Response: abort {res.abort} — expected"
        return "fail", f"{where} expected abort {_hexstr(spec['expect_abort'])}, got {res.abort}"
    if not res.ok:
        return "fail", f"{where} abort {res.abort}"
    if "expect" not in spec:
        return "ok", ""
    got, exp = _as_int(res.value), _as_int(spec["expect"])
    if is_text and "mask" not in spec and _string_text(res.value) == _unquoted(spec["expect"]):
        return "ok", ""
    if got is None or exp is None:
        # One side is not a number, so this is a text comparison — and the
        # answer has to be decoded for it. Comparing the raw hex against
        # the wanted characters could only ever fail: a device name comes
        # back as 0x0000003332315F4F4D4544, and no amount of it looks like
        # "DEMO_123". The quotes are the CSV's way of saying "these are
        # characters", and are not part of the value.
        want = _unquoted(spec["expect"])
        text = _hex_to_text(res.value)
        if text == want or str(res.value) == str(spec["expect"]):
            return "ok", ""
        shown = f'"{text}"' if text is not None else repr(res.value)
        return "fail", f"{where} = {shown}, expected {want!r}"
    mask = _as_int(spec["mask"]) if "mask" in spec else None
    ok = (got & mask) == (exp & mask) if mask is not None else got == exp
    if ok:
        return "ok", ""
    if is_text and mask is None and (text := _string_text(res.value)) is not None:
        return "fail", f'{where} = "{text}", expected {_unquoted(spec["expect"])!r}'
    detail = f" (mask {_hexstr(spec['mask'])})" if mask is not None else ""
    return "fail", f"{where} = {res.value}, expected {_hexstr(spec['expect'])}{detail}"


def _unquoted(expect: object) -> str:
    """An expectation as the characters it means: the quotes around it are
    the CSV's way of saying "these are characters", not part of them."""
    want = str(expect).strip()
    if len(want) >= 2 and want[0] == want[-1] == '"':
        want = want[1:-1]
    return want


def _with_registers(spec: dict, regs: dict) -> dict:
    """``expect``/``mask`` named as a register, replaced by its value.

    A case that works out what it expects — read the variant, derive the
    screen code from it, then compare — writes ``expect: R11``, which the
    format has always allowed. Without this the name reached the
    comparison as the literal string "R11", matched nothing, and the step
    could only fail.
    """
    if not any(spec.get(k) in regs for k in ("expect", "mask")):
        return spec
    out = dict(spec)
    for key in ("expect", "mask"):
        if out.get(key) in regs:
            out[key] = regs[out[key]]
    return out


#: The steps a case spends on itself: labels, jumps, register arithmetic,
#: and reading its own registers back out. Nothing of this goes out on the
#: bus, and the report marks them as one kind (report.py, testStepFlow) so
#: that a loop can be read as a loop — which of its lines repeat, and how
#: often.
_FLOW_KEYS = (tclib._ARITH | tclib._COND_JUMPS
              | {"label", "jump", "jump_on_error", "rand", "dump_registers",
                 "loop", "loop_end", "loop_break"})


def _step_text(key: str, val) -> str:
    """Human-readable step line for the run progress ("step 3/9 <text>")."""
    if key in ("manual", "ask"):
        return val if isinstance(val, str) else str(val.get("text", ""))
    if key == "adjust":
        where = f"{_hexstr(val['index'])}:{_hexstr(val['sub'])}"
        return f"adjust {where}" + (f" — {val['text']}" if val.get("text") else "")
    if key == "rand":
        return f"rand {val['to']} in {val.get('min', 0)}..{val.get('max', '2^32-1')}"
    if key == "jump_on_error":
        return f"jump to {val} if the case already failed"
    if key == "nmt":
        if isinstance(val, dict):
            return f"NMT {val['cmd']}" + (" (all)" if val.get("node") == "all" else "")
        return f"NMT {val}"
    if key == "sdo_read":
        return f"read {_hexstr(val['index'])}:{_subhex(val['sub'])}"
    if key == "sdo_write":
        where = f"write {_hexstr(val['index'])}:{_subhex(val['sub'])}"
        if "text" in val:
            # in quotes, the way a read prints a string back; the filled
            # length beside it, because that is what goes on the wire
            filled = f" ({val['size']} bytes)" if "size" in val else ""
            return f'{where} = "{val["text"]}"{filled}'
        return f"{where} = {val['value']}"
    if key == "wait":
        if isinstance(val, dict) and "ms" in val:
            return f"wait {val['ms']} ms"
        secs = val.get("s") if isinstance(val, dict) else val
        return f"wait {secs:g}s" if isinstance(secs, (int, float)) else f"wait {secs}s"
    if key == "wait_for":
        if "cob" in val:
            # the payload prefix belongs in the line, not only in the YAML:
            # a wait is on a COB-ID *and* on what the frame says, and a
            # report that names only the COB-ID describes a step failing
            # over a byte it never mentions
            cobs = val["cob"] if isinstance(val["cob"], list) else [val["cob"]]
            data = val.get("data")
            datas = data if isinstance(data, list) else [data] * len(cobs)
            parts = [f"{c} = {_frame_text(_hex_bytes(d) or b'') or d}" if d else str(c)
                     for c, d in zip(cobs, datas)] if len(datas) == len(cobs) \
                else [str(c) for c in cobs]
            line = f"wait for frame {' or '.join(parts)}"
        else:
            line = f"wait for heartbeat {val['heartbeat']}"
        return line + (f" — {val['text']}" if val.get("text") else "")
    if key == "can_send":
        return f"send frame {val['cob']}"
    if key == "lss_assign":
        return f"LSS assign 1..{val['count']}"
    if key == "lss_fastscan":
        return (f"LSS fastscan, node-IDs {val.get('first', 1)}..{val.get('last', 127)}"
                + (f", expect {val['expect']} device(s)" if "expect" in val else ""))
    if key == "expect_no_frame":
        return f"expect no frame {val['cob']} for {val['timeout']:g}s"
    if key in tclib._ARITH:
        return f"{key} {val['to']}, {val['value']}"
    if key == "loop":
        count = val.get("n") if isinstance(val, dict) else val
        return f"LoopBegin {count}"
    if key == "loop_end":
        return "LoopEnd"          # the executor appends how many turns are left
    if key == "loop_break":
        return "LoopBreak"
    if key in ("jump", "label"):
        return f"{key} {val}"
    if key in tclib._COND_JUMPS:
        return f"{key} {val['a']} {val['b']} → {val['to']}"
    if key == "psu":
        bits = [f"channel {val['ch']}"] if "ch" in val else []
        bits += [f"{val[k]} {u}" for k, u in (("volt", "V"), ("curr", "A")) if k in val]
        if "output" in val:
            bits += ["output " + ("on" if val["output"] in (True, "on") else "off")]
        return "supply " + ", ".join(bits)
    if key == "expect_emcy":
        # mask 0 compares nothing, which is how "any EMCY at all" is
        # written — saying "expect EMCY 0x00" for that would be a lie
        if "mask" in val and _as_int(val["mask"]) == 0:
            return "expect any EMCY" + _emcy_from(val)
        return _emcy_wanted(val).replace("expect_emcy ", "expect EMCY ")
    if key == "expect_no_emcy":
        return ("expect no EMCY" + _emcy_from(val) if not (val.keys() & {"code", "mec", "reg"})
                else _emcy_wanted(val).replace("expect_emcy ", "expect no EMCY "))
    if key == "emcy_clear":
        return "clear EMCY list"
    if key == "dump_registers":
        return "dump registers"
    if key == "scan":
        want = val.get("expect") if isinstance(val, dict) else None
        return "scan the bus" + (f", expect {want} device(s)" if want is not None else "")
    if key == "swdl":
        return (f"SWDL {val['file']}" + (f" → node {val['node']}" if "node" in val else "")
                + (f" ({val['mode'].upper()})" if "mode" in val else ""))
    if key in ("fail", "skip"):
        return f"{key}: {val}"
    if key == "end":
        return "end"
    return str(val)


class _StepBudget:
    """The loop runaway guard's count (``tclib.MAX_STEPS``), shared by
    everything one case runs: its preconditions and its steps together,
    which is what the format promises ("je Fall"). Counting each part on
    its own let a case with preconditions run up to twice the limit before
    it was stopped. A flow, or any other caller that passes none to
    ``Bench._run_program``, gets one of its own per run. A case of an
    unguarded grade (tclib.UNGUARDED_GRADES) runs on a budget without a
    limit."""

    __slots__ = ("used", "limit")

    def __init__(self, limit: int | None = tclib.MAX_STEPS) -> None:
        self.used = 0
        #: None: nothing stops this case by count
        self.limit = limit

    def take(self) -> bool:
        """Count one executed step; False once the limit is passed."""
        self.used += 1
        return self.limit is None or self.used <= self.limit


def _input_file(text: str, builtins: dict) -> str:
    """A file name as a step writes it: literal, or `$name` for one of the
    flow's inputs, as picked when the run started."""
    text = str(text)
    return builtins.get("inputs", {}).get(text[1:], "") if text.startswith("$") else text


def _resolve(value, regs: dict, builtins: dict) -> int:
    """Format-v2 value: int literal, hex string, register, or builtin."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    s = str(value)
    if s in regs:
        return regs[s]
    if s == "$node":
        return int(builtins["node"])
    if s == "$expected":
        return int(builtins["expected"])
    if s == "$line":
        # the number the report prints in front of this step. 0 where
        # nothing is running — a value, not an exception, because the
        # step that asks is usually one putting a marker on the bus and
        # "no line" is a thing it can say
        return int(builtins.get("line") or 0)
    base = base_of(s)
    if base is None:
        raise ValueError(f"{s!r} names a base that does not exist "
                         f"(known: {', '.join(sorted(BASES))})")
    return int(s, base)


def _resolve_num(value, regs: dict, builtins: dict) -> float:
    """Like _resolve, but volts and amps are not integers — a supply set to
    26.5 V is an ordinary thing to ask for. Registers stay whole numbers;
    they hold values read from a device."""
    if isinstance(value, float):
        return value
    return float(_resolve(value, regs, builtins))


def _slug(text: str) -> str:
    """A file-name-safe version of a case name, in the shape the previous
    tool used: words joined by underscores, nothing exotic left."""
    keep = [ch if ch.isalnum() else " " for ch in text]
    return "_".join("".join(keep).split()) or "case"


def _mec(mfr: bytes) -> int:
    """The manufacturer error code: the first two of the five manufacturer
    bytes, little-endian like every other multi-byte field in the frame.

    Reading only the first byte works right up to the first code above
    0xFF, and then compares a low byte against a whole number and says
    nothing arrived.
    """
    return (mfr[0] if mfr else 0) | ((mfr[1] << 8) if len(mfr) > 1 else 0)


class Emcy(NamedTuple):
    """One EMCY as the record kept it. ``at`` is monotonic, and only the
    bench's own bookkeeping reads it — a case asks about the frame."""
    node: int
    code: int
    reg: int
    mfr: bytes
    at: float = 0.0


def _emcy_str(entry: Emcy) -> str:
    """One recorded EMCY, in the terms a case is written in."""
    return (f"0x{entry.code:04X} reg 0x{entry.reg:02X} "
            f"mec 0x{_mec(entry.mfr):04X} from node {entry.node:02d}")


def _emcy_wanted(val: dict) -> str:
    """What the step asked for, for the failure line."""
    parts = []
    if "code" in val:
        parts.append(f"code {_hexstr(val['code'])}"
                     + (f" (mask {_hexstr(val['mask'])})" if "mask" in val else ""))
    if "mec" in val:
        parts.append(f"mec {_hexstr(val['mec'])}"
                     + (f" (mask {_hexstr(val['mec_mask'])})" if "mec_mask" in val else ""))
    if "reg" in val:
        parts.append(f"reg {_hexstr(val['reg'])}")
    return "expect_emcy " + (", ".join(parts) if parts else "any") + _emcy_from(val)


def _emcy_from(val: dict) -> str:
    """Whose EMCY the step is about. With several devices on the bus the
    line has to say it: "expect EMCY mec 0x0071" passing on a neighbour's
    looks exactly like passing on the DUT's. No node is any device's, and
    the line keeps saying that by saying nothing, as it always has."""
    if "node" not in val:
        return ""
    return " from the DUT" if val["node"] == "$node" else f" from node {val['node']}"


def _out_of_range(value: int, lo: object, hi: object) -> bool:
    """Whether a value falls outside the limits the EDS states, which is
    the only place a bench can learn them from. Limits it does not state
    are no limit — most objects state none, and a missing LowLimit must
    not read as zero."""
    try:
        return (lo is not None and value < int(lo)) or (hi is not None and value > int(hi))
    except (TypeError, ValueError):
        return False


def _in_base_of(value: object, like: object) -> str:
    """The answer written in the base the expectation was written in.

    A case asks in the base it wants to read back: `expect: 30` means the
    answer belongs in decimal, `expect: "0x1E"` means hex. The old tool
    worked that way and the cases were written against it — a tension in
    counts is unreadable as hex, and a screen id is unreadable as anything
    else. Without an expectation there is nothing to go on, so the answer
    stays as the device sent it.
    """
    number = _as_int(value)
    if number is None or like is None or isinstance(like, bool):
        return str(value)
    if isinstance(like, int):            # a YAML integer: decimal was meant
        return str(number)
    spelling = str(like).strip()[:2].lower()
    if spelling == "0b":
        return f"0b{number:b}"
    return str(value)                    # hex, and that is how it arrived


def _hex_to_text(value: object) -> str | None:
    """A device answer read back as the characters it is, or None.

    The bus builds the answer with int.from_bytes(data, "little"), so the
    bytes stand in the hex string back to front: "DEMO_123" arrives as
    0x0000003332315F4F4D4544. Reversing puts them right, and the leading
    zeros of the number are the trailing padding of the string.

    Anything outside printable ASCII means this was not text after all,
    and saying so beats printing control characters at somebody.
    """
    digits = str(value).strip()
    if digits[:2].lower() != "0x":
        return None
    digits = digits[2:]
    if not digits or len(digits) % 2:
        return None
    try:
        raw = bytes.fromhex(digits)[::-1].rstrip(b"\x00")
    except ValueError:
        return None
    if not raw or any(b < 0x20 or b > 0x7E for b in raw):
        return None
    return raw.decode("ascii")


def _string_text(value: object) -> str | None:
    """The same for an object the EDS calls a string, where nothing but
    zero bytes is an answer too: the empty string. Asked of any other
    object that would turn every zero into text, which is why it is a
    second function and the caller says which one it has."""
    digits = str(value).strip()
    if digits[:2].lower() == "0x" and digits[2:] and not digits[2:].strip("0"):
        return ""
    return _hex_to_text(value)


def _text_to_hex(text: str, size: int = 0) -> str:
    """Characters as the hex literal the bus sends them from: the way
    back from ``_hex_to_text``.

    The bus takes a number and sends its bytes lowest first, as many as
    the literal has digits. So the text goes in back to front, and its
    length is the length of the transfer: "Hello" is five bytes on the
    wire. CiA 301 lets a string be written shorter than the object is.

    ``size`` is for the device that wants the whole object every time:
    the text is filled up to that many bytes with zeros. A text longer
    than that goes out as it is — the device's abort says more than
    characters that were dropped on the way.

    An empty text is one zero byte, because a transfer carries at least
    one. Only ASCII: one character, one byte, and no encoding to guess.
    """
    try:
        raw = text.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{text[exc.start]!r} is not an ASCII character — "
                         "a string object takes one byte a character") from None
    raw = raw.ljust(max(int(size or 0), 1), b"\x00")
    return "0x" + raw[::-1].hex().upper()


def _write_value(val: dict, regs: dict, builtins: dict) -> str:
    """The hex literal an sdo_write actually puts on the wire.

    One function, because the step line shows this and the bus gets it: if
    the two were worked out separately, a report could name a value the
    device never saw, which is the kind of difference nobody catches by
    reading.

    `size` wins where it is given. Without one, a literal's own digits are
    the width — that is how a two-byte object is written as "0x001E".

    A step with `text` writes characters instead (see ``_text_to_hex``):
    as many bytes as the text has, filled up to `size` where one is given.
    """
    if "text" in val:
        return _text_to_hex(val["text"], val.get("size") or 0)
    raw = val["value"]
    declared = val.get("size")
    if (declared is None and isinstance(raw, str)
            and raw not in regs and not raw.startswith("$")):
        return raw
    size = int(declared or 4)
    v = _resolve(raw, regs, builtins) & ((1 << (size * 8)) - 1)
    return f"0x{v:0{size * 2}X}"


def _frame_bytes(val: dict, regs: dict, builtins: dict) -> bytes | None:
    """The payload a ``can_send`` puts on the wire, or None when it cannot
    be built yet.

    Same reason as ``_write_value``: the step line and the bus have to
    come from one place. A frame's bytes are the whole content of the
    step — the label only names a COB-ID — so a report that worked them
    out separately could show a frame that was never sent.

    None means the data needs an addressing provider that is not
    installed; the executor turns that into the failure, and the step
    line stays as it was written.
    """
    data = val["data"]
    session = builtins.get("session")
    if data == "$session":
        return bytes(session) if session is not None else None
    buf = bytearray()
    for item in data:
        if item == "$session":       # expands to the session identity bytes
            if session is None:
                return None
            buf += session
        else:
            buf.append(_resolve(item, regs, builtins) & 0xFF)
    return bytes(buf)


def _frame_text(data: bytes) -> str:
    """Payload bytes as the trace writes them — same spacing, same case,
    same order — so a report line and a trace row can be read against
    each other without transcribing either."""
    return " ".join(f"{b:02X}" for b in data)


def _hex_bytes(text: object) -> bytes | None:
    """A written payload as bytes, or None where it is not clean hex.

    A case may write a frame "0B00043200" or "0B 00 04 32 00"; both mean
    the same five bytes and both have to end up spelled the one way, or a
    report shows three spellings of one payload and the reader is left
    transcribing between them instead of comparing.
    """
    try:
        return bytes.fromhex(str(text).replace(" ", ""))
    except ValueError:
        return None


def _duplicate_ids(catalog: list) -> dict[str, list[str]]:
    """Ids that more than one file in the folder claims.

    The catalog is keyed by case id, so two files claiming 0070 means one
    of them is simply not in it — and until now nothing said so: the
    folder held 85 files, the list showed 81, and the four that went
    missing were whichever the directory order dropped. The id cannot
    just be made unique here, because it is what the run order, the
    results and the report are all written against. So the collision is
    reported instead, against the file that survived it.
    """
    seen: dict[str, list[str]] = {}
    for tc in catalog:
        seen.setdefault(tc.id, []).append(Path(tc.file).name if tc.file else "?")
    return {tid: files for tid, files in seen.items() if len(files) > 1}


def _stamp() -> str:
    """When a value was learned, as the database keeps it."""
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _bench_user() -> str:
    """Who ran it, for the report header. Best effort: on a bench machine
    this is a login name, and where the environment does not say, an empty
    field beats a made-up one."""
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return ""


def _bytes_str(data: bytes) -> str:
    return "0x" + data.hex().upper()


def _session_bytes(session_str: str) -> bytes:
    """mc.session display string back to raw bytes ($session builtin)."""
    digits = str(session_str).removeprefix("0x").removeprefix("0X")
    if len(digits) % 2:
        digits = "0" + digits
    try:
        return bytes.fromhex(digits) if digits else b"\x00"
    except ValueError:
        return b"\x00"


def _wheel_requires(content: bytes) -> list[str]:
    """The ``Requires-Dist`` lines of a wheel, read from its METADATA; none
    where the archive has no readable metadata (the install itself decides
    whether such a wheel is acceptable — this only feeds a diagnostic)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
        names = [n for n in zf.namelist()
                 if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
        if not names:
            return []
        text = zf.read(names[0]).decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError, OSError):
        return []
    return email.parser.HeaderParser().parsestr(text).get_all("Requires-Dist") or []


class SimSwdlStrategy(SwdlStrategy):
    """The shipped SWDL simulation: advances per-device progress each tick
    until all selected devices reach 100 %, then stamps the chosen
    firmware version. Real vendor download protocols replace this via
    BenchPlugin.swdl_strategy()."""

    name = "sim"

    def start(self, bench) -> None:
        bench.swdl_run = True
        bench.swdl_done = False
        bench.swdl_prog = {}
        bench.swdl_phase = {}
        bench.swdl_err = {}
        mode = bench.swdl_mode.upper() + (" parallel" if bench.swdl_mode == "pdo" else " serial")
        bench.log(f"SWDL v{bench.fw_sel} → {bench._sel_names()} ({mode})")

    def step(self, bench) -> None:
        targets = bench.sel_devices
        if bench.swdl_mode == "sdo":
            cur = next((d for d in targets if bench.swdl_prog.get(d["node"], 0) < 100), None)
            if cur:
                n = cur["node"]
                bench.swdl_prog[n] = min(100, bench.swdl_prog.get(n, 0) + 9 + random.random() * 8)
        else:
            for d in targets:
                n = d["node"]
                bench.swdl_prog[n] = min(100, bench.swdl_prog.get(n, 0) + 6 + random.random() * 6)
        for d in targets:
            prog = bench.swdl_prog.get(d["node"], 0)
            if prog:  # a node still queued has nothing to say yet
                bench.swdl_phase[d["node"]] = "done" if prog >= 100 else "simulating"
        if targets and all(bench.swdl_prog.get(d["node"], 0) >= 100 for d in targets):
            bench.swdl_run = False
            bench.swdl_done = True
            for d in bench.devices:
                if d["sel"]:
                    d["fw"] = bench.fw_sel
            bench.log(f"SWDL complete — {len(targets)} device(s) now on v{bench.fw_sel}")

    def stop(self, bench) -> None:
        """Nothing is in flight to wait for here, so the simulation ends
        where it stands: whoever was not finished is a device the operator
        stopped, and says so instead of sitting at 60 % forever."""
        bench.swdl_run = False
        unfinished = [d["node"] for d in bench.sel_devices
                      if bench.swdl_prog.get(d["node"], 0) < 100]
        for node in unfinished:
            bench.swdl_err[node] = "stopped by operator"
        bench.log(f"SWDL stopped — {len(unfinished)} device(s) unfinished")


class Bench:
    def __init__(self, db: Db, bus: BusInterface | None = None,
                 plugins: list[BenchPlugin] | None = None,
                 workspaces_root: Path | None = None, data_fixed: bool = False,
                 defer_testcases: bool = False):
        self.db = db
        # the EDS folder is one of the workspace's folders (see paths_custom),
        # settled here, before anything reads it: one chosen before that
        # existed becomes one of the stored choices, and with custom folders
        # off it is the workspace's own
        stored = db.get("paths") or {}
        if db.get("eds_dir") and "eds" not in stored:
            db.set("paths", stored | {"eds": db.get("eds_dir")})
        if db.get("paths_custom") is False and db.get("eds_dir"):
            db.set_eds_dir("")
        # multi-workspace mode: every subfolder of the root is one workspace
        # (db + eds/traces/flows inside); the app layer swaps the Bench on
        # switch and registers the callback below
        self.workspaces_root = workspaces_root
        #: shown under Setup, so nobody has to guess where the files are
        self.workspace_folder = str(db.path.parent.resolve())
        #: the data folder this bench runs on, and the one the next start
        #: will — chosen under Setup, kept per user (usersettings); fixed
        #: when --data named it for this start
        self.data_fixed = data_fixed
        self.data_folder = str(workspaces_root.resolve()) if workspaces_root else ""
        chosen = usersettings.load().get("data") if workspaces_root else None
        self.data_folder_next = str(Path(chosen).resolve()) if chosen else self.data_folder
        self.on_workspace_switch: Callable[[str], None] | None = None
        # GUI plugin install (Setup > Extensions): one directory next to the
        # workspaces, shared across all of them since plugins are a process
        # concept, not a per-workspace one — same reasoning as why it's tied
        # to workspaces_root rather than the current workspace's own folder.
        # Registered on sys.path before plugin discovery below, so packages
        # installed in an earlier run are found on every startup, not just
        # right after an install.
        self.plugin_dir: Path | None = None
        if workspaces_root is not None:
            self.plugin_dir = workspaces_root / "plugins"
            self.plugin_dir.mkdir(parents=True, exist_ok=True)
            if str(self.plugin_dir) not in sys.path:
                sys.path.insert(0, str(self.plugin_dir))
        self.on_plugin_reload: Callable[[], None] | None = None
        # None -> entry-point discovery; a list (possibly empty) -> injected,
        # same pattern as the bus parameter (tests, embedding).
        self.logs: list[dict] = []  # before the plugin hooks: symbol loading logs
        # the note goes into the state log rather than only into logging:
        # the one thing it reports — the same package installed twice — is
        # read as "my change did not arrive", and nobody debugging that
        # looks at a console the bench was not started from
        self.plugins = (load_plugins(note=lambda msg: self.log(msg, "emcy0"))
                        if plugins is None else list(plugins))
        # symbol tables from the device's own C headers, parsed before the
        # hooks below because object_fields() is written against them — the
        # workspace copy is the firmware actually under test, and the field
        # descriptions have to follow it rather than a packaged snapshot
        self.symbols_dir = db.path.parent / "symbols"
        self.symbols: SymbolTables = self._load_symbols()
        # Which plugin a device belongs to: the one whose seed_eds() names
        # the EDS file the device was assigned — the one thing a device
        # carries that says what family it is. A plugin that names rows is
        # a family; one that names none (a general-purpose extension) speaks
        # for every device. Worked out here, before anything is asked of the
        # hooks, because every answer below is asked per owner. A plugin
        # whose rows cannot be read adds nothing here — _seed_plugin_rows
        # says so, and is the one place that does.
        self._eds_owner: dict[str, str] = {}
        # a family by naming rows, not by winning one: a plugin whose every
        # file another plugin named first owns no device, and is still not
        # one that speaks for everybody's
        self._family_plugins: set[str] = set()
        for p in self.plugins:
            try:
                files = [e["file"] for e in p.seed_eds()]
            except Exception:
                continue
            if files:
                self._family_plugins.add(p.name)
            for file in files:
                self._eds_owner.setdefault(file, p.name)
        #: which plugin ships which test case and flow, by file name — the
        #: headers such a file is read against are that plugin's own
        #: (_symbols_for_file). Filled by the seeding, which is where a
        #: file's origin is known; empty for a file nobody ships.
        self._tc_owner: dict[str, str] = {}
        self._flow_owner: dict[str, str] = {}
        #: everybody who ships a flow, by file name: plugin names, "" for
        #: this package. Several where plugins of one family bring the same
        #: file from a package they share — ``_flow_owner`` keeps one of
        #: them, which is enough to find the headers and not enough to say
        #: whose devices the procedure is for. Empty for a file nobody ships.
        self._flow_shippers: dict[str, list[str]] = {}
        self.adapter_cards = ([c for p in self.plugins for c in p.adapters()]
                              + data.adapters_for(sys.platform))
        extra_backends = {key: backend for p in self.plugins
                          for key, backend in p.adapter_backends().items()}
        # firmware entries a plugin lists without a file of their own —
        # the library itself is the folder (paths["fw"], see _fw_catalog)
        self._plugin_fw = [f for p in self.plugins for f in p.firmware()]
        # first plugin (entry-point order) providing addressing support wins
        self.addressing = next((ap for p in self.plugins
                                if (ap := p.addressing_provider()) is not None), None)
        self._trace_decoders = [d for p in self.plugins for d in p.trace_decoders()]
        # blocks of measured numbers for the Stats view, namespaced like
        # panels; one that raises goes into _stats_broken and is never
        # retried, since render() runs on every snapshot
        self._stats_providers = [(f"{p.name}.{prov.key}", prov)
                                 for p in self.plugins for prov in p.stats_providers()]
        self._stats_broken: set[str] = set()
        #: what an opened capture says about itself — the Stats view reads
        #: this instead of the live counters while one is open
        self._capture_stats: dict | None = None
        # sidebar panels, namespaced like actions and step types; a panel
        # that raises is dropped into _panels_broken and never retried,
        # since render() runs on every snapshot
        self._device_panels = [(f"{p.name}.{panel.key}", panel)
                               for p in self.plugins for panel in p.device_panels()]
        self._panels_broken: set[str] = set()
        # Object-page panels (panelspec.py): plugin files first, the core's
        # own last, so a vendor panel takes its devices from the general
        # one rather than competing with it. Read from the packages, never
        # copied into the workspace.
        self._obj_panels = load_panels(
            [path for p in self.plugins for path in p.object_panels()] + [PANEL_DIR],
            log=lambda msg: self.log(msg, "emcy0"))
        # how to read an object's value symbolically, keyed "0x2007:09".
        # Each plugin is handed the tables as its own headers read them
        # (symbols_for), and its answer is kept apart as well as merged:
        # the merge is what a device nobody owns is shown with, the
        # separate answers are what a device of one family is shown with
        # (_fields_for) — two families may well use the same address for
        # different things, and the later one would win it for both.
        self._object_fields: dict[str, list[Field]] = {}
        self._plugin_fields: dict[str, dict[str, list[Field]]] = {}
        for p in self.plugins:
            fields = p.object_fields(self.symbols_for(p.name))
            self._object_fields.update(fields)
            self._plugin_fields.setdefault(p.name, {}).update(fields)
        # and what it means physically — the one thing about an object that
        # no EDS answers, so the only source is the device's documentation
        # by way of a plugin. Same key, and used wherever a value is shown
        self._object_units: dict[str, Quantity] = {}
        self._plugin_units: dict[str, dict[str, Quantity]] = {}
        for p in self.plugins:
            units = p.object_units(self.symbols_for(p.name))
            self._object_units.update(units)
            self._plugin_units.setdefault(p.name, {}).update(units)
        # CiA-301 EMCY texts with vendor codes merged over them (plugin wins)
        self._emcy_codes = dict(data.EMCY_CODES)
        self._plugin_emcy: dict[str, dict[int, str]] = {}
        for p in self.plugins:
            codes = p.emcy_codes()
            self._emcy_codes.update(codes)
            self._plugin_emcy.setdefault(p.name, {}).update(codes)
        #: the three answers above, merged over the plugins that may speak
        #: for one owner's devices — (fields, units, EMCY texts), per owner
        self._owner_cache: dict[str, tuple[dict, dict, dict]] = {}
        # plugin actions are namespaced "<plugin>.<name>" — they can never
        # shadow a core act_* handler
        self._plugin_actions = {f"{p.name}.{name}": fn
                                for p in self.plugins
                                for name, fn in p.actions(self).items()}
        # plugin step primitives, referenced in YAML as "<plugin>.<key>"
        self._step_types = {f"{p.name}.{st.key}": st
                            for p in self.plugins for st in p.step_types()}
        # firmware download: first plugin strategy wins, else the simulation
        self._swdl = next((s for p in self.plugins
                           if (s := p.swdl_strategy()) is not None), None) \
            or SimSwdlStrategy()
        self._hw_bus = bus or CanopenBus(extra_backends=extra_backends)
        self._demo_bus = EdsDemoBus(db)
        self._demo_bus.install_hooks([h for p in self.plugins for h in p.demo_hooks()])
        self._notify: Callable[[], Awaitable[None]] | None = None
        self._tasks: set[asyncio.Task] = set()
        #: bumped by every connect or disconnect somebody asks for: a
        #: reconnect that was waiting gives way to it
        self._reconnect_gen = 0
        #: attempts in the current row (RECONNECT_DELAYS_S)
        self._reconnect_streak = 0
        #: when the bus last came up (monotonic)
        self._connected_at = 0.0
        # one state push at a time, plus a note that another was asked for
        # while it ran (see _changed)
        self._push_task: asyncio.Task | None = None
        self._push_again = False
        self._push_error = ""
        self._catalog_cache: dict[str, tuple[float, tuple[dict, list] | str]] = {}
        #: what the plugins' headers call an address (see _symbol_label).
        #: Asked per trace frame and per table row per tick, and answered
        #: from the symbol tables alone — so it is worked out once, per
        #: owner of the device it is asked for: (owner, index, sub)
        self._sym_labels: dict[tuple[str, str, str], str] = {}
        #: manufacturer error codes a plugin has named (_mec_text),
        #: per owner: (owner, code)
        self._mec_texts: dict[tuple[str, int], str] = {}
        self._ods = OdCache(db.eds_dir)  # object names for the trace interpreter
        # bus backends report a vanished interface (adapter unplugged) from
        # their worker threads; the captured loop gets us back on the loop
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hw_bus.on_lost = self._on_bus_lost
        self._hw_bus.on_warning = self._on_bus_warning
        self._demo_bus.on_lost = self._on_bus_lost

        # --- live state ---------------------------------------------------
        # The tool starts offline: connect explicitly, then scan populates
        # the device list. Disconnecting (or shutdown) drops the devices.
        self.connected = False
        self.scan_busy = False
        adapter = db.get("adapter", "demo")  # out of the box: no hardware needed
        if not any(a["key"] == adapter for a in self.adapter_cards):
            adapter = "demo"  # persisted adapter's plugin is no longer installed
        self.adapter = adapter
        self.bitrate = db.get("bitrate", "500")
        # which channel of which adapter to open, adapter key -> channel;
        # empty means the backend's default. What the driver reports as
        # attached is fetched on demand (act_detect_channels), never on a
        # snapshot — enumeration talks to the driver.
        self.channels: dict[str, str] = db.get("channels", {})
        self.channel_list: dict = {"adapter": "", "rows": []}
        self.own_node_id: int = int(db.get("own_node_id", 127))
        sr = db.get("scan_range", [1, 127])
        self.scan_range: tuple[int, int] = (int(sr[0]), int(sr[1]))
        #: the setup page's SDO timeout, in ms. It used to be a field that
        #: showed 500 and changed nothing, while the library's own 300 ms
        #: applied — short for a device that answers some objects only
        #: after an internal transfer of its own
        self.sdo_timeout_ms: int = int(db.get("sdo_timeout_ms", 500))
        if hasattr(self._hw_bus, "sdo_timeout"):
            self._hw_bus.sdo_timeout = self.sdo_timeout_ms / 1000
        self.browse: dict | None = None  # directory-picker state while the modal is open
        self.devices: list[dict] = []
        #: node → serial number of the devices ticked when the bus was lost;
        #: the next scan ticks them again (_apply_scan)
        self._sel_before_loss: dict[int, str] = {}
        self.emcy_new = 0
        #: every EMCY seen since the last emcy_clear, as
        #: (node, error code, error register, manufacturer bytes) — what a
        #: test case checks against. A device sends an EMCY when it is
        #: ready, not when a step happens to be waiting, so the check reads
        #: a record rather than a live window (deque: a run that never
        #: clears must not grow without bound).
        #:
        #: The manufacturer bytes are kept because that is where a device
        #: family puts its own error code, and that is what a case is
        #: usually about — CiA 301 says nothing about their content, so
        #: only the frame carries it.
        self.emcy_seen: deque[Emcy] = deque(maxlen=200)
        self.obj_vals: dict[str, str] = {}
        #: when each obj_vals entry was learned (monotonic), so a value the
        #: bus carried past can be told from an older one somebody read
        self.obj_vals_at: dict[str, float] = {}
        #: what obj_vals held for a key before the operator staged another
        #: value over it — until a read or an accepted write settles it
        self.obj_held: dict[str, str | None] = {}
        #: values seen on the wire, (node, "0x2007:01") -> (value, when).
        #: Separate from obj_vals, which also holds what the operator has
        #: typed and not yet written (see _bus_sample)
        #: keyed by the device's identity — its serial number where the
        #: scan learned one, else "node:<n>" — not by node: a node-ID is
        #: what re-addressing hands to a different unit, and the values
        #: the old one broadcast would then be shown for the new one
        self.seen_vals: dict[tuple[str, str], tuple[str, float]] = {}
        #: which of those the database has not seen yet, and when it last
        #: did. Flushed every SEEN_FLUSH_S, on a device switch and at
        #: shutdown — never per frame, a PDO every 10 ms is not a disk write
        self._seen_dirty: set[tuple[str, str]] = set()
        self._seen_flushed_at = time.monotonic()
        # bench instruments beside the bus (canopen_bench/instruments): the
        # port that once answered is remembered, so a restart reconnects to
        # that one instead of writing *IDN? to every serial port it finds
        self.psu: instruments.PowerSupply | None = None
        self.psu_error = ""
        self._psu_state: instruments.SupplyState | None = None
        self._psu_opener = None            # tests inject a fake serial port
        self._psu_ports = None
        #: whether the supply also gets a box in the sidebar. A run that has
        #: to watch the voltage should not have to leave the page it is
        #: watching to do it — but a bench with no supply in play does not
        #: want the room taken, so it is a choice and it is remembered.
        self.psu_sidebar = bool(db.get("psu_sidebar", False))
        # Whether the test list offers the cases that need the supply.
        # They are worth offering when one answered: without it they can
        # only fail on the step that reaches for it, and a list of tests
        # that cannot run is not one to read a verdict off. So the chip
        # starts where the hardware is and follows it — a search that
        # finds a supply brings those cases back — until somebody clicks
        # it, after which the click stands. Declared before the connect
        # below, which is the first thing that points it anywhere.
        self.tool_filter = False
        self._tool_filter_pinned = False
        self._psu_connect(str(db.get("psu_port") or ""), announce=False)
        self.test_sel: set[str] = set()   # demo seeds below, once the catalog is known
        self.running = False
        self.run_order: list[str] = []
        self.run_idx = 0
        # what the run writes into the results folder, as it goes and at
        # the end: the records, the stamp every file of one run shares, the
        # per-id counter that numbers a repeated case, and when the live
        # write last happened (see _live_case_begin)
        self._run_cases: list[reportlib.CaseRecord] = []
        self._run_record: reportlib.CaseRecord | None = None
        #: the step log of the run in progress (report.StepLog), None between runs
        self._step_log: reportlib.StepLog | None = None
        self._run_started = ""
        self._run_stamp = ""
        self._run_nth: Counter[str] = Counter()
        #: how many of the running case's steps are on its page already,
        #: where its line in the summary begins, which pages are finished,
        #: and whether a write has already failed (said once, not per step)
        self._written_steps = 0
        self._patch_at: dict[str, int] = {}
        self._summary_tail = 0
        self._finalised: set[str] = set()
        self._report_live_failed = False
        #: monotonic start of the case or flow now running — the floor for
        #: how far a `wait_for` looks back (0.0 = nothing running, no floor)
        self._sequence_started_at = 0.0
        #: the boot-up that last answered a `wait_for`, per COB-ID, as the
        #: time the trace gave it — and the sequence it was answered in,
        #: since the next case starts with nothing answered
        self._bootups_answered: dict[int, str] = {}
        self._bootups_answered_in = 0.0
        self.results: dict[str, str] = {}
        self.run_prog: dict | None = None       # {tid, step, of, text} while executing
        self.manual_prompt: dict | None = None  # {tid, text} while waiting for the operator
        self._manual_event: asyncio.Event | None = None
        self._manual_result = "cancel"   # "ok" | "no" | "cancel" | "abort"
        self._manual_value = ""          # what an `adjust` prompt was given
        self._run_stop_requested = False
        self._run_mode = "sim"  # "exec" once a run uses real test-case files
        # off by default: one failing case is a result, not a reason to
        # stop finding out about the rest. The option is on the Tests page
        # for the runs where the first failure invalidates what follows.
        self.stop_on_err = False
        self.repeat_case = 1
        self.repeat_run = 1
        self.reports: list[dict] = []  # demo seeds are injected per snapshot, demo adapter only
        #: the last overview across runs, once one was asked for
        self.overview: dict | None = None
        #: what the results folder says about each case in some window,
        #: once the test list has asked — {days, runs, verdicts}
        self.test_history: dict | None = None
        # expected/found/last/result start empty — they only carry values
        # once a state was adopted and a verify actually ran
        self.mc: dict = {"enabled": False, "session": "", "expected": 0, "found": 0,
                         "last": "", "result": "", "busy": False}
        # the flow the core itself ships; normalized below to a plugin's
        # procedure where one is installed, since the addressing a real
        # device family uses is that family's, not this file's
        self.mc.update({"autoStart": True, "autoReaddr": True, "scanStart": True,
                        "teachFlow": DEFAULT_FLOW, "hbTimeoutMs": 3000}
                       | db.get("mc_opts", {}))
        # heartbeat-loss monitoring (Machine Control only — see
        # _check_heartbeats): last-seen time per node, nodes currently past
        # the timeout, and the grace-window anchor after a (re)start
        self._hb_seen: dict[int, float] = {}
        self._hb_lost: set[int] = set()
        self._hb_monitor_since = 0.0
        #: the file name of the selected firmware. Repaired against the
        #: library every time that is read (_fw_catalog): the folder is
        #: somebody else's — a build writes into it — and a selection
        #: pointing at a file that is gone must not survive one listing.
        self.fw_sel = ""
        #: file name -> ((mtime, size), what the plugins said about it),
        #: so the snapshot can list the firmware folder without reading
        #: every file in it ten times a second (_fw_files)
        self._fw_cache: dict[str, tuple[tuple[int, int], dict]] = {}
        #: plugins whose describe_firmware raised — asked once, then never
        #: again this session (same rule as the panels and stats blocks)
        self._fw_broken: set[str] = set()
        self.swdl_mode = "sdo"
        self.swdl_run = False
        self.swdl_done = False
        self.swdl_prog: dict[int, float] = {}
        #: what each node is busy with, and why one of them did not make it
        #: — a node named in swdl_err is drawn as failed (plugin.SwdlStrategy)
        self.swdl_phase: dict[int, str] = {}
        self.swdl_err: dict[int, str] = {}
        #: The record of what the bus carried. Fills whenever the interface
        #: is connected and is never emptied or replaced by the trace panel:
        #: test steps read it (`wait_for` with a `cob`), so a frame missing
        #: from it is a step that cannot pass.
        self.trace: list[dict] = []
        self.trace_paused = False  # freezes the *view*; recording continues
        self.trace_hide: set[str] = set()  # classes hidden by the trace filter
        self.trace_dev_filter = False  # True = only frames of the selected devices
        self._trace_counts: dict[tuple[str, int | None], int] = {}  # rows per (class, node)
        #: What stands between the panel and the live record, as
        #: (rows, counts): an opened capture file — a second source, not a
        #: halted first one — or a pause, which is the live rows held still
        #: while the record goes on filling underneath.
        self._trace_import: tuple[list[dict], dict] | None = None
        self._trace_freeze: tuple[list[dict], dict] | None = None
        self._tick_rows: list[dict] = []  # drained since the last tick, for the statistics
        #: node -> when its EDS is due to be looked at again after a boot-up
        self._eds_recheck: dict[int, float] = {}
        self.bus_load = 0.0  # rolling %, estimated from traced frames
        self.err_frames = 0  # error frames seen since connect
        self._load_win: deque[tuple[float, int]] = deque()  # (monotonic, bits) per tick
        # trace statistics (Stats view): cumulative per-COB counters since
        # connect/clear, a short window for frames/s, and a bus-load history
        self._cob_stats: dict[str, dict] = {}  # cob -> {"n", "dec", "cls"}
        self._rate_win: deque[tuple[float, dict[str, int]]] = deque()  # (monotonic, cob->n) per tick
        self._load_hist: deque[float] = deque(maxlen=75)  # ~60 s of bus-load %, one point per tick
        self._stats_t0 = 0.0  # monotonic start of the current observation
        self.trace_dir = db.path.parent / "traces"  # saved capture files
        self.trace_loaded: str | None = None  # capture file currently shown instead of live data
        self._trace_saved: list[dict] = []  # cached dir listing: refreshed on save/delete, not per tick
        # autosave: every recorded frame appended to a capture file as it
        # arrives. The setting persists (a bench that wants its record kept
        # wants it kept tomorrow too); the open segment does not — it starts
        # on the first frame after a start, so a tool left offline writes
        # nothing.
        self.trace_autosave: bool = bool(db.get("trace_autosave", False))
        self._autosave_fh: TextIO | None = None
        self._autosave_name: str | None = None
        self._autosave_bytes = 0
        self._autosave_checked = 0  # bytes written at the last free-space look
        self._autosave_warn = ""    # why it is not writing right now ("" = it is)
        self._autosave_retry_at = 0.0  # monotonic: no attempt before this
        self._refresh_trace_saved()
        # first row: the device type, which every CANopen device has
        self.raw_rows: list[dict] = db.get("raw_sdo", [{"i": "0x1000", "s": "00", "l": "4", "v": ""}])
        self._cyc_seq = 0  # id source for raw rows (cyclic scheduler key)
        for r in self.raw_rows:  # rows saved before typed rows / per-row nodes existed
            r.setdefault("type", "sdo")
            r.setdefault("node", "")
            r.setdefault("cyc", "100")  # cycle time ms — persisted with the row
            r["run"] = False  # cyclic senders never resume on their own after a restart
            self._cyc_seq += 1
            r["id"] = self._cyc_seq
        self._cyc_next: dict[int, float] = {}  # row id -> monotonic next-due
        self.sync_ms = int(db.get("sync", {"ms": 100}).get("ms", 100))
        self.sync_run = False  # like row runs: no surprise traffic on startup
        # favorites: one auto-saved list per workspace ({idx, sub, label});
        # old named-set workspaces carry over their last active set
        stored_favs = db.get("favorites")
        if stored_favs is None:
            stored_favs = (db.get("fav_sets") or {}).get(db.get("fav_set", "Default"), [])
        self.favorites: list[dict] = stored_favs
        # signal plot selection ({idx, sub, label}, same shape/keys as
        # favorites — separate list since "watch this on a chart" and
        # "quick-write this" are different intents); series are in-memory
        # only (time-windowed, not meaningful to persist across restarts)
        self.plot_sel: list[dict] = db.get("plot_sel", [])
        self.plot_series: dict[str, deque[tuple[float, float]]] = {}
        self._plot_keys: set[str] = {f"{r['idx']}:{r['sub']}" for r in self.plot_sel}
        # symbol tables from the device's own C headers, seeded per plugin
        # like flows and parsed before the test-case catalog — cases may
        # reference $Symbol and must fail to load, not mid-run, on a typo
        # hex or dec for every object value shown; the other reading stays
        # one hover away, so switching can never hide anything
        self.num_base: str = db.get("num_base", "hex")
        # object area: the numeric table, or the panel a plugin describes
        # for this device. Both a habit rather than a per-session choice,
        # so both are remembered — including which boxes are folded away,
        # keyed "<panel>/<group title>"
        self.obj_view: str = db.get("obj_view", "table")
        self.panel_open: dict[str, bool] = db.get("panel_open", {})
        self.panel_busy = False  # a box- or page-wide read is walking the objects
        # the test-case, results and firmware folders are the workspace's own
        # subfolders, computed rather than stored so a copied or moved
        # workspace keeps pointing at its own copy. Folders elsewhere are a
        # choice ("custom folders" under Setup); a workspace that already
        # had one keeps it.
        self.paths_custom: bool = db.get("paths_custom")
        if self.paths_custom is None:
            stored = db.get("paths") or {}
            self.paths_custom = any(stored.get(k) and Path(stored[k]) != Path(v)
                                    for k, v in self._default_paths().items()) \
                or db.eds_dir != db.path.parent / "eds"
        self.paths = self._chosen_paths()
        # the results folder's run count, recounted only when it changed
        self._report_count_cache: tuple[tuple | None, int] = (None, 0)
        # the firmware library, once, so a download started before the
        # page was ever drawn still has a version selected
        self._fw_catalog()
        self.testcases: dict[str, tclib.TestCase] = {}
        #: the TestCases folder has not been read yet: true until the first
        #: catalog is taken over, which the server start leaves to the
        #: background (load_testcases_deferred)
        self.tc_loading: bool = True
        #: counts catalogs taken over, so a background read can tell that a
        #: synchronous one got in before it
        self._tc_gen = 0
        self._seed_packaged_testcases()
        if not defer_testcases:
            self._load_testcases(log=False)
        # test suites: name -> {sel, repeat_case, repeat_run, stop_on_err}
        self.suites: dict[str, dict] = db.get("suites", {})
        self.active_suite: str = db.get("active_suite", "")
        # button-teach addressing (A-05): flow files + live progress
        self.flows_dir = self.db.path.parent / "flows"
        #: file name -> ((mtime, size), header), so the snapshot can ask
        #: what is on the buttons without re-reading the folder
        self._flow_header_cache: dict[str, tuple[tuple[int, int], dict]] = {}
        #: which of them a plugin brought — see the normalization below
        self._plugin_flows: set[str] = set()
        #: production flow file -> how its last run ended, {ok, text}: the
        #: Production view still says so once the run itself is gone
        self.production_last: dict[str, dict] = {}
        self._seed_default_flows()
        # normalize the persisted procedure choice: heal names that no longer
        # exist (e.g. plugin uninstalled) and prefer a procedure a plugin
        # brought over the standard-LSS flow this package ships, the one its
        # addressing provider names first. By where it came from, not by
        # what it is called: how a device family is addressed is that
        # family's business, and a core that knew the file name of one
        # would be carrying a fact about it
        flow_files = self._addressing_flows()
        if dict(db.get("mc_opts", {})).get("teachFlow") not in flow_files:
            first = getattr(self.addressing, "flow", "")
            vendor = sorted(self._plugin_flows & set(flow_files), key=lambda f: (f != first, f))
            self.mc["teachFlow"] = next(iter(vendor), "") \
                or (DEFAULT_FLOW if DEFAULT_FLOW in flow_files
                    else (flow_files[0] if flow_files else ""))
        self.teach: dict | None = None  # {step, of, text} while teaching
        self._teach_abort = False

        # the files first, then the rows that name them — a row whose EDS is
        # not in the folder matches no identity and reads as a broken install
        self._seed_plugin_eds()
        if not db.eds_count(devices_only=True):
            for e in data.SEED_EDS_FILES:
                self._register_seed(e)
        # every start, not only into an empty registry: a plugin that arrived
        # after the registry was first filled gets its rows too — its files
        # came above
        self._seed_plugin_rows()
        # after the seeding above, which only runs on an empty registry: this
        # row would otherwise make the registry non-empty and swallow it
        self._seed_base_eds()

        if db.is_first_run:
            self._seed_demo_eds()

        # machine control's expected state (device count, session, node→EDS)
        # lives in the workspace kv — adopted deliberately via the MC card
        self.mc_ref: dict | None = db.get("mc_ref")
        self._adopt_ref()

    @property
    def bus(self) -> BusInterface:
        """The demo adapter routes to the EDS-driven demo bus (no hardware);
        every other adapter key goes to the real backend (CanopenBus via
        python-can, or whatever was injected for tests)."""
        return self._demo_bus if self.adapter == "demo" else self._hw_bus

    @property
    def demo(self) -> bool:
        """No hardware behind the bus: devices are generated from the EDS
        files, and every value read is something this process made up.

        Plugins need this. Anything that mirrors a device — a panel
        showing what the front of it looks like, a readout of its state —
        is a measurement, and a measurement invented by the tool itself is
        worse than none: it shows a device that is not there. Such a
        feature belongs to the real bus, and the demo keeps whatever
        generic stand-in the core provides.
        """
        return self.adapter == "demo"

    def shutdown(self) -> None:
        """Server is stopping: close the bus connection like a disconnect,
        and let go of the supply's serial port.

        A port this process still holds is one the next start cannot have,
        and the search that then finds nothing says "no known power supply
        found" — which reads as a hardware fault and sends the reader to
        the cable. Closed, not released: ``psu_port`` stays in the
        database, so the next start finds the same supply again.
        """
        if self.connected:
            self.connected = False
            self.bus.disconnect()
            self.log("BUS  disconnected — server shutdown")
        self._flush_seen()      # the last seconds of the bus, not lost
        self._autosave_close("closed")
        if self.psu is not None:
            try:
                self.psu.close()
            except Exception as exc:  # noqa: BLE001 — nothing left to save it for
                self.log(f"PSU  port not closed cleanly — {exc}", "emcy0")
            self.psu, self._psu_state = None, None

    # ------------------------------------------------------------------
    def set_notifier(self, notify: Callable[[], Awaitable[None]]) -> None:
        self._notify = notify

    # -- connection loss (auto-disconnect) --------------------------------
    def _capture_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:  # sync context (tests): lost-callbacks apply directly
            pass

    def _on_bus_warning(self, reason: str) -> None:
        """The controller is past its error warning limit while frames still
        come in: frames of ours went unacknowledged for a moment, as while
        every device restarts at once. Said, at most once a minute
        (CanopenBus); the connection stays. From the rx thread."""
        msg = f"BUS  {reason} — frames went unacknowledged for a moment; the connection stays"
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self.log, msg)
                return
            except RuntimeError:  # loop closed between check and call (shutdown race)
                pass
        self.log(msg)

    def _on_bus_lost(self, reason: str) -> None:
        """A bus backend detected that the interface vanished mid-session
        (adapter unplugged, driver gone) and already tore itself down.
        Arrives from a backend worker thread — hop into the event loop
        before touching state."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._apply_bus_lost, reason)
                return
            except RuntimeError:  # loop closed between check and call (shutdown race)
                pass
        self._apply_bus_lost(reason)

    def _apply_bus_lost(self, reason: str) -> None:
        if not self.connected:  # already disconnected — nothing to do, no duplicate log
            return
        had_devices = bool(self.devices)
        if had_devices:  # a loss before the rescan found anything keeps the earlier ticks
            self._sel_before_loss = {d["node"]: d["sn"] for d in self.devices if d["sel"]}
        self._stop_cyclic()
        self.connected = False
        self.devices = []
        self._autosave_close("bus lost")
        self.log(f"BUS  connection lost — {reason} — auto-disconnected", "emcy0")
        if any(word in reason.lower() for word in TRANSIENT_BUS_ERRORS):
            if time.monotonic() - self._connected_at >= RECONNECT_SETTLED_S:
                self._reconnect_streak = 0
            self._schedule_reconnect(rescan=had_devices)
        self._changed()

    def _schedule_reconnect(self, rescan: bool) -> None:
        """Connect again after a disturbed bus, a little later each time.

        A loose contact makes the driver give up on the bus, but the
        adapter is still there and the next connect usually works. A bus
        that keeps failing is not helped by more attempts: after the last
        delay the bench says so and leaves it to the operator. What was
        running when the bus went — a test, a download — has ended with
        it and is not started again; the devices are scanned again if
        there were any.
        """
        if self._reconnect_streak >= len(RECONNECT_DELAYS_S):
            self._reconnect_streak = 0
            self.log("BUS  not reconnecting — the bus kept failing; check the wiring, "
                     "then connect by hand", "emcy0")
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # no event loop (a script, a test): nothing to wait on
            return
        delay = RECONNECT_DELAYS_S[self._reconnect_streak]
        self._reconnect_streak += 1
        self.log(f"BUS  reconnecting in {delay:g} s "
                 f"(attempt {self._reconnect_streak} of {len(RECONNECT_DELAYS_S)})")
        self.spawn(self._reconnect_after(delay, self._reconnect_gen, rescan))

    async def _reconnect_after(self, delay: float, gen: int, rescan: bool) -> None:
        await asyncio.sleep(delay)
        if gen != self._reconnect_gen or self.connected:
            return  # somebody connected, disconnected or changed the adapter meanwhile
        if not self._connect():
            self._schedule_reconnect(rescan)
            return
        if rescan:
            self.act_scan({})

    def _changed(self) -> None:
        """Ask for a state push, with at most one of them in flight.

        A push is a full snapshot of everything on screen, and the executor
        asks for one after every step — including the register arithmetic
        and the jumps that a case spends most of its steps on. Measured on
        three short cases against a browser: 3627 pushes, 41 MB through the
        socket in five seconds. The page spends all of it parsing JSON, so
        it never repaints between the first case and the end of the run.
        That does not look like a slow screen, it looks like a frozen one —
        the run is over and the panel still names the first case.

        A request that arrives while a push is running becomes a single
        trailing push once that one lands. The trailing part is the whole
        point: plain throttling drops the last request, and the last
        request is the one carrying "the run has finished".
        """
        if self._notify is None:
            return
        if self._push_task is not None and not self._push_task.done():
            self._push_again = True
            return
        self._push_again = False
        self._push_task = asyncio.ensure_future(self._push_state())
        self._tasks.add(self._push_task)
        self._push_task.add_done_callback(self._tasks.discard)

    async def _push_state(self) -> None:
        """Push, then push once more for everything that asked while it ran.

        The loop can only exit with no request outstanding: nothing awaits
        between the check and the return, so no request can slip in behind
        it and be forgotten.

        A notifier that raises is caught here. It used to be caught by the
        tick loop, which awaited it directly; now that every push comes
        through this one task, a raise would otherwise be an unretrieved
        exception on the console while the screen quietly stopped updating
        — which is the failure this whole path exists to make visible. The
        same message is logged once, not once per push.
        """
        notify = self._notify
        if notify is None:
            return
        while True:
            try:
                await notify()
            except Exception as exc:      # noqa: BLE001 — a push must not take the run with it
                text = f"{type(exc).__name__}: {exc}"
                if text != self._push_error:
                    self._push_error = text
                    self.log(f"APP  state push failed — {text}", "emcy0")
            else:
                self._push_error = ""
            if not self._push_again:
                return
            self._push_again = False

    def log(self, msg: str, type_: str = "info") -> None:
        self.logs = self.logs[-40:] + [{"t": now_str(), "type": type_, "msg": msg}]
        if type_ == "emcy":
            self.emcy_new += 1

    # -- helpers ---------------------------------------------------------
    @property
    def sel_devices(self) -> list[dict]:
        return [d for d in self.devices if d["sel"]]

    def _sel_names(self) -> str:
        return ", ".join(f"node {d['node']:02d}" for d in self.sel_devices) or "no selection"

    def _adapter_info(self, adapter: str = "") -> dict:
        want = adapter or self.adapter
        return next((a for a in self.adapter_cards if a["key"] == want),
                    {"key": want, "full": want, "label": want})

    @property
    def eds_enabled(self) -> set[str]:
        return {e["file"] for e in self.db.eds_list() if e["enabled"]}

    @property
    def eds_codes(self) -> dict[str, str]:
        return {e["file"]: e["code"] for e in self.db.eds_list()}

    def _dut_code(self, eds: str) -> str:
        return self.eds_codes.get(eds) or eds[:3].upper()

    # ------------------------------------------------------------------
    # periodic tick — drives run/swdl/trace simulation
    async def tick_loop(self) -> None:
        self._capture_loop()
        # the cyclic transmit engine lives and dies with the tick loop —
        # cancelling the ticker (workspace switch) tears it down too
        cyclic = asyncio.create_task(self._cyclic_loop())
        loader = (asyncio.create_task(self.load_testcases_deferred())
                  if self.tc_loading else None)
        try:
            await self._tick_loop_body()
        finally:
            cyclic.cancel()
            if loader is not None:
                loader.cancel()

    async def _tick_loop_body(self) -> None:
        """The loop everything on screen comes from — trace, bus load,
        heartbeats, every state push.

        So one bad tick must not end it. It used to have no guard at all:
        an exception anywhere inside, including out of the notifier that
        pushes state to the browsers, killed the loop for good. Nothing
        closed the WebSocket, so the screen simply stopped changing while
        looking connected, and a run that had long finished still read
        "Running…". A repeat of the same failure is logged once, so a
        persistent fault says so without filling the log every 0.8 s.
        """
        last_error = ""
        while True:
            await asyncio.sleep(TICK_S)
            try:
                await self._tick_once()
            except Exception as exc:
                text = f"{type(exc).__name__}: {exc}"
                if text != last_error:
                    last_error = text
                    self.log(f"APP  tick failed — {text}", "emcy0")
                continue
            last_error = ""

    def _drain_frames(self, max_frames: int = 4096) -> None:
        """Move what the interface has received into the trace.

        The tick calls this, and so does any test step waiting for a frame:
        the record has to be current when it is read, not up to one tick
        stale. Draining twice is harmless — whoever gets there first empties
        the queue, and the rows land in the trace exactly once either way.

        Recording does not ask whether the trace panel is paused. A pause
        belongs to the view (`_trace_view`); the record underneath is what
        `wait_for` and the statistics read, and a gap in it cannot be
        recovered afterwards.
        """
        frames = self.bus.poll_frames(max_frames)
        if not frames:
            return
        rows = [{"time": f.time or now_us_str(), "dir": f.direction,
                 "cob": f.cob_id, "len": f.length, "data": f.data,
                 "dec": f.decoded, "flag": f.flag,
                 "cls": trace_class(f.decoded),
                 "node": trace_node(f.cob_id),
                 "obj": "", "val": ""} for f in frames]
        for row in rows:
            self._annotate_sdo(row)
            self._annotate_pdo(row)
            self._annotate_emcy(row)
            _annotate_lss(row)
            # last: a matching vendor decoder overrides generic decode
            self._annotate_plugin(row)
            self._observe_stats(row)
            if row["cls"] == "HB" and row["node"] is not None:
                self._hb_seen[row["node"]] = time.monotonic()
                if row["dir"] == "RX":
                    self._follow_heartbeat(row["node"], row["data"].replace(" ", ""))
            key = (row["cls"], row["node"])
            self._trace_counts[key] = self._trace_counts.get(key, 0) + 1
        self.trace += rows
        self._tick_rows += rows
        if self.trace_autosave:
            # after annotation, so a row on disk carries the same decode as
            # the one on screen, and before the ring is trimmed
            self._autosave_write(rows)
        cut = len(self.trace) - TRACE_CAP
        if cut > 0:
            for old in self.trace[:cut]:
                self._trace_counts[(old["cls"], old["node"])] -= 1
            del self.trace[:cut]

    def _follow_heartbeat(self, node: int, data: str) -> None:
        """The device list shows the NMT state the device itself reports.

        A scan and the bench's own NMT commands used to be the only things
        that set it, so a device that started itself into Operational after
        a power cycle stayed "Pre-Operational" in the list until the next
        scan. Every device sends this once a second, so it costs one lookup
        and a push only when the state really changed.
        """
        if data == "00":
            # a boot-up: the heartbeat's COB-ID, one byte 00 — the device has
            # just started, whatever made it
            self._forget_dev_cmds(node, "the device restarted")
            if any(d["node"] == node for d in self.devices):
                # and it may have started as something else — its
                # bootloader, another firmware, another unit: read again
                # once it has settled (_recheck_eds)
                self._eds_recheck[node] = time.monotonic() + EDS_RECHECK_S
        state = HB_STATE.get(data)
        if state is None:
            return
        for dev in self.devices:
            if dev["node"] == node:
                if dev["nmt"] != state:
                    dev["nmt"] = state
                    self._changed()
                return

    async def _tick_once(self) -> None:
        dirty = False
        if self.connected:
            self._drain_frames()
            # also with zero rows: load, rate window and history must
            # decay on an idle bus instead of freezing at the last value.
            # Rows a waiting test step drained are counted here, not there,
            # so who did the draining cannot skew the load figures.
            rows, self._tick_rows = self._tick_rows, []
            self._update_bus_stats(rows)
            self._check_heartbeats()
            self._recheck_eds()
            dirty = True  # stats/load move every tick while draining
        if self.running and self._run_mode == "sim":
            self._run_step()
            dirty = True
        if self.swdl_run:
            self._swdl.step(self)
            dirty = True
        if self._seen_dirty and time.monotonic() - self._seen_flushed_at >= SEEN_FLUSH_S:
            self._flush_seen()
        if dirty:
            # through the same gate as every other push, so a tick and a
            # running case cannot end up writing to one socket at once
            self._changed()

    # -- test runner -------------------------------------------------------
    def _run_step(self) -> None:
        if self.run_idx >= len(self.run_order):
            self.running = False
            return
        tid = self.run_order[self.run_idx]
        fail = tid in data.FAILING_TESTS
        self.results[tid] = "FAIL" if fail else "PASS"
        self.log(f"TEST {tid} {'FAILED' if fail else 'passed'}", "emcy0" if fail else "test")
        if fail and self.stop_on_err:
            self.running = False
            self.log(f"RUN  aborted — stop on error (after {self.run_idx + 1} of {len(self.run_order)})")
            self._push_report(self.run_order[: self.run_idx + 1])
            return
        self.run_idx += 1
        if self.run_idx >= len(self.run_order):
            self.running = False
            self.log("RUN  finished — report created")
            self._push_report(self.run_order)

    def _push_report(self, order: list[str]) -> None:
        """End of a run: write the files, then show the run in the list.

        The list used to be the whole thing — a name that looked like a
        file and a score, with nothing on disk behind it. A run nobody can
        open a week later is not a record of anything.
        """
        cases = [c for c in self._run_cases if c.id in order]
        run = reportlib.RunRecord(
            started=self._run_started or datetime.now().isoformat(timespec="seconds"),
            finished=datetime.now().isoformat(timespec="seconds"),
            user=_bench_user(), workspace=self.workspace_name,
            tool=f"canopen-bench {__version__}", cases=cases)
        name = self._write_report(run)
        if cases:
            # counted over the same records the summary counts, so the two
            # cannot disagree. Counting the run's ids against the verdict
            # each of them left behind could: a case repeated 99 times is
            # 99 entries in `order` sharing one entry in `results`, so the
            # last run decided all 99 — 99/99 next to a summary that said
            # 70 pass, 29 fail
            passed, total = sum(1 for c in cases if c.verdict == reportlib.PASS), len(cases)
            # green once the run has something green to show and nothing
            # red: a skipped case did not fail, so it must not turn the
            # entry red — but a run that only skipped has demonstrated
            # nothing and does not get to look like a pass either. The
            # score counts every run, so "48/50" in green says by itself
            # that two of them did not apply.
            ok = run.verdict == reportlib.PASS
        else:
            # the demo catalog runs through the tick loop and leaves no case
            # records behind (data.TESTS, _run_step), so its score is the
            # one thing there is: a verdict per id
            passed, total = sum(1 for tid in order if self.results.get(tid) == "PASS"), len(order)
            ok = passed == total
        # `file` is what the UI links to, and only a run that really wrote
        # one has it — the demo's example entries name files that were
        # never on any disk, and a link to a 404 is worse than plain text
        self.reports = [{"name": name, "file": name,
                         "score": f"{passed}/{total}", "ok": ok}] + self.reports[:4]

    def _report_count(self) -> int:
        """Runs in the results folder, one summary each — not the few this
        start made, which after a restart are none: a full folder read
        "0 reports". Counted again only when the folder changed."""
        folder = Path(self.paths.get("res") or "")
        try:
            key = (str(folder), folder.stat().st_mtime_ns)
        except OSError:
            return 0
        if self._report_count_cache[0] != key:
            self._report_count_cache = (key, sum(1 for _ in folder.glob(reportlib.SUMMARY_GLOB)))
        return self._report_count_cache[1]

    def _report_stamp(self) -> str:
        """The run's own stamp, so every file it writes shares one — the
        live ones during the run and the final ones after it. A run that
        stamped again at the end would write its reports twice, under two
        names, and leave the half-finished set behind."""
        if not self._run_stamp:
            self._run_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return self._run_stamp

    def _case_file(self, case: reportlib.CaseRecord) -> str:
        """What this case's page is called, decided when it starts.

        A repeated case runs many times and each run is its own file:
        without the number they all carried one name, so every run after
        the first overwrote the one before it and all of the summary's
        rows — the failed ones too — linked to whichever ran last.

        Numbered when the case comes up more than once — by the plan
        (`run_order`) or by what is already recorded, whichever knows.
        The name is needed before the case runs, so the plan is what
        there is to go on then; a file already on disk cannot be renamed
        afterwards without breaking a link somebody may have followed. A
        run that stops early therefore leaves `__001` on a case that
        ended up running once.
        """
        if case.file:
            return case.file
        name = f"{self._report_stamp()}__{case.id}__{_slug(case.name)}"
        recorded = sum(1 for c in self._run_cases if c.id == case.id)
        if max(Counter(self.run_order)[case.id], recorded) > 1:
            self._run_nth[case.id] += 1
            name += f"__{self._run_nth[case.id]:03d}"
        case.file = f"{name}.html"
        return case.file

    def _live_run(self) -> reportlib.RunRecord:
        """The run as it stands, for the summary's header."""
        return reportlib.RunRecord(
            started=self._run_started or "", finished="(running)",
            user=_bench_user(), workspace=self.workspace_name,
            tool=f"canopen-bench {__version__}", cases=list(self._run_cases))

    def _report_write(self, name: str, text: str, mode: str = "w") -> bool:
        """One write into the results folder, or a single complaint.

        A run writes hundreds of times; a folder that cannot be written
        is worth saying once, not once per step.

        ``newline=""``, because what lands here is later addressed by byte:
        the two header rows `_patch_case` writes over, the summary row
        `_live_summary_row` cuts. Both offsets count one byte per line end.
        A text file on Windows writes two (CR LF), which put every row a
        few bytes from where it was counted — the patch never once matched
        there, and every case end wrote its whole page again.
        """
        try:
            folder = self._results_dir()
            folder.mkdir(parents=True, exist_ok=True)
            reportlib.write_stylesheet(folder)
            with (folder / name).open(mode, encoding="utf-8", newline="") as out:
                out.write(text)
        except OSError as exc:
            if not self._report_live_failed:
                self._report_live_failed = True
                self.log(f"RUN  report not written — {exc}", "emcy0")
            return False
        return True

    def _live_case_begin(self, case: reportlib.CaseRecord) -> None:
        """Start this case's page and give it a line in the summary.

        The page is opened with its header and then grows by one row per
        step (`_live_steps`). Appending rather than re-rendering is what
        keeps a long run off the disk: a page of ten thousand steps
        written whole per step is gigabytes of the same document, and an
        endurance run does that all night.
        """
        self._written_steps = 0
        head = reportlib.case_head(case)
        # where the two rows the end of the case writes over begin. Which
        # rows a header carries depends on what the case declares, so this
        # is read off the head that was written, not assumed
        self._patch_at = reportlib.patch_offsets(head)
        if self._report_write(self._case_file(case), head):
            self._live_summary_row(case, replace=False)

    def _live_steps(self, case: reportlib.CaseRecord) -> None:
        """Append the steps that have happened since the last time."""
        new = case.steps[self._written_steps:]
        if not new:
            return
        if self._report_write(self._case_file(case),
                              "".join(reportlib.step_row(s) for s in new), mode="a"):
            self._written_steps = len(case.steps)

    def _live_case_end(self, case: reportlib.CaseRecord) -> None:
        """Close this case off: the rest of its steps, the two header rows
        it can only fill in now, and the tags that end the document.

        The rows are written over the bytes they already occupy — they
        were laid down at a fixed width for exactly this (see
        report.PATCH_LABELS), so nothing behind them has to move. What the
        old tool did with its header, and the reason the end of a case
        costs a few hundred bytes rather than the whole page.

        Every assumption behind that is checked before anything is
        written, and a page that does not look the way this left it gets
        rendered whole instead. It is one write either way; a report with
        a row overwritten at the wrong offset would be worse than either.
        """
        self._live_steps(case)
        if self._patch_case(case):
            self._finalised.add(case.file)
        elif self._report_write(self._case_file(case), reportlib.case_html(case)):
            self._finalised.add(case.file)
        self._live_summary_row(case, replace=True)

    def _patch_case(self, case: reportlib.CaseRecord) -> bool:
        """Overwrite the two header rows and append the closing tags.

        False where anything is not as expected — the offsets are gone,
        the file was written by something else, a row came out a
        different length — and the caller writes the page whole instead.
        """
        rows = reportlib.patch_rows(case)
        if set(self._patch_at) != set(rows):
            return False
        try:
            with (self._results_dir() / case.file).open("r+b") as out:
                for label, offset in self._patch_at.items():
                    row = rows[label].encode("utf-8")
                    out.seek(offset)
                    # what is there has to be this row, and exactly as
                    # long: it opens with the label and closes with the
                    # end of a row after precisely as many bytes
                    was = out.read(len(row))
                    if not (was.startswith(f"<tr><td>{label}</td>".encode())
                            and was.endswith(b"</td></tr>\n")):
                        return False
                    out.seek(offset)
                    out.write(row)
                out.seek(0, 2)
                out.write(reportlib.page_tail().encode("utf-8"))
        except OSError as exc:
            if not self._report_live_failed:
                self._report_live_failed = True
                self.log(f"RUN  report not written — {exc}", "emcy0")
            return False
        return True

    def _live_summary_row(self, case: reportlib.CaseRecord, replace: bool) -> None:
        """The case's line in the summary: appended when it starts, and
        rewritten in place when it ends.

        In place, because the running case is always the last line in the
        file: seek to where it began, cut, write the finished one. That
        keeps the summary append-only too — rewriting it per case would
        put an endurance run's whole index on the disk once per case.
        """
        row = reportlib.summary_row(case).encode("utf-8")
        # bytes, not text: `tell` on a text file is a cookie rather than an
        # offset, and `truncate` is about the stream underneath it
        try:
            path = self._results_dir() / f"{self._report_stamp()}__summary.html"
            with path.open("r+b") as out:
                if replace:
                    out.seek(self._summary_tail)
                    out.truncate()
                else:
                    out.seek(0, 2)                 # after the last line
                    self._summary_tail = out.tell()
                out.write(row)
        except OSError as exc:
            if not self._report_live_failed:
                self._report_live_failed = True
                self.log(f"RUN  report not written — {exc}", "emcy0")

    def _write_report(self, run: reportlib.RunRecord) -> str:
        """One file per case, one summary, one JSON beside it. Returns the
        summary's file name — that is what the UI links to.

        The pages were written as the run went, a row per step, and each
        was closed off at the end of its case. What is left here is the
        summary — whose header carries the run's own result — the JSON
        beside it, and any page that never got an ending because the run
        did not get that far."""
        stamp = self._report_stamp()
        folder = Path(self.paths.get("res") or (self.db.path.parent / "results"))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            reportlib.write_stylesheet(folder)
            # a page the run already closed off stays as it is — the run
            # wrote it once, at the end of that case, and writing every
            # page again here would be a second full copy of a long run.
            # newline="" like the live writes (_report_write): one file, one
            # kind of line end, whichever of the two wrote it last
            for case in run.cases:
                if case.file not in self._finalised:
                    (folder / self._case_file(case)).write_text(
                        reportlib.case_html(case), encoding="utf-8", newline="")
            summary = f"{stamp}__summary.html"
            (folder / summary).write_text(reportlib.summary_html(run),
                                          encoding="utf-8", newline="")
            (folder / f"{stamp}__summary.json").write_text(
                reportlib.summary_json(run), encoding="utf-8", newline="")
        except OSError as exc:
            # never let a full disk or a bad path swallow the run itself —
            # the verdicts are already in the log and on screen
            self.log(f"RUN  report not written — {exc}", "emcy0")
            return f"{stamp}__summary.html"
        self.log(f"RUN  report {summary} ({len(run.cases)} case(s)) in {folder}")
        # the Result filter is a window over this folder, and the run that
        # just wrote into it is the one its reader cares about most. Folded
        # again rather than left as it was: a case that went red in this
        # run would otherwise stay out of "failed · 1 d" until somebody
        # picked the window a second time
        if self.test_history:
            self.test_history = self._fold_history(self.test_history["window"]) \
                or self.test_history
        return summary

    def _results_dir(self) -> Path:
        return Path(self.paths.get("res") or (self.db.path.parent / "results"))

    def act_tests_history(self, p: dict) -> None:
        """What the results folder says about each case over a window, for
        the test list's Result filter.

        On request rather than in every snapshot: it reads the whole
        results folder, and a page that is not filtering by result has no
        use for it. Same reason the overview is a button.

        The window is the whole fold — variant is a filter beside this one
        in the same toolbar, so a run on another device still counts here
        and `Variant:` is what narrows it. Which is the honest split: this
        says what happened, that says which cases are meant.
        """
        history = self._fold_history(str(p.get("window") or "7"))
        if history is None:
            return
        self.test_history = history
        window = history["window"]
        verdicts = history["verdicts"]
        red = sum(1 for v in verdicts.values() if v in (reportlib.FAIL, reportlib.ERROR))
        span = "last run" if window == "run" else f"last {window} day(s)"
        self.log(f"RUN  {span}: {history['runs']} run(s), {len(verdicts)} case(s), "
                 f"{red} still red")

    def _fold_history(self, window: str) -> dict | None:
        """One of the Result filter's windows, or None where the folder
        could not be read.

        ``"run"`` is the last run that *finished*, read from the folder
        like the day windows are — not this session's verdicts. Those are
        cleared the moment a run starts, so a filter standing on them
        emptied the list at the press of Start and let the rows back in
        one at a time as they failed again: the one moment the list has a
        job to do is the one moment it stopped doing it. Out of the
        folder it holds still while the run goes, and the report the run
        writes at the end is what moves it on.
        """
        window = window if window == "run" else str(max(1, min(90, int(window or 7))))
        folder = self._results_dir()
        try:
            runs = reportlib.load_runs(
                folder, reportlib.EVERY_DAY if window == "run" else int(window))
        except OSError as exc:
            self.log(f"RUN  results in {folder} could not be read — {exc}", "emcy0")
            return None
        if window == "run":
            runs = reportlib.newest_run(runs)
        return {"window": window, "runs": len(runs),
                "verdicts": reportlib.last_verdicts(runs),
                # the other side of the same window, for "not run · 30 d":
                # which cases these runs executed at all. A SKIP is not a
                # run, and the newest verdict may be one over an earlier
                # PASS — so a list of its own, not read off the verdicts
                "ran": sorted(reportlib.executed_ids(runs))}

    def act_report_overview(self, p: dict) -> None:
        """Fold the last so many days of runs into one page per hardware
        variant. Written on request rather than after every run: it reads
        the whole results folder, and most runs are one more data point in
        a picture nobody is looking at right now.
        """
        days = max(1, min(90, int(p.get("days") or 7)))
        folder = self._results_dir()
        try:
            runs = reportlib.load_runs(folder, days)
            variants = reportlib.collect_overview(runs)
            reportlib.write_stylesheet(folder)
            generated = datetime.now().isoformat(timespec="seconds")
            (folder / reportlib.OVERVIEW).write_text(
                reportlib.overview_html(variants, days, generated), encoding="utf-8")
        except OSError as exc:
            self.log(f"RUN  overview not written — {exc}", "emcy0")
            return
        self.overview = {"name": reportlib.OVERVIEW, "days": days, "runs": len(runs),
                         "variants": [{"key": v.key, "runs": v.runs,
                                       "passed": v.passed, "of": v.executions,
                                       "verdict": v.verdict} for v in variants]}
        what = (f"{len(runs)} run(s), {len(variants)} variant(s)" if runs
                else f"no runs in the last {days} day(s)")
        self.log(f"RUN  overview {reportlib.OVERVIEW} — {what} in {folder}")

    # ------------------------------------------------------------------
    # actions (dispatched from the API layer)
    def _label_step(self, key: str, val, regs: dict | None = None,
                    builtins: dict | None = None) -> str:
        """Progress text for one step — plugin step types label themselves.

        Object steps get the EDS name of what they touch appended. A line
        reading "write 0x1F51:0x02 = 2" is a line somebody has to go and
        look up before they can say whether the run did the right thing;
        the name is already in the registry, so it belongs in the report.

        With the registers to hand, a write whose value is a register or a
        builtin also shows what that came out as: "= R12 = 0x00007211".
        Otherwise the number that went on the wire appears nowhere on the
        step line, and a run a week old cannot say what it wrote.

        A raw frame gets its payload for the same reason, and always: the
        label is a COB-ID and nothing else, so without the bytes the step
        line says a frame went out and never which one.
        """
        ext = self._step_types.get(key)
        if ext:
            return ext.label(val)
        text = _step_text(key, val)
        if key == "can_send" and regs is not None and isinstance(val, dict):
            data = _frame_bytes(val, regs, builtins or {})
            if data:
                text += f" = {_frame_text(data)}"
        if key == "swdl" and isinstance(val, dict) and str(val["file"]).startswith("$"):
            text += f" = {_input_file(val['file'], builtins or {}) or '?'}"
        if key == "loop" and regs is not None:
            # a count the case worked out is a register in the file, and
            # "LoopBegin R11" says nothing about how long this run turned
            count = val.get("n") if isinstance(val, dict) else val
            if isinstance(count, str):
                text += f" = {_resolve(count, regs, builtins or {})}"
        if key == "wait" and regs is not None and isinstance(val, dict) \
                and isinstance(val.get("ms"), str):
            # the same for a wait: "wait R0 ms" does not say how long this
            # run held still, and that is the number to hold against the
            # delay the case read from the device
            text = f"wait {val['ms']} = {_resolve(val['ms'], regs, builtins or {})} ms"
        if key == "sdo_write" and regs is not None and isinstance(val, dict) \
                and "text" not in val:
            actual = _write_value(val, regs, builtins or {})
            # only when it says something the value in the line does not —
            # a literal is already there, in whatever width it was written
            if _as_int(actual) != _as_int(val["value"]):
                text += f" = {actual}"
        if key in ("sdo_read", "sdo_write", "adjust") and isinstance(val, dict):
            idx, sub = _hexstr(val["index"]), _subhex(val["sub"])
            # the firmware's own name wins where a plugin can give one: the
            # case was written against the headers, and its author is who
            # this line is for. The EDS name stands in when none can be
            name = self._label(idx, sub, self._object_label(idx, sub),
                               self._owner(self._step_node(val, regs, builtins)))
            if name:
                text += f"  ({name})"
        return text

    def _step_node(self, val: dict, regs: dict | None, builtins: dict | None) -> int | None:
        """The node a step is about, as far as a progress line can tell:
        the one it names itself, else the case's device, else None — the
        selected one.

        A step's own ``node:`` may be a register the case has not filled
        yet, or ``$node`` with nothing to resolve it against. That is for
        the run to report when it gets there; the line before it only
        wants to know whose names to use, and goes on without one.
        """
        if "node" in val:
            try:
                return _resolve(val["node"], regs or {}, builtins or {})
            except (ValueError, KeyError, TypeError):
                pass
        return builtins.get("node") if builtins else None

    # -- whose knowledge answers for a device ------------------------------
    def symbols_for(self, plugin: str) -> SymbolTables:
        """The symbol tables as one plugin's own headers read them.

        What a plugin's own code should ask — its actions, device panels and
        MCP tools — instead of ``bench.symbols``. Those are every plugin's
        headers merged, so two device families that both have an
        ``eObjIdx`` with other values make the name ambiguous there, for
        both of them; here each reads its own, and what the other family
        defines is visible only where it does not contradict (see
        ``SymbolTables.scoped``). A plugin with no headers, and a bench with
        only one plugin's, get the merged tables back.
        """
        return self.symbols.scoped(plugin)

    def _owner(self, node: int | None = None) -> str:
        """The plugin a device belongs to — the one whose ``seed_eds()``
        names the EDS file assigned to it — or "" when none does.

        "" does not mean nobody knows: it means every plugin, which is what
        the bench did before a device had an owner, and still does for one
        whose EDS no plugin seeded (a file somebody uploaded, the generic
        base). With no node it is the selected device that is asked about,
        which is what the object table and a report line are written for.
        """
        if node is None:
            sel = self.sel_devices
            dev = sel[0] if sel else None
        else:
            dev = next((d for d in self.devices if d["node"] == node), None)
        eds = dev["eds"] if dev is not None else ""
        return "" if eds in ("", "—") else self._eds_owner.get(eds, "")

    def _case_family(self, file: str) -> str:
        """The device family a test case is for: the plugin that ships the
        file, where that plugin is a family. "" for a case of one's own and
        for one a plugin without devices ships — those are for every device."""
        owner = self._tc_owner.get(Path(file).name, "")
        return owner if owner in self._eds_owner.values() else ""

    def _selected_families(self) -> list[str] | None:
        """The families the selected devices belong to, for the test list to
        follow — or None where it has nothing to follow: no device selected,
        or one among them that no family owns, which every case may be for."""
        owners = {self._owner(d["node"]) for d in self.sel_devices}
        return sorted(owners) if owners and "" not in owners else None

    def _plugins_for(self, owner: str) -> list:
        """The plugins that may speak about one owner's devices: the owner
        and every plugin that is not a family of its own, in plugin order.

        A plugin that seeds no EDS has no devices to call its own, so what
        it knows is about all of them. A family's knowledge is about its own
        devices only: its addresses and its names mean something else on
        another family's, and answering from them is how a lamp comes to be
        called after a motor. Owner "" is every plugin, as before.
        """
        if not owner:
            return list(self.plugins)
        return [p for p in self.plugins
                if p.name == owner or p.name not in self._family_plugins]

    def _symbols_of(self, owner: str) -> SymbolTables:
        """The tables a device of this owner is read with: its plugin's view
        of them (``symbols_for``), the merged ones for no owner."""
        return self.symbols.scoped(owner) if owner else self.symbols

    def _merged_for(self, owner: str) -> tuple[dict, dict, dict]:
        """(fields, units, EMCY texts) as the plugins that may speak for one
        owner's devices gave them — later over earlier, like the merged
        dicts, with the CiA-301 texts underneath. Built once per owner: the
        object table asks per row per tick."""
        hit = self._owner_cache.get(owner)
        if hit is None:
            fields: dict[str, list[Field]] = {}
            units: dict[str, Quantity] = {}
            codes = dict(data.EMCY_CODES)
            for p in self._plugins_for(owner):
                fields.update(self._plugin_fields.get(p.name, {}))
                units.update(self._plugin_units.get(p.name, {}))
                codes.update(self._plugin_emcy.get(p.name, {}))
            hit = self._owner_cache[owner] = (fields, units, codes)
        return hit

    def _fields_for(self, key: str, owner: str) -> list[Field]:
        """How the object at ``key`` ("0x2007:09") is read symbolically on a
        device of this owner. No owner: the merged answer of every plugin."""
        return (self._merged_for(owner)[0] if owner else self._object_fields).get(key, [])

    def _unit_for(self, key: str, owner: str) -> Quantity | None:
        """What the object at ``key`` means physically on a device of this
        owner, or None."""
        return (self._merged_for(owner)[1] if owner else self._object_units).get(key)

    def _emcy_codes_for(self, owner: str) -> dict[int, str]:
        """The EMCY texts a device of this owner is explained with: CiA 301,
        and over it what the plugins that may speak for it say."""
        return self._merged_for(owner)[2] if owner else self._emcy_codes

    def _symbols_for_file(self, name: str, flow: bool = False) -> SymbolTables:
        """The tables a test case or flow file is read against: the headers
        of the plugin that ships a file of that name, the merged ones for a
        file nobody ships.

        A case a plugin ships was written against that plugin's headers and
        has to keep loading when another family defines the same names. One
        nobody ships — somebody's own, in the TestCases folder — belongs to
        no family, sees every origin, and needs ``$<origin>:NAME`` where two
        of them disagree. By file name, since that is all the catalog and
        the flow folder know about where a file came from.
        """
        owners = self._flow_owner if flow else self._tc_owner
        return self._symbols_of(owners.get(Path(name).name, ""))

    def _symbol_label(self, idx: str, sub: str, owner: str = "") -> str:
        """What a plugin's headers call this object, or "" — first answer
        wins, and a plugin that raises is one that does not get to stop a
        run over a label.

        Only the plugins that may speak for the device's owner are asked
        (``_plugins_for``), each with the tables as its own headers read
        them: another family's name for the same address is a name for
        something else.

        Memoised, because the answer depends on the loaded symbol tables
        and on nothing else: the trace asks it per frame, and the object
        table per row per tick. ``act_symbols_reload`` empties the memo,
        which is the only thing that can change an answer.
        """
        hit = self._sym_labels.get((owner, idx, sub))
        if hit is not None:
            return hit
        found = ""
        for plugin in self._plugins_for(owner):
            try:
                name = plugin.describe_object(idx, sub, self.symbols_for(plugin.name))
            except Exception:
                continue
            if name:
                found = name
                break
        self._sym_labels[(owner, idx, sub)] = found
        return found

    def _label(self, idx: str, sub: str, eds_name: str = "", owner: str = "") -> str:
        """What to call this object, wherever it is shown.

        The firmware's own name wins where a plugin can give one, and the
        EDS's stands in when none can. Object dictionaries are historical
        documents — a name in one was right when it was written and has
        been carried forward ever since — while the headers the firmware
        is built from are what its authors actually call the thing today.

        One rule, in the report line, the object table, the favourites,
        the signal plot and the trace alike. It used to hold in the
        report only, so the same object answered to two names on one
        screen depending on which box you were looking at.

        ``owner`` is whose device it is shown for (``_owner``): the name is
        the owner's, not that of the first plugin that has one.
        """
        return self._symbol_label(idx, sub, owner) or eds_name

    def _value_note(self, idx: str, sub: str, value: object, like: object = None,
                    node: int | None = None) -> str:
        """A value as the report should show it: what came back, and what
        it means where the device's own headers say so — those of the
        family ``node`` belongs to, not another one's on the same bench."""
        key = f"{idx}:{sub}"
        owner = self._owner(node)
        fields = self._fields_for(key, owner)
        number = _as_int(value)
        if fields and number is not None:
            meaning = describe(number, fields, self._symbols_of(owner))
            if meaning:
                return f"{value} — {meaning}"
        # "160 — 16.0 cN". A report is read by somebody who wants to know
        # what the machine did, and 160 is the number the bus carried
        # rather than the quantity anybody set
        quantity = self._unit_for(key, owner)
        if quantity is not None and number is not None:
            info = self._sel_info(idx, sub)
            reading = quantity.with_unit(f"0x{number:X}", info.signed_bits if info else 0)
            if reading:
                return f"{_in_base_of(value, like)} — {reading}"
        # an object the EDS calls a string is one somebody wants to read,
        # not decode: 0x0000003332315F4F4D4544 is "DEMO_123" written back
        # to front, and nobody recognises their device name in that
        info = self._sel_info(idx, sub)
        if info is not None and info.is_text:
            text = _string_text(value)
            if text is not None:
                return f'"{text}"'
        return _in_base_of(value, like)

    def dispatch(self, action: str, p: dict[str, Any]) -> None:
        fn = self._plugin_actions.get(action)  # namespaced "<plugin>.<name>"
        if fn is None:
            fn = getattr(self, "act_" + action, None)
        if fn is None:
            raise ValueError(f"unknown action: {action}")
        fn(p)
        self._changed()

    # -- connection / devices --------------------------------------------
    def act_connect_toggle(self, p: dict) -> None:
        self._reconnect_gen += 1
        self._reconnect_streak = 0
        if self.connected:
            self._stop_cyclic()
            self.connected = False
            self.bus.disconnect()
            self.devices = []
            self.bus_load = 0.0
            # one segment per connected session: nothing arrives while
            # offline, so an open file would only blur where the gap is
            self._autosave_close("bus disconnected")
            self.log("BUS  disconnected")
            return
        self._connect()

    def _connect(self) -> bool:
        """Open the selected adapter; False, and said so, where it fails."""
        self._capture_loop()
        try:
            self.bus.connect(self.adapter, int(self.bitrate), self.channel_for(self.adapter))
        except Exception as exc:  # driver missing, adapter unplugged, channel busy
            self.log(f"BUS  connect failed — {exc}", "emcy0")
            return False
        self._connected_at = time.monotonic()
        self.bus_load = 0.0
        self.err_frames = 0
        self._load_win.clear()
        self._cob_stats = {}
        self._rate_win.clear()
        self._load_hist.clear()
        self._stats_t0 = 0.0
        self._reset_stats_providers()
        self.connected = True
        self._reset_hb_monitor()
        # the channel is in the line because opening the wrong one does not
        # fail: it delivers silence, and a bus that is simply quiet looks
        # exactly the same. Named here, it is one glance instead of an
        # afternoon.
        opened = getattr(self.bus, "channel", None)
        on_device = getattr(self.bus, "serial", None)
        self.log(f"BUS  connected — {self._adapter_info()['full']} @ {self.bitrate} kbit/s"
                 + (f" · port {opened + 1}" if isinstance(opened, int) and on_device
                    else f" · channel {opened}" if opened is not None else "")
                 + (f" · SN {on_device}" if on_device else ""))
        # machine-control startup validation: the tool starts offline, so
        # "validate on start" (A-05) fires on connect
        if self.mc["enabled"] and self.mc.get("scanStart"):
            self.act_mc_verify({})
        return True

    def spawn(self, coro) -> None:
        """Run a coroutine alongside the bench, keeping a reference to it.

        Public because a plugin has no other way to do something *later*.
        An action is dispatched on the event loop and the browser waits for
        it to return, so anything that has to wait for the device — read a
        value again once it has finished moving — cannot sleep in there
        without stopping the whole bench for that long. Its own
        ``ensure_future`` would be collected mid-flight; this holds the
        reference until the coroutine is done.

        A state push follows, so whatever it changed is on screen when it
        finishes rather than at the next tick. The core's own tasks push as
        they go and this one more costs nothing (``_changed`` keeps at most
        one push in flight); a plugin's would otherwise have to reach for a
        private method to be seen at all.
        """
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(finished) -> None:
            self._tasks.discard(finished)
            self._changed()
        task.add_done_callback(done)

    def _production_running(self) -> bool:
        """A production procedure owns the bus while it runs: a scan, a
        verify or a test run beside it would pull its board away mid-download."""
        return bool(self.teach and self.teach.get("file"))

    def act_scan(self, p: dict) -> None:
        if not self.connected or self.scan_busy:
            return
        if self._production_running():
            self.log("SCAN not started — a production procedure is running", "emcy0")
            return
        self.spawn(self._scan_async())

    def _ensure_demo_eds_available(self) -> None:
        """Demo mode needs at least one enabled EDS with a real, loadable
        file to ever find a device. The one-shot first-run seed
        (Db.is_first_run, see _seed_demo_eds) only fires when the whole
        workspace directory didn't exist yet — it misses the case where
        that directory survives but its database was reset (e.g. the .db
        file was deleted by hand and the app restarted), leaving a demo
        scan permanently empty. Self-heal here instead, right before a
        scan actually needs the registry to have something in it.
        """
        if self.adapter != "demo":
            return
        # devices_only: the shipped CiA 301 base is enabled and loads, but a
        # demo scan cannot find anything with it — it describes no device
        if any(e["enabled"] and self._ods.load(e["file"]) is not None
               for e in self.db.eds_list(devices_only=True)):
            return
        if any(e["file"] == "DemoDevice.eds" for e in self.db.eds_list()):
            return  # already registered (disabled) — an explicit choice, not ours to override
        self._seed_demo_eds()

    async def _scan_async(self) -> None:
        """The full scan flow (A-02); also the first step of scan & verify."""
        self.scan_busy = True
        self._ensure_demo_eds_available()
        node_from, node_to = self.scan_range
        self.log(f"SCAN node-id {node_from}…{node_to}")
        bus = self.bus
        eds_by_ident = self._eds_by_identity()
        for ident, files in self._eds_conflicts().items():
            winner = eds_by_ident[ident]["file"]
            self.log(f"EDS  identity conflict {ident}: {', '.join(files)} — newest file wins ({winner})")

        states = self._eds_states()

        def probe() -> list[tuple]:
            """All bus traffic — probe, identity and variant reads — off the
            event loop: on real hardware this holds settle waits and SDO
            timeouts that would otherwise stall WebSocket, trace and UI."""
            results = []
            for f in bus.scan(node_from, node_to):
                entry = self._eds_for(f.node, f.identity, eds_by_ident, states)
                variant = self._read_variant(f.node, entry) if entry else ""
                results.append((f, entry, variant))
            return results

        try:
            if bus.simulated:
                await asyncio.sleep(SCAN_DELAY_S)
            results = await asyncio.to_thread(probe)
            self._apply_scan(bus, results)
        except Exception as exc:
            self.log(f"SCAN failed — {exc}", "emcy0")
        finally:
            self.scan_busy = False
            self._changed()

    def _apply_scan(self, bus: BusInterface, results: list[tuple]) -> None:
        """The devices found, each keeping its tick. After a lost bus the list
        is empty, so the ticks come from before the loss: a download that sent
        the devices into their bootloader could push the adapter past its error
        warning limit, and the page then ended with no device and a grey Start
        button. A device ticked then is ticked again where the same serial
        number answers on its node."""
        prev = {d["node"]: d for d in self.devices}
        lost, self._sel_before_loss = self._sel_before_loss, {}
        devices: list[dict] = []
        for f, entry, variant in results:
            sel = prev[f.node]["sel"] if f.node in prev else f.node in lost and lost[f.node] == f.sn
            devices.append({"node": f.node, "name": f.name, "nmt": f.nmt,
                            "sel": sel,
                            "cmds": prev.get(f.node, {}).get("cmds", {}),
                            "fw": f.fw, "sn": f.sn, "variant": variant,
                            "ident": f.identity,
                            "eds": entry["file"] if entry else "—"})
            if entry:
                self.log(f"SCAN identity 0x1018 node {f.node:02d} → {f.identity} ⇒ {entry['file']}", "sdo")
            else:
                self.log(f"SCAN identity 0x1018 node {f.node:02d} → {f.identity} — no active EDS match", "sdo")
        self.devices = devices
        # selection survives a scan by node-id, but the device sitting at
        # that node may be a different unit than before — so the object
        # table is rebuilt from whoever is there now, quietly: the scan
        # says enough already
        self._load_obj_vals(announce=False)
        if not results and self.adapter == "demo":
            self.log("SCAN demo mode found nothing — upload and enable at least one real EDS file first", "emcy0")
        elif not results and bus.bus_state() in ("passive", "error"):
            self.log("SCAN 0 found — bus errors detected, check bitrate/wiring", "emcy0")
        else:
            self.log(f"SCAN done — {len(results)} devices found, EDS auto-assigned")

    def _update_bus_stats(self, rows: list[dict]) -> None:
        """Rolling bus-load estimate from the traced frames (~47 framing bits
        plus payload per standard frame) over the last ~5 s, a cumulative
        error-frame counter, and the per-COB statistics behind the trace
        Stats view. Called every tick while draining — also with zero rows,
        so load and history decay on an idle bus. A paused trace does not
        stop any of it: the pause holds the view, the record underneath
        goes on being written and measured."""
        bits = 0
        tick_counts: dict[str, int] = {}
        for r in rows:
            try:
                dlc = int(r["len"])
            except (TypeError, ValueError):
                dlc = 8
            bits += 47 + 8 * dlc
            if r["flag"] == "red":
                self.err_frames += 1
            st = self._cob_stats.get(r["cob"])
            if st is None:
                st = self._cob_stats[r["cob"]] = {"n": 0, "dec": "", "cls": r["cls"]}
            st["n"] += 1
            st["dec"] = r["dec"]  # latest label (HB labels carry the NMT state)
            tick_counts[r["cob"]] = tick_counts.get(r["cob"], 0) + 1
        now = time.monotonic()
        if not self._stats_t0:
            self._stats_t0 = now
        self._load_win.append((now, bits))
        self._rate_win.append((now, tick_counts))
        while self._load_win and now - self._load_win[0][0] > 5.0:
            self._load_win.popleft()
        while self._rate_win and now - self._rate_win[0][0] > 5.0:
            self._rate_win.popleft()
        span = now - self._load_win[0][0] if len(self._load_win) > 1 else TICK_S
        try:
            bitrate = int(self.bitrate) * 1000
        except (TypeError, ValueError):
            bitrate = 500_000
        total = sum(b for _, b in self._load_win)
        self.bus_load = min(100.0, 100.0 * total / (max(span, TICK_S) * bitrate))
        self._load_hist.append(round(self.bus_load, 2))

    def _reset_hb_monitor(self) -> None:
        """(Re)anchor the heartbeat-loss grace window and drop stale
        alerts — called whenever the monitored device set or the
        connection changes (connect, adopt, MC activation), so a fresh
        start never inherits alerts from a different configuration."""
        self._hb_monitor_since = time.monotonic()
        self._hb_lost.clear()

    def _check_heartbeats(self) -> None:
        """Heartbeat-loss monitoring — deliberately Machine Control only:
        the generic Devices box never flags this on its own. Only nodes in
        the adopted expected state's assignments are watched, and only
        while MC is active; a device outside that responsibility going
        quiet is not this tool's business. A grace window after (re)start
        avoids flagging a node before its first heartbeat had a chance to
        arrive. Freezes while the trace is paused, like the other
        tick-driven bus health metrics (nothing is being drained then)."""
        if not (self.mc["enabled"] and self.mc_ref and self.connected):
            if self._hb_lost:
                self._hb_lost.clear()
            return
        monitored = {int(n) for n in (self.mc_ref.get("assignments") or {})}
        if not monitored:
            return
        timeout = max(0.5, self.mc.get("hbTimeoutMs", 3000) / 1000)
        now = time.monotonic()
        grace = now - self._hb_monitor_since < timeout
        stale = set()
        for node in monitored:
            last = self._hb_seen.get(node)
            if last is None:
                if not grace:
                    stale.add(node)
            elif now - last > timeout:
                stale.add(node)
        for node in sorted(stale - self._hb_lost):
            self.log(f"MC   node {node:02d} — heartbeat lost (no HB for >{timeout:g}s)", "emcy0")
        for node in sorted(self._hb_lost - stale):
            self.log(f"MC   node {node:02d} — heartbeat resumed")
        self._hb_lost = stale

    def _plot_sample(self, idx: int, sub: int, value) -> None:
        """Record a decoded numeric value for the signal plot, if that
        object is currently selected. Called from the SDO/PDO annotators
        that already decode a value — the plot needs no bus access of its
        own, it just taps values the trace already computes."""
        key = f"0x{idx:04X}:{sub:02X}"
        if key not in self._plot_keys:
            return
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        self.plot_series.setdefault(key, deque(maxlen=PLOT_POINTS)).append((time.monotonic(), v))

    def _bus_sample(self, node, idx: int, sub: int, value: int, width: int) -> None:
        """Remember a value the bus just carried, for whoever shows it.

        The same tap the signal plot uses, and for the same reason: the
        trace already decodes every SDO answer and unpacks every mapped
        PDO signal, so a panel showing one of those objects can have the
        value for nothing. A test case reading a register next door, a
        device publishing its TPDO — the box follows without a single
        frame of its own. Which is the only kind of "live" a bench should
        offer, since the other kind is polling.

        Kept apart from ``obj_vals`` on purpose. That one holds what was
        read *and* what the operator has typed but not yet written; a
        value arriving from the bus must never overwrite the second.
        """
        if node is None:
            return
        at = (self._identity(int(node)), f"0x{idx:04X}:{sub:02X}")
        self.seen_vals[at] = (f"0x{value:0{max(2, width * 2)}X}", time.monotonic())
        self._seen_dirty.add(at)

    # -- trace interpretation ---------------------------------------------
    _EXPEDITED_LEN = {0x4F: 1, 0x4B: 2, 0x47: 3, 0x43: 4,   # upload response
                      0x2F: 1, 0x2B: 2, 0x27: 3, 0x23: 4}   # download request

    def _annotate_sdo(self, row: dict, live: bool = True) -> None:
        """Interpret SDO frames for the trace: `obj` = index:sub plus the
        object name from the EDS assigned to that node, `val` = expedited
        payload in decimal (or the abort code). `live=False` (imported/
        replayed rows) skips feeding the signal plot — those samples
        aren't "now", and would otherwise inject stale points into it."""
        try:
            cob = int(row["cob"], 16)
            data = bytes.fromhex(row["data"].replace(" ", ""))
        except ValueError:
            return
        if (cob & 0x780) not in (0x580, 0x600) or len(data) < 4:
            return
        cmd, idx, sub = data[0], data[1] | (data[2] << 8), data[3]
        obj = f"0x{idx:04X}:{sub:02X}"
        node = cob & 0x7F
        info = self._object_info(node, f"0x{idx:04X}", f"{sub:02X}")
        name = self._label(f"0x{idx:04X}", f"{sub:02X}", info.name if info else "",
                           self._owner(node))
        if name:
            obj += f" {name}"
        row["obj"] = obj
        if cmd == 0x80 and len(data) >= 8:
            # said in words as well as in hex: an abort is the device
            # explaining itself, and 0x05040000 explains nothing until
            # somebody has the standard open. "Timed out" and "no such
            # object" are the two that look alike as numbers and mean
            # completely different things about the bench in front of you
            abort = int.from_bytes(data[4:8], "little")
            text = ABORT_CODES.get(abort, "")
            row["val"] = f"abort 0x{abort:08X}" + (f" {text}" if text else "")
        elif (n := self._EXPEDITED_LEN.get(cmd)) and len(data) >= 4 + n:
            value = int.from_bytes(data[4:4 + n], "little")
            # what a word means as a number is what the EDS declares it to
            # be, here as everywhere else: -1 rather than 65535. The plot
            # follows, or a signed signal jumps the height of its range
            # every time it crosses zero
            shown = info.signed(value, n * 8) if info is not None else value
            row["val"] = str(shown)
            if live:
                self._plot_sample(idx, sub, shown)
                # not a text object: an expedited frame carries the first
                # four bytes of a device name, and "DemoDevice" would come
                # back as 68 — the first letter read as a number. The
                # rest arrives in segments this decoder does not follow,
                # so there is nothing here worth remembering for one.
                if info is None or info.width:
                    self._bus_sample(node, idx, sub, value, n)

    # predefined connection set: PDO function code -> mapping object
    _PDO_MAPPING_INDEX = {0x180: 0x1A00, 0x280: 0x1A01, 0x380: 0x1A02, 0x480: 0x1A03,
                          0x200: 0x1600, 0x300: 0x1601, 0x400: 0x1602, 0x500: 0x1603}

    def _annotate_pdo(self, row: dict, live: bool = True) -> None:
        """Decode PDO payloads into named signals via the default mapping
        (0x1600-/0x1A00-series) in the EDS assigned to that node: `obj` =
        "name=value" pairs (single-signal PDOs use the SDO column style).
        Signals are unpacked LSB-first from the little-endian payload;
        INTEGER types are sign-extended. `live=False`: see `_annotate_sdo`.
        Assumes the predefined connection set (function code -> PDO
        number) and the EDS *default* mapping —
        a live remapped device may pack differently; reading the actual
        mapping from the device is commissioning territory."""
        if row["cls"] != "PDO" or row["node"] is None:
            return
        try:
            cob = int(row["cob"], 16)
            payload = bytes.fromhex(row["data"].replace(" ", ""))
        except ValueError:
            return
        mapping_index = self._PDO_MAPPING_INDEX.get(cob & 0x780)
        if mapping_index is None:
            return
        eds = next((d["eds"] for d in self.devices if d["node"] == row["node"]), "")
        if not eds or eds == "—":
            return
        od = self._ods.load(eds)
        if od is None:
            return
        owner = self._eds_owner.get(eds, "")
        entries = pdo_mapping(od, mapping_index)
        raw = int.from_bytes(payload, "little")
        pos = 0
        decoded: list[tuple[str, int, int, int]] = []  # (name, idx, sub, value)
        for idx, sub, bits in entries:
            if bits <= 0 or pos + bits > len(payload) * 8:
                break
            val = (raw >> pos) & ((1 << bits) - 1)
            pos += bits
            var = find_var(od, idx, sub)
            info = info_of(var) if var is not None else None
            # sign-extended at the *mapped* width, not the declared one: a
            # mapping may carry fewer bits of an object than it has
            if info is not None:
                val = info.signed(val, bits)
            name = self._label(f"0x{idx:04X}", f"{sub:02X}", info.name if info else "", owner) \
                or f"0x{idx:04X}:{sub:02X}"
            decoded.append((name, idx, sub, val))
            if live:
                self._plot_sample(idx, sub, val)
                self._bus_sample(row["node"], idx, sub,
                                 val & ((1 << bits) - 1), -(-bits // 8))
        if not decoded:
            return
        if len(decoded) == 1:
            name, idx, sub, val = decoded[0]
            row["obj"] = f"0x{idx:04X}:{sub:02X} {name}"
            row["val"] = str(val)
        else:
            row["obj"] = " · ".join(f"{name}={val}" for name, _, _, val in decoded)

    def _emcy_text(self, code: int, owner: str = "") -> str:
        """Resolve an EMCY error code against the code table of the device's
        owner (``_emcy_codes_for``): exact match, then the 0xXX00 class,
        then the 0xX000 group."""
        codes = self._emcy_codes_for(owner)
        for key in (code, code & 0xFF00, code & 0xF000):
            if key in codes:
                return codes[key]
        return "Unknown error code"

    def _mec_text(self, mec: int, owner: str = "") -> str:
        """What the device calls this manufacturer error code, or "".

        The five manufacturer bytes of an EMCY are the device's own, and
        the standard says nothing about what is in them — so the frame is
        read here and named there, the same split as an object's address
        and its name (``describe_object``). Only the plugins that may speak
        for the device's owner are asked: a code is a number in one
        family's table and means something else in the next one's.
        Memoised per owner and code: a device raising the same error twice
        a second would otherwise walk every plugin's table per frame.
        """
        hit = self._mec_texts.get((owner, mec))
        if hit is not None:
            return hit
        found = ""
        for plugin in self._plugins_for(owner):
            try:
                name = plugin.emcy_mec_text(mec)
            except Exception:
                continue
            if name:
                found = name
                break
        self._mec_texts[(owner, mec)] = found
        return found

    def _annotate_emcy(self, row: dict, live: bool = True) -> None:
        """Interpret EMCY frames for the trace: `obj` = error code with its
        CiA-301 (or plugin-supplied vendor) text, `val` = error-register
        bits — and mirror the event into the state log, which drives the
        EMCY badge. Frame layout (CiA 301): error code u16 LE, error
        register u8, 5 bytes manufacturer-specific. `live=False` (imported/
        replayed rows) skips the state-log mirror — a historical EMCY
        isn't a fresh alarm and shouldn't move the "since connect" badge."""
        if row["cls"] != "EMCY":
            return
        try:
            payload = bytes.fromhex(row["data"].replace(" ", ""))
        except ValueError:
            return
        if len(payload) < 3:
            return
        code = payload[0] | (payload[1] << 8)
        # whose texts: the sender's, where the row says who that is
        sender = row.get("node")
        owner = self._owner(sender) if sender is not None else ""
        text = self._emcy_text(code, owner)
        # the manufacturer field, where the device puts its own error
        # number. Shown only when there is one: five zero bytes are what
        # every frame that has nothing to say there carries, and a "MEC
        # 0x0000" on all of them would be a column of noise
        mfr = payload[3:8]
        if any(mfr):
            named = self._mec_text(_mec(mfr), owner)
            text += f" · MEC 0x{_mec(mfr):04X}" + (f" {named}" if named else "")
        row["obj"] = f"0x{code:04X} {text}"
        reg = f"reg 0x{payload[2]:02X}"
        bits = [name for i, name in enumerate(data.ERROR_REGISTER_BITS)
                if payload[2] & (1 << i)]
        if bits:
            reg += " " + "+".join(bits)
        row["val"] = reg
        if not live:
            return
        self.emcy_seen.append(
            Emcy(row["node"], code, payload[2], payload[3:8], time.monotonic()))
        node = f"node {row['node']:02d}" if row["node"] else "node ?"
        # an error reset clears, it doesn't alarm — log it without the badge
        self.log(f"EMCY {node}  0x{code:04X}  {text}", "emcy" if code else "info")

    def _annotate_plugin(self, row: dict) -> None:
        """Let plugin trace decoders interpret vendor-specific frames the
        generic CANopen decoding leaves blank (e.g. teach telegrams)."""
        if not self._trace_decoders:
            return
        try:
            cob = int(row["cob"], 16)
            data = bytes.fromhex(row["data"].replace(" ", ""))
        except ValueError:
            return
        for decoder in self._trace_decoders:
            try:
                res = decoder.decode(cob, data)
            except Exception:  # a broken decoder must not stall the trace
                continue
            if res:
                row.update({k: v for k, v in res.items()
                            if k in ("dec", "obj", "val")})
                return

    def _observe_stats(self, row: dict, providers: list | None = None) -> None:
        """Hand one recorded frame to the plugin stats providers.

        Called from the drain, where the queue is emptied, so every live
        frame reaches them exactly once — a provider assembles a
        measurement out of a sequence of frames, and a frame counted twice
        or missed is a wrong number, not a missing row. An opened capture
        passes its own second set of providers instead; the ones this
        bench holds only ever see the bus.
        """
        providers = self._stats_providers if providers is None else providers
        if not providers:
            return
        try:
            cob = int(row["cob"], 16)
            data = bytes.fromhex(row["data"].replace(" ", ""))
        except ValueError:
            return
        for _key, prov in providers:
            try:
                prov.observe(cob, data)
            except Exception:  # a broken provider must not stall the trace
                continue

    def _reset_stats_providers(self) -> None:
        """Start the plugin blocks over, wherever the frame counters beside
        them start over: connect and trace clear."""
        for _key, prov in self._stats_providers:
            try:
                prov.reset()
            except Exception:
                continue

    def _read_variant(self, node: int, eds_entry: dict) -> str:
        """Auto-detect the device variant from the object configured on its
        EDS entry, instead of a hardcoded global toggle — every manufacturer
        places this somewhere different, so it's per-EDS config, not a fixed
        app-wide concept.
        """
        index, sub = eds_entry["variant_index"], eds_entry["variant_sub"]
        if not index:
            return ""
        res = self.bus.sdo_read(node, index, sub or "00")
        if not res.ok:
            return ""
        return eds_entry["variant_map"].get(res.value, res.value)

    def _load_obj_vals(self, announce: bool = True) -> None:
        """Fill the object table from the device it belongs to — the first
        selected one — and from nothing else.

        Replaces the cache rather than merging into it. Merging left the
        previous device's values standing for every object the new one has
        no stored value for, so the table showed numbers under a device
        they were never read from, and Write would have sent them there.

        Values are kept per serial number (db.last_values), which is the
        only identity that survives re-addressing. A device that answers no
        serial number reports "?" — every such device would share one set
        of values, which is the very thing this method exists to prevent,
        so those get an empty table and a line saying why.
        """
        # what the bus carried past for the device being left goes to the
        # database first, so it is there when that device is selected again
        self._flush_seen()
        sel = self.sel_devices
        first = sel[0] if sel else None
        self.obj_vals = ({} if first is None or first["sn"] == NO_SERIAL
                         else dict(self.db.last_values(first["sn"])))
        # …and no moment for any of them: these are last known, not just
        # read. Left in place, the previous device's timestamps said the
        # restored numbers were seconds old
        self.obj_vals_at = {}
        self.obj_held = {}
        if not announce:
            return
        if first is None:
            self.log("DB   no device selected — object values cleared")
        elif first["sn"] == NO_SERIAL:
            self.log(f"DB   node {first['node']:02d} · no serial number — "
                     "values are not remembered for this device", "emcy0")
        else:
            self.log(f"DB   node {first['node']:02d} · SN {first['sn']} "
                     "→ last known values restored")

    def act_dev_toggle(self, p: dict) -> None:
        node = int(p["node"])
        before = self.sel_devices[0]["node"] if self.sel_devices else None
        for d in self.devices:
            if d["node"] == node:
                d["sel"] = not d["sel"]
        self._load_obj_vals()
        sel = self.sel_devices
        # the panels show the first device selected: tell them when the click made
        # it so — picked, or next in line after the one shown was let go. Ticking a
        # second device leaves the first one shown, with nothing new to tell
        if sel and (sel[0]["node"] == node or sel[0]["node"] != before):
            self._panels_shown(sel[0])

    def _panels_shown(self, dev: dict) -> None:
        """Tell the plugin panels that apply to ``dev`` that it is the one
        they show now (``DevicePanel.shown``). One that fails is hidden for
        the session, as one whose render fails is; the click stands."""
        if not self._device_panels:
            return
        eds = next((e for e in self.db.eds_list() if e["file"] == dev["eds"]), None)
        for key, panel in self._device_panels:
            if key in self._panels_broken:
                continue
            try:
                if panel.matches(dev, eds):
                    panel.shown(self, dev)
            except Exception as exc:
                self._panels_broken.add(key)
                self.log(f'PLG  panel "{key}" failed — hidden for this session ({exc})', "emcy0")

    def act_nmt(self, p: dict) -> None:
        cmd = p["cmd"]
        if not self.sel_devices or not self.connected:
            return
        state = NMT_STATE[cmd]
        reset = []
        for d in self.devices:
            if d["sel"]:
                d["nmt"] = state
                self.bus.nmt(cmd, d["node"])
                if cmd == "reset":
                    reset.append(d["node"])
        self.log(f"NMT  {NMT_LABEL[cmd]} → {self._sel_names()}", "nmt")
        # after the NMT line, so the log reads cause before effect
        for node in reset:
            self._forget_dev_cmds(node, "reset node")

    def _device_commands(self, eds_file: str) -> list[dict]:
        """Device commands declared by the EDS registry entry this device is
        assigned to — special functions like a vendor's SuperUser mode are
        per-EDS data (db.eds_set_commands), not an app-wide concept."""
        entry = next((e for e in self.db.eds_list() if e["file"] == eds_file), None)
        return entry["device_commands"] if entry else []

    def _apply_dev_cmd(self, dev: dict, cmd: dict) -> bool | None:
        """Toggle one device command on one device; SDO-write the on/off
        value when the command declares one. Returns the new state, or
        None when the device refused the write (state unchanged)."""
        on = not dev["cmds"].get(cmd["key"], False)
        write = cmd.get("write")
        if write and self.connected:
            value = write["on"] if on else write["off"]
            res = self.bus.sdo_write(dev["node"], str(write["index"]),
                                     str(write.get("sub", "00")), str(value))
            if not res.ok:
                self.log(f'CMD  {cmd["label"]} node {dev["node"]:02d} — '
                         f'write {write["index"]} abort {res.abort}', "emcy0")
                return None
        dev["cmds"][cmd["key"]] = on
        return on

    def _forget_dev_cmds(self, node: int, why: str) -> None:
        """A device that restarted has forgotten what its device commands
        switched on — that lives in its RAM, and a reset, a power cycle or
        a watchdog ends it. The state the bench shows goes with it: a badge
        still saying "on" for a device that has forgotten is how a write
        gets refused for no visible reason.

        Both ways the bench learns of a restart come here: the boot-up a
        device sends whenever it starts, and a reset the bench sends itself
        (which the demo bus answers without a boot-up). Says which commands
        it switched off, and nothing when none was on.
        """
        dev = next((d for d in self.devices if d["node"] == node), None)
        if dev is None:
            return
        on = [key for key, state in dev["cmds"].items() if state]
        if not on:
            return
        labels = {c["key"]: c["label"] for c in self._device_commands(dev["eds"])}
        for key in on:
            dev["cmds"][key] = False
        self.log(f"CMD  {', '.join(labels.get(k, k) for k in on)} off → node {node:02d} ({why})")
        self._changed()

    def act_dev_cmd(self, p: dict) -> None:
        """Toggle a per-EDS device command ({key}), on one device ({node})
        or on the whole selection."""
        key = p["key"]
        if "node" in p:
            targets = [d for d in self.devices if d["node"] == int(p["node"])]
        else:
            targets = self.sel_devices
        hit = []
        for d in targets:
            cmd = next((c for c in self._device_commands(d["eds"])
                        if c["key"] == key), None)
            if cmd is None:  # this device's profile doesn't offer the command
                continue
            on = self._apply_dev_cmd(d, cmd)
            if on is None:  # refused — the abort is already logged
                continue
            hit.append((d, cmd, on))
        if hit:
            label = hit[0][1]["label"]
            state = "on" if hit[0][2] else "off"
            nodes = ", ".join(f"node {d['node']:02d}" for d, _, _ in hit)
            self.log(f"CMD  {label} {state} → {nodes}")

    def act_dev_menu(self, p: dict) -> None:
        node = int(p["node"])
        what = p["what"]
        dev = next((d for d in self.devices if d["node"] == node), None)
        if dev is None:
            return
        if what in ("restart", "op", "preop", "resetcomm"):
            # actually send the NMT command — this used to only flip the
            # displayed state and log, without ever touching the bus
            if not self.connected:
                return
            cmd = {"restart": "reset", "op": "start", "preop": "preop",
                   "resetcomm": "resetcomm"}[what]
            self.bus.nmt(cmd, node)
            state = NMT_STATE.get(cmd)
            if state:
                dev["nmt"] = state
            self.log(f"NMT  {NMT_LABEL.get(cmd, 'reset comm')} → node {node:02d}", "nmt")
            if what in ("restart", "resetcomm"):
                self._forget_dev_cmds(node, "reset node" if what == "restart" else "reset communication")
        elif what == "eds_set":
            # The file the operator picked from the menu's list. This used to
            # be "the next enabled file", one click each in alphabetical
            # order — clicked twice to get past a wrong one, a device landed
            # on whatever came after, and took that file's display and
            # device commands with it. Enabled files only: a disabled one is
            # out of the way on purpose, and a name the registry does not
            # have would assign something no scan could ever match.
            file = str(p.get("file", ""))
            if file not in self.eds_enabled:
                self.log(f'EDS  node {node} — "{file}" is not an enabled EDS file', "emcy0")
                return
            dev["eds"] = file
            self.log(f"EDS  node {node} manually assigned → {file}")

    def act_mirror_refresh(self, p: dict) -> None:
        sel = self.sel_devices
        slots = self._mirror_slots(sel[0]["eds"]) if sel else []
        if slots:
            node = sel[0]["node"]
            for slot in slots:
                res = self.bus.sdo_read(node, slot["idx"], slot["sub"])
                if res.ok:
                    self.remember(f"{slot['idx']}:{slot['sub']}", res.value)
        self.log("LCD  refresh display mirror")

    # -- setup: interface ---------------------------------------------------
    def act_set_adapter(self, p: dict) -> None:
        if p["adapter"] == self.adapter:
            return
        self._reconnect_gen += 1  # a reconnect still waiting was for the other adapter
        if self.connected:
            # the bus property routes by adapter key, so disconnect the old
            # backend before the key flips underneath it
            self.bus.disconnect()
            self.connected = False
            self.devices = []
            self.log("BUS  disconnected — adapter changed")
        self.adapter = p["adapter"]
        self.db.set("adapter", self.adapter)

    def act_set_bitrate(self, p: dict) -> None:
        self.bitrate = p["bitrate"]
        self.db.set("bitrate", self.bitrate)
        if self.connected:
            # applied immediately — reconnect the running interface
            self._capture_loop()
            try:
                self.bus.connect(self.adapter, int(self.bitrate), self.channel_for(self.adapter))
                self.log(f"BUS  bitrate applied — reconnected @ {self.bitrate} kbit/s")
            except Exception as exc:
                self.connected = False
                self.devices = []
                self.log(f"BUS  reconnect failed — {exc}", "emcy0")

    def channel_for(self, adapter: str) -> str:
        """The channel picked for this adapter, or "" for its default.

        Per adapter rather than one setting: a bench with an IXXAT in the
        drawer and a Vector on the desk would otherwise carry one card's
        channel number over to the other, where it means something else
        entirely."""
        return str(self.channels.get(adapter, ""))

    def act_set_channel(self, p: dict) -> None:
        """Which channel of the adapter to open. Empty = the backend's
        default. Takes effect on the next connect, like the adapter card
        itself — reconnecting a running bus behind the operator's back is
        what the bitrate does, and that one is a number, not a port."""
        value = str(p.get("channel", "")).strip()
        adapter = str(p.get("adapter") or self.adapter)
        if value:
            self.channels[adapter] = value
        else:
            self.channels.pop(adapter, None)
        self.db.set("channels", self.channels)

    def act_detect_channels(self, p: dict) -> None:
        """Ask the driver what is attached, for the channel dropdown.

        On demand, never on a snapshot: enumeration talks to the driver,
        and a page that polls it would do so for every browser that has
        the Setup page open.
        """
        adapter = str(p.get("adapter") or self.adapter)
        self.channel_list = {"adapter": adapter, "rows": self.bus.channels(adapter)}
        found = len(self.channel_list["rows"])
        self.log(f"BUS  {found} channel{'' if found == 1 else 's'} reported by the "
                 f"{self._adapter_info(adapter)['full']} driver"
                 + ("" if found else " — driver missing, or nothing attached"), "sdo")

    def act_set_own_node_id(self, p: dict) -> None:
        try:
            node_id = int(str(p["node_id"]), 0)  # hex accepted, like the RAW rows
        except (KeyError, ValueError):
            self.log(f'CFG  own node-ID unchanged — "{p.get("node_id")}" is not a number', "emcy0")
            return
        if not 1 <= node_id <= 127:
            self.log(f"CFG  own node-ID unchanged — {node_id} outside 1..127", "emcy0")
            return
        self.own_node_id = node_id
        self.db.set("own_node_id", node_id)
        self.log(f"CFG  tool's own node-ID set to {node_id:02d}")

    def act_set_sdo_timeout(self, p: dict) -> None:
        """How long an SDO transfer waits for each answer — 50 ms to 10 s.
        Applies from the next transfer on, to every device."""
        try:
            ms = int(str(p["ms"]).strip(), 0)
        except (KeyError, TypeError, ValueError):
            return
        ms = max(50, min(10000, ms))
        self.sdo_timeout_ms = ms
        self.db.set("sdo_timeout_ms", ms)
        if hasattr(self._hw_bus, "sdo_timeout"):
            self._hw_bus.sdo_timeout = ms / 1000
        self.log(f"CFG  SDO timeout set to {ms} ms")

    def act_set_scan_range(self, p: dict) -> None:
        try:
            lo, hi = int(str(p["from"]), 0), int(str(p["to"]), 0)
        except (KeyError, TypeError, ValueError):
            return
        lo, hi = max(1, min(127, lo)), max(1, min(127, hi))
        if lo > hi:
            lo, hi = hi, lo
        self.scan_range = (lo, hi)
        self.db.set("scan_range", [lo, hi])
        self.log(f"CFG  scan range set to node-id {lo}…{hi}")

    def _default_paths(self) -> dict[str, str]:
        ws = self.db.path.parent
        return {"tc": str(ws / "testcases"), "res": str(ws / "results"),
                "fw": str(ws / "firmware")}

    def _chosen_paths(self) -> dict[str, str]:
        """The folders in use: the workspace's own, or with custom folders
        on, the ones chosen (a gap filled from the defaults). Only the
        workspace's own are created — a chosen one that is missing is a
        typo or a share not mounted today, not a folder to make."""
        paths = self._default_paths()
        for folder in paths.values():
            Path(folder).mkdir(parents=True, exist_ok=True)
        if self.paths_custom:
            paths |= {k: v for k, v in (self.db.get("paths") or {}).items() if k in paths and v}
        return paths

    def _use_paths(self, paths: dict[str, str]) -> None:
        changed = {k for k in paths if paths[k] != self.paths.get(k)}
        self.paths = paths
        if "tc" in changed:
            self._load_testcases()
        if "fw" in changed:
            # the cache is keyed by file name, and another folder may hold
            # the same name — nothing of the old one survives
            self._fw_cache.clear()

    def act_paths_custom(self, p: dict) -> None:
        """Custom folders on or off. Off, the workspace's own subfolders are
        used again and cannot be edited by accident; the chosen ones stay
        stored, so on brings them back."""
        self.paths_custom = bool(p.get("on"))
        self.db.set("paths_custom", self.paths_custom)
        self._use_paths(self._chosen_paths())
        self._use_eds_dir()
        self.log("CFG  folders: " + ("custom" if self.paths_custom else "the workspace's own"))

    def act_set_path(self, p: dict) -> None:
        which, value = p["which"], p["value"]
        if which == "data":
            self._set_data_folder(str(value).strip())
            return
        if which in self.paths or which == "eds":
            # setting a folder is choosing one: Setup asks for the box to be
            # ticked first, a script just says which folder it wants
            if not self.paths_custom:
                self.paths_custom = True
                self.db.set("paths_custom", True)
            value = str(value).strip() if which == "eds" else value
            self.db.set("paths", (self.db.get("paths") or {}) | {which: value})
            self._use_paths(self._chosen_paths())
            self._use_eds_dir()

    def _use_eds_dir(self) -> None:
        """The EDS folder the custom-folders choice says (empty = the
        workspace's own), moved to only where it is another one."""
        chosen = (self.db.get("paths") or {}).get("eds", "") if self.paths_custom else ""
        if (self.db.get("eds_dir") or "") != chosen:
            self._set_eds_dir(chosen)

    def _set_data_folder(self, value: str) -> None:
        """The data folder of the next start (empty = this one again). Kept
        per user, outside every data folder, since that is what it finds;
        not switched at once, because the workspaces, the uploaded plugins
        and the one-bench-per-folder lock all hang off it."""
        if not self.workspaces_root:
            return
        if self.data_fixed:
            self.log("CFG  data folder is set by --data for this start — not changed", "emcy0")
            return
        folder = str(Path(value).expanduser().resolve()) if value else self.data_folder
        try:
            usersettings.save(data=folder)
        except OSError as exc:
            self.log(f"CFG  data folder not remembered — {exc}", "emcy0")
            return
        self.data_folder_next = folder
        later = "" if folder == self.data_folder else " — from the next start on"
        self.log(f"CFG  data folder → {folder}{later}")

    def _set_eds_dir(self, value: str) -> None:
        """Move the EDS folder (empty = back to the workspace default) and
        refresh everything that cached the old location."""
        self.db.set_eds_dir(value)
        self._ods.retarget(self.db.eds_dir)
        self._demo_bus.retarget_eds(self.db.eds_dir)
        self._catalog_cache.clear()
        self._rematch_devices()
        self.log(f"CFG  EDS folder → {self.db.eds_dir}" + ("" if value else " (workspace default)"))

    def _select_demo_defaults(self) -> None:
        # The demo catalog comes with a few cases ticked, so that the shipped
        # demo shows what a selection looks like rather than an empty list.
        # A real TestCases folder must not inherit it: the demo ids are
        # ordinary numbers and overlap with real ones, so cases nobody had
        # chosen sat ticked at every start — one press of Start away from
        # running against the hardware on the bench. Gated exactly like the
        # demo catalog itself (see _catalog_rows).
        if not self.testcases and self.adapter == "demo":
            self.test_sel = set(data.DEFAULT_TEST_SEL)

    def _load_testcases(self, log: bool = True) -> None:
        self._adopt_catalog(self._read_catalog(), log)

    def _read_catalog(self) -> list:
        """Parse the TestCases folder. Touches no state: it runs in a thread."""
        return tclib.load_catalog(self.paths.get("tc", ""),
                                  extensions=self._step_types,
                                  symbols=self.symbols,
                                  symbols_for=self._symbols_for_file)

    def _adopt_catalog(self, catalog: list, log: bool) -> None:
        first, self.tc_loading = self.tc_loading, False
        self._tc_gen += 1
        self.testcases = {tc.id: tc for tc in catalog}
        if first:  # whichever read is the start's: the background one, or one that got in before it
            self._select_demo_defaults()
        clashes = _duplicate_ids(catalog)
        for tid, files in clashes.items():
            kept = self.testcases.get(tid)
            if kept is None:
                continue
            lost = [f for f in files if f != Path(kept.file).name]
            note = (f"duplicate id {tid} — also claimed by {', '.join(lost)}; "
                    "only this file is loaded")
            kept.error = f"{kept.error}; {note}" if kept.error else note
        if log:
            broken = sum(1 for tc in catalog if tc.error)
            msg = f"CFG  testcases folder scanned — {len(catalog)} test cases discovered"
            if broken:
                msg += f", {broken} with schema errors"
            self.log(msg, "emcy0" if broken else "info")
            for tid, files in clashes.items():
                self.log(f"CFG  test case id {tid} is claimed by {len(files)} files "
                         f"({', '.join(files)}) — only one of them can be run", "emcy0")

    async def load_testcases_deferred(self) -> None:
        """Read the TestCases folder after the server is already answering.

        121 files take about 4 s to parse, and the server used to answer
        only after that. The parsing runs in a thread; the result is taken
        over here, on the event loop, where the state lives.
        """
        if not self.tc_loading:
            return
        gen = self._tc_gen
        # Parsing is pure Python and holds the interpreter lock; every time
        # the event loop waits on a socket it would then queue up to 5 ms
        # behind the parser to get it back, and the first page took seven
        # times as long to arrive. A shorter switch interval for the
        # duration hands the lock back to the loop almost at once.
        interval = sys.getswitchinterval()
        sys.setswitchinterval(min(interval, 0.0005))
        try:
            catalog = await asyncio.to_thread(self._read_catalog)
        finally:
            sys.setswitchinterval(interval)
        if self._tc_gen != gen:
            return  # a rescan, a run start or a folder change read it meanwhile
        self._adopt_catalog(catalog, log=False)
        self._changed()

    def ensure_testcases(self) -> None:
        """For callers that need the catalog now: read it here if the
        background read has not finished."""
        if self.tc_loading:
            self._load_testcases(log=False)

    def act_tc_rescan(self, p: dict) -> None:
        self._load_testcases()

    def act_tc_open(self, p: dict) -> None:
        """Open a test case in whatever the machine opens .yaml with.

        The bench does not edit test cases — they are files, and people
        already have an editor they like. This only hands one to the
        system, which is also why it is the *server's* system: the browser
        cannot, and this tool runs on the bench it is looking at.

        Only files inside the configured TestCases folder are opened, and
        only ones the catalog knows. A path arriving from the outside is
        not a path this resolves.
        """
        self.ensure_testcases()
        tc = self.testcases.get(str(p.get("id") or ""))
        if tc is None or not tc.file:
            self.log("CFG  open — no such test case", "emcy0")
            return
        folder = Path(self.paths.get("tc") or "").resolve()
        try:
            target = (folder / tc.file).resolve()
            target.relative_to(folder)          # no escaping the folder
            if not target.is_file():
                raise FileNotFoundError(target)
        except (OSError, ValueError) as exc:
            self.log(f"CFG  open {tc.file} — {exc}", "emcy0")
            return
        try:
            _open_in_editor(target)
        except OSError as exc:
            self.log(f"CFG  open {tc.file} — {exc}", "emcy0")
            return
        self.log(f"CFG  opening {tc.file} in the system editor")

    # -- workspaces --------------------------------------------------------
    _WS_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,49}$")
    _RESERVED_WORKSPACE_NAMES = {"plugins"}  # plugin_dir lives beside the workspaces

    @property
    def workspace_name(self) -> str:
        return self.db.path.parent.name if self.workspaces_root else self.db.path.stem

    def _workspace_names(self) -> list[str]:
        if not self.workspaces_root or not self.workspaces_root.is_dir():
            return []
        return sorted((d.name for d in self.workspaces_root.iterdir()
                       if d.is_dir() and not d.name.startswith(".")
                       and d.name not in self._RESERVED_WORKSPACE_NAMES), key=str.lower)

    def act_workspace_create(self, p: dict) -> None:
        if not (self.workspaces_root and self.on_workspace_switch):
            self.log("WS   workspace switching disabled (started with an explicit --db)", "emcy0")
            return
        name = str(p.get("name", "")).strip()
        if not self._WS_NAME.match(name) or name.lower() in self._RESERVED_WORKSPACE_NAMES:
            self.log(f'WS   invalid workspace name "{name}" — letters, digits, space, ._- only', "emcy0")
            return
        path = self.workspaces_root / name
        if not path.exists():
            path.mkdir(parents=True)
            self.log(f'WS   workspace "{name}" created — switching')
        self.on_workspace_switch(name)

    def act_workspace_switch(self, p: dict) -> None:
        if not (self.workspaces_root and self.on_workspace_switch):
            self.log("WS   workspace switching disabled (started with an explicit --db)", "emcy0")
            return
        name = Path(str(p.get("name", ""))).name
        if name == self.workspace_name:
            return
        if name not in self._workspace_names():
            self.log(f'WS   unknown workspace "{name}"', "emcy0")
            return
        self.log(f'WS   switching to workspace "{name}"')
        self.on_workspace_switch(name)

    # -- GUI plugin install (Setup > Extensions) -----------------------------
    # importlib.metadata's standard finder only recognizes a `*.dist-info`
    # directory as a *direct child* of a scanned sys.path entry — exactly
    # how site-packages itself is laid out (package dir and its dist-info
    # side by side). A wheel must therefore be extracted flat into
    # plugin_dir, not into its own per-package subfolder (verified
    # empirically — the nested layout silently finds nothing, no error).
    # That flat layout mixes files from every installed plugin together,
    # so a small self-maintained manifest (not RECORD, which lives inside
    # the now-scattered dist-info and is awkward to re-locate later) is
    # what makes a clean removal possible: distribution name -> {version,
    # the top-level paths that came from its wheel}.
    def _plugin_manifest_path(self) -> Path:
        return self.plugin_dir / ".manifest.json"

    def _plugin_manifest(self) -> dict:
        try:
            return json.loads(self._plugin_manifest_path().read_text())
        except (OSError, ValueError):
            return {}

    def _save_plugin_manifest(self, manifest: dict) -> None:
        self._plugin_manifest_path().write_text(json.dumps(manifest))

    def _installed_plugin_packages(self) -> list[dict]:
        if self.plugin_dir is None:
            return []
        manifest = self._plugin_manifest()
        return sorted(({"name": name, "version": info["version"]}
                       for name, info in manifest.items()), key=lambda r: r["name"])

    def _remove_plugin_files(self, dist_name: str) -> None:
        manifest = self._plugin_manifest()
        info = manifest.pop(dist_name, None)
        if info is None:
            return
        for rel in info["paths"]:
            target = self.plugin_dir / rel
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
        self._save_plugin_manifest(manifest)

    def _install_plugin_wheel(self, filename: str, content: bytes) -> tuple[bool, str]:
        """Extract an uploaded wheel flat into plugin_dir (see class of
        comments above) so importlib.metadata's standard finder discovers
        its entry points without a real `pip install`. Pure-Python wheels
        need no build step; that's the whole point of the wheel format.
        Returns (ok, "name-version" or an error text)."""
        if self.plugin_dir is None:
            return False, "plugin install needs multi-workspace mode (a data root)"
        safe_name = Path(filename).name
        if not safe_name.lower().endswith(".whl"):
            return False, f"not a .whl file: {filename!r}"
        parts = safe_name[:-4].split("-")  # PEP 427: {dist}-{version}-...
        if len(parts) < 2:
            return False, f"not a valid wheel filename: {safe_name!r}"
        dist_name, version = parts[0], parts[1]
        try:
            zf = zipfile.ZipFile(io.BytesIO(content))
        except zipfile.BadZipFile:
            return False, "not a valid zip/wheel archive"
        root = self.plugin_dir.resolve()
        top_level: set[str] = set()
        for name in zf.namelist():
            # zip-slip guard: no archive member may resolve outside
            # plugin_dir, regardless of what the standard library's own
            # extraction already blocks — this is untrusted, uploaded input
            if not (root / name).resolve().is_relative_to(root):
                return False, f"refusing to extract unsafe path in archive: {name!r}"
            top_level.add(name.split("/", 1)[0])
        self._remove_plugin_files(dist_name)  # re-upload = clean reinstall/upgrade
        zf.extractall(self.plugin_dir)
        manifest = self._plugin_manifest()
        manifest[dist_name] = {"version": version, "paths": sorted(top_level)}
        self._save_plugin_manifest(manifest)
        importlib.invalidate_caches()
        return True, f"{dist_name}-{version}"

    def act_plugin_install(self, p: dict) -> None:
        try:
            content = base64.b64decode(p["content"])
        except Exception:
            self.log("PLUGIN install rejected — invalid file content", "emcy0")
            return
        ok, msg = self._install_plugin_wheel(p.get("filename", ""), content)
        if not ok:
            self.log(f"PLUGIN install rejected — {msg}", "emcy0")
            return
        self.log(f'PLUGIN "{msg}" installed — reloading to activate it')
        # unpacked, not installed: what the wheel needs has to be here already.
        # Guarded, because the files are in place by now and the reload below
        # is what activates them — a diagnostic must not stop it halfway
        try:
            unmet = unmet_requirements(_wheel_requires(content))
        except Exception:
            unmet = []
        if unmet:
            self.log(f'PLUGIN "{msg}" {describe_unmet(unmet)}', "emcy0")
        if self.on_plugin_reload:
            self.on_plugin_reload()
        else:
            self.log("PLUGIN installed but can't activate without a restart "
                     "(no reload hook — embedded/test setup)", "emcy0")

    def act_plugin_remove(self, p: dict) -> None:
        if self.plugin_dir is None:
            return
        dist_name = str(p.get("pkg", "")).strip()
        if dist_name not in self._plugin_manifest():
            self.log(f'PLUGIN remove rejected — unknown package "{dist_name}"', "emcy0")
            return
        self._remove_plugin_files(dist_name)
        importlib.invalidate_caches()
        self.log(f'PLUGIN "{dist_name}" removed — reloading')
        if self.on_plugin_reload:
            self.on_plugin_reload()

    # -- directory picker (Browse… buttons) --------------------------------
    # The browser cannot open a native dialog for *server-side* paths, so the
    # picker is a modal fed from here: one listing per navigation step.
    def _browse_listing(self, path: Path) -> dict:
        try:
            dirs = sorted((d.name for d in path.iterdir() if d.is_dir()), key=str.lower)
            error = ""
        except OSError as exc:
            dirs, error = [], str(exc)
        return {"path": str(path), "dirs": dirs, "error": error,
                "hasParent": path.parent != path}

    def act_browse_open(self, p: dict) -> None:
        which = p.get("which")
        if which not in ("eds", "data") and which not in self.paths:
            return
        if (which in self.paths or which == "eds") and not self.paths_custom:
            return
        configured = (str(self.db.eds_dir) if which == "eds" else
                      self.data_folder_next if which == "data" else self.paths[which])
        start = Path(configured or "~").expanduser()
        while not start.is_dir() and start.parent != start:
            start = start.parent  # configured path may not exist on this machine
        if not start.is_dir():
            start = Path.home()
        self.browse = {"which": which} | self._browse_listing(start.resolve())

    def act_browse_nav(self, p: dict) -> None:
        if not self.browse:
            return
        base = Path(self.browse["path"])
        name = str(p.get("dir", ""))
        target = base.parent if name == ".." else base / Path(name).name
        self.browse = {"which": self.browse["which"]} | self._browse_listing(target.resolve())

    def act_browse_select(self, p: dict) -> None:
        if not self.browse:
            return
        which, path = self.browse["which"], self.browse["path"]
        self.browse = None
        self.act_set_path({"which": which, "value": path})

    def act_browse_close(self, p: dict) -> None:
        self.browse = None

    # -- setup: EDS -----------------------------------------------------------
    def _seed_demo_eds(self) -> None:
        """First-ever run: install the bundled DemoDevice.eds like a manual upload, so Demo mode works out of the box."""
        src = SEED_EDS
        try:
            content = src.read_text(encoding="utf-8")
        except OSError as e:
            # Never silent: without this file a demo scan finds nothing, and
            # an empty device list with no explanation is the worst way to
            # learn that. It went missing once already — see SEED_EDS.
            self.log(f'EDS  demo seed unavailable ({src.name}) — {e}', "emcy0")
            return
        ok, msg = self.add_eds_file(src.name, content)
        if not ok:
            self.log(f'EDS  demo seed "{src.name}" rejected — {msg}', "emcy0")
            return
        # the sidebar display mirror is specific to this device profile —
        # velocity + board temperature are the only two live gauges
        # DemoDevice.eds actually has (see canopen_bench/seed/DemoDevice.eds)
        self.db.eds_set_display(src.name, [
            {"label": "m/min", "idx": "0x606C", "sub": "00"},
            {"label": "°C", "idx": "0x2002", "sub": "00"},
        ])
        # a neutral example device command, so the OSS demo shows the
        # mechanism vendor profiles use for special functions (SuperUser & co)
        self.db.eds_set_commands(src.name, [
            {"key": "svc", "label": "Service mode", "badge": "SVC"},
        ])

    def _seed_plugin_eds(self) -> None:
        """The EDS files a plugin ships (``eds_dirs()``), into the workspace
        EDS folder, written over on every start where they differ — the
        same rule as flows, test cases and headers. A copy left behind by
        an older plugin is what the next colleague debugs; an EDS of one's
        own goes in under a name no plugin ships.

        Failing to copy one is logged rather than raised: a bench whose EDS
        folder is read-only still runs, it just cannot match identities.
        """
        for packaged in [d for p in self.plugins for d in p.eds_dirs()]:
            if not packaged.is_dir():
                continue
            for src in sorted(packaged.glob("*.eds")):
                dst = self.db.eds_dir / src.name
                try:
                    data = src.read_bytes()
                    if dst.is_file() and dst.read_bytes() == data:
                        continue
                    self.db.eds_dir.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(data)
                except OSError as exc:
                    self.log(f"EDS  {src.name} could not be installed — {exc}", "emcy0")

    def _register_seed(self, e: dict) -> None:
        """One seed row into the registry, with what it carries beyond the
        row itself."""
        self.db.eds_add(e["file"], e["dev"], e["ident"], e["code"], e["enabled"])
        if e.get("commands"):
            self.db.eds_set_commands(e["file"], e["commands"])
        if e.get("when"):
            self.db.eds_set_when(e["file"], e["when"])
        if e.get("also"):
            self.db.eds_set_also(e["file"], e["also"])
        if variant := e.get("variant"):
            # where this device family keeps its variant number. The panel
            # lets an operator configure it per row; a family whose plugin
            # already knows should not make them.
            self.db.eds_set_variant(e["file"], variant.get("index", ""),
                                    variant.get("sub", ""), variant.get("map") or {})

    def _seed_plugin_rows(self) -> None:
        """The rows a plugin's ``seed_eds()`` names, in a workspace whose
        registry already had rows when the plugin arrived.

        The seeding in ``__init__`` fills an empty registry only, while the
        files a plugin ships come on every start (_seed_plugin_eds). So a
        plugin installed into an existing workspace put its EDS files into
        the folder and nothing into the list — a device family that the
        bench then matched to nothing, with the files for it right there.

        The base EDS rule, for the same reason: a row is added when none
        names that file, so one the operator disabled stays disabled and one
        they edited keeps the edit. Removed, it comes back on the next
        start; disabling is how to put it away for good. Asked of each
        plugin on its own and every start now, so one that fails here is
        logged and skipped instead of failing every start after it.

        A row that is already there gets one thing from the plugin: its
        device commands, when they differ. Those are the plugin's to say —
        the EDS list shows them and offers no way to edit them — and seeded
        once only, a command the plugin later taught to write stayed the
        badge-only one the workspace was made with: a button that lit up
        and sent nothing. Enabled, code and variant are the operator's,
        since the list edits them, and are left as they are.
        """
        have = {e["file"]: e["device_commands"] for e in self.db.eds_list()}
        whens = {e["file"]: e["when"] for e in self.db.eds_list()}
        alsos = {e["file"]: e["also"] for e in self.db.eds_list()}
        for p in self.plugins:
            try:
                rows = list(p.seed_eds())
            except Exception as exc:  # a plugin's fault must not stop the bench
                self.log(f'EDS  plugin "{getattr(p, "name", type(p).__name__)}" '
                         f"named no rows — {exc}", "emcy0")
                continue
            for e in rows:
                wanted = list(e.get("commands") or [])
                if e["file"] not in have:
                    self._register_seed(e)
                    have[e["file"]] = wanted
                    self.log(f"EDS  {e['file']} added to the list — shipped by an installed plugin")
                elif have[e["file"]] != wanted:
                    self.db.eds_set_commands(e["file"], wanted)
                    have[e["file"]] = wanted
                    self.log(f"EDS  {e['file']} device commands updated from the installed plugin")
                # the state a row is for is the plugin's to say, like its
                # commands: it decides which object dictionary a device gets
                if e["file"] in whens and whens[e["file"]] != (e.get("when") or {}):
                    self.db.eds_set_when(e["file"], e.get("when") or {})
                    whens[e["file"]] = e.get("when") or {}
                if e["file"] in alsos and alsos[e["file"]] != (e.get("also") or []):
                    self.db.eds_set_also(e["file"], e.get("also") or [])
                    alsos[e["file"]] = e.get("also") or []

    def _seed_base_eds(self) -> None:
        """Install the generic CiA 301 EDS and register it with no identity.

        On every start, not only the first: a workspace made before this file
        existed should get it too. Only when the registry has no row for it —
        so an operator who disabled it keeps it disabled, and one who edited
        the file keeps their edit. Removing the row brings it back on the
        next start, the same way a deleted default flow comes back; disabling
        is how to put it out of the way for good.

        Registered directly rather than through add_eds_file, which derives
        the identity from the file and would give this one 0x0·0x0. The empty
        identity is the point: _rematch_devices only looks up devices that
        report one, and no reported identity normalizes to empty, so nothing
        can be assigned this file by accident.
        """
        if any(e["file"] == BASE_EDS.name for e in self.db.eds_list()):
            return
        try:
            content = BASE_EDS.read_text(encoding="utf-8")
        except OSError as exc:
            self.log(f"EDS  base file unavailable ({BASE_EDS.name}) — {exc}", "emcy0")
            return
        self.db.eds_write_file(BASE_EDS.name, content)
        self.db.eds_add(BASE_EDS.name, "CiA 301 base (generic)", "", "", True)

    def add_eds_file(self, filename: str, content: str | bytes) -> tuple[bool, str]:
        """Parse and register a real EDS file, stored as a plain file under
        db.eds_dir (not a DB blob) so it stays individually browsable and
        copyable outside the app — the sqlite row only holds metadata keyed
        by this filename.

        Kept separate from dispatch() (called directly from the 'eds_upload'
        action, see act_eds_upload) since it returns a message the caller
        needs synchronously, unlike the fire-and-forget act_* actions.
        """
        safe_name = Path(filename).name
        if not safe_name or safe_name in (".", ".."):
            return False, f"invalid filename: {filename!r}"

        # bytes where the caller has them — an upload does. The encoding an
        # EDS was written in is a property of its bytes, and a str has
        # already had that decided for it, possibly wrongly.
        raw = content.encode("utf-8") if isinstance(content, str) else content
        try:
            od = load_eds(raw)
        except Exception as exc:  # malformed EDS - report, don't crash the bench
            return False, f"could not parse EDS: {exc}"

        dev_name = od.device_information.product_name or safe_name
        vendor = od.device_information.vendor_number
        product = od.device_information.product_number
        if vendor is None or product is None:
            return False, "EDS has no VendorNumber/ProductNumber in [DeviceInfo] — can't match devices on scan"
        ident = f"0x{vendor:X}·0x{product:X}"

        # stored as UTF-8 whatever it arrived as: the characters are the
        # vendor's, the encoding is nobody's, and normalising once here
        # means every later reader gets it right without asking
        self.db.eds_write_file(safe_name, eds_text(raw))
        self.db.eds_add(safe_name, dev_name, ident, code=safe_name[:3].upper())
        self.log(f'EDS  "{safe_name}" added — {dev_name}, identity {ident}')
        self._rematch_devices()
        return True, "ok"

    def act_eds_upload(self, p: dict) -> None:
        """An EDS from the browser, as base64 of the file's own bytes.

        Not as text: a browser reading a file as text decodes it as UTF-8,
        and the EDS files vendors ship are INI files written on Windows —
        an umlaut in a parameter name then arrives as a replacement
        character and is written to disk that way. The original is on the
        far side of that, and there is no getting it back.
        """
        try:
            raw = base64.b64decode(str(p.get("content", "")), validate=True)
        except Exception:
            self.log(f'EDS  "{p.get("filename", "")}" rejected — unreadable upload',
                     "emcy0")
            return
        ok, msg = self.add_eds_file(p["filename"], raw)
        if not ok:
            self.log(f'EDS  "{p["filename"]}" rejected — {msg}', "emcy0")

    def act_eds_remove(self, p: dict) -> None:
        f = p["file"]
        self.db.eds_remove(f)
        self.log(f'EDS  "{f}" removed from registry')

    def act_eds_toggle(self, p: dict) -> None:
        f = p["file"]
        enable = f not in self.eds_enabled
        self.db.eds_set_enabled(f, enable)
        if enable:
            self._rematch_devices()

    def _eds_rows(self) -> list[dict]:
        """Registry rows whose EDS file is really in the folder.

        A plugin seeds the profiles of a whole device family
        (BenchPlugin.seed_eds), so a fresh workspace starts out with rows for
        files nobody has put there yet. Such a row can do nothing — there is
        no object dictionary to load, to match a scanned device against or to
        generate a demo DUT from — and showing it only raises the question
        which of those devices are real. The row is not deleted: it is the
        family's pre-configuration, so dropping the file into the folder
        brings it back with its identity, code and variant already set."""
        return [e for e in self.db.eds_list() if (self.db.eds_dir / e["file"]).is_file()]

    def _eds_matches(self) -> dict[str, str]:
        """By node: the enabled EDS file the device's identity names, for
        the device menu to mark in its list. The same lookup a scan assigns
        with, so the mark and the scan cannot disagree — and not a compare
        in the browser, where the device's raw identity and the registry's
        normalized one are two spellings of one number."""
        by_identity = self._eds_by_identity()
        states = self._eds_states()
        out: dict[str, str] = {}
        for d in self.devices:
            if d.get("ident"):
                key = normalize_identity(d["ident"])
                entry = next((e for e in states.get(key, []) if e["file"] == d["eds"]),
                             by_identity.get(key))
                if entry:
                    out[str(d["node"])] = entry["file"]
        return out

    def _eds_by_identity(self) -> dict[str, dict]:
        """Enabled EDS entries keyed by normalized identity. When several
        enabled files claim the same identity, the newest file on disk wins —
        the EDS list marks all of them with a conflict warning."""
        def mtime(e: dict) -> float:
            try:
                return (self.db.eds_dir / e["file"]).stat().st_mtime
            except OSError:
                return 0.0
        out: dict[str, dict] = {}
        for e in sorted((e for e in self._eds_rows() if e["enabled"] and not e.get("when")),
                        key=mtime):
            out[normalize_identity(e["ident"])] = e
        return out

    def _eds_states(self) -> dict[str, list[dict]]:
        """Normalized identity → the enabled rows that need an object value
        besides it (``when``): the states of one device that answer with
        one identity — a bootloader beside its firmware. They are not
        conflicts. The row without one stays what the identity alone gets."""
        out: dict[str, list[dict]] = {}
        for e in self._eds_rows():
            if not e["enabled"]:
                continue
            if e.get("when"):
                out.setdefault(normalize_identity(e["ident"]), []).append(e)
            # another identity the row takes under a condition of its own
            # (``also``): a device answering as an older product it stands in
            # for, told apart by an object that older product does not have
            for other in e.get("also") or []:
                if other.get("ident") and other.get("when"):
                    out.setdefault(normalize_identity(other["ident"]), []).append(
                        {**e, "when": other["when"]})
        return out

    def _eds_for(self, node: int, ident: str, by_ident: dict | None = None,
                 states: dict | None = None) -> dict | None:
        """The row for the device at ``node``: one of its identity's state
        rows whose object answers the value that row names, otherwise the
        row the identity alone matches. Each object is read once, and only
        where a state row asks for it; a read that fails picks no state.

        On the bus, so off the event loop wherever a wait matters — the
        scan does this in its probe thread."""
        key = normalize_identity(ident)
        by_ident = self._eds_by_identity() if by_ident is None else by_ident
        states = self._eds_states() if states is None else states
        answers: dict[tuple[str, str], int | None] = {}
        answered: dict[tuple[str, str], bool] = {}
        for e in states.get(key, []):
            when = e["when"]
            at = (str(when.get("index", "")), _subhex(when.get("sub", "00")))
            if at not in answers:
                res = self.bus.sdo_read(node, *at)
                answers[at] = _typed_number(res.value) if res.ok else None
                answered[at] = res.ok
            if str(when.get("value", "")).strip() == "":
                if answered[at]:          # no value named: that the object answers is the state
                    return e
                continue
            try:
                wanted = int(str(when.get("value", "")), 0)
            except ValueError:
                continue
            if answers[at] is not None and answers[at] == wanted:
                return e
        return by_ident.get(key)

    def _recheck_eds(self) -> None:
        """After a boot-up: is the device still what the scan found?

        A device that restarts may come back as something else. Its
        bootloader answers either with the firmware's identity and another
        object dictionary — a state row (``when``) tells those two apart —
        or under a product code of its own. After a download it runs
        another firmware, and across a power cycle another unit can take
        the node-ID. So the device is read again the way the scan reads it,
        once it has settled (EDS_RECHECK_S), and its entry follows what it
        answers now (``_read_again``).

        Not while a download, a run, a scan, an addressing run or a
        production flow talks to the devices: the reads would race their
        own SDO transfers, and they put devices through their bootloader on
        purpose. It waits for them and then sees the state they left the
        device in.

        One device per tick. A reset of the whole bus has every device boot
        at once, and reading them all in one go would hold the tick loop —
        trace, heartbeat watch, the page — for as long as that takes."""
        if not self._eds_recheck or self.swdl_run or self.running or self.scan_busy \
                or self.teach is not None or self._production_running():
            return
        now = time.monotonic()
        for node, due in list(self._eds_recheck.items()):
            if now < due:
                continue
            del self._eds_recheck[node]
            dev = next((d for d in self.devices if d["node"] == node), None)
            if dev is None or not self.connected:
                continue
            self._read_again(dev)
            return

    def _read_again(self, dev: dict) -> None:
        """Bring one device's entry up to what it answers now: the scan's
        reading (``bus.identify``) and the EDS that goes with it.

        An optional object that does not answer this time keeps what the
        scan read, unless the identity changed — then that reading belongs
        to what the device was. A device that does not answer its identity,
        or a bus that cannot ask, keeps the identity the scan found; its
        state rows are read all the same."""
        node = dev["node"]
        found = self.bus.identify(node)
        before = dict(dev)
        other = found is not None and \
            normalize_identity(found.identity) != normalize_identity(dev.get("ident", ""))
        if found is not None:
            for key, value, unknown in (("name", found.name, f"node {node:02d}"),
                                        ("fw", found.fw, "?"), ("sn", found.sn, NO_SERIAL)):
                if other or value != unknown:
                    dev[key] = value
            if other:
                dev["ident"] = found.identity
        entry = self._eds_for(node, dev.get("ident", ""))
        # without a row for it, a new identity has no EDS: the old file
        # describes what the device no longer is
        dev["eds"] = entry["file"] if entry else ("—" if other else dev["eds"])
        unit = dev["sn"] != before["sn"]
        if other or unit or dev["eds"] != before["eds"]:
            variant = self._read_variant(node, entry) if entry else ""
            # a row that names no variant object leaves the variant as it
            # was: the hardware did not change with the state it booted
            # into. Another unit's is another matter
            if variant or unit:
                dev["variant"] = variant
        if entry is None and other:
            self.log(f"EDS  node {node:02d} answers as {dev['ident']} after its boot-up"
                     " — no active EDS match", "sdo")
        elif other or dev["eds"] != before["eds"]:
            when = entry.get("when") or {}
            why = [f"identity {dev['ident']}"] if other else []
            if when:
                value = str(when.get("value", "")).strip()
                why.append(f"{when.get('index')}:{_subhex(when.get('sub', '00'))[2:]}"
                           + (f" = {value}" if value else " answers"))
            self.log(f"EDS  node {node:02d} ⇒ {dev['eds']}"
                     f" ({', '.join(why) or 'the identity alone'}, after its boot-up)")
        if not other and dev["fw"] != before["fw"]:
            self.log(f"DEV  node {node:02d} runs {dev['fw']} now, was {before['fw']}"
                     " (after its boot-up)")
        if unit:
            if NO_SERIAL not in (dev["sn"], before["sn"]):
                self.log(f"DEV  node {node:02d} is another device after its boot-up"
                         f" — serial {dev['sn']}, was {before['sn']}")
            # the values shown are kept per serial number: whoever answers
            # now has its own, or none
            sel = self.sel_devices
            if sel and sel[0] is dev:
                self._load_obj_vals(announce=False)
        if dev != before:
            self._changed()

    def _eds_conflicts(self) -> dict[str, list[str]]:
        """Normalized identity → file names, for identities that more than
        one enabled EDS file claims. A row for a state (``when``) claims
        nothing on its own and is left out."""
        groups: dict[str, list[str]] = {}
        for e in self._eds_rows():
            if e["enabled"] and not e.get("when"):
                groups.setdefault(normalize_identity(e["ident"]), []).append(e["file"])
        return {ident: files for ident, files in groups.items() if len(files) > 1}

    def _rematch_devices(self) -> None:
        """A newly uploaded or enabled EDS may match devices that are already
        on the list — assign it right away instead of demanding a re-scan."""
        eds_by_ident = self._eds_by_identity()
        for d in self.devices:
            if d["eds"] in ("", "—") and d.get("ident"):
                entry = eds_by_ident.get(normalize_identity(d["ident"]))
                if entry:
                    d["eds"] = entry["file"]
                    self.log(f"EDS  node {d['node']:02d} identity {d['ident']} ⇒ {entry['file']}")

    def act_eds_code(self, p: dict) -> None:
        self.db.eds_set_code(p["file"], p["code"])

    def act_eds_variant(self, p: dict) -> None:
        value_map = p.get("map") or {}
        self.db.eds_set_variant(p["file"], p.get("index", ""), p.get("sub", ""), value_map)

    # -- machine control ---------------------------------------------------------
    # There is no separate "setup" entity: the workspace IS the configuration.
    # Everything else (adapter, bitrate, EDS registry, paths) persists on
    # change; only machine control's expected state is adopted deliberately —
    # auto-updating it on every scan would make verification meaningless.
    def _adopt_ref(self) -> None:
        """Machine control expects what the workspace's stored reference
        recorded (F-5)."""
        ref = self.mc_ref or {}
        if "expected" in ref:
            self.mc["expected"] = int(ref["expected"])
        if ref.get("session"):
            self.mc["session"] = ref["session"]

    def act_mc_adopt(self, p: dict) -> None:
        """Store the current bus state as the expected state — device count,
        session-ID and the node→EDS assignments."""
        if not self.devices:
            self.log("MC   nothing to adopt — connect and scan first", "emcy0")
            return
        self.mc_ref = {
            "expected": len(self.devices),
            "session": self.mc["session"],
            "assignments": {str(d["node"]): d["eds"] for d in self.devices},
            "adopted": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.db.set("mc_ref", self.mc_ref)
        self.mc["expected"] = len(self.devices)
        self._reset_hb_monitor()  # newly adopted device set — drop stale alerts
        assigns = ", ".join(f"{d['node']:02d}→{d['eds'].removesuffix('.eds')}" for d in self.devices)
        self.log(f'MC   expected state adopted — {len(self.devices)} device(s), '
                 f'session-ID {self.mc["session"]}, EDS assignments: {assigns}')
    def _save_mc_opts(self) -> None:
        self.db.set("mc_opts", {k: self.mc[k]
                                for k in ("enabled", "autoStart", "autoReaddr", "scanStart",
                                          "teachFlow", "hbTimeoutMs")})

    def act_mc_toggle(self, p: dict) -> None:
        self.mc["enabled"] = not self.mc["enabled"]
        self._save_mc_opts()
        if self.mc["enabled"]:
            self._reset_hb_monitor()
            hint = "" if self.mc_ref else " — no expected state yet, adopt the current state first"
            self.log("MC   machine control activated" + hint)
        else:
            self.log("MC   machine control deactivated")

    def act_mc_opt(self, p: dict) -> None:
        key = p["key"]
        if key in ("autoStart", "autoReaddr", "scanStart"):
            self.mc[key] = not self.mc[key]
            self._save_mc_opts()

    def act_mc_set_hb_timeout(self, p: dict) -> None:
        try:
            ms = int(str(p["ms"]).strip())
        except (KeyError, ValueError):
            return
        self.mc["hbTimeoutMs"] = min(600_000, max(500, ms))
        self._save_mc_opts()

    def act_mc_verify(self, p: dict) -> None:
        if self.mc["busy"] or self.scan_busy:
            return
        if self._production_running():
            self.log("MC   scan & verify skipped — a production procedure is running", "emcy0")
            return
        if not self.connected:
            self.log("MC   scan & verify skipped — interface not connected", "emcy0")
            return
        if not self.mc_ref:
            self.log("MC   scan & verify skipped — no expected state adopted", "emcy0")
            return
        self.mc["busy"] = True
        self.log("MC   scan & verify against the expected state")
        self.spawn(self._mc_verify_task(self.mc_ref))

    async def _mc_verify_task(self, ref: dict, allow_teach: bool = True) -> None:
        try:
            await self._scan_async()  # F-4: a real scan, not the stale device list
            expected = int(ref.get("expected", self.mc["expected"]))
            assignments = ref.get("assignments")
            mismatches: list[str] = []
            if assignments is not None:
                mismatches = [
                    f"node {d['node']:02d} {assignments.get(str(d['node'])) or '—'} ≠ {d['eds']}"
                    for d in self.devices if assignments.get(str(d["node"])) != d["eds"]]
            found = len(self.devices)
            ok = found == expected and not mismatches
            self.mc.update(found=found, expected=expected,
                           result="ok" if ok else "mismatch", last=now_str()[:8])
            if ok:
                self.log(f'MC   {found}/{expected} devices · session-ID {self.mc["session"]} ✓ — expected state valid')
            else:
                detail = f" · {mismatches[0]}" if mismatches and found == expected else ""
                self.log(f'MC   {found}/{expected} devices — mismatch{detail}', "emcy0")
                # auto-addressing only while machine control is active (A-05);
                # never from a teach's own final verify (no loop)
                if allow_teach and self.mc["enabled"] and self.mc["autoReaddr"] \
                        and self.teach is None:
                    self.log("MC   validation failed — starting button-teach addressing")
                    self._start_teach(auto=True)
        finally:
            self.mc["busy"] = False
            self._changed()

    # -- button-teach addressing (A-05) -------------------------------------
    def _seed_packaged_testcases(self) -> None:
        """The test cases a plugin ships, into the folder the catalog reads.

        A device family's own cases belong with the plugin that knows the
        family, the same as its panels and its headers — a bench that has
        the plugin has the cases, without anyone copying a folder or
        running a converter. Same rule as the headers: what a plugin ships
        is written over on every start, and a file no plugin ships is left
        alone, which is where hand-written cases live.

        A case that has stopped shipping is not deleted. The folder is
        also somebody's, and guessing which files in it were once ours is
        exactly the bookkeeping the headers no longer do.

        Which plugin ships which file is remembered (``_tc_owner``): the
        case is read against that plugin's own headers when the catalog is
        loaded, and that has to hold on a start that copied nothing as well
        as on the one that did. The last plugin to ship a name is the one
        whose copy is in the folder, and is the one remembered.
        """
        folder = Path(self.paths.get("tc") or "")
        packaged = [(p.name, Path(d)) for p in self.plugins for d in p.testcase_dirs()]
        shipped = [(plugin, src) for plugin, src_dir in packaged if src_dir.is_dir()
                   for src in sorted(src_dir.glob("*.yaml"))]
        for plugin, src in shipped:
            self._tc_owner[src.name] = plugin
        if not packaged or not str(folder):
            return
        folder.mkdir(parents=True, exist_ok=True)
        for _plugin, src in shipped:
            dst = folder / src.name
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                shutil.copy2(src, dst)

    def _seed_default_flows(self) -> None:
        """Workspace flows dir with the shipped procedures — from the core
        package and from every plugin's flow_dirs() — written over on every
        start where they differ, the same rule as test cases, headers and
        EDS files. Kept as they were, an update brought its new procedure
        and the bench went on running the old one. A flow of one's own goes
        in under a name no package ships.

        Which names a plugin brought is remembered: that, and not the name
        itself, is what makes one of them the addressing procedure to
        prefer. The plugin it was is remembered too (``_flow_owner``),
        since a flow is read against the headers of the plugin that ships
        it."""
        self.flows_dir.mkdir(parents=True, exist_ok=True)
        sources: list[tuple[Path, str | None]] = [(Path(__file__).parent / "flows", None)]
        sources += [(d, p.name) for p in self.plugins for d in p.flow_dirs()]
        written: dict[str, bytes] = {}
        for packaged, plugin in sources:
            if not packaged.is_dir():
                continue
            for src in sorted(packaged.glob("*.yaml")):
                if plugin is not None:
                    self._plugin_flows.add(src.name)
                    self._flow_owner[src.name] = plugin
                dst = self.flows_dir / src.name
                data = src.read_bytes()
                # the same file from a second package has two shippers; a
                # different one under the same name replaces the first, and
                # whoever shipped that is no longer who the workspace has
                # the procedure from
                if written.get(src.name) != data:
                    self._flow_shippers[src.name] = []
                written[src.name] = data
                shipper = plugin or ""
                if shipper not in self._flow_shippers[src.name]:
                    self._flow_shippers[src.name].append(shipper)
                if not dst.is_file() or dst.read_bytes() != data:
                    dst.write_bytes(data)

    def _load_flow(self, name: str) -> tclib.TestCase | None:
        path = self.flows_dir / name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            self.log(f'MC   flow "{name}" not found in {self.flows_dir}', "emcy0")
            return None
        flow = tclib.parse_testcase(text, name, require_prefix=False,
                                    extensions=self._step_types,
                                    symbols=self._symbols_for_file(name, flow=True))
        if flow.error:
            self.log(f'MC   flow "{name}" invalid — {flow.error}', "emcy0")
            return None
        return flow

    def _flow_files(self) -> list[str]:
        try:
            return sorted(p.name for p in self.flows_dir.glob("*.yaml"))
        except OSError:
            return []

    def _addressing_flows(self) -> list[str]:
        """The flows that may be *the* addressing procedure: the ones that
        do not offer themselves as a button.

        A file is one or the other. A procedure with a button is one
        somebody presses when they want it — forcing a single device onto
        a known node-ID is not a way to address a machine, and it must not
        be selectable as one: auto re-address runs the selected procedure
        by itself, on a bus with every device still on it.
        """
        return [f for f, head in self._flow_headers().items()
                if not head["button"] and not head["production"]]

    def _flow_buttons(self) -> list[dict]:
        """The flows that ask for a button of their own — ``{file, label}``.

        A procedure somebody needs at the press of a key rather than as
        part of a run — force a single device onto a known node-ID, put a
        family into a service mode — is a sequence of frames like the
        addressing procedure is, and it belongs in a flow file for the
        same reasons: a vendor ships it, and whoever owns the bench can
        edit it without touching the tool. What the tool cannot work out
        is what to call it, so the file says (``button:``).
        """
        return [{"file": name, "label": head["button"]}
                for name, head in self._flow_headers().items()
                if head["button"] and not head["production"]]

    def _flow_origins(self) -> dict[str, list[str]]:
        """``{file: [plugin name, ...]}`` for the flows a package ships —
        "" stands for the bench itself. A file missing here is the
        workspace's own, shipped by nobody.

        A procedure addresses the devices of whoever wrote it: the frames
        in a vendor's flow are that family's, and the name on the row says
        "button-teach" or "fastscan", not for which devices. Which packages
        brought the file is the one thing the tool does know about that.
        """
        return {f: list(self._flow_shippers[f]) for f in self._flow_files()
                if self._flow_shippers.get(f)}

    def _flow_headers(self) -> dict[str, dict]:
        """``{file: header}`` of every flow in the folder, as
        ``tclib.flow_header`` reads it.

        Read from the folder, so a file that appeared or lost its button
        is the truth about what can be pressed — but only re-read when it
        changed on disk: this is asked for on every snapshot, and reading
        every flow ten times a second to find two lines of header is the
        kind of cost that never shows up in one place.

        The header alone, not the whole file: a flow with a broken step
        still has a name on its button, and pressing it is where that is
        said.
        """
        out: dict[str, dict] = {}
        for name in self._flow_files():
            try:
                info = (self.flows_dir / name).stat()
                stamp = (info.st_mtime_ns, info.st_size)
            except OSError:
                continue
            known = self._flow_header_cache.get(name)
            if known is None or known[0] != stamp:
                try:
                    text = (self.flows_dir / name).read_text(encoding="utf-8")
                except OSError:
                    continue
                self._flow_header_cache[name] = known = (stamp, tclib.flow_header(text))
            out[name] = known[1]
        return out

    def act_mc_flow(self, p: dict) -> None:
        """Select which addressing procedure (flow file) machine control runs."""
        name = p.get("file", "")
        if name in self._addressing_flows():
            self.mc["teachFlow"] = name
            self._save_mc_opts()
            self.log(f'MC   addressing procedure set to "{name}"')

    def act_mc_readdress(self, p: dict) -> None:
        """Operator-requested re-addressing — runs the selected procedure,
        or the one in ``file`` without selecting it: which procedure machine
        control falls back on is one choice, which one addresses the bus
        right now is another."""
        name = p.get("file") or ""
        if name and name not in self._addressing_flows():
            self.log(f'MC   "{name}" is not an addressing procedure', "emcy0")
            return
        self._start_teach(flow_file=name)

    def _start_teach(self, auto: bool = False, flow_file: str = "") -> None:
        """Teach in two modes. Operator-initiated (auto=False): open-ended
        across the address range — the flow's device bound is the range's
        upper node-id, the procedure ends via Addr-End/assignment running
        dry, and the freshly addressed bus is adopted as the new expected
        state. That is the escape hatch when the machine grew or shrank:
        bounded by a stale expected count, teach could never address more
        devices, and adopt needs the devices addressed first.
        Auto re-address after a failed verification (auto=True) stays
        bounded by the adopted count and verifies against it — it restores
        the expected state and must never silently adopt a shrunken bus,
        else a dead device would vanish from verification."""
        if self.teach is not None or self.scan_busy:
            return
        if not self.connected:
            self.log("MC   teach skipped — interface not connected", "emcy0")
            return
        if auto:
            expected = int(self.mc.get("expected") or 0)
            if expected < 1:
                self.log("MC   teach skipped — expected device count unknown "
                         "(adopt the current state first)", "emcy0")
                return
        else:
            expected = int(self.scan_range[1])
        flow = self._load_flow(flow_file or self.mc.get("teachFlow") or DEFAULT_FLOW)
        if flow is None:
            return
        self._teach_abort = False
        self.teach = {"step": 0, "of": len(flow.steps), "text": "starting…", "name": flow.name}
        self.spawn(self._teach_task(flow, expected, adopt_after=not auto))

    def act_mc_teach_abort(self, p: dict) -> None:
        if self.teach is not None:
            self._teach_abort = True
            # a flow waiting on the person at the bench is let go too, not
            # left waiting out its prompt's timeout after Abort — but only
            # its own: with a test run going, the open prompt is the run's
            if not self.running:
                self._answer("abort", {})

    def act_mc_procedure(self, p: dict) -> None:
        """Run one flow that declared a button, once.

        Not the addressing procedure and not a test case: a sequence
        somebody presses a key for. So it distributes no session, adopts
        nothing and verifies nothing afterwards — it runs the frames in
        the file and says how it went. A flow that needs a session
        identity is the addressing procedure and belongs on that button,
        where the session is made; here ``$session`` fails as it does
        anywhere else it cannot be answered.
        """
        name = p.get("file", "")
        if self.teach is not None or self.scan_busy:
            return
        if not any(b["file"] == name for b in self._flow_buttons()):
            self.log(f'MC   no procedure button for "{name}"', "emcy0")
            return
        if not self.connected:
            self.log(f'MC   "{name}" not started — interface not connected', "emcy0")
            return
        flow = self._load_flow(name)
        if flow is None:
            return
        self._teach_abort = False
        self.teach = {"step": 0, "of": len(flow.steps), "text": "starting…",
                      "name": flow.button or flow.name}
        self.spawn(self._procedure_task(flow))

    async def _procedure_task(self, flow: tclib.TestCase) -> None:
        # the same floor a teach and a case get: a look-back inside this
        # sequence sees nothing from before it started (_match_traced)
        self._sequence_started_at = time.monotonic()
        what = flow.button or flow.name
        self.log(f'MC   procedure "{what}" started')
        try:
            regs = {name: 0 for name in tclib.REGISTERS}
            builtins = {"node": 0, "expected": int(self.mc.get("expected") or 0),
                        "session": None}

            def on_step(idx: int, text: str) -> None:
                self.teach = {"step": idx, "of": len(flow.steps), "text": text,
                              "name": what}
                self._changed()

            status, why = await self._run_program(
                flow, flow.steps, 0, regs, builtins, 0, on_step,
                lambda: self._teach_abort)
            if status == "ok":
                self.log(f'MC   procedure "{what}" done')
            else:
                label = "aborted" if self._teach_abort else status.upper()
                reason = "by operator" if self._teach_abort else why
                self.log(f'MC   procedure "{what}" {label} — {reason}', "emcy0")
        finally:
            self.teach = None
            self._teach_abort = False
            self._changed()

    # -- production procedures (grade: production) ---------------------------
    # A flow marked `grade: production` is a procedure for the bench at the
    # end of a line rather than for development: flash a board, address it,
    # check it. The Production view lists these, each with the firmware
    # files it asks for (`inputs:`), and runs one at the press of a button.
    def _production_flows(self) -> list[dict]:
        chosen = self.db.get("flow_inputs", {})
        usable = {e["file"] for e in self._fw_catalog() if e["known"] and e.get("disk")}
        return [{"file": f, "name": head["name"] or f, "desc": head["desc"],
                 "inputs": [{"name": k, "label": label,
                             "value": v if (v := chosen.get(f, {}).get(k, "")) in usable else ""}
                            for k, label in head["inputs"].items()],
                 "last": self.production_last.get(f)}
                for f, head in self._flow_headers().items() if head["production"]]

    def _fw_file(self, name: str) -> bool:
        """A file in the firmware library a download can use: on disk, in a
        format an installed extension knows."""
        return bool(name) and any(e["file"] == name and e["known"] and e.get("disk")
                                  for e in self._fw_catalog())

    def act_flow_input(self, p: dict) -> None:
        """What was picked for one input of a production flow, kept per
        workspace, so the next run starts from it."""
        file, name, value = (str(p.get(k) or "") for k in ("file", "name", "value"))
        head = self._flow_headers().get(file)
        if not head or name not in head["inputs"] or (value and not self._fw_file(value)):
            return
        chosen = self.db.get("flow_inputs", {})
        chosen.setdefault(file, {})[name] = value
        self.db.set("flow_inputs", chosen)

    def act_flow_run(self, p: dict) -> None:
        """Run a production flow with the inputs picked for it.

        It runs the way an addressing run does, with a session of its own
        (a board taught by the procedure stores it) and its progress where
        the addressing shows it, which also keeps machine control from
        re-addressing in the middle of it. Nothing is adopted or verified
        afterwards: what the procedure leaves on the bus is its business.
        """
        file = str(p.get("file") or "")
        head = self._flow_headers().get(file)
        if not head or not head["production"]:
            self.log(f'PROD "{file}" is not a production procedure', "emcy0")
            return
        what = head["name"] or file
        if self.teach is not None or self.scan_busy or self.running or self.swdl_run:
            self.log(f'PROD "{what}" not started — the bench is busy', "emcy0")
            return
        if not self.connected:
            self.log(f'PROD "{what}" not started — interface not connected', "emcy0")
            return
        chosen = self.db.get("flow_inputs", {}).get(file, {})
        inputs = {k: chosen.get(k, "") for k in head["inputs"]}
        if missing := [head["inputs"][k] for k, v in inputs.items() if not self._fw_file(v)]:
            self.log(f'PROD "{what}" not started — choose {", ".join(missing)} first', "emcy0")
            return
        flow = self._load_flow(file)
        if flow is None:
            return
        self._teach_abort = False
        self.production_last.pop(file, None)
        self.teach = {"step": 0, "of": len(flow.steps), "text": "starting…",
                      "name": flow.name, "file": file, "say": ""}
        # a failure ends the run where it happened, unless the file asks to
        # go on to its own clean-up (on_fail: continue + jump_on_error):
        # going on by default would start the next download after a failed one
        self.spawn(self._production_task(flow, file, inputs,
                                         on_to_the_end=head["on_fail"] == "continue"))

    async def _production_task(self, flow: tclib.TestCase, file: str, inputs: dict,
                               on_to_the_end: bool = False) -> None:
        self._sequence_started_at = time.monotonic()
        session = self.addressing.new_session(self.db) if self.addressing else None
        self.log(f'PROD "{flow.name}" started'
                 + "".join(f" · {k} {v}" for k, v in inputs.items()))
        say = ""  # what the flow's last `log` step told the person at the bench
        failed_at = None  # ... when its first failure happened, which a clean-up outlives
        try:
            regs = {name: 0 for name in tclib.REGISTERS}
            builtins = {"node": 0, "expected": int(self.mc.get("expected") or 0),
                        "session": session, "inputs": inputs}

            def on_step(idx: int, text: str) -> None:
                nonlocal say, failed_at
                if failed_at is None and builtins.get("failed"):
                    failed_at = say
                if 0 < idx <= len(flow.steps) and "log" in flow.steps[idx - 1]:
                    say = text
                self.teach = {"step": idx, "of": len(flow.steps), "text": text,
                              "name": flow.name, "file": file, "say": say}
                self._changed()

            status, why = await self._run_program(
                flow, flow.steps, 0, regs, builtins, 0, on_step,
                lambda: self._teach_abort, allow_continue=on_to_the_end)
            if status == "ok":
                self.production_last[file] = {"ok": True, "text": say or "done"}
                self.log(f'PROD "{flow.name}" done')
            else:
                label = "aborted" if self._teach_abort else status.upper()
                reason = "by operator" if self._teach_abort else why
                # where it stood: what the flow last told the operator
                phase = say if failed_at is None else failed_at
                where = f" at \"{phase}\"" if phase else ""
                self.production_last[file] = {"ok": False, "text": f"{label}{where} — {reason}"}
                self.log(f'PROD "{flow.name}" {label} — {reason}', "emcy0")
        finally:
            self.teach = None
            self._teach_abort = False
            self._changed()

    async def _swdl_step(self, val: dict, node: int, regs: dict, builtins: dict,
                         should_stop) -> tuple[str, str]:
        """``swdl``: one firmware download to one device, waited for — the
        file and the device are resolved here, the download is
        ``_swdl_download``'s."""
        file = _input_file(val["file"], builtins)
        if not self._fw_file(file):
            return "fail", (f"swdl: {file or val['file']} is not a firmware file in the "
                            "library that an installed extension knows")
        n = _resolve(val["node"], regs, builtins) if "node" in val else node
        if not n and len(self.devices) == 1:
            n = self.devices[0]["node"]
        dev = next((d for d in self.devices if d["node"] == n), None)
        if dev is None:
            return "fail", (f"swdl: no device on node {n} — scan first" if n else
                            "swdl: which device? Name a node, or scan a bus with exactly one")
        return await self._swdl_download(file, [n], val.get("mode", "sdo"), should_stop)

    async def _swdl_download(self, file: str, nodes: list[int], mode: str,
                             should_stop) -> tuple[str, str]:
        """One download of ``file`` to these devices — one after another by
        SDO, all at once by PDO — waited for, with the page's own selection
        put back afterwards. The ``swdl`` step and the MCP tool both end
        here; the devices are known to be on the bus."""
        if self.swdl_run:
            return "error", "swdl: a download is already running"
        if self.adapter != "demo" and isinstance(self._swdl, SimSwdlStrategy):
            return "error", "swdl: no vendor download protocol installed"
        kept = ({d["node"]: d["sel"] for d in self.devices}, self.fw_sel, self.swdl_mode)
        for d in self.devices:
            d["sel"] = d["node"] in nodes
        self.fw_sel, self.swdl_mode = file, mode
        stopping = False
        try:
            self._swdl.start(self)
            if not self.swdl_run:
                return "fail", f"swdl: {file} did not start — the log says why"
            while self.swdl_run:
                if (should_stop() or not self.connected) and not stopping:
                    self._swdl.stop(self)  # it finishes cleanly, then says so
                    stopping = True
                self._drain_frames()  # a rejected header is told by EMCY
                await asyncio.sleep(0.2)
        finally:
            sel, self.fw_sel, self.swdl_mode = kept
            for d in self.devices:
                d["sel"] = sel.get(d["node"], False)
            self._changed()
        if stopping:
            said = "; ".join(e for n in nodes if (e := self.swdl_err.get(n)))
            return "error", ("connection lost" if not self.connected else "aborted") + (
                f" — {said}" if said else "")
        # each device on its own: "done" from the strategy, not the absence of an error —
        # a download whose task died leaves no error behind
        bad = [n for n in nodes if self.swdl_err.get(n) or self.swdl_phase.get(n) != "done"]
        if bad:
            return "fail", f"swdl {file} " + "; ".join(
                f"node {n:02d}: {self.swdl_err.get(n) or 'did not finish'}" for n in bad)
        return "ok", f"{file} on " + ", ".join(f"node {n:02d}" for n in nodes)

    def act_demo_press(self, p: dict) -> None:
        """Demo mode only: simulate the operator pressing a device button."""
        if self.adapter == "demo":
            self._demo_bus.press_button()

    async def _teach_task(self, flow: tclib.TestCase, expected: int,
                          adopt_after: bool = False) -> None:
        # session identity is vendor-specific — without an addressing
        # provider (plugin) the run has none, and flows that reference
        # $session fail with a clear message instead
        # a flow is a sequence like a case is, and its look-backs get the
        # same floor: nothing from before it started — see _match_traced
        self._sequence_started_at = time.monotonic()
        session = self.addressing.new_session(self.db) if self.addressing else None
        via = f", new session {_bytes_str(session)}" if session is not None else ""
        how = f"up to {expected} device(s) (address range)" if adopt_after \
            else f"{expected} device(s)"
        self.log(f'MC   teach started — {how}, flow "{flow.name}"{via}')
        try:
            regs = {name: 0 for name in tclib.REGISTERS}
            builtins = {"node": 0, "expected": expected, "session": session}

            def on_step(idx: int, text: str) -> None:
                self.teach = {"step": idx, "of": len(flow.steps), "text": text, "name": flow.name}
                self._changed()

            status, why = await self._run_program(
                flow, flow.steps, 0, regs, builtins, 0, on_step,
                lambda: self._teach_abort)
            if status != "ok":
                label = "aborted" if self._teach_abort else status.upper()
                reason = "by operator" if self._teach_abort else why
                self.log(f"MC   teach {label} — {reason}", "emcy0")
                return
            if session is not None:
                self.mc["session"] = _bytes_str(session)
                if self.mc_ref:  # the expected state follows the re-addressing
                    self.mc_ref["session"] = self.mc["session"]
                    self.db.set("mc_ref", self.mc_ref)
                self.log(f'MC   teach complete — session {self.mc["session"]} distributed')
            else:
                self.log("MC   teach complete")
            if adopt_after:
                # operator-declared count: the freshly addressed bus IS the
                # machine now — scan and adopt it as the new expected state
                await self._scan_async()
                if self.devices:
                    self.act_mc_adopt({})
                else:
                    self.log("MC   teach done but scan found nothing — expected state unchanged", "emcy0")
            elif self.mc_ref:
                self.mc["busy"] = True
                self.log("MC   scan & verify against the expected state")
                await self._mc_verify_task(self.mc_ref, allow_teach=False)
        finally:
            self.teach = None
            self._teach_abort = False
            self._changed()

    def startup(self) -> None:
        """Machine-control behaviour on server start: restore the remembered
        on/off state instead of force-activating — autoStart off always
        starts deactivated."""
        if not (self.mc.get("autoStart") and self.mc["enabled"]):
            self.mc["enabled"] = False
            return
        if not self.mc_ref:
            self.mc["enabled"] = False
            self.log("MC   startup — machine control stays off, no expected state adopted")
            return
        self.log("MC   startup — machine control restored "
                 f"({int(self.mc_ref.get('expected', 0))} device(s) expected)")
        if self.mc.get("scanStart"):
            if self.connected:
                self.act_mc_verify({})
            else:
                self.log("MC   startup scan skipped — connect the interface, then scan & verify")

    # -- bench instruments (power supply) ------------------------------------
    # A supply the tool can set is what keeps an under-voltage case
    # automated: without it the case degrades to "operator, turn the knob".
    # Nothing here polls — the box reads when the operator asks and after
    # it has changed something itself.
    def _psu_connect(self, port: str, announce: bool = True) -> bool:
        """Reconnect to a remembered port. No probing of other ports —
        writing to a serial port that might be the CAN adapter is not a
        way to look around."""
        if not port:
            return False
        try:
            found = instruments.connect(port, opener=self._psu_opener)
        except Exception as exc:
            self.psu_error = str(exc)
            found = None
        if found is None:
            if announce:
                self.log(f"PSU  nothing answered on {port}", "emcy0")
            return False
        self.psu, idn = found
        self.psu_error = ""
        self.db.set("psu_port", port)
        self._psu_read()
        self._tool_filter_follow()
        if announce:
            self.log(f"PSU  {self.psu.name} on {port} — {idn}")
        return True

    def _psu_read(self) -> None:
        if self.psu is None:
            return
        try:
            self._psu_state = self.psu.state()
            self.psu_error = ""
        except Exception as exc:      # the port can vanish mid-session
            self.psu_error = str(exc)
            self._psu_state = None

    def _psu_data(self) -> dict | None:
        """Snapshot form. Values are the instrument's *set* values, which
        is why the UI labels them that way — a set voltage is not a
        measurement of what the terminals are doing."""
        if self.psu is None:
            return {"found": False, "error": self.psu_error} if self.psu_error else None
        st = self._psu_state
        base = {"found": True, "name": self.psu.name, "error": self.psu_error,
                "sidebar": self.psu_sidebar}
        if st is None:
            return base | {"port": self.psu.link.port, "channels": []}
        return base | {
            # vendor and model as two fields rather than one string: the
            # box sets them in different weights, and a driver that knows
            # only one of the two must not print a stray space
            "vendor": st.vendor, "model": st.model, "sn": st.serial, "fw": st.firmware,
            "port": st.port, "output": st.output, "raw": st.raw,
            "channels": [{"volt": ch.volt, "curr": ch.curr, "limit": ch.limit,
                          "mvolt": ch.meas_volt, "mcurr": ch.meas_curr,
                          "extra": ch.extra} for ch in st.channels]}

    def act_psu_search(self, p: dict) -> None:
        try:
            found = instruments.discover(opener=self._psu_opener, ports=self._psu_ports)
        except Exception as exc:
            self.psu_error = str(exc)
            self.log(f"PSU  search failed — {exc}", "emcy0")
            return
        if found is None:
            self.psu_error = "no known power supply found"
            self.log("PSU  no known power supply found on the serial ports", "emcy0")
            return
        psu, idn = found
        self.psu, self.psu_error = psu, ""
        self.db.set("psu_port", psu.link.port)
        self._psu_read()
        self._tool_filter_follow()
        self.log(f"PSU  {psu.name} on {psu.link.port} — {idn}")

    def act_psu_sidebar_toggle(self, p: dict) -> None:
        """Show the supply in the sidebar, or stop showing it. A view
        preference, so it is remembered and says nothing in the log."""
        self.psu_sidebar = not self.psu_sidebar
        self.db.set("psu_sidebar", self.psu_sidebar)

    def act_psu_refresh(self, p: dict) -> None:
        self._psu_read()

    def act_psu_release(self, p: dict) -> None:
        """Hand the port back — another program on this machine may need
        it, and holding it open would be the reason it cannot have it."""
        if self.psu is not None:
            self.psu.close()
            self.log(f"PSU  released {self.psu.link.port}")
        self.psu, self._psu_state, self.psu_error = None, None, ""
        self.db.set("psu_port", "")
        self._tool_filter_follow()

    def act_psu_output(self, p: dict) -> None:
        if self.psu is None:
            return
        on = bool(p.get("on"))
        try:
            self.psu.set_output(on)
        except Exception as exc:
            self.psu_error = str(exc)
            self.log(f"PSU  output {'on' if on else 'off'} failed — {exc}", "emcy0")
            return
        self.log(f"PSU  output {'on' if on else 'off'}")
        self._psu_read()

    def act_psu_set(self, p: dict) -> None:
        if self.psu is None:
            return
        ch = int(p.get("ch") or 1)
        try:
            if p.get("volt") not in (None, ""):
                volts = float(p["volt"])
                self.psu.set_voltage(ch, volts)
                self.log(f"PSU  channel {ch} → {volts:g} V")
            if p.get("curr") not in (None, ""):
                amps = float(p["curr"])
                self.psu.set_current(ch, amps)
                self.log(f"PSU  channel {ch} → {amps:g} A")
        except ValueError:
            self.log(f'PSU  channel {ch} unchanged — "{p.get("volt") or p.get("curr")}"'
                     " is not a number", "emcy0")
            return
        except Exception as exc:
            self.psu_error = str(exc)
            self.log(f"PSU  channel {ch} unchanged — {exc}", "emcy0")
            return
        self._psu_read()

    # -- objects -------------------------------------------------------------
    def _target_node(self) -> int:
        sel = self.sel_devices
        return sel[0]["node"] if sel else 1

    def remember(self, key: str, value: str, node: int | None = None) -> None:
        """A read of the selected device answered: keep the value everywhere
        it is kept — the table, how old it is, and the workspace database
        under the device's serial number, which is what brings it back
        when this device is selected again.

        `node` names the device that answered, for a read that may finish
        after the selection has moved on — one running off the event loop,
        or a re-read scheduled for later. Its value goes under that
        device's serial number, and into the table only while that device
        is still the one the table shows. Without it, a box read or a
        display re-read that outlasted a device switch put one device's
        values under the other, on the page and in the database, and the
        wrong display came back on every switch after that.

        The one way in, for the core and for plugins alike. There used to
        be five: two wrote the database, three wrote the table only, and a
        device switched away from came back with whatever the two had
        happened to catch — the display a plugin had just read was gone.
        A device that answers no serial number is remembered for the
        session only; every such device would otherwise share one set.

        It also retires whatever the bus buffer still holds for the same
        object. That buffer is flushed with the moment of the flush, not of
        the frame, and this read's own answer reaches it only when the next
        tick drains the interface — so until then it holds the value from
        *before* the read. Flushed in that window, on a device switch or at
        shutdown, it put the device back one read: every session opened on
        the display as it was before the last refresh.
        """
        sel = self.sel_devices
        shown = sel[0] if sel else None
        dev = shown if node is None else next(
            (d for d in self.devices if d["node"] == node), None)
        if node is None or (shown is not None and shown["node"] == node):
            self.obj_vals[key] = value
            self.obj_vals_at[key] = time.monotonic()
            self.obj_held.pop(key, None)
        if dev is not None and dev["sn"] != NO_SERIAL:
            self.db.remember_value(dev["sn"], key, value, _stamp())
            self._seen_dirty.discard((self._identity(dev["node"]), key))

    def _identity(self, node: int) -> str:
        """What a value seen at a node belongs to: the device's serial
        number, or the node itself where the scan learned none."""
        dev = next((d for d in self.devices if d["node"] == node), None)
        if dev is not None and dev.get("sn") and dev["sn"] != NO_SERIAL:
            return str(dev["sn"])
        return f"node:{node}"

    def _flush_seen(self) -> None:
        """Write what the bus carried past since the last time.

        Only values with a serial number behind them — "node:3" is not a
        device, it is where one happened to be — and only the changed
        ones, in one transaction.
        """
        rows = [(ident, key, self.seen_vals[(ident, key)][0], _stamp())
                for ident, key in self._seen_dirty
                if not ident.startswith("node:") and (ident, key) in self.seen_vals]
        self._seen_dirty.clear()
        self._seen_flushed_at = time.monotonic()
        if rows:
            self.db.remember_values(rows)

    def act_obj_read(self, p: dict) -> None:
        idx, sub = p["idx"], p["sub"]
        node = self._target_node()
        res = self.bus.sdo_read(node, idx, sub)
        key = f"{idx}:{sub}"
        if res.ok:
            self.remember(key, res.value)
            self.log(f"SDO  read {idx}:{sub} → {res.value} (node {node})", "sdo")
        else:
            self.log(f"SDO  read {idx}:{sub} ✗ abort {res.abort} (node {node})", "emcy0")

    def act_obj_set(self, p: dict) -> None:
        """Value typed into the object table / favorites: staged in
        obj_vals — the next Write sends it. No bus traffic by itself.

        Input is resolved here rather than on write, so the field shows
        what it became before anything reaches the device: "0x2A", "42",
        a symbol name from the device's own headers, or several joined
        with "+" for a flag register. Unreadable input is refused and
        logged — staging text that only fails later, mid-write, is the
        one outcome worth avoiding.
        """
        key = f"{p['idx']}:{p['sub']}"
        text = str(p.get("val", ""))
        if not text.strip():
            self._stage(key, "")
            return
        info = self._object_info(self._target_node(), p["idx"], p["sub"])
        if info is not None and info.takes_text and self._stage_typed_text(key, text):
            return
        owner = self._owner()
        try:
            value = parse_value(text, self._fields_for(key, owner), self._symbols_of(owner))
        except ValueError as exc:
            self.log(f"OBJ  {key} ← {text!r} rejected — {exc}", "emcy0")
            return
        # a box that shows a negative has to accept one back. Stored as the
        # two's complement of the object's own width, because that is the
        # only width at which a two's complement is itself — the digits of
        # whatever the last read happened to answer are not it
        bits = info.signed_bits if info is not None else 0
        if value < 0:
            if not bits:
                self.log(f"OBJ  {key} ← {text!r} rejected — the EDS declares this "
                         "object unsigned", "emcy0")
                return
            if value < -(1 << (bits - 1)):
                self.log(f"OBJ  {key} ← {text!r} rejected — does not fit in {bits} "
                         "signed bits", "emcy0")
                return
            value += 1 << bits
        # a positive number is taken at face value even where it is above
        # the signed half of the range: with the table in hex, 0xFE0C is
        # what the box *shows* for -500, and a field that will not accept
        # back what it just printed is worse than one that is strict
        self._stage(key, f"0x{value:0{self._staged_width(key, info, bits)}X}")

    def _stage_typed_text(self, key: str, typed: str, size: int = 0) -> bool:
        """What was typed into the box of a string object, staged as its
        characters. False where it was not text, and the caller goes on as
        with any other object.

        The box shows a string as the word it is, so the word is what it
        takes back: ``Hello`` is five characters, and ``30`` is the two
        characters and not the number thirty. Two spellings mean something
        else. ``0x…`` is the bytes written as the number they are, as the
        table always took them — a string that is not printable is shown
        that way, and a box has to accept what it prints. And quotes are
        not part of the text: ``"0x10"`` is four characters, ``""`` is the
        empty string, and spaces at either end count inside them.

        ``size`` fills the text up with zero bytes (``_text_to_hex``).
        """
        typed = typed.strip()
        quoted = len(typed) >= 2 and typed[0] == typed[-1] == '"'
        if not quoted and typed[:2].lower() == "0x" and _typed_number(typed) is not None:
            return False
        try:
            value = _text_to_hex(typed[1:-1] if quoted else typed, size)
        except ValueError as exc:
            self.log(f"OBJ  {key} ← {typed!r} rejected — {exc}", "emcy0")
            return True
        self._stage(key, value)
        return True

    def _stage(self, key: str, value: str) -> None:
        """A value the operator set and has not written: into the table,
        with what the device was last known to hold kept beside it."""
        self.obj_held.setdefault(key, self.obj_vals.get(key))
        self.obj_vals[key] = value
        if value:
            self.obj_vals_at[key] = time.monotonic()

    def device_value(self, key: str) -> str | None:
        """What the device was last known to hold at ``key`` — the table's
        value, or the one from before the operator staged another over it.
        For a view that mirrors the device: a staged value is an intention,
        and a picture that followed it would show a state the device is
        not in. None for an object nothing is known of."""
        if key not in self.obj_vals:
            return None
        return self.obj_held[key] if key in self.obj_held else self.obj_vals[key]

    def _staged_width(self, key: str, info: ObjectInfo | None, bits: int) -> int:
        """How many hex digits a staged value is written with.

        The object's own width wherever it is known, because that is what
        the download will carry and because a two's complement is only
        itself at its own width. What was read last is the fallback and
        was once the only rule, which made the spelling of a staged value
        depend on whether anybody had read the object first.
        """
        if bits:
            return bits // 4
        if info is not None and info.width:
            return info.width * 2
        return len(self.obj_vals.get(key, "").removeprefix("0x")) or 2

    @staticmethod
    def _pad_hex(value: str, width_bytes: int) -> str:
        """Normalize a typed value to the object's byte width, so the SDO
        download carries the length the EDS declares ("0x42" as U16 ->
        "0x0042" -> 2 bytes on the wire; the bus layer sizes the transfer
        from the digit count). Longer values are never truncated — the
        device's abort is more honest than silently dropped bytes.

        The value is read the way a person writes one: hex only with an
        explicit ``0x`` (see ``_typed_number``). This box used to read
        everything as hex, so typing 30 wrote forty-eight — and a field
        that quietly means something else than it says is worse on a bench
        than one that refuses.
        """
        num = _typed_number(value)
        if num is None:
            return value              # a string value (device name) — untouched
        if num < 0 or width_bytes <= 0:
            return value
        digits = max(width_bytes * 2, (num.bit_length() + 3) // 4)
        return f"0x{num:0{digits}X}"

    def _eds_of(self, node: int) -> str:
        """The EDS file assigned to a node, or "" — "—" is the registry's
        way of writing "none", and loading it would be a missing file."""
        eds = next((d["eds"] for d in self.devices if d["node"] == node), "")
        return "" if eds in ("", "—") else eds

    def _object_info(self, node: int, idx: str, sub: str) -> ObjectInfo | None:
        """What the EDS assigned to this node says about one object.

        The one question the panel, the table, the trace and the write
        path all used to ask separately — each with its own copy of the
        CiA-301 type numbers, and two of those copies disagreed. None
        where there is no EDS or no such object in it; every caller then
        treats the value as the plain unsigned word it always was, which
        is what they all did before anything was asked.
        """
        want_i, want_s = _addr_int(idx), _addr_int(sub)
        if want_i is None:
            return None
        od = self._ods.load(self._eds_of(node)) if self._eds_of(node) else None
        return object_info(od, want_i, want_s or 0)

    def _sel_info(self, idx: str, sub: str) -> ObjectInfo | None:
        """The same for the selected device — what a report line and the
        object table are written about."""
        dev = self.sel_devices[0] if self.sel_devices else None
        if dev is None:
            return None
        want_i, want_s = _addr_int(idx), _addr_int(sub)
        if want_i is None:
            return None
        return object_info(self._ods.load(dev["eds"]), want_i, want_s or 0)

    def act_obj_write(self, p: dict) -> None:
        """The staged value to every selected device, like a firmware
        download: one that cannot take it answers with an abort, and the
        others are not held back by it. It used to reach the first one
        only, while the selection said all of them."""
        idx, sub = p["idx"], p["sub"]
        key = f"{idx}:{sub}"
        staged = p.get("val") or self.obj_vals.get(key) or ""
        if not staged:
            catalog, _groups, _hint = self._object_catalog()
            for rows in catalog.values():
                for r in rows:
                    if r[0] == idx and r[1] == sub:
                        staged = r[5]
        for node in [d["node"] for d in self.sel_devices] or [self._target_node()]:
            # padded to each device's own width: two EDS may not agree
            info = self._object_info(node, idx, sub)
            value = self._pad_hex(staged, info.width if info else 0)
            if info is not None and info.takes_text and value[:2].lower() != "0x":
                # the text of an EDS default that nobody read or typed
                # over: the bus takes a number, and "Hello" is none
                try:
                    value = _text_to_hex(value)
                except ValueError as exc:
                    self.log(f"SDO  write {idx}:{sub} ← {value!r} rejected — {exc} "
                             f"(node {node})", "emcy0")
                    continue
            res = self.bus.sdo_write(node, idx, sub, value)
            if res.ok:
                # a write the device accepted is what it holds now — remembered
                # the same way a read is
                self.remember(key, value, node)
                self.log(f"SDO  write {idx}:{sub} ← {value} (node {node})", "sdo")
            else:
                self.log(f"SDO  write {idx}:{sub} ✗ abort {res.abort} (node {node})", "emcy0")

    # -- object panels (a device's values as named boxes) ---------------------
    def _panel(self):
        """The panel for the selected device, or None.

        A panel that names the devices it is for beats one that takes
        every device: the core ships a general-purpose panel of the
        objects CiA 301 makes mandatory, so the view is never an empty
        promise, and a vendor panel has to be able to replace it rather
        than queue behind it. Among equals the first wins, and plugin
        panels are asked before the core's own (see ``_obj_panels``).

        And a panel for the device's EDS beats one for its name: the EDS
        says which object dictionary the device has, and a device that
        went into its bootloader keeps the firmware's name with another
        one (``_recheck_eds``).
        """
        sel = self.sel_devices
        if not sel:
            return None
        fits = [p for p in self._obj_panels if p.matches(sel[0])]
        ranked = sorted(fits, key=lambda p: (not p.match, "eds" not in p.match))  # stable
        return ranked[0] if ranked else None

    def _panel_open(self, panel, group) -> bool:
        """Whether a box is unfolded. The spec says how it opens the first
        time; what the operator folded away afterwards outranks it."""
        return self.panel_open.get(f"{panel.name}/{group.title}", not group.collapsed)

    def _panel_field(self, idx: str, sub: str, bit=None, flag: bool = False,
                     lane: str = ""):
        """The field a click came from.

        Address alone does not name one: a status word is exactly the case
        where several fields sit on the same object — a mode lane, the
        selection beside it, the flags beside that — so what kind of
        control it was, which bit, and which lane decide between them. A
        click that names no lane takes the first, which is every object
        with only one.
        """
        panel = self._panel()
        if panel is None:
            return None
        key = f"{idx}:{sub}"
        # parts included: a part is a row somebody can click, and it sits
        # on the object of the row above it rather than on one of its own
        want = [f for g in panel.groups for p in g.fields
                for f in p.every if f.key == key]
        if flag:
            return next((f for f in want if f.widget == "flag"
                         and (bit is None or f.bit == int(bit))), None)
        rest = [f for f in want if f.widget != "flag"]
        if lane:
            return next((f for f in rest if f.lane == lane), None)
        return next(iter(rest), None)

    def _panel_enum(self, key: str, lane: str = "", owner: str = ""):
        """The symbol table behind an enum field: the field a plugin
        declared for this object (``object_fields``), or None — the one the
        plugins that may speak for ``owner``'s devices declared.

        The names come from the device's own headers that way, so a panel
        says ``widget: enum`` and gets whatever the firmware calls those
        values — a list written into the panel file instead would be a
        second copy to keep in step with the first.

        ``lane`` picks one of them, for the objects that carry several: a
        status word assembled out of a mode, a selection and a keylock is
        one object with three names in it, and a box that could only ever
        show the first of them showed a third of the word and said nothing
        about the rest. Without a name the first non-flag field wins,
        which is what a single-lane object wants.

        The name is the field's table, or its label where it has one. A
        table name is the firmware's own word for what the lane holds and
        needs nothing invented alongside it; a label is what tells three
        lanes of the same table apart, which is the case a table name
        cannot cover — three colours of one LED enum.
        """
        fields = [f for f in self._fields_for(key, owner) if not f.flags]
        if lane:
            return next((f for f in fields if lane in (f.label, f.table)), None)
        return next(iter(fields), None)

    def _panel_value(self, key: str, node: int) -> tuple[str | None, str, float]:
        """The freshest thing known about an object: what was read or
        staged, or what the bus carried past since — value, where it came
        from, and how many seconds ago.

        The newer wins, which puts the two in the right order by itself. A
        value the operator typed a moment ago is newer than a PDO from
        before it, so typing is not overwritten; a PDO from a second ago
        is newer than a read from ten minutes back, so the box follows the
        device without asking it anything.
        """
        mine, mine_at = self.obj_vals.get(key), self.obj_vals_at.get(key, 0.0)
        theirs, theirs_at = self.seen_vals.get((self._identity(node), key), (None, 0.0))
        now = time.monotonic()
        if theirs is not None and theirs_at >= mine_at:
            return theirs, "bus", now - theirs_at
        if mine is None:
            return None, "", 0.0
        # no moment attached: the value came back out of the database when
        # the device was selected, and "read just now" is the one thing it
        # was not
        if not mine_at:
            return mine, "db", 0.0
        return mine, "read", now - mine_at

    def _quantity(self, key: str, own: Quantity | None = None, owner: str = "") -> Quantity:
        """What a value at this address means physically.

        What the caller states itself where it states anything — a panel
        field's own ``unit``/``scale`` is written for that box. Otherwise
        what a plugin declared for the address, which is a fact about the
        device rather than about one view of it: a panel that repeated it
        would be the same fact written down twice, kept in step by hand.
        Of the plugins that may speak for ``owner``'s devices: the same
        address is something else on another family's.
        """
        if own is not None and own.stated:
            return own
        return self._unit_for(key, owner) or own or Quantity()

    def _panel_field_view(self, f, node: int) -> dict:
        raw, src, age = self._panel_value(f.key, node)
        info = self._object_info(node, f.idx, f.sub)
        bits = info.signed_bits if info is not None and f.widget == "number" else 0
        # every name, unit and table below is the one of the family this
        # device belongs to — the panel is drawn for one device
        owner = self._owner(node)
        symbols = self._symbols_of(owner)
        # a text object is a word, whatever the wire carried it as; the
        # widgets below all mean numbers, so this is the whole of it. A
        # value that is already a word — the trace decodes SDO answers and
        # stores one — passes through, since it does not parse as hex
        # what the device itself calls this object, for the hover: a box
        # labels a row the way the file's author reads it, and at a narrow
        # window that label is the first thing the row cuts off. The name
        # rule is the one every other view uses — the firmware's word for
        # it, the EDS's where no plugin has one (_label)
        name = self._label(f.idx, f.sub, info.name if info is not None else "", owner)
        if raw and f.widget == "number" and info is not None and info.is_text:
            text = _string_text(raw)
            return {"idx": f.idx, "sub": f.sub, "label": f.label, "unit": "",
                    "name": name, "wo": info.access == "wo",
                    "rw": f.rw, "widget": "number", "val": str(raw) if text is None else text,
                    "src": src, "age": round(age, 1)}
        # a unit and a scale belong to a number; the widgets that mean a
        # name or a bit reject them in the file, and must not pick one up
        # from a plugin's declaration either
        q = self._quantity(f.key, f.quantity, owner) if f.widget == "number" else f.quantity
        # a field the file calls a register is shown as one: the bit
        # pattern written the way its documentation writes it, padded to
        # the object's own width so a byte stays two digits. Display only —
        # what is typed back is read by the one rule the whole bench reads
        # typed numbers by, and 20 is twenty in this box like in every
        # other. The 0x the box prints is what makes that round-trip: type
        # back what you see and it means what it showed
        register = _typed_number(raw or "") if f.base == "hex" else None
        out = {"idx": f.idx, "sub": f.sub, "label": f.label, "unit": q.unit,
               "name": name,
               "rw": f.rw, "widget": f.widget, "base": f.base,
               # an object the EDS says is write-only has nothing to fetch:
               # the SDO could only abort, and a ⟳ that can only fail is a
               # button offering to break something
               "wo": info is not None and info.access == "wo",
               "val": (format_number(register, "hex", (info.width * 2) if info else 0)
                       if register is not None else q.show(raw, bits)),
               # where the number comes from and how old it is: a value a
               # PDO carried past three minutes ago must not look like a
               # reading taken just now
               "src": src, "age": round(age, 1)}
        # every reading of the number for the tooltip — hex, decimal, and
        # the symbolic one where a plugin declared fields. A panel prints
        # decimal because that is what its units are read in, which is
        # exactly why the other readings have to stay one hover away
        # (the same `alternatives` the object table and favourites use)
        shown = _typed_number(raw or "")
        if shown is not None:
            out["alt"] = alternatives(shown, self._fields_for(f.key, owner),
                                      symbols, len((raw or "").removeprefix("0x")) or 2,
                                      info.signed(shown) if info is not None else None)
        value = _typed_number(raw or "") or 0
        if f.widget == "flag":
            out["on"] = bool(value >> f.bit & 1)
            out["bit"] = f.bit
        elif f.widget == "enum":
            field = self._panel_enum(f.key, f.lane, owner)
            # sent back on a pick: several lanes can sit on one object, and
            # the address alone would stage whichever the core listed first
            out["lane"] = f.lane
            table = symbols.tables.get(field.table, {}) if field else {}
            shift = field.resolved_shift(symbols) if field else 0
            # every choice sheds the prefix it shares with its table: a
            # table name repeated on all four of them says nothing the one
            # open dropdown does not already say, and costs the width the
            # word itself needs — the same reason describe_object drops it
            # from an object's name. removeprefix, so a table whose members
            # are named otherwise keeps them whole.
            prefix = f"{field.table}_" if field else ""
            # only what this lane can hold. Several lanes of one register
            # share a table — the sensor's two bits, the run monitoring's
            # two, a permanent bit — and offering a neighbour's choice
            # here would write it into these bits, where the mask cuts it
            # down to something nobody picked
            out["options"] = [[str(sym.value), sym.name.removeprefix(prefix)]
                              for sym in table.values()
                              if sym.value << shift & ~field.mask == 0]
            # An object nobody has asked about yet has no reading, and the
            # zero a missing value falls back to is a state most tables
            # name: an untouched page claimed the device was in whatever
            # its table calls 0 — "None", "Off" — with the same confidence
            # as a value that had actually come back. Empty says the one
            # true thing about it, and reads as the dash the other widgets
            # show.
            known = _typed_number(raw or "") is not None
            out["val"] = (str(field.extract(value, symbols))
                          if field and known else "" if field else out["val"])
            # a value no symbol names is still a fact about the device, so
            # it is shown rather than snapped to the nearest name — as the
            # bare hex it is. It used to carry a "?", which said only that
            # the bench had nothing to add and left the reader wondering
            # whether the number itself was in doubt
            current = _typed_number(out["val"] or "")
            if current is not None and out["val"] not in {o[0] for o in out["options"]}:
                # …and zero is not such a value: a lane whose bits are all
                # clear is one the device has not set, the same "none" the
                # reading under the row shows rather than a "0x0" that
                # reads like something unnamed came back
                out["options"] = [*out["options"],
                                  [out["val"], f"0x{current:X}" if current else "none"]]
            # …and a dropdown needs something to stand on while it says so,
            # or the browser shows the first choice as if it were picked
            if not out["val"]:
                out["options"] = [["", "—"], *out["options"]]
            out["shift"] = shift
        # the readings of this value, drawn under it. They are the same
        # object, so they need no ⟳ of their own and no second read — the
        # page draws them as parts of the row above rather than as rows
        if f.parts:
            out["parts"] = [self._panel_field_view(p, node) for p in f.parts]
        return out

    def _panel_view(self) -> dict | None:
        """The panel as the browser draws it: values already formatted,
        because scale and unit belong to the field that declares them and
        formatting them twice is how the two drift apart."""
        panel = self._panel()
        if panel is None:
            return None
        node = self._target_node()
        return {
            "name": panel.name,
            "busy": self.panel_busy,
            "groups": [{
                "title": g.title,
                "cols": g.cols,
                "flow": g.flow,
                "open": self._panel_open(panel, g),
                "fields": [self._panel_field_view(f, node) for f in g.fields],
            } for g in self._panel_groups(panel, node)],
        }

    def _panel_groups(self, panel, node: int) -> list:
        """The boxes this device has. A ``when`` that has been settled and
        says no takes its box away entirely — the machine does not have
        that part, so an empty box to open would be a worse answer than no
        box at all."""
        return [g for g in panel.groups
                if g.when is None or g.when.holds(self._panel_value(g.when.key, node)[0])]

    def act_obj_view(self, p: dict) -> None:
        """Numeric table or panel for the object area."""
        self.obj_view = "panel" if str(p.get("view")) == "panel" else "table"
        self.db.set("obj_view", self.obj_view)

    def act_panel_fold(self, p: dict) -> None:
        panel = self._panel()
        group = next((g for g in panel.groups if g.title == p.get("group")), None) \
            if panel else None
        if panel is None or group is None:
            return
        self.panel_open[f"{panel.name}/{group.title}"] = not self._panel_open(panel, group)
        self.db.set("panel_open", self.panel_open)

    def act_panel_set(self, p: dict) -> None:
        """A value typed into a box: staged like the object table's, the
        next Write sends it — but read through the field's own scale. The
        box says 16.0 cN and the device stores 160; a panel that staged
        the digits as typed would write a sixteenth of what it shows.

        A field without a scale goes through the table's own parsing,
        which knows hex, binary and symbol names — none of which a scaled
        physical quantity has any use for.
        """
        fld = self._panel_field(p.get("idx", ""), p.get("sub", ""), p.get("bit"),
                                flag="on" in p, lane=str(p.get("lane") or ""))
        if fld is not None and fld.widget in ("enum", "flag"):
            self._panel_stage_part(fld, p)
            return
        node = self._target_node()
        info = (self._object_info(node, p.get("idx", ""), p.get("sub", ""))
                if fld is not None else None)
        bits = info.signed_bits if info is not None else 0
        key = f"{p['idx']}:{p['sub']}"
        # a string object shows its characters and takes characters back,
        # filled up to the length the file gives the field
        if info is not None and info.takes_text and str(p.get("val", "")).strip() \
                and self._stage_typed_text(key, str(p["val"]), fld.size):
            return
        # the scale the box displayed it with — the owner's of this device,
        # or what is typed would be read in another family's units
        quantity = (self._quantity(key, fld.quantity, self._owner(node))
                    if fld is not None else Quantity())
        # an unscaled field goes through the object table's own parsing,
        # which knows hex, binary and symbol names. A signed one does not:
        # that path stages the digits as an unsigned word, and -500 leaves
        # the box as a number no width can hold
        if fld is None or (quantity.scale == 1.0 and not bits):
            self.act_obj_set(p)
            return
        text = str(p.get("val", ""))
        if not text.strip():
            self._stage(key, "")
            return
        try:
            raw = quantity.to_raw(text, bits)
        except ValueError_ as exc:
            self.log(f"OBJ  {key} ← {text!r} rejected — {exc}", "emcy0")
            return
        # a two's complement is only itself at the object's own width, so
        # the EDS decides it here rather than the digits of whatever the
        # last read happened to answer
        width = self._staged_width(key, info, bits)
        self._stage(key, f"0x{raw:0{width}X}")

    def _panel_stage_part(self, fld, p: dict) -> None:
        """Stage a change that touches only part of an object's value: one
        bit for a flag, one masked lane for an enum.

        Read-modify-write against the value last read, because the rest of
        that word belongs to somebody else. A checkbox that wrote a lone
        1 would clear every other flag in the register, which is the kind
        of help nobody asks for twice — so a part that was never read
        refuses rather than guesses.

        Except where reading is not a thing that can happen: an object the
        EDS declares write-only answers no read, ever, so "read it first"
        is advice nobody can take and every checkbox on such a register
        was refused for good. There the unstaged word is zero — which is
        not a guess about the device but the only thing the bench can
        mean by a word it is composing rather than editing.
        """
        key = fld.key
        known = self.obj_vals.get(key, "")
        current = _typed_number(known)
        if current is None:
            info = self._object_info(self._target_node(), fld.idx, fld.sub)
            if info is None or info.access != "wo":
                self.log(f"OBJ  {key} — read it before writing part of it "
                         f"({'bit' if fld.widget == 'flag' else 'field'} "
                         f"{fld.label}): the other bits of that value are "
                         f"unknown", "emcy0")
                return
            current = 0
        if fld.widget == "flag":
            bit = 1 << fld.bit
            value = current | bit if p.get("on") else current & ~bit
        else:
            # the table of the device the write goes to, as the box showed it
            owner = self._owner(self._target_node())
            field = self._panel_enum(key, fld.lane, owner)
            if field is None:
                return
            shift = field.resolved_shift(self._symbols_of(owner))
            try:
                chosen = int(str(p.get("val", "")), 0)
            except ValueError:
                return
            value = (current & ~field.mask) | (chosen << shift & field.mask)
        # the digits of what was read, and the EDS's width where nothing
        # has been: a word composed from scratch on a write-only register
        # is as wide as the object, not as wide as the two digits a
        # missing value used to default to
        width = len(known.removeprefix("0x")) or self._staged_width(
            key, self._object_info(self._target_node(), fld.idx, fld.sub), 0)
        self._stage(key, f"0x{value:0{width}X}")

    def act_panel_read(self, p: dict) -> None:
        """Read one box (``group``) or every box that is open.

        Folded boxes are not read: folding one away is the only thing that
        says "not interested right now", and a page-wide read that walks
        them anyway would make it meaningless. Nothing here is periodic —
        a panel that polls turns showing a value into bus load nobody
        asked for.
        """
        if not self.connected or self.panel_busy:
            return
        panel = self._panel()
        if panel is None:
            return
        want = p.get("group")
        node = self._target_node()
        addrs: list[tuple[str, str]] = []
        # what a condition asks about is read too, even though no box shows
        # it: otherwise a box whose device does not have that part only
        # disappears after somebody reads the object by hand, and nothing
        # on the page says which object that is
        if not want:
            addrs += [(g.when.idx, g.when.sub) for g in panel.groups if g.when is not None]
        for g in self._panel_groups(panel, node):
            if (g.title != want) if want else (not self._panel_open(panel, g)):
                continue
            addrs += [(f.idx, f.sub) for f in g.fields]
        seen: set[tuple[str, str]] = set()  # one read per object, in panel order
        addrs = [a for a in addrs if not (a in seen or seen.add(a))]
        # a write-only object cannot be read, and asking anyway turns one
        # Read of a box into a row of aborts in the log that look like a
        # fault and are only the EDS telling the truth (same as fav_read_all)
        catalog, _groups, _hint = self._object_catalog()
        acc = {f"{row[0]}:{row[1]}": row[4] for rows in catalog.values() for row in rows}
        addrs = [a for a in addrs if acc.get(f"{a[0]}:{a[1]}") != "wo"]
        if addrs:
            self.spawn(self._panel_read_async(addrs))

    async def _panel_read_async(self, addrs: list[tuple[str, str]]) -> None:
        """Walk a list of objects, one SDO at a time, off the event loop.

        Values land as they arrive rather than in one lump at the end: a
        box of forty objects takes a noticeable moment, and watching it
        fill is the difference between a slow tool and a hung one. Only
        the failures are logged individually — a line per successful read
        would bury the run log under something nobody reads back.
        """
        self.panel_busy = True
        node = self._target_node()
        done = 0
        try:
            for idx, sub in addrs:
                if not self.connected:
                    break
                res = await asyncio.to_thread(self.bus.sdo_read, node, idx, sub)
                key = f"{idx}:{sub}"
                if res.ok:
                    self.remember(key, res.value, node)
                    done += 1
                else:
                    self.log(f"SDO  read {idx}:{sub} ✗ abort {res.abort} (node {node})", "emcy0")
                self._changed()
        finally:
            self.panel_busy = False
            self.log(f"OBJ  read {done} of {len(addrs)} objects (node {node})", "sdo")
            self._changed()

    # -- favorites (named object sets, persisted in the workspace db) --------
    def _fav_rows(self) -> list[dict]:
        """The stored list itself — callers add to it and remove from it."""
        return self.favorites

    def _fav_view(self) -> list[dict]:
        """The same favourites with their names looked up now.

        The name is stored alongside the address when a favourite is added,
        and that copy is the only thing a panel could show while no device
        is selected — so it stays. But it was also the only thing shown
        while one *is*, which made every stored name permanent: favourites
        added while sub-indices 0A…0F resolved to the wrong object kept
        that name after the resolving was fixed, and re-adding each one by
        hand was the only way out. A name the catalog can answer for is
        answered for here, every tick, and the stored one stands in when it
        cannot.
        """
        if not self.favorites:
            return self.favorites
        catalog, _groups, _hint = self._object_catalog()
        names = {(_addr_int(r[0]), _addr_int(r[1])): r[2]
                 for rows in catalog.values() for r in rows}
        return [{**f, "label": names.get((_addr_int(f["idx"]), _addr_int(f["sub"])),
                                         f.get("label", ""))}
                for f in self.favorites]

    def _save_favs(self) -> None:
        self.db.set("favorites", self.favorites)

    def _object_label(self, idx: str, sub: str) -> str:
        """The EDS name of an object, or "".

        Matched numerically. The catalog writes a sub-index as "04" and a
        step writes it "0x04" — comparing the text found nothing, silently,
        for every caller that did not happen to use the catalog's spelling.
        """
        want = (_addr_int(idx), _addr_int(sub))
        if want[0] is None or want[1] is None:
            return ""
        catalog, _groups, _hint = self._object_catalog()
        for rows in catalog.values():
            for r in rows:
                if (_addr_int(r[0]), _addr_int(r[1])) == want:
                    return r[2]
        return ""

    def act_fav_toggle(self, p: dict) -> None:
        idx, sub = p["idx"], p["sub"]
        rows = self._fav_rows()
        for r in rows:
            if r["idx"] == idx and r["sub"] == sub:
                rows.remove(r)
                self._save_favs()
                self.log(f"FAV  {idx}:{sub} removed")
                return
        label = self._object_label(idx, sub)
        rows.append({"idx": idx, "sub": sub, "label": label})
        self._save_favs()
        self.log(f'FAV  {idx}:{sub} {label or "?"} added')

    def act_fav_read(self, p: dict) -> None:
        self.act_obj_read({"idx": p["idx"], "sub": p["sub"]})

    def act_fav_read_all(self, p: dict) -> None:
        catalog, _groups, _hint = self._object_catalog()
        acc = {f"{row[0]}:{row[1]}": row[4] for rows in catalog.values() for row in rows}
        for r in list(self._fav_rows()):
            # write-only objects can't be read — the SDO would only abort
            if acc.get(f"{r['idx']}:{r['sub']}") == "wo":
                continue
            self.act_obj_read({"idx": r["idx"], "sub": r["sub"]})

    # -- signal plot (Trace page) ---------------------------------------------------
    def _save_plot_sel(self) -> None:
        self.db.set("plot_sel", self.plot_sel)
        self._plot_keys = {f"{r['idx']}:{r['sub']}" for r in self.plot_sel}

    def act_plot_toggle(self, p: dict) -> None:
        idx, sub = p["idx"], p["sub"]
        for r in self.plot_sel:
            if r["idx"] == idx and r["sub"] == sub:
                self.plot_sel.remove(r)
                self.plot_series.pop(f"{idx}:{sub}", None)
                self._save_plot_sel()
                self.log(f"PLOT {idx}:{sub} removed")
                return
        if len(self.plot_sel) >= PLOT_SEL_MAX:
            self.log(f"PLOT  can't add {idx}:{sub} — at most {PLOT_SEL_MAX} signals plotted "
                     "at once, remove one first", "emcy0")
            return
        label = self._object_label(idx, sub)
        self.plot_sel.append({"idx": idx, "sub": sub, "label": label})
        self._save_plot_sel()
        self.log(f'PLOT {idx}:{sub} {label or "?"} added')

    def act_plot_clear(self, p: dict) -> None:
        self.plot_sel = []
        self.plot_series = {}
        self._save_plot_sel()

    # -- raw rows: SDO / PDO / NMT (autosaved) -------------------------------------
    _RAW_FIELDS = ("type", "node", "i", "s", "l", "v", "pdo", "data", "cmd", "cyc")
    _PDO_BASES = {"RxPDO1": 0x200, "RxPDO2": 0x300, "RxPDO3": 0x400, "RxPDO4": 0x500,
                  "TxPDO1": 0x180, "TxPDO2": 0x280, "TxPDO3": 0x380, "TxPDO4": 0x480}
    _RAW_NMT_CMDS = ("start", "preop", "stop", "reset", "resetcomm")
    _RAW_NO_TARGET = "no target: tick a device, or enter a node-id in the row"

    def _save_raw(self) -> None:
        self.db.set("raw_sdo", self.raw_rows)

    def _raw_untargeted(self, r: dict) -> bool:
        """An empty NODE field while no device is ticked: the row has
        nowhere to go. It used to go to node 1, which the page never said."""
        return not str(r.get("node", "")).strip() and not self.sel_devices

    def _raw_node(self, r: dict) -> int | None:
        """The row's own node-id — decimal, "02" as the page writes it, or
        hex with 0x; empty means the first ticked device. None = no device
        ticked, unparsable, or outside 1..127."""
        raw = str(r.get("node", "")).strip()
        if not raw:
            sel = self.sel_devices
            return sel[0]["node"] if sel else None
        try:
            node = int(raw, 16) if raw.lower().startswith("0x") else int(raw, 10)
        except ValueError:
            return None
        return node if 1 <= node <= 127 else None

    @staticmethod
    def _raw_sdo_addr_ok(r: dict) -> bool:
        try:
            int(str(r.get("i", "")), 16)
            int(str(r.get("s") or "0"), 16)
            return True
        except ValueError:
            return False

    def act_raw_update(self, p: dict) -> None:
        i, field, value = int(p["row"]), p["field"], p["value"]
        if 0 <= i < len(self.raw_rows) and field in self._RAW_FIELDS:
            self.raw_rows[i][field] = value
            self._save_raw()

    def act_raw_add(self, p: dict) -> None:
        if len(self.raw_rows) < 8:
            self._cyc_seq += 1
            self.raw_rows.append({"type": "sdo", "node": "", "i": "0x", "s": "00", "l": "1",
                                  "v": "", "cyc": "100", "run": False, "id": self._cyc_seq})
            self._save_raw()

    def act_raw_remove(self, p: dict) -> None:
        if len(self.raw_rows) > 1:
            gone = self.raw_rows.pop()
            self._cyc_next.pop(gone.get("id"), None)
            self._save_raw()

    def act_raw_read(self, p: dict) -> None:
        r = self.raw_rows[int(p["row"])]
        if self._raw_untargeted(r):
            self.log(f"RAW  SDO read skipped — {self._RAW_NO_TARGET}", "emcy0")
            return
        node = self._raw_node(r)
        if node is None or not self._raw_sdo_addr_ok(r):
            self.log(f'RAW  SDO read skipped — invalid index/sub/node '
                     f'("{r.get("i")}:{r.get("s")}", node "{r.get("node")}")', "emcy0")
            return
        res = self.bus.sdo_read(node, r["i"], r["s"])
        if res.ok:
            r["v"] = res.value
            self._save_raw()
            self.log(f"SDO  read {r['i']}:{r['s']} → {res.value} (node {node})", "sdo")
        else:
            self.log(f"SDO  read {r['i']}:{r['s']} ✗ abort {res.abort} (node {node})", "emcy0")

    def act_raw_write(self, p: dict) -> None:
        r = self.raw_rows[int(p["row"])]
        if self._raw_untargeted(r):
            self.log(f"RAW  SDO write skipped — {self._RAW_NO_TARGET}", "emcy0")
            return
        node = self._raw_node(r)
        if node is None or not self._raw_sdo_addr_ok(r):
            self.log(f'RAW  SDO write skipped — invalid index/sub/node '
                     f'("{r.get("i")}:{r.get("s")}", node "{r.get("node")}")', "emcy0")
            return
        try:
            width = int(str(r.get("l") or "0"))
        except ValueError:
            width = 0
        value = self._pad_hex(r["v"] or "0x00", width)
        res = self.bus.sdo_write(node, r["i"], r["s"], value)
        if res.ok:
            self.log(f"SDO  write {r['i']}:{r['s']} ← {value} (node {node})", "sdo")
        else:
            self.log(f"SDO  write {r['i']}:{r['s']} ✗ abort {res.abort} (node {node})", "emcy0")

    def _raw_pdo_frame(self, r: dict) -> tuple[int, bytes] | str:
        """(cob, data) a PDO row would put on the wire, or an error text."""
        if self._raw_untargeted(r):
            return self._RAW_NO_TARGET
        base = self._PDO_BASES.get(r.get("pdo") or "RxPDO1")
        node = self._raw_node(r)
        if base is None or node is None:
            return f'invalid PDO/node ({r.get("pdo")}, "{r.get("node")}")'
        try:
            data = bytes.fromhex(str(r.get("data") or "").replace("0x", "").replace(",", " "))
        except ValueError:
            return f'data must be hex bytes, got "{r.get("data", "")}"'
        if len(data) > 8:
            return f"{len(data)} bytes > 8"
        return base + node, data

    def act_raw_send(self, p: dict) -> None:
        """Send button of PDO and NMT rows."""
        r = self.raw_rows[int(p["row"])]
        if not self.connected:
            self.log("RAW  send skipped — interface not connected", "emcy0")
            return
        kind = r.get("type")
        if kind == "pdo":
            frame = self._raw_pdo_frame(r)
            if isinstance(frame, str):
                self.log(f"RAW  PDO send skipped — {frame}", "emcy0")
                return
            cob, data = frame
            self.bus.send_raw(cob, data)
            self.log(f"PDO  {r.get('pdo') or 'RxPDO1'} → node {cob & 0x7F:02d}  [{data.hex(' ').upper() or '—'}]")
        elif kind == "nmt":
            cmd = r.get("cmd") or "start"
            if cmd not in self._RAW_NMT_CMDS:
                self.log(f'RAW  NMT send skipped — unknown command "{cmd}"', "emcy0")
                return
            raw_node = str(r.get("node", "")).strip()
            node: int | None = None  # empty/0 = broadcast to all nodes
            if raw_node:
                try:
                    node = int(raw_node, 16) if raw_node.lower().startswith("0x") else int(raw_node, 10)
                except ValueError:
                    node = -1
                if node == 0:
                    node = None
                elif not 1 <= node <= 127:
                    self.log(f'RAW  NMT send skipped — invalid node "{raw_node}"', "emcy0")
                    return
            self.bus.nmt(cmd, node)
            state = NMT_STATE.get(cmd)
            if state:
                for d in self.devices:
                    if node is None or d["node"] == node:
                        d["nmt"] = state
            label = NMT_LABEL.get(cmd, "reset comm")
            self.log(f"NMT  {label} → {'all nodes' if node is None else f'node {node:02d}'}", "nmt")

    # -- cyclic transmit (Sendeliste + SYNC producer) -----------------------
    # Runs beside tick_loop with ms granularity — TICK_S is far too coarse
    # for PDO cycle times. asyncio/Python jitter means this feeds devices
    # and generates load; it is not a hardware-timed frame generator.
    _SYNC_KEY = -1  # scheduler key of the SYNC producer among the row ids

    def act_raw_cycle(self, p: dict) -> None:
        """⟳ toggle of a PDO row: start/stop cyclic sending."""
        r = self.raw_rows[int(p["row"])]
        if r.get("type") != "pdo":
            return
        if r.get("run"):
            r["run"] = False
            return
        if not self.connected:
            self.log("CYC  start skipped — interface not connected", "emcy0")
            return
        frame = self._raw_pdo_frame(r)
        if isinstance(frame, str):
            self.log(f"CYC  start skipped — {frame}", "emcy0")
            return
        r["run"] = True
        self._cyc_next[r["id"]] = 0.0  # first frame goes out immediately

    def act_sync_toggle(self, p: dict) -> None:
        if self.sync_run:
            self.sync_run = False
            self.log("SYNC producer stopped")
            return
        if not self.connected:
            self.log("SYNC start skipped — interface not connected", "emcy0")
            return
        self.sync_run = True
        self._cyc_next[self._SYNC_KEY] = 0.0
        self.log(f"SYNC producer started — every {self.sync_ms} ms")

    def act_set_sync_ms(self, p: dict) -> None:
        try:
            ms = int(str(p["ms"]).strip())
        except (KeyError, ValueError):
            return
        self.sync_ms = min(60000, max(5, ms))
        self.db.set("sync", {"ms": self.sync_ms})

    def _stop_cyclic(self) -> None:
        """Disconnect/bus-lost: nothing keeps transmitting into the void."""
        self.sync_run = False
        for r in self.raw_rows:
            r["run"] = False
        self._cyc_next.clear()

    def _cyc_period(self, r: dict) -> float:
        try:
            return max(0.005, float(str(r.get("cyc") or "100")) / 1000)
        except ValueError:
            return 0.1

    def _cyc_fire(self, r: dict) -> None:
        frame = self._raw_pdo_frame(r)
        if isinstance(frame, str):  # row edited into an invalid state mid-run
            r["run"] = False
            self.log(f"CYC  row stopped — {frame}", "emcy0")
            return
        cob, data = frame
        self.bus.send_raw(cob, data)

    async def _cyclic_loop(self) -> None:
        while True:
            if not self.connected or not (self.sync_run or any(r.get("run") for r in self.raw_rows)):
                await asyncio.sleep(0.2)
                continue
            now = time.monotonic()
            wake = now + 0.25
            senders: list[tuple[int, float, dict | None]] = [
                (r["id"], self._cyc_period(r), r) for r in self.raw_rows if r.get("run")]
            if self.sync_run:
                senders.append((self._SYNC_KEY, max(0.005, self.sync_ms / 1000), None))
            for key, period, row in senders:
                due = self._cyc_next.get(key, 0.0)
                if now >= due:
                    try:
                        if row is None:
                            self.bus.send_raw(0x080, b"")
                        else:
                            self._cyc_fire(row)
                    except Exception as exc:  # bus torn down mid-send
                        self._stop_cyclic()
                        self.log(f"CYC  stopped — send failed ({exc})", "emcy0")
                        break
                    # keep the cadence when we're on time; re-anchor after a stall
                    due = due + period if now - due < period else now + period
                    self._cyc_next[key] = due
                wake = min(wake, due)
            await asyncio.sleep(max(0.002, wake - time.monotonic()))

    # -- tests ---------------------------------------------------------------------
    def act_test_toggle(self, p: dict) -> None:
        tid = p["id"]
        if tid in self.test_sel:
            self.test_sel.discard(tid)
        else:
            self.test_sel.add(tid)

    def _catalog_rows(self) -> list[tuple]:
        """Selectable catalog rows (id, name, tools, est): the real test-case
        files when the TestCases folder has any, else the demo catalog.
        Files with schema errors are listed in the snapshot but not here —
        they cannot be selected or run."""
        if self.tc_loading:
            return []  # unknown yet whether the folder is empty, so no demo rows either
        if self.testcases:
            return [(tc.id, tc.name, ", ".join(tc.tools) or "—", tc.est or "—")
                    for tc in sorted(self.testcases.values(), key=lambda t: t.id)
                    if not tc.error]
        # demo catalog only in demo mode — with real hardware an empty
        # TestCases folder means an empty list, not invented tests
        return data.TESTS if self.adapter == "demo" else []

    def _shown_tests(self) -> list[tuple]:
        return [t for t in self._catalog_rows() if self.tool_filter or t[2] == "—"]

    def _visible(self, p: dict) -> list[str]:
        """The ids on screen, in catalog order.

        Variant, category and the search box are filters the frontend
        applies to the catalog it was sent — the server never hears about
        them, and its own `_shown_tests` knows only the tool filter. So
        anything that acts on "what is shown" has to be told, and both
        callers ask here rather than each keeping their own idea of it.

        What comes back is intersected with what is actually runnable, so
        a stale list cannot name a case that has since gone or broken.
        Without a list at all — any caller that sends none — it means
        everything, which is what it always meant.
        """
        runnable = [t[0] for t in self._shown_tests()]
        asked = p.get("ids")
        if not isinstance(asked, list):
            return runnable
        wanted = set(asked)
        return [tid for tid in runnable if tid in wanted]

    def act_tests_all(self, p: dict) -> None:
        self.test_sel = set(self._visible(p))

    def act_tests_none(self, p: dict) -> None:
        self.test_sel = set()

    def act_tool_filter_toggle(self, p: dict) -> None:
        self.tool_filter = not self.tool_filter
        self._tool_filter_pinned = True

    def _tool_filter_follow(self) -> None:
        """Point the tool filter at the hardware that is there — until the
        operator has said otherwise, after which their click stands even
        across a supply coming or going."""
        if not self._tool_filter_pinned:
            self.tool_filter = self.psu is not None

    def act_stop_err_toggle(self, p: dict) -> None:
        self.stop_on_err = not self.stop_on_err

    def act_set_repeat(self, p: dict) -> None:
        n = max(1, min(99, int(p["n"] or 1)))
        if p["which"] == "case":
            self.repeat_case = n
        else:
            self.repeat_run = n

    def _runnable_ids(self) -> set[str]:
        """The ids that can actually be run: parsed without a schema error."""
        return {tc.id for tc in self.testcases.values() if not tc.error}

    def act_run_start(self, p: dict) -> None:
        if self._production_running():
            self.log("RUN  not started — a production procedure is running", "emcy0")
            return
        # Re-read the folder first, so a case edited since the last scan runs
        # as it stands on disk rather than as it stood at startup. Whatever
        # the re-read costs is said out loud: the selection is narrowed to
        # what is runnable a few lines below, and a case that a fresh typo
        # just made unreadable would otherwise simply not run, quietly, with
        # the count on the button still promising it.
        selected_before = self._runnable_ids() & self.test_sel
        self._load_testcases(log=False)
        lost = sorted(selected_before - self._runnable_ids())
        if lost:
            self.log(f"RUN  {len(lost)} selected test case(s) no longer readable after "
                     f"re-reading the folder: {', '.join(lost)}", "emcy0")
        # what is selected *and* on screen. A filter narrows the list and
        # not the selection, so a case selected before the filter was set
        # stays selected while being invisible — and ran. The button has
        # always counted the other way, "selected among shown", so this is
        # the number it was already promising.
        sel = [tid for tid in self._visible(p) if tid in self.test_sel]
        if self.running or not sel:
            return
        if self.testcases:
            if not self.connected:
                self.log("RUN  cannot start — interface not connected", "emcy0")
                return
            needs_selection = any(self.testcases[t].dut == "selected"
                                  for t in sel if t in self.testcases)
            if needs_selection and not self.sel_devices:
                self.log("RUN  no target device — select a DUT in the Devices box", "emcy0")
                return
            self._run_mode = "exec"
        else:
            self._run_mode = "sim"  # demo catalog (data.TESTS) has no step files
        order: list[str] = []
        for _ in range(self.repeat_run):
            for tid in sel:
                order.extend([tid] * self.repeat_case)
        self.running = True
        self.run_order = order
        self.run_idx = 0
        self.results = {}
        self._run_stop_requested = False
        extra = "" if len(order) == len(sel) else f" ({len(sel)} selected × repeats)"
        self.log(f"RUN  started — {len(order)} test cases{extra}")
        if self._run_mode == "exec":
            task = asyncio.ensure_future(self._run_task())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # -- suites (named selection + run configuration) ------------------------
    def act_suite_save(self, p: dict) -> None:
        name = (p.get("name") or "").strip()
        if not name:
            return
        self.suites[name] = {"sel": sorted(self.test_sel), "repeat_case": self.repeat_case,
                             "repeat_run": self.repeat_run, "stop_on_err": self.stop_on_err}
        self.active_suite = name
        self.db.set("suites", self.suites)
        self.db.set("active_suite", name)
        self.log(f'SUITE "{name}" saved — {len(self.test_sel)} tests, '
                 f'case×{self.repeat_case}, run×{self.repeat_run}')

    def act_suite_load(self, p: dict) -> None:
        s = self.suites.get(p["name"])
        if not s:
            return
        self.test_sel = set(s.get("sel", []))
        self.repeat_case = s.get("repeat_case", 1)
        self.repeat_run = s.get("repeat_run", 1)
        self.stop_on_err = s.get("stop_on_err", True)
        self.active_suite = p["name"]
        self.db.set("active_suite", self.active_suite)
        self.log(f'SUITE "{p["name"]}" loaded — {len(self.test_sel)} tests selected')

    def act_suite_delete(self, p: dict) -> None:
        name = p["name"]
        if name in self.suites:
            del self.suites[name]
            if self.active_suite == name:
                self.active_suite = ""
                self.db.set("active_suite", "")
            self.db.set("suites", self.suites)
            self.log(f'SUITE "{name}" deleted')

    def act_run_stop(self, p: dict) -> None:
        if not self.running:
            return
        if self._run_mode == "exec":
            self._run_stop_requested = True
            if self._manual_event is not None:  # unblock a waiting manual step
                self._manual_result = False
                self._manual_event.set()
        else:
            self.running = False
            self.log("RUN  stopped by user")

    @contextlib.contextmanager
    def _showing(self, prompt: dict):
        """A prompt on the screen for as long as the block runs; yields the
        event an answer sets. The one way a prompt gets on and off the
        screen, for every kind — a second one would be a second way to
        leave the run stuck with no dialog.
        """
        self.manual_prompt = prompt
        self._manual_event = asyncio.Event()
        self._manual_result, self._manual_value = "cancel", ""
        self._changed()
        try:
            yield self._manual_event
        finally:
            self.manual_prompt = None
            self._manual_event = None
            self._changed()

    async def _prompt(self, prompt: dict, timeout: float) -> str | None:
        """Put a question on the screen and wait for the person at the bench.

        Returns their answer ("ok" | "no" | "cancel"), or None on timeout.
        """
        with self._showing(prompt) as answered:
            try:
                await asyncio.wait_for(answered.wait(), timeout)
            except asyncio.TimeoutError:
                return None
        return self._manual_result

    def act_manual_confirm(self, p: dict) -> None:
        self._answer("ok", p)

    def act_manual_abort(self, p: dict) -> None:
        self._answer("abort", p)

    def act_manual_answer(self, p: dict) -> None:
        """The three-way answer to `ask`, and the value typed into `adjust`."""
        choice = str(p.get("choice") or "cancel")
        self._answer(choice if choice in ("ok", "no", "cancel") else "cancel", p)

    def _answer(self, choice: str, p: dict) -> None:
        if self.manual_prompt and self._manual_event is not None:
            # a wait ends when the device answers, not when somebody says
            # it did: only Abort reaches it
            if self.manual_prompt.get("kind") == "wait" and choice not in ("abort", "cancel"):
                return
            self._manual_result = choice
            self._manual_value = str(p.get("value", ""))
            self._manual_event.set()

    # -- step executor (real test-case files, see docs/ablaeufe/A-04) --------
    async def _read_variants_now(self) -> None:
        """Each device's variant, read again before a run decides on it.

        The scan reads it once and the device list keeps it, and a device
        answers for the state it is in at that moment. Two units scanned
        while their bootloader was running answered 0 at the variant object;
        an hour later, back in their application and answering their real
        variant to every case that asked, a run skipped every case written
        for a variant — on the number from the scan.

        The reads go off the event loop, as the scan's do; what changed is
        applied and said here. A read that fails keeps what the scan found:
        it says nothing about the variant, and a device that does not answer
        now fails its cases on that, not on this.
        """
        by_file = {e["file"]: e for e in self.db.eds_list()}
        wanted = [(d["node"], by_file[d["eds"]]) for d in self.devices
                  if d.get("eds") in by_file and by_file[d["eds"]]["variant_index"]]
        if not wanted:
            return
        fresh = await asyncio.to_thread(
            lambda: {node: self._read_variant(node, entry) for node, entry in wanted})
        for dev in self.devices:
            now = fresh.get(dev["node"], "")
            if now and now != dev.get("variant", ""):
                self.log(f"RUN  node {dev['node']:02d} variant {dev.get('variant') or '—'} → {now} "
                         f"(read again at the start of the run)")
                dev["variant"] = now

    async def _run_task(self) -> None:
        await self._read_variants_now()
        self._run_cases = []
        self._run_started = datetime.now().isoformat(timespec="seconds")
        # one stamp for every file this run writes, live ones included
        self._run_stamp = ""
        self._run_nth = Counter()
        self._finalised = set()
        self._report_live_failed = False
        self._report_write(f"{self._report_stamp()}__summary.html",
                           reportlib.summary_head(self._live_run()))
        self._step_log = reportlib.StepLog(
            self._results_dir() / reportlib.STEP_LOG,
            on_error=lambda why: self.log(f"RUN  step log: {why}", "emcy0"))
        self._step_log.run_start(self._report_stamp(), len(self.run_order),
                                 f"canopen-bench {__version__}", self.workspace_name)
        try:
            for i, tid in enumerate(self.run_order):
                self.run_idx = i
                if self._run_stop_requested:
                    self.log("RUN  stopped by user")
                    self._push_report(self.run_order[:i])
                    return
                verdict, reason = await self._exec_case(tid)
                self.results[tid] = verdict
                suffix = f" ({reason})" if reason else ""
                if verdict == "PASS":
                    self.log(f"TEST {tid} passed", "test")
                elif verdict == "SKIP":
                    self.log(f"TEST {tid} SKIPPED{suffix}", "test")
                else:
                    self.log(f"TEST {tid} {verdict}{suffix}", "emcy0")
                self._changed()
                if self._run_stop_requested:
                    self.log("RUN  stopped by user")
                    self._push_report(self.run_order[: i + 1])
                    return
                if reason == "connection lost":
                    self.log("RUN  aborted — connection lost", "emcy0")
                    self._push_report(self.run_order[: i + 1])
                    return
                if verdict in ("FAIL", "ERROR") and self.stop_on_err:
                    self.log(f"RUN  aborted — stop on error (after {i + 1} of {len(self.run_order)})")
                    self._push_report(self.run_order[: i + 1])
                    return
            self.run_idx = len(self.run_order)
            self.log("RUN  finished — report created")
            self._push_report(self.run_order)
        finally:
            if self._step_log is not None:
                self._step_log.run_end(self._report_stamp())
                self._step_log.close()
                self._step_log = None
            self.running = False
            self.run_prog = None
            self.manual_prompt = None
            self._manual_event = None
            self._changed()

    def _emcy_window(self, max_age: float | None = None,
                     through_reset: bool = False) -> list[Emcy]:
        """The EMCYs that describe the device right now, newest last.

        An EMCY is not a state the way a PDO is — it is a report, and a
        device that has three things wrong with it says so three times.
        So unlike a PDO's newest frame, all of them count. What ends the
        window is a *reset*: error code 0x0000 says every error has been
        accepted or cleared, so nothing before it is still true. That is
        the device's own word on the subject, and it beats any duration.

        Two more bounds, both because the record outlives the question:
        nothing from before the case started (a repeat of a case would
        otherwise inherit the errors of its own previous pass), and,
        where the caller asks for one, nothing older than `max_age`.

        Without `max_age` the window is the whole case — which is what
        "nothing has gone wrong" has to mean, or an error early in a case
        would fall out of sight and the check would pass on a device that
        had already failed.

        `through_reset` decides whether the reset frame itself is in the
        window or only ends it, and the two callers genuinely differ. "Is
        anything wrong" must not see it — a device that just cleared its
        error would read as still reporting one. "Did the device tell me
        X" must, because a case acknowledges an error and then waits for
        exactly that frame: `expect_emcy mec 0x0` is a step asking to be
        shown the reset, and a window that always cut in front of it
        answered "nothing arrived at all" about the one frame it was
        waiting for. Either way the window stops there — what came before
        a reset does not stand — the flag only says whether the boundary
        frame is inside or outside.

        The record is brought up to date first. What fills it is the trace
        drain, which the tick does every TICK_S — so an EMCY that arrived
        half a second ago is on the bus, in the trace the operator is
        looking at, and not yet in here. A step waiting a second for it
        then times out and lists everything *except* the frame it was
        waiting for, which is what a device raising an under-voltage
        0.8 seconds into a 1 second wait actually did. `expect_frame`
        drains in its own loop for the same reason and says so; this
        drains here instead of in each caller, because the next reader of
        this record would forget too.
        """
        if self.connected:
            self._drain_frames()
        out: list[Emcy] = []
        now = time.monotonic()
        for entry in reversed(self.emcy_seen):
            if self._sequence_started_at and entry.at < self._sequence_started_at:
                break                      # belongs to whatever ran before this
            if max_age is not None and now - entry.at > max_age:
                break
            if not entry.code:             # error reset: nothing before it stands
                if through_reset:
                    out.append(entry)
                break
            out.append(entry)
        out.reverse()
        return out

    def _emcy_matcher(self, val: dict, regs: dict, builtins: dict):
        """One predicate over a recorded EMCY, from the fields a step gave.

        The three parts of the frame are asked about separately, and every
        part a step names has to agree. CiA 301 fixes only the first
        three bytes — error code u16, error register u8 — and leaves the
        remaining five to the manufacturer, which is exactly where a
        device family puts the code its own test cases are written
        against. Folding those into `code` would mean one number standing
        for two unrelated things; asking about them by name keeps a case
        readable and lets it check a manufacturer code and the error
        register in the same step.

        A step that names none of them matches any EMCY at all, which is
        what "an EMCY, never mind which" looks like.
        """
        def num(key):
            return _resolve(val[key], regs, builtins)
        code = num("code") if "code" in val else None
        mask = num("mask") if "mask" in val else 0xFFFF
        mec = num("mec") if "mec" in val else None
        mec_mask = num("mec_mask") if "mec_mask" in val else 0xFFFF
        reg = num("reg") if "reg" in val else None
        want_node = num("node") if "node" in val else None

        def match(entry: Emcy) -> bool:
            if want_node not in (None, entry.node):
                return False
            if code is not None and entry.code & mask != code & mask:
                return False
            if reg is not None and entry.reg != reg:
                return False
            if mec is not None:
                if _mec(entry.mfr) & mec_mask != mec & mec_mask:
                    return False
            return True
        return match

    async def _exec_case(self, tid: str) -> tuple[str, str]:
        tc = self.testcases.get(tid)
        started = time.time()
        # the floor for every look-back this case does — see _match_traced
        self._sequence_started_at = time.monotonic()
        rec = reportlib.CaseRecord(id=tid, started=datetime.now().isoformat(timespec="seconds"),
                                   user=_bench_user())
        self._run_record = rec
        # in the run's record now, not once it is over: the report is
        # written while the run goes, and a case missing from the summary
        # until it ends is the one somebody is looking for
        self._run_cases.append(rec)
        if tc is None:
            rec.verdict, rec.reason = "ERROR", "unknown test case"
            rec.seconds = time.time() - started
            return rec.verdict, rec.reason
        rec.name, rec.desc, rec.grade, rec.tools = tc.name, tc.desc, tc.grade, list(tc.tools)
        if tc.error:
            rec.verdict, rec.reason = "ERROR", f"invalid test file: {tc.error}"
            rec.seconds = time.time() - started
            return rec.verdict, rec.reason
        node = self._resolve_dut(tc)
        if node is None:
            rec.verdict, rec.reason = "ERROR", "no target device"
            rec.seconds = time.time() - started
            return rec.verdict, rec.reason
        dev = next((d for d in self.devices if d["node"] == node), None)
        if dev is not None:
            rec.device, rec.variant = dev.get("name", ""), dev.get("variant", "")
            rec.sn, rec.node = dev.get("sn", ""), node
        # a case that says which variants it is for, against a device that
        # says which one it is: only a real mismatch skips. An unknown
        # variant runs the case — refusing to run because the bench could
        # not read a number is how coverage disappears without a trace
        if tc.variants and rec.variant and not _variant_matches(tc.variants, rec.variant):
            rec.seconds = time.time() - started
            rec.verdict = "SKIP"
            rec.reason = f"for variant {', '.join(tc.variants)}, this is {rec.variant}"
            return rec.verdict, rec.reason
        regs = {name: 0 for name in tclib.REGISTERS}
        sess = self.mc.get("session") or ""  # "" until an addressing run distributed one
        builtins = {"node": node, "expected": int(self.mc.get("expected") or 0),
                    "session": _session_bytes(sess) if sess else None,
                    "failed": ""}   # set by a failure the case chose to survive
        total = len(tc.preconditions) + len(tc.steps)
        self._live_case_begin(rec)             # the page exists before step 1
        # what the page lists of this case — every step goes to the step log,
        # a long case's page only its start, what stood out and its end
        window = reportlib.StepWindow(rec, log=self._step_log,
                                      head=reportlib.PAGE_HEAD_STEPS,
                                      notable=reportlib.PAGE_NOTABLE_STEPS,
                                      tail=reportlib.PAGE_TAIL_STEPS)
        if self._step_log is not None:
            self._step_log.case_start(rec)

        def on_step(idx: int, text: str) -> None:
            self.run_prog = {"tid": tc.id, "step": idx, "of": total, "text": text}
            # the steps behind this one are in the record and go to disk;
            # the one about to run is not a step that happened yet
            self._live_steps(rec)
            self._changed()

        def stop() -> bool:
            return self._run_stop_requested

        def done(verdict: str, why: str = "") -> tuple[str, str]:
            rec.verdict, rec.reason = verdict, why
            rec.seconds = time.time() - started
            window.finish()    # the last gap and the held-back end go on the page
            if self._step_log is not None:
                self._step_log.case_end(rec)
            # the last write of this case: from here its page carries the
            # result and the duration, which is what the header was
            # missing all the way through
            self._live_case_end(rec)
            return verdict, why

        # one count for the whole case, preconditions and steps together —
        # and none at all for a case somebody runs by hand
        # (tclib.UNGUARDED_GRADES): an endurance run ends with Stop
        budget = _StepBudget(None if tc.grade in tclib.UNGUARDED_GRADES else tclib.MAX_STEPS)
        status, why = await self._run_program(tc, tc.preconditions, node, regs,
                                              builtins, 0, on_step, stop, window,
                                              lines=tc.precondition_lines,
                                              budget=budget)
        if status in ("fail", "skip"):
            return done("SKIP", f"precondition: {why}")
        if status == "error":
            return done("ERROR", why)
        # only the body may carry on after a failure — a precondition that
        # fails means the case does not apply, and there is nothing to undo
        status, why = await self._run_program(tc, tc.steps, node, regs, builtins,
                                              len(tc.preconditions), on_step, stop,
                                              window, allow_continue=True,
                                              lines=tc.step_lines, budget=budget)
        if status == "ok":
            return done("PASS")
        if status == "skip":
            return done("SKIP", why)
        return done("FAIL" if status == "fail" else "ERROR", why)

    async def _run_program(self, tc: tclib.TestCase, steps: list, node: int,
                           regs: dict, builtins: dict, base: int,
                           on_step, should_stop,
                           record: list | reportlib.StepWindow | None = None,
                           allow_continue: bool = False,
                           lines: list[int] | None = None,
                           budget: _StepBudget | None = None) -> tuple[str, str]:
        """Program-counter loop over one step list (format v2: labels, jumps,
        registers). Returns ("ok" | "fail" | "error", reason).

        ``base`` counts steps for the progress line ("step 3/9"), ``lines``
        names them for the report — the file's own line numbers, which a
        reader looks up in the editor. A caller with no file behind it
        (a built-in case, a test) passes none and gets the count. The same
        number is ``$line`` while the step runs, so a step that puts a
        marker on the bus carries what the report will print.
        ``budget`` is the count the loop guard checks against
        ``tclib.MAX_STEPS``: a case hands one budget to its preconditions
        and its steps alike, every other caller gets a fresh one per call."""
        labels = {step["label"]: i for i, step in enumerate(steps)
                  if len(step) == 1 and "label" in step}
        # Where each `loop` finds its `loop_end`. Loops are flat (checked at
        # load, testcases._check_loops), so one pass pairs them and at most
        # one is ever running — which is why the counter can live here in the
        # frame rather than in a register a case could overwrite.
        loop_end_of: dict[int, int] = {}
        opened: int | None = None
        for i, step in enumerate(steps):
            if len(step) != 1:
                continue
            k = next(iter(step))
            if k == "loop":
                opened = i
            elif k == "loop_end" and opened is not None:
                loop_end_of[opened] = i
                opened = None
        loop_at: int | None = None   # the running loop's `loop` step
        loop_left = 0                # turns after the one running now
        pc = 0
        if budget is None:
            budget = _StepBudget()
        while pc < len(steps):
            if not budget.take():
                return "error", "step limit exceeded"
            if not self.connected:
                return "error", "connection lost"
            if should_stop():
                return "error", "aborted"
            key, val = next(iter(steps[pc].items()))
            # where this step is, as one number: the row the report prints,
            # the line an editor jumps to, and `$line` for a step that puts
            # a marker on the bus — a trace and a report meet on it
            builtins["line"] = lines[pc] if pc < len(lines or ()) else base + pc + 1
            text = self._label_step(key, val, regs, builtins)
            if key == "loop_end" and loop_at is not None:
                # said here rather than in _step_text, which sees the file and
                # not the run: "how many turns are left" is a fact about this
                # moment, and it is the whole reason the line is worth a row
                text += f", loopsLeft: {loop_left}"
            on_step(base + pc + 1, text)
            # when the step began, not when the runner was done with it.
            # Stamped afterwards, a row carried the moment its logging and
            # its state push had finished — which is about when the *next*
            # request went out, so a report line and the frame it is about
            # sat a step apart in the trace. A step's own duration is still
            # there to read: it is the gap to the row below.
            started_at = datetime.now().strftime("%Y%m%d_%H%M%S.%f")[:-3]
            status, info = await self._exec_one(tc, key, val, node, regs,
                                                builtins, should_stop)
            if record is not None:
                # a note (log step) is neither pass nor fail — it is the
                # sentence somebody wrote to make the report readable
                state = "note" if key == "log" else {
                    "jump": "ok", "end": "ok"}.get(status, status)
                # nor is the case's own bookkeeping: it sets the loop
                # apart from the traffic, so a body that ran seventeen
                # times is visible as seventeen. A step that went wrong
                # keeps saying so — that outweighs what kind it was.
                if state == "ok" and key in _FLOW_KEYS:
                    state = "flow"
                record.append(reportlib.StepRecord(
                    line=builtins["line"], text=text, state=state,
                    note=val.get("note", "") if isinstance(val, dict) else "",
                    # on the passing path this is what came back, not a
                    # reason — both belong in the file for the same reason
                    detail=info, ts=started_at, key=key))
            if key not in _FLOW_KEYS:
                # Let the loop run before the next step. on_step asked for a
                # push, and a push only goes out while this task is not
                # running; the tick and a Stop wait for the same turn. That
                # used to be left to the steps — every one on the bus awaits
                # a thread, and that await suspended. From Python 3.13 on it
                # does not when the thread finished before anything waited
                # for it: always for the call that starts the pool's first
                # worker, now and then after that. A case on the demo bus
                # then reached its last step, or its end, with nothing on
                # the screen. The case's bookkeeping keeps the loop — it is
                # most of a case's steps, and what _changed coalesces. After
                # the step rather than before, so that a Stop arriving in
                # this turn is seen at the top of the loop, not one step on.
                await asyncio.sleep(0)
            if key == "loop":
                count = val.get("n") if isinstance(val, dict) else val
                # resolved once, here: from now on the frame holds the
                # number, so writing to that register does not move a loop
                # that is already turning
                count = _resolve(count, regs, builtins)
                if count:
                    loop_at, loop_left = pc, count - 1
                    pc += 1
                else:
                    # `loop: 0` runs the body no times. Saying so beats making
                    # the author write a jump around it, and a converter that
                    # computes the count does not have to special-case zero.
                    loop_at, loop_left = None, 0
                    pc = loop_end_of.get(pc, pc) + 1
                continue
            if key == "loop_end":
                if loop_at is not None and loop_left > 0:
                    loop_left -= 1
                    pc = loop_at + 1
                else:
                    # also the way out when a jump landed inside a body: with
                    # no loop running this is a step that does nothing, rather
                    # than a jump back into a loop nobody opened
                    loop_at = None
                    pc += 1
                continue
            if key == "loop_break":
                end = loop_end_of.get(loop_at) if loop_at is not None else None
                loop_at, loop_left = None, 0
                pc = (end + 1) if end is not None else pc + 1
                continue
            if status == "jump":
                pc = labels[info]
                continue
            if status == "end":
                break
            if status == "fail" and allow_continue and tc.on_fail == "continue":
                # the case says it wants to reach its own last steps even
                # when something failed — that is where it puts the bench
                # back. The failure is remembered, not forgiven: the first
                # one is the verdict's reason, and jump_on_error can see it.
                #
                # An explicit `fail:` counts as one of those. It used to end
                # the case on the grounds that somebody had written it on
                # purpose — but what they wrote it into is an error branch,
                # and cutting the case off there leaves the device wherever
                # the failure found it. Observed: a case failed while the
                # device was still booting, its closing wait never ran, and
                # the next case failed on a device that had never left
                # startup. A failure that spreads to the following case is
                # worse than a case that runs a few more steps.
                if not builtins.get("failed"):
                    builtins["failed"] = info or "step failed"
                pc += 1
                continue
            if status != "ok":
                # a case that already failed does not get to end as SKIP
                # because a later step was cancelled — the device failed,
                # and that is the verdict the report has to carry
                if status == "skip" and builtins.get("failed"):
                    return "fail", builtins["failed"]
                return status, info
            pc += 1
        return ("fail", builtins["failed"]) if builtins.get("failed") else ("ok", "")

    def _resolve_dut(self, tc: tclib.TestCase) -> int | None:
        if tc.dut == "none":
            # a case without a device runs as a flow does: on node 0, which
            # no step of it reaches for (testcases._needs_dut)
            return 0
        if isinstance(tc.dut, dict):
            code = str(tc.dut.get("code", ""))
            for d in self.devices:
                if self._dut_code(d["eds"]) == code:
                    return d["node"]
            return None
        sel = self.sel_devices
        return sel[0]["node"] if sel else None

    async def _exec_one(self, tc: tclib.TestCase, key: str, val, node: int,
                        regs: dict, builtins: dict, should_stop) -> tuple[str, str]:
        """One step. Returns ("ok" | "fail" | "error" | "jump" | "end", info)."""
        bus = self.bus
        # -- local: registers, arithmetic, control flow (no bus traffic) -----
        if key == "label":
            return "ok", ""
        if key == "jump":
            return "jump", val
        if key == "jump_on_error":
            # only ever true in a case with on_fail: continue — anywhere
            # else the run would already have ended at the failure
            return ("jump", val) if builtins.get("failed") else ("ok", "")
        if key == "rand":
            lo = _resolve(val.get("min", 0), regs, builtins)
            hi = _resolve(val.get("max", 0xFFFFFFFF), regs, builtins)
            if lo > hi:
                return "error", f"rand {val['to']}: min {lo} above max {hi}"
            regs[val["to"]] = random.randint(lo, hi) & 0xFFFFFFFF
            return "ok", ""
        if key in tclib._COND_JUMPS:
            a = _resolve(val["a"], regs, builtins)
            b = _resolve(val["b"], regs, builtins)
            hit = {"jump_eq": a == b, "jump_ne": a != b,
                   "jump_gt": a > b, "jump_lt": a < b,
                   "jump_ge": a >= b, "jump_le": a <= b}[key]
            return ("jump", val["to"]) if hit else ("ok", "")
        if key in tclib._ARITH:
            v = _resolve(val["value"], regs, builtins)
            cur = regs[val["to"]]
            if key == "div" and v == 0:
                return "error", f"div {val['to']} by zero"
            # a mapping of every result would divide even when the step is
            # an add — the operands come from the device, so that is a real
            # crash waiting for a zero
            ops = {"mov": lambda: v, "add": lambda: cur + v, "sub": lambda: cur - v,
                   "mul": lambda: cur * v, "div": lambda: cur // v,
                   "and": lambda: cur & v, "or": lambda: cur | v,
                   "xor": lambda: cur ^ v}
            regs[val["to"]] = ops[key]() & 0xFFFFFFFF
            return "ok", ""
        if key == "fail":
            return "fail", val
        if key == "skip":
            return "skip", val
        if key == "end":
            return "end", ""
        if key == "log":
            self.log(f"TEST {tc.id} · {val}", "test")
            return "ok", ""
        if key == "wait":
            if isinstance(val, dict) and "ms" in val:
                # resolved here and not at load: the length may be a
                # register the case filled a step earlier — a delay read
                # from the device, a random one it has just written
                secs = _resolve(val["ms"], regs, builtins) / 1000
            else:
                secs = float(val["s"] if isinstance(val, dict) else val)
            # in slices, like every other step that waits: a length worked
            # out at run time is in no file for anybody to check, and a
            # stop has to end it rather than sit it out
            loop = asyncio.get_running_loop()
            deadline = loop.time() + secs
            while (left := deadline - loop.time()) > 0:
                if should_stop():
                    return "error", "aborted"
                if not self.connected:
                    return "error", "connection lost"
                await asyncio.sleep(min(0.1, left))
            return "ok", ""
        # -- bus -------------------------------------------------------------
        if key == "nmt":
            if isinstance(val, dict):
                cmd, n = val["cmd"], val.get("node")
                target = None if n == "all" else (
                    _resolve(n, regs, builtins) if n is not None else node)
            else:
                cmd, target = val, node
            # node-ID 0 is how CiA 301 itself writes "all" — and asked for
            # a node 0, python-canopen raises instead of sending anything
            await asyncio.to_thread(bus.nmt, cmd, target or None)
            return "ok", ""
        if key == "can_send":
            cob = _resolve(val["cob"], regs, builtins)
            data = _frame_bytes(val, regs, builtins)
            if data is None:
                return "fail", ("$session unavailable — no addressing provider "
                                "installed (vendor plugin)")
            await asyncio.to_thread(bus.send_raw, cob, data)
            return "ok", ""
        if key == "lss_assign":
            count = _resolve(val["count"], regs, builtins)
            try:
                assigned = await asyncio.to_thread(bus.lss_assign, count)
            except ConnectionError:
                return "error", "connection lost"
            if "into" in val:
                regs[val["into"]] = assigned & 0xFFFFFFFF
            return "ok", ""
        if key == "lss_fastscan":
            known = {sub: _resolve(val[part], regs, builtins) & 0xFFFFFFFF
                     for sub, part in enumerate(lsslib.PARTS) if part in val}
            first = _resolve(val.get("first", 1), regs, builtins)
            last = _resolve(val.get("last", 127), regs, builtins)
            if not 1 <= first <= last <= 127:
                return "fail", f"lss_fastscan: node-IDs {first}..{last} are not a range within 1..127"
            failed = ""
            try:
                found = await asyncio.to_thread(
                    lsslib.assign, bus, first, last, known, float(val.get("timeout", 0.01)),
                    float(val.get("bootup", 0.5)), should_stop, val.get("others") == "leave",
                    val.get("switch", True) is not False)
            except lsslib.LssError as exc:
                found, failed = exc.assigned, str(exc)
            except ConnectionError:
                return "error", "connection lost"
            for dev in found:
                self.log(f"LSS  {dev.text()}")
            if "into" in val:
                regs[val["into"]] = len(found)
            if should_stop():
                return "error", "aborted"
            done = "; ".join(dev.text() for dev in found)
            if failed:
                return "fail", f"lss_fastscan: {failed}" + (f" — assigned before: {done}" if done else "")
            if "expect" in val and len(found) != (want := _resolve(val["expect"], regs, builtins)):
                return "fail", (f"lss_fastscan assigned {len(found)} device(s), expected {want}"
                                + (f": {done}" if done else ""))
            return "ok", done or "no unconfigured device answered"
        if key in ("sdo_read", "sdo_write") and "node" in val:
            # a case may talk to more than the one device it is about — a
            # second drive, a gateway. Default stays the
            # DUT resolved from the file's `dut`.
            node = _resolve(val["node"], regs, builtins)
        if key == "sdo_write":
            value_str = _write_value(val, regs, builtins)
            res = await asyncio.to_thread(
                bus.sdo_write, node, _hexstr(val["index"]), _hexstr(val["sub"]), value_str)
            where = f"sdo_write {_hexstr(val['index'])}:{_hexstr(val['sub'])}"
            if "expect_abort" in val:
                if res.ok:
                    return "fail", f"{where} expected abort {_hexstr(val['expect_abort'])}, wrote ok"
                code = _as_int(res.abort.split()[0]) if res.abort else None
                if code is not None and code == _as_int(val["expect_abort"]):
                    return "ok", f"Response: abort {res.abort} — expected"
                return "fail", f"{where} expected abort {_hexstr(val['expect_abort'])}, got {res.abort}"
            # nothing on the passing path: the step line already carries
            # the value, resolved, so a "wrote …" underneath it is the same
            # number a second time
            return ("ok", "") if res.ok else ("fail", f"{where} abort {res.abort}")
        if key == "sdo_read":
            index_s, sub_s = _hexstr(val["index"]), _hexstr(val["sub"])
            res = await asyncio.to_thread(bus.sdo_read, node, index_s, sub_s)
            # resolved *before* the result is stored: with `into: R0` an
            # `expect: R0` resolved afterwards would compare the value
            # against itself and pass no matter what the device answered
            spec = _with_registers(val, regs)
            # only where the case says: a plain read that also wrote R0 would
            # overwrite what an earlier read put there for later
            if res.ok and "into" in val:
                regs[val["into"]] = (_as_int(res.value) or 0) & 0xFFFFFFFF
            obj = self._object_info(node, index_s, sub_s)
            status, info = _judge_read(spec, res, is_text=bool(obj and obj.is_text))
            if status == "ok" and res.ok:
                # what came back, on the passing path too: a report that
                # only records failures cannot answer "what did it read
                # last Tuesday", which is most of why anybody keeps them
                info = "Response: " + self._value_note(
                    index_s, sub_s, res.value, spec.get("expect"), node=node)
            return status, info
        if key == "psu":
            if self.psu is None:
                # equipment the case needs is not there — that is not the
                # device failing, and calling it FAIL would blame the DUT
                return "error", "no power supply connected"
            ch = int(val.get("ch", 1))
            try:
                if "volt" in val:
                    await asyncio.to_thread(self.psu.set_voltage, ch,
                                            _resolve_num(val["volt"], regs, builtins))
                if "curr" in val:
                    await asyncio.to_thread(self.psu.set_current, ch,
                                            _resolve_num(val["curr"], regs, builtins))
                if "output" in val:      # YAML turns bare on/off into a bool
                    await asyncio.to_thread(self.psu.set_output,
                                            val["output"] in (True, "on"))
            except Exception as exc:
                return "error", f"power supply: {exc}"
            self._psu_read()
            return "ok", ""
        if key == "emcy_clear":
            self.emcy_seen.clear()
            return "ok", ""
        if key in ("loop", "loop_end", "loop_break"):
            # nothing to execute: a loop is program counter work, and that
            # lives in _run_program, which is the only place that has one
            return "ok", ""
        if key == "dump_registers":
            # every register, whether the case has touched it or not: the
            # point of asking is to see the state, and "R7 is missing"
            # would be a fact about this list rather than about the run.
            # Hex and decimal together, because a case mixes both — a
            # screen id reads in hex, a count does not.
            cells = [f"{name} = 0x{regs[name] & 0xFFFFFFFF:08X} ({regs[name]})"
                     for name in tclib.REGISTER_ORDER]
            rows = ["   ".join(cells[i:i + 4]) for i in range(0, len(cells), 4)]
            return "ok", "<code>" + "<br>".join(rows) + "</code>"
        if key == "expect_emcy":
            match = self._emcy_matcher(val, regs, builtins)
            timeout = float(val.get("timeout", 1.0))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout

            # What arrives while this step waits counts whatever follows
            # it. A device that goes bus-off reports 0x8140 when it is back
            # and clears it 3 ms later; looked at every 50 ms, the report
            # was nearly always behind its own reset by then, and the step
            # said "none seen" about a frame that came while it listened.
            # A reset unsays what was reported *before* the step — it does
            # not make the step deaf to what it was told.
            self._emcy_window()             # brings the record up to date
            began = time.monotonic()

            def heard() -> list[Emcy]:
                window = self._emcy_window(through_reset=True)
                floor = window[0].at if window else float("inf")
                during = [e for e in self.emcy_seen if began <= e.at < floor]
                return during + window

            def seen() -> bool:
                return any(match(e) for e in heard())

            # An EMCY that arrived before this step is a hit too: the
            # device sends it when the event happens, and the case then
            # checks the consequences — a screen, an error code, an LED —
            # before asking about the frame. Three SDO reads and a 0.4s
            # settle are a normal gap, so a window measured in fractions of
            # a second answered "nothing arrived" about a frame it was
            # listing in the same breath, since the failure message never
            # had that limit.
            #
            # The window is the case, ending at the device's own error
            # reset, which is what keeps it strict: a cleared error stops
            # counting, so a case that enters a state, leaves it, and
            # enters it again is asking about the *fresh* report each time
            # — the exact regression such a case is usually written for.
            # That is the same window "did anything go wrong" uses, with
            # the reset frame itself inside it, because `mec 0` is a step
            # asking to be shown the clear.
            while True:
                if seen():
                    return "ok", ""
                if loop.time() >= deadline:
                    break
                if should_stop():
                    return "error", "aborted"
                if not self.connected:
                    return "error", "connection lost"
                await asyncio.sleep(0.05)
            seen_now = ", ".join(_emcy_str(e) for e in heard()[-3:])
            return "fail", (f"{_emcy_wanted(val)} — none seen within {timeout:g}s"
                            + (f"; saw {seen_now}" if seen_now
                               else "; nothing arrived at all"))
        if key == "expect_no_emcy":
            # the opposite of expect_emcy, and it cannot wait: no amount of
            # waiting proves nothing will arrive.
            #
            # It asks of the whole case rather than the last fraction of a
            # second. The two questions are not mirror images: a short
            # window makes "did it report X" stricter, and makes "did it
            # report nothing" weaker — an error early in a long case would
            # simply fall out of sight and the step would pass on a device
            # that had already failed. What ends this window is the device
            # saying so itself, with an error reset.
            match = self._emcy_matcher(val, regs, builtins)
            hits = [e for e in self._emcy_window() if match(e)]
            if not hits:
                return "ok", ""
            return "fail", (f"expected no EMCY{_emcy_from(val)}, saw "
                            + ", ".join(_emcy_str(e) for e in hits[-3:]))
        if key == "wait_for" and val.get("text"):
            # Somebody at the bench does something to the device and the
            # device answers: the dialog says what to do and goes when the
            # answer comes. A `manual` in front of a plain wait_for asked
            # for an OK nobody needed, and an answer that came while its
            # dialog was open was past the wait's look-back by the time the
            # wait began — the case failed a device that had done it right.
            plain = {k: v for k, v in val.items() if k != "text"}
            with self._showing({"tid": tc.id, "text": str(val["text"]),
                                "kind": "wait"}) as answered:
                status, info = await self._exec_one(
                    tc, key, plain, node, regs, builtins,
                    lambda: should_stop() or answered.is_set())
            if (status, info) == ("error", "aborted") and not should_stop():
                return "error", "wait_for aborted at the bench"
            return status, info
        if key == "wait_for":
            timeout = float(val["timeout"])
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            on_timeout = val.get("on_timeout")  # jump target instead of FAIL
            if "cob" in val:  # frame form (v2)
                # cob/data may each be a single value or a list — a list
                # races every (cob, prefix) pair concurrently in the same
                # wait, so a step can't miss an out-of-band signal (e.g.
                # addressing's Addr-End) while blocked waiting on the
                # primary one; `into` reports which pair matched (index)
                cob_val = val["cob"]
                cob_list = cob_val if isinstance(cob_val, list) else [cob_val]
                data_val = val.get("data")
                data_list = data_val if isinstance(data_val, list) else [data_val] * len(cob_list)
                pairs = [(_resolve(c, regs, builtins),
                         bytes.fromhex(str(d).replace(" ", "")) if d else b"")
                        for c, d in zip(cob_list, data_list, strict=True)]
                into = val.get("into")
                value_into = val.get("value_into")
                # Anchored at the step's start, so the window does not
                # slide while the step waits: FRAME_LOOKBACK_S back from
                # there, and everything that arrives from there on.
                started = loop.time()
                while True:
                    if should_stop():
                        return "error", "aborted"
                    if not self.connected:
                        return "error", "connection lost"
                    # keep the record current instead of waiting out the
                    # tick — at TICK_S the answer could otherwise arrive in
                    # the trace only after this step has already timed out
                    self._drain_frames()
                    hit = self._match_traced_frame(
                        pairs, FRAME_LOOKBACK_S + (loop.time() - started),
                        answered_bootups=self._answered_bootups())
                    if hit is not None:
                        idx, payload = hit
                        if into:
                            regs[into] = idx
                        if value_into:
                            # The payload as the number it carries: low
                            # byte first, like every CANopen value, over
                            # every byte the frame had. A 4-byte PDO is
                            # the U32 the device sent; a longer frame is a
                            # wider number, and a case wanting one field
                            # of it masks or divides — a register is an
                            # int, so nothing is cut off on the way.
                            regs[value_into] = int.from_bytes(payload, "little")
                        return "ok", ""
                    left = deadline - loop.time()
                    if left <= 0:
                        break
                    await asyncio.sleep(min(0.01, left))
                if on_timeout:
                    return "jump", on_timeout
                # What was waited for *and* what the bus carried. A wait is
                # on a COB-ID and a payload prefix, and naming only the
                # first turns "the last byte differs" into a line that
                # reads as "the frame never came" — about frames sitting in
                # the trace, in the window, on that very COB-ID.
                want = " / ".join(f"0x{c:03X}" + (f" {_frame_text(p)}" if p else "")
                                  for c, p in pairs)
                seen = self._traced_seen({c for c, _ in pairs},
                                         FRAME_LOOKBACK_S + (loop.time() - started))
                note = ("; saw " + ", ".join(f"0x{c:03X} {seen[c]}" for c in seen)
                        if seen else "; nothing arrived on it at all")
                return "fail", f"wait_for {want} — timeout after {timeout:g}s{note}"
            target = val["heartbeat"]
            n = _resolve(val["node"], regs, builtins) if "node" in val else node
            while loop.time() < deadline:
                if bus.nmt_state(n) == target:
                    return "ok", ""
                if should_stop():
                    return "error", "aborted"
                if not self.connected:
                    return "error", "connection lost"
                await asyncio.sleep(0.1)
            if on_timeout:
                return "jump", on_timeout
            return "fail", f"wait_for heartbeat {target} — timeout after {timeout:g}s"
        if key == "expect_no_frame":
            # Silence on one COB-ID for `timeout`, counted from the step's
            # start and not FRAME_LOOKBACK_S before it like wait_for: the
            # frame just before is what the previous step was about — the
            # last heartbeat before an AddrControl 02 silenced the device —
            # and would fail the step on a device that did nothing wrong.
            cob = _resolve(val["cob"], regs, builtins)
            timeout = float(val["timeout"])
            loop = asyncio.get_running_loop()
            self._drain_frames()    # so what came before is stamped before
            started = loop.time()
            while True:
                if should_stop():
                    return "error", "aborted"
                if not self.connected:
                    return "error", "connection lost"
                self._drain_frames()
                waited = loop.time() - started
                if seen := self._traced_seen({cob}, waited):
                    return "fail", (f"expect no frame 0x{cob:03X} for {timeout:g}s"
                                    f" — saw 0x{cob:03X} {seen[cob]} after {waited:.2f}s")
                if waited >= timeout:
                    return "ok", ""
                await asyncio.sleep(min(0.01, timeout - waited))
        if key == "scan":
            while self.scan_busy:  # one the page started: wait for it, not a second one
                if should_stop():
                    return "error", "aborted"
                await asyncio.sleep(0.1)
            await self._scan_async()
            found = [f"{d['node']:02d} {d['name']}" for d in self.devices]
            want = val.get("expect") if isinstance(val, dict) else None
            if want is not None and len(found) != want:
                return "fail", f"scan found {len(found)} device(s), expected {want}"
            return "ok", f"{len(found)} device(s)" + (f": {', '.join(found)}" if found else "")
        if key == "swdl":
            return await self._swdl_step(val, node, regs, builtins, should_stop)
        if key in self._step_types:  # plugin step "<plugin>.<key>"
            try:
                return await self._step_types[key].execute(
                    self, bus, node, val, regs, builtins)
            except Exception as exc:  # a broken plugin step must not kill the run
                return "error", f"{key}: {exc}"
        if key == "manual":
            text = val if isinstance(val, str) else val["text"]
            timeout = tclib.MANUAL_TIMEOUT_S if isinstance(val, str) \
                else float(val.get("timeout", tclib.MANUAL_TIMEOUT_S))
            answer = await self._prompt(
                {"tid": tc.id, "text": text, "kind": "confirm"}, timeout)
            if answer is None:
                return "error", "manual step timed out"
            self._manual_result = answer
            if should_stop():
                return "error", "aborted"
            return ("ok", "") if self._manual_result == "ok" \
                else ("error", "manual step aborted")
        if key == "ask":
            text = val if isinstance(val, str) else val["text"]
            title = "" if isinstance(val, str) else str(val.get("title", ""))
            timeout = tclib.MANUAL_TIMEOUT_S if isinstance(val, str) \
                else float(val.get("timeout", tclib.MANUAL_TIMEOUT_S))
            answer = await self._prompt({"tid": tc.id, "text": text, "title": title,
                                         "kind": "ask"}, timeout)
            if answer is None:
                return "error", "question timed out"
            if should_stop():
                return "error", "aborted"
            # the operator looked and said no: that is a verdict about the
            # device, not an aborted run, so it is a FAIL and the question
            # is the reason — nobody has to guess what was answered
            if answer == "no":
                return "fail", text
            return ("ok", "") if answer == "ok" else ("skip", f"cancelled: {text}")
        if key == "adjust":
            index, sub = _hexstr(val["index"]), _hexstr(val["sub"])
            node_ = _resolve(val["node"], regs, builtins) if "node" in val else node
            res = await asyncio.to_thread(bus.sdo_read, node_, index, sub)
            if not res.ok:
                return "fail", f"adjust {index}:{sub} abort {res.abort}"
            answer = await self._prompt(
                {"tid": tc.id, "kind": "adjust", "text": str(val.get("text", "")),
                 "index": index, "sub": sub, "value": str(res.value)},
                float(val.get("timeout", tclib.MANUAL_TIMEOUT_S)))
            if answer is None:
                return "error", "adjust step timed out"
            if should_stop():
                return "error", "aborted"
            if answer != "ok":
                return "skip", f"cancelled: {val.get('text') or index}"
            number = _typed_number(self._manual_value)
            if number is None:
                return "error", (f"adjust {index}:{sub}: "
                                 f"{self._manual_value!r} is not a number")
            # width travels in the literal, the way the sdo_write step does
            # it. Default it from the value the device just answered rather
            # than from 4: this step read the object a moment ago, so its
            # width is known, and widening a U16 to four bytes is an abort
            # the operator would have to guess the cause of.
            size = int(val.get("size", 0)) or _hexstr_width(res.value) or 4
            if number.bit_length() > size * 8 or number < 0:
                # truncating what somebody typed while watching a meter
                # writes a different value than they read back
                return "error", (f"adjust {index}:{sub}: {number} does not fit "
                                 f"in {size} byte(s)")
            wres = await asyncio.to_thread(bus.sdo_write, node_, index, sub,
                                           f"0x{number:0{size * 2}X}")
            if not wres.ok:
                return "fail", f"adjust {index}:{sub} write abort {wres.abort}"
            regs["R0"] = number
            return "ok", ""
        return "error", f"unknown step {key!r}"

    # -- SWDL ---------------------------------------------------------------------
    def _describe_fw(self, path: Path) -> dict:
        """What the installed extensions make of one file in the firmware
        folder — the first one with an answer describes it.

        A file nobody claims is described here as unknown rather than
        left out of the listing: "the file I copied there is not on the
        page" is a question about the folder, the file name or the tool,
        and only one of the three is the answer. Listed and greyed says
        it in one line.
        """
        for plugin in self.plugins:
            if plugin.name in self._fw_broken:
                continue
            try:
                desc = plugin.describe_firmware(path)
            except Exception as exc:  # a firmware file is a file, not a promise
                self._fw_broken.add(plugin.name)
                self.log(f'PLG  "{plugin.name}" failed on a firmware file — '
                         f"asked no more this session ({exc})", "emcy0")
                continue
            if desc:
                return {"ver": str(desc.get("ver", "")), "tag": str(desc.get("tag", "")),
                        "meta": str(desc.get("meta", "")), "known": True}
        return {"ver": "", "tag": "", "known": False,
                "meta": "no installed extension knows this format"}

    def _fw_files(self) -> list[dict]:
        """The firmware folder, described — ``{file, ver, tag, meta,
        known}`` per file, sorted by name.

        Read from the folder on every snapshot, because that folder is
        somebody else's: it is often the build output of the firmware
        project, and the file that was not there a minute ago is the one
        the operator came to flash. Describing it is the expensive half
        (a plugin reads the file), so that answer is kept per file until
        its mtime or size moves — the same bargain ``_flow_buttons()``
        makes with the flow folder, and for the same reason: this runs
        ten times a second.

        A folder that does not exist is empty, not an error. It is a
        path somebody typed on the setup page, on a machine that may not
        be the one they typed it on.
        """
        folder = Path(self.paths.get("fw", ""))
        try:
            files = sorted((f for f in folder.iterdir()
                            if f.is_file() and not f.name.startswith(".")),
                           key=lambda f: f.name)
        except OSError:
            return []
        out: list[dict] = []
        for path in files:
            try:
                info = path.stat()
                stamp = (info.st_mtime_ns, info.st_size)
            except OSError:  # deleted between listing and stat
                continue
            known = self._fw_cache.get(path.name)
            if known is None or known[0] != stamp:
                self._fw_cache[path.name] = known = (stamp, self._describe_fw(path))
            # `disk`: there is a file behind this row, so the page may
            # offer to delete it — the entries a plugin or the demo
            # catalog lists have none
            out.append({"file": path.name, "disk": True} | known[1])
        return out

    def _fw_catalog(self) -> list[dict]:
        """The firmware library the SWDL page offers, and the place where
        ``fw_sel`` is kept honest.

        Three sources, in the order they are worth something: the files
        in the folder, the entries a plugin lists without a file of their
        own, and the demo catalog in demo mode. The last two have no file
        to be named by, so they answer to their version — the selection
        is one name for all three.

        Reading the library repairs the selection, because reading it is
        the only moment the bench learns that the folder changed: a file
        that was selected and has since been deleted, renamed or rebuilt
        into something no extension knows would otherwise still be what
        Start downloads.
        """
        static = [{**f, "file": f["ver"], "known": True, "disk": False}
                  for f in self._plugin_fw]
        if self.adapter == "demo":
            static += [{**f, "file": f["ver"], "known": True, "disk": False}
                       for f in data.FIRMWARE]
        entries = self._fw_files() + static
        if not any(e["file"] == self.fw_sel and e["known"] for e in entries):
            self.fw_sel = next((e["file"] for e in entries if e["known"]), "")
        return entries

    def fw_path(self) -> Path | None:
        """The selected firmware as a file on disk, for a strategy that
        has to read it — None when the selection names no file (the
        entries a plugin or the demo catalog lists are display entries;
        there is nothing to open)."""
        name = Path(self.fw_sel).name
        folder = self.paths.get("fw", "")
        if not name or not folder:
            return None
        path = Path(folder) / name
        return path if path.is_file() else None

    def act_fw_upload(self, p: dict) -> None:
        """A firmware file from the browser, as base64 of its own bytes —
        the way an EDS arrives, and here it is not a preference: an image
        is binary, and a browser reading it as text hands over whatever a
        UTF-8 decoder made of the bytes it did not recognise.

        It lands in the firmware folder, which is the whole library: a
        file the tool kept somewhere of its own would be one the build
        that produced its successor never overwrites.
        """
        name = Path(str(p.get("filename", ""))).name
        try:
            raw = base64.b64decode(str(p.get("content", "")), validate=True)
        except Exception:
            raw = b""
        if not name or name in (".", "..") or not raw:
            self.log(f'SWDL "{p.get("filename", "")}" rejected — unreadable upload',
                     "emcy0")
            return
        folder = Path(self.paths.get("fw", ""))
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(raw)
        except OSError as exc:
            self.log(f'SWDL "{name}" rejected — {exc}', "emcy0")
            return
        self._fw_cache.pop(name, None)  # same name, other bytes: ask again
        entry = next((e for e in self._fw_catalog() if e["file"] == name), None)
        known = bool(entry and entry["known"])
        if known:
            self.fw_sel = name
        size = f"{len(raw) // 1024} kB" if len(raw) >= 1024 else f"{len(raw)} bytes"
        # said in the line that reports the upload, not in a second one:
        # the file arrived, and the reason it is greyed out on the page is
        # usually a missing extension package rather than a bad file
        note = "" if known else " — no installed extension knows this format"
        self.log(f'SWDL "{name}" uploaded ({size}){note}', "info" if known else "emcy0")

    def act_fw_delete(self, p: dict) -> None:
        """Delete one file from the firmware folder — for real, off the
        disk, because the folder is the library and there is nowhere else
        a file could be taken out of it.

        Only a name the listing shows as a file: a bare name, in this
        folder, and never a path — the page sends the name it listed, and
        anything with a directory in it came from somewhere else. The
        entries a plugin or the demo catalog lists have no file and are
        refused the same way.

        Not the file a download is reading. The strategy opens it when it
        needs the bytes, and the selection would move on to another file
        mid-run — which the page would then show as what is being
        flashed. After the run it can go.

        The selection repairs itself through ``_fw_catalog``, the same
        way it does when the file is deleted outside the tool.
        """
        name = str(p.get("file", ""))
        folder = Path(self.paths.get("fw", ""))
        listed = {e["file"] for e in self._fw_files()}
        if Path(name).name != name or name not in listed:
            self.log(f'SWDL "{name}" not deleted — no such file in {folder}', "emcy0")
            return
        if self.swdl_run and name == self.fw_sel:
            self.log(f'SWDL "{name}" not deleted — it is being downloaded', "emcy0")
            return
        try:
            (folder / name).unlink()
        except OSError as exc:  # open in another program, read-only share…
            self.log(f'SWDL "{name}" not deleted — {exc}', "emcy0")
            return
        self._fw_cache.pop(name, None)
        self._fw_catalog()  # moves the selection off the file that went
        self.log(f'SWDL "{name}" deleted from {folder}')

    def act_swdl_fw(self, p: dict) -> None:
        """Select a firmware by file name. ``ver`` is what the page sent
        before the library became a folder, and means the same thing —
        taken for one release."""
        name = str(p.get("file") or p.get("ver") or "")
        entry = next((e for e in self._fw_catalog() if e["file"] == name), None)
        if entry is None or not entry["known"]:
            # refusing rather than selecting and failing at Start: what
            # the bench would do with those bytes is nothing anybody can
            # say, and the row is greyed out for exactly this reason
            self.log(f'SWDL "{name}" — no installed extension knows this format',
                     "emcy0")
            return
        self.fw_sel = name

    def act_swdl_mode(self, p: dict) -> None:
        self.swdl_mode = p["mode"]

    def act_swdl_start(self, p: dict) -> None:
        if self.swdl_run or not self.sel_devices:
            return
        if self.teach is not None:
            # a running flow chose its own device and file and puts them
            # back when it is done; a start from the page now would flash
            # whatever the page has selected in the middle of it
            self.log("SWDL not started — a procedure is running", "emcy0")
            return
        if self.adapter != "demo" and isinstance(self._swdl, SimSwdlStrategy):
            # never fake-flash real hardware: the simulation is demo-only
            self.log("SWDL no vendor download protocol installed — firmware "
                     "update needs a vendor extension package", "emcy0")
            return
        self._swdl.start(self)

    def act_swdl_stop(self, p: dict) -> None:
        # asking, not killing: what a stopped download leaves on the
        # device is the strategy's business, and only it can say
        if self.swdl_run:
            self._swdl.stop(self)

    # -- trace --------------------------------------------------------------------
    def _match_traced(self, pairs: list[tuple[int, bytes]], max_age: float) -> int | None:
        """Which of `pairs` is satisfied by the newest frame its COB-ID
        carried inside `max_age`, or None — the index alone; the frame
        that satisfied it comes from `_match_traced_frame`, which has the
        rules."""
        hit = self._match_traced_frame(pairs, max_age)
        return None if hit is None else hit[0]

    def _answered_bootups(self) -> dict[int, str]:
        """The boot-ups that have answered a `wait_for` of the case or flow
        running now: COB-ID -> the trace time of the newest one that did.
        Empty again with every new case, like the window itself."""
        if self._bootups_answered_in != self._sequence_started_at:
            self._bootups_answered_in = self._sequence_started_at
            self._bootups_answered = {}
        return self._bootups_answered

    def _match_traced_frame(self, pairs: list[tuple[int, bytes]], max_age: float,
                            answered_bootups: dict[int, str] | None = None,
                            ) -> tuple[int, bytes] | None:
        """Which of `pairs` is satisfied by the newest frame its COB-ID
        carried inside `max_age`, with that frame's payload — or None.

        Reads the trace, not the wire. A device answers when it is ready,
        not when a step happens to start listening, and the answer to the
        step before this one can land while that step is still finishing.
        Scans from the newest row and stops at the first one outside the
        window, so the cost is the window, not the buffer.

        **Of a PDO, only the newest frame is asked.** A PDO carries a
        state and the device keeps saying it, so the frame before the
        newest describes a moment that has passed and is not evidence
        about now: reading further back let "the tension is reduced" be
        answered by the pass before the device was switched off. An older
        PDO of a COB-ID whose newest one does not match is therefore
        skipped rather than consulted.

        Everything else keeps its say, because it is an event and not a
        state — and on one COB-ID the two even share the wire. A device
        announces itself once with a boot-up (0x700+id, ``00``) and then
        sends heartbeats on the same COB-ID for as long as it lives. Ask
        only the newest there and the boot-up is gone behind the first
        heartbeat, which is how addressing loses the device it just
        addressed.

        **A boot-up answers one wait.** It says "I have just started", once
        per start, and a case that sends a device from the firmware into
        its bootloader and back waits for it twice within a second. The
        second wait found the first boot-up still inside the window and
        took it, 10 ms after the write that was to cause a new one — the
        case went on to read the program it had just told to leave, which
        answers for another 100 ms. So a boot-up that has satisfied a
        `wait_for` is not asked again, nor is one older than it, by any
        later `wait_for` of the same case (``answered_bootups``, which the
        match also writes). Heartbeats are left alone: they say a state,
        and "still operational" is a fair thing to be told twice.

        The window is bounded twice over: by ``max_age``, and by the start
        of the case or flow doing the waiting.

        TX rows are skipped — our own frame is not an answer to itself,
        which a `can_send` immediately followed by a `wait_for` on the same
        COB-ID would otherwise make it.
        """
        # Never past the start of the case (or flow) doing the waiting. The
        # record holds the runs before this one too, and their frames
        # describe a device that has since been switched, reset or
        # re-addressed — right down to a repeat of this very case, whose
        # own previous pass would otherwise answer for this one.
        if self._sequence_started_at:
            max_age = min(max_age, time.monotonic() - self._sequence_started_at)
        now_tod = _tod_seconds(now_us_str()) or 0.0
        answered: set[int] = set()   # COB-IDs whose newest frame we have seen
        spent: set[int] = set()      # COB-IDs whose boot-ups from here back have answered
        for row in reversed(self.trace):
            stamp = _tod_seconds(row["time"])
            if stamp is None:
                continue
            age = now_tod - stamp
            if age < 0.0:
                age += 86400.0  # the record crossed midnight
            if age > max_age:
                break
            if row["dir"] != "RX":
                continue
            try:
                cob = int(row["cob"], 16)
                data = bytes.fromhex(row["data"].replace(" ", ""))
            except ValueError:
                continue
            if cob in answered:
                continue         # this PDO's newest frame has had its say
            bootup = (answered_bootups is not None and data == bytes(1)
                      and 0x700 < cob <= 0x77F)
            if bootup:
                if answered_bootups.get(cob) == row["time"]:
                    spent.add(cob)
                if cob in spent:
                    continue     # this boot-up has answered a wait already
            for i, (want, prefix) in enumerate(pairs):
                if cob != want:
                    continue
                if data.startswith(prefix):
                    if bootup:
                        answered_bootups[cob] = row["time"]
                    return i, data
                if row.get("cls") == "PDO":
                    answered.add(cob)
        return None

    def _traced_seen(self, cobs: set[int], max_age: float) -> dict[int, str]:
        """The newest frame each of `cobs` carried inside the window, as the
        trace spells its data — for saying what did arrive when a wait times
        out on what did not.

        Same bounds and the same TX rule as `_match_traced`, because it
        answers about the same window: a line reporting frames the match
        never looked at would be worse than no line.
        """
        if self._sequence_started_at:
            max_age = min(max_age, time.monotonic() - self._sequence_started_at)
        now_tod = _tod_seconds(now_us_str()) or 0.0
        seen: dict[int, str] = {}
        for row in reversed(self.trace):
            stamp = _tod_seconds(row["time"])
            if stamp is None:
                continue
            age = now_tod - stamp
            if age < 0.0:
                age += 86400.0      # the record crossed midnight
            if age > max_age:
                break
            if row["dir"] != "RX":
                continue
            try:
                cob = int(row["cob"], 16)
            except ValueError:
                continue
            if cob in cobs and cob not in seen:
                seen[cob] = row["data"]
                if len(seen) == len(cobs):
                    break
        return seen

    def _trace_view(self) -> tuple[list[dict], dict]:
        """The (rows, counts) the trace panel shows: an opened capture file
        if there is one, otherwise the live record — held still if paused.
        Either way the record itself keeps filling."""
        if self._trace_import is not None:
            return self._trace_import
        if self._trace_freeze is not None:
            return self._trace_freeze
        return self.trace, self._trace_counts

    def act_trace_toggle(self, p: dict) -> None:
        self.trace_paused = not self.trace_paused
        if self.trace_paused:
            # hold the rows as they stand; the record goes on recording
            self._trace_freeze = (list(self.trace), dict(self._trace_counts))
        else:
            self._trace_freeze = None
            self._trace_import = None  # resuming shows live data, not the capture
            self._capture_stats = None
            self.trace_loaded = None

    def act_trace_clear(self, p: dict) -> None:
        if self._trace_import is not None:
            # with a capture open, "clear" closes it and goes back to live
            # data — the record is not the view's to erase
            self._trace_import = None
            self._capture_stats = None
            self.trace_loaded = None
            self.trace_paused = False
            return
        self.trace = []
        self._trace_counts = {}
        self._trace_freeze = None
        self.trace_loaded = None
        # statistics restart with the cleared buffer; err_frames stays on
        # its connect lifecycle — it tracks bus health, not the buffer
        self._cob_stats = {}
        self._rate_win.clear()
        self._stats_t0 = 0.0
        self._reset_stats_providers()

    def act_trace_filter(self, p: dict) -> None:
        self.trace_hide = set(p.get("hide", [])) & set(TRACE_CLASSES)

    def act_trace_devfilter(self, p: dict) -> None:
        self.trace_dev_filter = not self.trace_dev_filter

    #: What a capture file may be called. ``.json`` is one object written in
    #: one go; ``.jsonl`` is one row per line, which is what autosave needs —
    #: a file being appended to cannot be a single JSON object, since that
    #: object is only complete once its closing bracket is there, and the
    #: whole point is that a capture cut short by a crash still reads.
    CAPTURE_SUFFIXES = (".json", ".jsonl")

    def _capture_files(self) -> list[Path]:
        """Capture files, newest first — by modification time, not by name.
        The names carry a timestamp but also a prefix (``trace_``,
        ``import_``, ``auto_``), and sorting those as strings groups by
        prefix and only then by time."""
        if not self.trace_dir.is_dir():
            return []
        files = [f for f in self.trace_dir.iterdir()
                 if f.suffix in self.CAPTURE_SUFFIXES and f.is_file()]
        return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)

    def _refresh_trace_saved(self) -> None:
        self._trace_saved = [{"file": f.name, "size": f.stat().st_size}
                             for f in self._capture_files()]

    def _saved_listing(self) -> list[dict]:
        """The cached listing, with the open autosave segment flagged
        rather than measured.

        It is the one file that grows between refreshes, so a size here
        would be either the 0 bytes it was created with — a capture that
        reads as empty — or a number that moves every tick. This list
        fills the capture dropdown, and a dropdown whose entries change
        ten times a second is rebuilt under the pointer. So the panel
        writes "recording" for this one instead, and the live figure sits
        on the autosave chip beside it, where nothing depends on it
        holding still.
        """
        if not self._autosave_name:
            return self._trace_saved
        return [{**f, "live": True} if f["file"] == self._autosave_name else f
                for f in self._trace_saved]

    # -- autosave ----------------------------------------------------------
    def act_trace_autosave(self, p: dict) -> None:
        self.trace_autosave = not self.trace_autosave
        self.db.set("trace_autosave", self.trace_autosave)
        if self.trace_autosave:
            # a deliberate switch-on tries at once, whatever the last
            # attempt ran into — the operator may well have just made room
            self._autosave_warn, self._autosave_retry_at = "", 0.0
            self.log("TRACE autosave on — every recorded frame is written to a capture as it arrives")
        else:
            self._autosave_close("off")

    def _autosave_write(self, rows: list[dict]) -> None:
        """Append the just-drained rows to the open autosave segment.

        Unfiltered, like the record it copies: the trace filter is a
        property of the view, and a record that only kept what someone
        happened to be looking at would answer no question asked
        afterwards. Flushed per batch, because the run this protects is
        the one that ends badly — a buffer still in the process is a
        buffer lost with it.
        """
        if not rows:
            return
        if self._autosave_fh is None and time.monotonic() < self._autosave_retry_at:
            return  # waiting out a failed attempt, see AUTOSAVE_RETRY_S
        try:
            if self._autosave_fh is not None and self._autosave_bytes >= AUTOSAVE_SEGMENT_BYTES:
                self._autosave_close("segment full")
            if self._autosave_fh is None:
                self._autosave_open()
                if self._autosave_fh is None:  # no room for one — _autosave_open said so
                    return
            text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
            self._autosave_fh.write(text)
            self._autosave_fh.flush()
            self._autosave_bytes += len(text.encode("utf-8"))
            self._autosave_watch_space()
        except OSError as exc:
            fh = self._autosave_fh
            self._autosave_forget()
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            self._autosave_wait("cannot write", str(exc))

    def _autosave_wait(self, kind: str, detail: str) -> None:
        """Autosave cannot write at the moment — hold off and try again.

        Never "switch it off". A run can last months, and a recorder that
        gave up for good the one night the disk was tight would still be
        off weeks later, when the fault it exists for finally happens.
        `kind` is what the chip shows and is deliberately stable, so a
        condition that lasts a fortnight costs one log line and not one
        every retry: the state log is evidence too, and a warning that
        floods it destroys what it was warning about.
        """
        self._autosave_retry_at = time.monotonic() + AUTOSAVE_RETRY_S
        if self._autosave_warn == kind:
            return
        self._autosave_warn = kind
        self.log(f"TRACE autosave paused — {detail}. It stays on and keeps trying; "
                 f"the trace itself is unaffected", "emcy0")

    def _autosave_writing(self) -> None:
        """A segment is open again. Says so if anyone was told otherwise."""
        self._autosave_retry_at = 0.0
        if self._autosave_warn:
            self.log(f"TRACE autosave writing again — {self._autosave_warn} cleared")
            self._autosave_warn = ""

    def _autosave_open(self) -> None:
        """Start a segment — after making room for it, and only if there is
        room. Leaves `_autosave_fh` at None when there is not; the caller
        reads that as "not now", not as "not any more"."""
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self._autosave_prune()
        free = self._free_bytes()
        if free is not None and free < AUTOSAVE_FREE_BYTES:
            # everything droppable is gone and the reserve still is not
            # met, so something other than autosave is filling this disk.
            # Wait for it to let go — and name the number, because "no
            # space" alone sends the reader to the wrong volume.
            self._autosave_wait("low disk space",
                                f"{_gb(free)} free, below the {_gb(AUTOSAVE_FREE_BYTES)} "
                                f"the bench keeps clear")
            return
        stem = datetime.now().strftime("auto_%Y%m%d_%H%M%S")
        path = self.trace_dir / f"{stem}.jsonl"
        n = 0
        while path.exists():  # same second twice (off and on again) — don't append to the old one
            n += 1
            path = self.trace_dir / f"{stem}_{n}.jsonl"
        # newline="": `_autosave_bytes` counts what is written, and it is
        # what rolls the segment and what the chip shows. On Windows a text
        # file adds a CR to every row, and the count fell a byte per frame
        # behind the file it describes
        self._autosave_fh = path.open("w", encoding="utf-8", newline="")
        self._autosave_name = path.name
        # a header line, so a reader can tell what it has before parsing
        # rows; the loader skips any line that is not a frame
        head = json.dumps({"v": 1, "kind": "autosave",
                           "started": datetime.now().isoformat(timespec="seconds")},
                          separators=(",", ":")) + "\n"
        self._autosave_fh.write(head)
        self._autosave_bytes = len(head)
        self._autosave_checked = self._autosave_bytes
        self._refresh_trace_saved()
        self.log(f"TRACE autosave → {path.name}")
        self._autosave_writing()

    def _autosave_close(self, why: str = "stopped") -> None:
        fh, name, size = self._autosave_fh, self._autosave_name, self._autosave_bytes
        self._autosave_forget()
        if fh is None:
            return
        try:
            fh.close()
        except OSError:
            pass
        self._refresh_trace_saved()
        self.log(f"TRACE autosave {why} — {name} ({size // 1024} kB)")

    def _autosave_forget(self) -> None:
        self._autosave_fh, self._autosave_name, self._autosave_bytes = None, None, 0
        self._autosave_checked = 0

    def _free_bytes(self) -> int | None:
        """Free space where the captures go, or None if the filesystem will
        not say. Unknown is not the same as full: a guard that cannot read
        the number must not act as though it read a small one."""
        try:
            return shutil.disk_usage(self.trace_dir).free
        except OSError:
            return None

    def _autosave_watch_space(self) -> None:
        """Roll the segment early when the disk is filling up.

        Pruning happens when a segment opens, so on its own the reserve
        could be undercut by up to a whole segment before anything gave
        way. Closing early brings that forward: the next batch opens a
        segment, opening prunes, and the two weeks shorten to what fits.
        """
        if self._autosave_bytes - self._autosave_checked < AUTOSAVE_SPACE_EVERY_BYTES:
            return
        self._autosave_checked = self._autosave_bytes
        free = self._free_bytes()
        if free is not None and free < AUTOSAVE_FREE_BYTES:
            self._autosave_close(f"{_gb(free)} free — rolling early")

    def _autosave_prune(self) -> None:
        """Drop autosaved segments past AUTOSAVE_KEEP_DAYS, and then, while
        the free space is under AUTOSAVE_FREE_BYTES, keep dropping the
        oldest — the disk decides when two weeks is too long to promise.

        The newest segment is never a candidate. If the reserve is still
        not met once everything else is gone, autosave's own files are not
        what is filling the disk, and deleting the last of the record buys
        the volume nothing while costing exactly the hour most likely to
        matter. Only files autosave wrote itself are considered — a capture
        saved by hand is a decision, not a by-product — and each removal is
        logged with the reason, so a hole in the record is never silent.
        """
        try:  # stat once, oldest first — the directory can change underneath
            dated = sorted((f.stat().st_mtime, f) for f in self.trace_dir.glob("auto_*.jsonl"))
        except OSError:
            return
        segments = [f for _, f in dated]
        cutoff = time.time() - AUTOSAVE_KEEP_DAYS * 86400
        for mtime, old in dated:
            if mtime >= cutoff:
                break                       # sorted by age: the rest are younger
            if self._drop_segment(old, f"older than {AUTOSAVE_KEEP_DAYS} days"):
                segments.remove(old)
        while len(segments) > 1:            # never the newest one
            free = self._free_bytes()
            if free is None or free >= AUTOSAVE_FREE_BYTES:
                return
            old = segments.pop(0)
            self._drop_segment(old, f"only {_gb(free)} free")

    def _drop_segment(self, path: Path, why: str) -> bool:
        try:
            path.unlink()
        except OSError:
            return False
        self.log(f"TRACE autosave — capture {path.name} removed, {why}")
        return True

    def act_trace_save(self, p: dict) -> None:
        rows, _ = self._trace_view()  # what is on screen is what gets saved
        if not rows:
            return
        name = datetime.now().strftime("trace_%Y%m%d_%H%M%S") + f"_{len(rows)}f.json"
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        (self.trace_dir / name).write_text(
            json.dumps({"v": 1, "rows": rows}, separators=(",", ":")), encoding="utf-8")
        self._refresh_trace_saved()
        self.log(f"TRACE {len(rows)} frames saved → {name}")

    def _read_capture(self, path: Path) -> list[dict]:
        """The rows of a capture file, in either format — the object one
        `act_trace_save` writes, or the line-per-row one autosave appends
        to. An autosave segment is read the same way whether it was closed
        or is still being written to: every line that is there is complete,
        so "the newest frames so far" needs no special case."""
        if path.suffix == ".jsonl":
            rows = []
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if isinstance(row, dict) and "cob" in row:  # anything else is the header
                        rows.append(row)
            return rows
        rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
        if not isinstance(rows, list):
            raise ValueError("rows is not a list")
        return rows

    def act_trace_load(self, p: dict) -> None:
        name = Path(p["file"]).name  # basename only: no path traversal out of trace_dir
        try:
            rows = self._read_capture(self.trace_dir / name)
        except (OSError, ValueError, KeyError) as exc:
            self.log(f"TRACE load failed — {name}: {exc}", "emcy0")
            return
        self._activate_trace_rows(rows, name)
        self.log(f"TRACE {len(rows)} frames loaded from {name} — view paused, recording continues")

    _IMPORT_FORMATS = ("candump",)

    def act_trace_import(self, p: dict) -> None:
        """Import a foreign capture file (currently: SocketCAN `candump -l`
        logs) — parsed frames run through the normal decode pipeline
        (non-live: no state-log/plot side effects for historical data,
        see `_annotate_*`), then get saved as an ordinary capture and
        loaded live, exactly like `act_trace_load` — an import behaves
        like any other saved capture from that point on."""
        fmt = p.get("fmt", "candump")
        filename = Path(str(p.get("filename") or "capture")).name
        if fmt not in self._IMPORT_FORMATS:
            self.log(f"TRACE import failed — unsupported format {fmt!r}", "emcy0")
            return
        try:
            text = base64.b64decode(p["data"]).decode("utf-8", errors="replace")
        except Exception as exc:
            self.log(f"TRACE import failed — {filename}: {exc}", "emcy0")
            return
        frames, skipped = parse_candump(text)
        if not frames:
            self.log(f"TRACE import failed — no recognized candump frames in {filename}", "emcy0")
            return
        rows = []
        for rel, cob_id, frame_data in frames:
            dec = _decode_cob(cob_id)
            cob = f"0x{cob_id:03X}"
            row = {"time": _seconds_to_trace_time(rel), "dir": "RX", "cob": cob,
                   "len": str(len(frame_data)),
                   "data": " ".join(f"{b:02X}" for b in frame_data),
                   "dec": dec, "flag": "", "cls": trace_class(dec), "node": trace_node(cob),
                   "obj": "", "val": ""}
            self._annotate_sdo(row, live=False)
            self._annotate_pdo(row, live=False)
            self._annotate_emcy(row, live=False)
            _annotate_lss(row)
            self._annotate_plugin(row)
            rows.append(row)
        name = datetime.now().strftime("import_%Y%m%d_%H%M%S") + f"_{len(rows)}f.json"
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        (self.trace_dir / name).write_text(
            json.dumps({"v": 1, "rows": rows}, separators=(",", ":")), encoding="utf-8")
        self._refresh_trace_saved()
        self._activate_trace_rows(rows, name)
        skip_note = f", {skipped} unrecognized line(s) skipped" if skipped else ""
        self.log(f"TRACE {len(rows)} frames imported from {filename} ({fmt}) → saved as {name}{skip_note}")

    def _activate_trace_rows(self, rows: list[dict], name: str) -> None:
        """Common tail of load/import: open `rows` as the shown capture and
        compute its class/node counters. The live record is untouched — it
        keeps recording underneath, so a capture opened during a run cannot
        cost a test step the frame it is waiting for; closing the capture
        returns to it."""
        rows = rows[-TRACE_CAP:]
        counts: dict[tuple[str, int | None], int] = {}
        for row in rows:
            row.setdefault("cls", trace_class(row.get("dec", "")))
            row.setdefault("node", trace_node(row.get("cob", "")))
            key = (row["cls"], row["node"])
            counts[key] = counts.get(key, 0) + 1
        self._trace_import = (rows, counts)
        # worked out once, here: the Stats view is rebuilt into every
        # snapshot, and a capture is up to TRACE_CAP frames
        self._capture_stats = self._capture_stats_of(rows, name)
        self._trace_freeze = None
        self.trace_paused = True
        self.trace_loaded = name

    def act_trace_del_saved(self, p: dict) -> None:
        name = Path(p["file"]).name
        if name == self._autosave_name:
            # close before unlinking: Windows refuses to remove an open file,
            # and a handle left pointing at a deleted path writes into
            # nothing. Autosave stays on and starts a fresh segment.
            self._autosave_close("capture deleted")
        try:
            (self.trace_dir / name).unlink()
        except OSError:
            pass
        self._refresh_trace_saved()
        if self.trace_loaded == name:  # the open capture is gone: back to live data
            self._trace_import = None
            self._capture_stats = None
            self.trace_loaded = None
            self.trace_paused = False
        self.log(f"TRACE capture {name} deleted")

    def _trace_filter_predicate(self) -> Callable[[str, int | None], bool]:
        """The trace/device filter as a (cls, node) -> bool predicate,
        shared between the live snapshot (capped scrollback) and export
        (the full matching set) so the two can never drift apart."""
        hide = self.trace_hide
        sel_nodes = ({d["node"] for d in self.sel_devices}
                     if self.trace_dev_filter else None)

        def passes(cls: str, node: int | None) -> bool:
            if cls in hide:
                return False
            return sel_nodes is None or node is None or node in sel_nodes

        return passes

    def _trace_match(self) -> tuple[int, int]:
        """(rows matching the filter, rows in the shown source). The match
        count comes from the per-(class, node) counters rather than from
        walking the rows — the buffer holds 200k of them and this is read
        on every snapshot."""
        shown, counts = self._trace_view()
        if not (self.trace_hide or self.trace_dev_filter):
            return len(shown), len(shown)
        passes = self._trace_filter_predicate()
        return (sum(n for (cls, node), n in counts.items() if passes(cls, node)),
                len(shown))

    def _trace_page(self, end: int, n: int) -> dict:
        """A window of the filtered trace, counted back from the newest row:
        skip `end` matching rows from the new end, then take `n`. Newest
        first, the order the panel shows them in.

        This is what makes a scrollback longer than one snapshot possible.
        The snapshot carries the last TRACE_VIEW rows and is pushed ten
        times a second — it cannot also carry the hour behind them. So the
        panel asks for the window it is actually scrolled to, on demand,
        and only once the operator has left the live end; up there the rows
        it already has are the newest ones.

        Reading the same source as the panel (`_trace_view`) is the point:
        a capture that is open answers here too, which is where hours of
        scrollback actually come from — the live record is a ring, an
        autosaved capture is not.
        """
        shown, _ = self._trace_view()
        match, _total = self._trace_match()
        if not (self.trace_hide or self.trace_dev_filter):
            hi = max(0, len(shown) - end)
            rows = shown[max(0, hi - n):hi][::-1]
        else:
            passes = self._trace_filter_predicate()
            rows, skipped = [], 0
            for row in reversed(shown):
                if not passes(row["cls"], row["node"]):
                    continue
                if skipped < end:
                    skipped += 1
                    continue
                rows.append(row)
                if len(rows) >= n:
                    break
        return {"rows": rows, "end": end, "total": match}

    def _trace_snapshot(self) -> dict:
        """Last TRACE_VIEW rows *matching the filters* — scanned from the end
        of the full retained buffer, so hidden classes or devices don't push
        visible frames out of the window. The device filter never hides
        broadcast frames (node None: NMT, SYNC, …)."""
        shown, _counts = self._trace_view()
        passes = self._trace_filter_predicate()
        if self.trace_hide or self.trace_dev_filter:
            rows: list[dict] = []
            for row in reversed(shown):
                if passes(row["cls"], row["node"]):
                    rows.append(row)
                    if len(rows) == TRACE_VIEW:
                        break
            rows.reverse()
        else:
            rows = shown[-TRACE_VIEW:]
        match, _ = self._trace_match()
        return {"rows": rows, "paused": self.trace_paused, "hide": sorted(self.trace_hide),
                "devSel": self.trace_dev_filter,
                "total": len(shown), "match": match,
                "saved": self._saved_listing(), "loaded": self.trace_loaded,
                "auto": {"on": self.trace_autosave, "file": self._autosave_name,
                         "bytes": self._autosave_bytes, "warn": self._autosave_warn},
                "stats": self._trace_stats(),
                "plot": {"sel": self.plot_sel,
                        "series": {k: list(v) for k, v in self.plot_series.items()}}}

    def _export_trace_rows(self) -> list[dict]:
        """The full filtered trace — same predicate as `_trace_snapshot`,
        but not capped to TRACE_VIEW: export formats hand over everything
        that matches the current filter, not just the browser's scrollback."""
        shown, _ = self._trace_view()
        if not (self.trace_hide or self.trace_dev_filter):
            return list(shown)
        passes = self._trace_filter_predicate()
        return [row for row in shown if passes(row["cls"], row["node"])]

    def _trace_csv(self) -> str:
        """The filtered trace as CSV — one row per frame, same columns the
        Trace table shows plus the raw node-id."""
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "dir", "cob", "len", "data", "dec", "flag", "node", "obj", "val"])
        for row in self._export_trace_rows():
            w.writerow([row["time"], row["dir"], row["cob"], row["len"], row["data"],
                        row["dec"], row["flag"], row["node"] if row["node"] is not None else "",
                        row["obj"], row["val"]])
        return buf.getvalue()

    def _trace_candump(self) -> str:
        """The filtered trace as a SocketCAN `candump -l` log
        ("(seconds) interface ID#DATA"). Timestamps are relative to the
        first exported frame — trace rows only keep time-of-day, not the
        original capture date, so a real epoch can't be reconstructed for
        a reloaded or imported capture."""
        lines: list[str] = []
        t0: float | None = None
        for row in self._export_trace_rows():
            t = _trace_time_to_seconds(row["time"])
            if t0 is None:
                t0 = t if t is not None else 0.0
            rel = (t - t0) if t is not None else 0.0
            if rel < 0:
                rel += 86400  # crossed midnight
            cob = row["cob"].removeprefix("0x") or "0"
            frame_data = row["data"].replace(" ", "")
            lines.append(f"({rel:.6f}) can0 {cob}#{frame_data}")
        return "\n".join(lines) + ("\n" if lines else "")

    _STATS_TOP = 40  # COB rows shipped per snapshot; the rest is aggregated
    #: caps on a plugin stats block — it is rebuilt into every snapshot,
    #: so a provider with a runaway table cannot make the push expensive
    _BLOCK_TABLES = 8
    _BLOCK_ROWS = 200
    _BLOCK_COLS = 12
    _BLOCK_CONTROLS = 8

    def _trace_stats(self) -> dict:
        """Statistics view: cumulative per-COB counters (since connect or
        trace clear), frames/s over the last ~5 s, per-class totals, the
        bus-load history and the error-frame counter.

        A capture that is open describes itself instead, worked out once
        when it was opened (`_capture_stats`). The whole view switches
        together, the way the trace panel does: half these numbers from a
        file and half from this session would be a reading of neither.
        """
        if self._capture_stats is not None:
            return self._capture_stats
        now = time.monotonic()
        rate_span = (now - self._rate_win[0][0]
                     if len(self._rate_win) > 1 else TICK_S)
        rates: dict[str, int] = {}
        for _, counts in self._rate_win:
            for cob, n in counts.items():
                rates[cob] = rates.get(cob, 0) + n
        span = max(rate_span, TICK_S)
        return self._stats_view(
            self._cob_stats, {cob: n / span for cob, n in rates.items()},
            observed=round(now - self._stats_t0, 1) if self._stats_t0 else 0.0,
            err=self.err_frames, load_hist=list(self._load_hist),
            blocks=self._stats_blocks())

    def _stats_view(self, cob_stats: dict, rates: dict, observed: float, err: int,
                    load_hist: list, blocks: list) -> dict:
        """The shape the Stats view reads, from counters and frames/s —
        whether those were measured on the bus or read out of a file."""
        ordered = sorted(cob_stats.items(), key=lambda kv: (-kv[1]["n"], kv[0]))
        top = [{"cob": cob, "dec": st["dec"], "cls": st["cls"], "n": st["n"],
                "rate": round(rates.get(cob, 0.0), 1)}
               for cob, st in ordered[:self._STATS_TOP]]
        rest = ordered[self._STATS_TOP:]
        classes: dict[str, int] = {}
        for _, st in ordered:
            key = st["cls"] or "other"
            classes[key] = classes.get(key, 0) + st["n"]
        return {"cobs": top,
                "restN": sum(st["n"] for _, st in rest), "restCobs": len(rest),
                "classes": classes,
                "total": sum(st["n"] for _, st in ordered),
                "rate": round(sum(rates.values()), 1),
                "span": observed, "loadHist": load_hist, "err": err,
                "blocks": blocks}

    def _capture_stats_of(self, rows: list[dict], name: str) -> dict:
        """What an opened capture says about itself, worked out once.

        Everything here is counted from the file. Bus load is not: it is
        frame bits against a bitrate, and a file carries no bitrate —
        shown against this session's, a capture from a slower bus would
        read as half the load it was. The view says "not measured" rather
        than a number that looks like one.
        """
        cob_stats: dict[str, dict] = {}
        err = 0
        first = last = None
        providers = self._fresh_stats_providers()
        for row in rows:
            st = cob_stats.get(row["cob"])
            if st is None:
                st = cob_stats[row["cob"]] = {"n": 0, "dec": "", "cls": row.get("cls", "")}
            st["n"] += 1
            st["dec"] = row.get("dec", "")
            if row.get("flag") == "red":
                err += 1
            when = _trace_time_to_seconds(row.get("time", ""))
            if when is not None:
                first = when if first is None else first
                last = when
            self._observe_stats(row, providers)
        # the rows are in the order the bus carried them, so this is the
        # first and the last stamp rather than the smallest and the
        # largest — a capture running past midnight would otherwise
        # measure as the wrong way round and come out nearly a day long
        span = 0.0
        if first is not None and last is not None:
            span = round(last - first + (86400 if last < first else 0), 1)
        div = span or 1.0
        rates = {cob: st["n"] / div for cob, st in cob_stats.items()}
        view = self._stats_view(cob_stats, rates, observed=span, err=err, load_hist=[],
                                blocks=self._stats_blocks(providers, controls=False))
        return view | {"of": name}

    def _fresh_stats_providers(self) -> list[tuple[str, object]]:
        """A second set of providers, for a capture — the ones the bench
        holds are counting this session and must not be handed a file's
        frames on top of it. Each is asked for one of its own, and a
        provider that hands its live self back is left out: a block
        missing from a capture is a gap, two measurements added together
        is a wrong number nobody can see is wrong."""
        out = []
        live = {id(prov) for _key, prov in self._stats_providers}
        for key, prov in self._stats_providers:
            try:
                other = prov.fresh()
            except Exception as exc:
                self.log(f'PLG  stats block "{key}" has no second reader ({exc})', "emcy0")
                continue
            if other is None or id(other) in live:
                # counting a file into the session's own numbers is worse
                # than not reading the file
                self.log(f'PLG  stats block "{key}" reads the bus only — '
                         f"fresh() gave back the live provider", "emcy0")
                continue
            out.append((key, other))
        return out

    def _stats_blocks(self, providers: list | None = None,
                      controls: bool = True) -> list[dict]:
        """What the plugins have measured, as blocks under the COB table.

        The plugin formats every value; this only takes the shape apart and
        drops what is not in it, the way a trace decoder's return is
        filtered — a block is drawn by the core, so what a provider may say
        has to be exactly as wide as what the core can draw. A provider
        that raises is hidden for the session and said so once, since this
        runs on every snapshot and a line per tick is not a report.
        """
        out = []
        for key, prov in (self._stats_providers if providers is None else providers):
            if key in self._stats_broken:
                continue
            try:
                data = prov.render(self)
            except Exception as exc:  # a broken block must not break the snapshot
                self._stats_broken.add(key)
                self.log(f'PLG  stats block "{key}" failed — hidden for this session ({exc})',
                         "emcy0")
                continue
            if not data:
                continue
            block = {"key": key, "title": prov.title}
            if data.get("note"):
                block["note"] = str(data["note"])
            fields = [{"label": str(f.get("label", "")), "value": str(f.get("value", "")),
                       "hint": str(f.get("hint", ""))}
                      for f in data.get("fields") or []]
            tables = []
            for t in (data.get("tables") or [])[:self._BLOCK_TABLES]:
                cols = [{"label": str(c.get("label", "")),
                         "align": "r" if c.get("align") == "r" else "l"}
                        for c in (t.get("cols") or [])[:self._BLOCK_COLS]]
                if not cols:
                    continue
                rows = [[str(cell) for cell in row[:len(cols)]]
                        for row in (t.get("rows") or [])[:self._BLOCK_ROWS]]
                tables.append({"title": str(t.get("title", "")), "cols": cols, "rows": rows})
            # a capture is read, not driven: a button here would act on the
            # bus, which is not what these numbers are about
            buttons = [{"id": str(c["id"]), "label": str(c.get("label", "")),
                        "title": str(c.get("title", ""))}
                       for c in (data.get("controls") or [])[:self._BLOCK_CONTROLS]
                       if c.get("id")] if controls else []
            if buttons and data.get("action"):
                block["controls"] = buttons
                block["action"] = str(data["action"])
            if fields:
                block["fields"] = fields
            if tables:
                block["tables"] = tables
            if len(block) > 2 or block.get("note"):
                # a heading alone is a card that says a device answered
                out.append(block)
        return out

    def act_emcy_ack(self, p: dict) -> None:
        self.emcy_new = 0

    # -- object catalog ---------------------------------------------------
    def _catalog_from_eds(self, file: str) -> tuple[dict, list] | str:
        """Build the Objects-page catalog from a real EDS file on disk.

        Returns (catalog, groups), or an error text when the file is missing
        or unparseable — the Objects page shows that instead of staying
        silently empty. Cached per file mtime, parse failures included:
        snapshot() runs every tick.
        """
        path = self.db.eds_dir / file
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return f'EDS file "{file}" is missing from the workspace — upload it again in Setup'
        cached = self._catalog_cache.get(file)
        if cached and cached[0] == mtime:
            return cached[1]

        try:
            od = load_eds(path)
        except Exception as exc:
            err = f'EDS "{file}" could not be parsed — {exc}'
            self._catalog_cache[file] = (mtime, err)
            return err

        # The object dictionary's areas (CiA 301), and only those this EDS has
        # objects in: an empty one listed beside the rest reads as a part of
        # the device that is there and holds nothing. The manufacturer area
        # comes in its 0x1000 blocks — vendors lay their objects out by
        # block, and one list from 0x2000 to 0x5FFF ran to hundreds of rows
        # on a device using three of them, with no way to go to one. The
        # areas above 0x9FFF were dropped without a word before; a device
        # that has objects there now shows them.
        group_defs = [("comm", "Communication", 0x1000, 0x1FFF),
                      *[(f"manu-{block:04X}", "Manufacturer", block, block + 0xFFF)
                        for block in (0x2000, 0x3000, 0x4000, 0x5000)],
                      ("profile", "Device profile", 0x6000, 0x9FFF),
                      ("netvar", "Network variables", 0xA000, 0xAFFF),
                      ("sysvar", "System variables", 0xB000, 0xBFFF)]
        catalog: dict[str, list] = {k: [] for k, _, _, _ in group_defs}
        # named by the family whose EDS this is; a file no plugin seeded has
        # no owner and takes the first answer of any
        owner = self._eds_owner.get(file, "")

        def add_row(var: ODVariable) -> None:
            for key, _, lo, hi in group_defs:
                if lo <= var.index <= hi:
                    info = info_of(var)
                    default = var.value if var.value is not None else var.default
                    if default is None:
                        val = "—"
                    elif isinstance(default, str):
                        val = default
                    elif isinstance(default, float):
                        val = str(default)
                    elif isinstance(default, (bytes, bytearray)):
                        # DOMAIN and OCTET_STRING come from the EDS as bytes,
                        # and a download object's "DefaultValue=" as none of
                        # them. Shown the way a read shows them, low byte
                        # first; int() of them raised, and with it every
                        # state push while such a device was selected
                        val = "0x" + bytes(default)[::-1].hex().upper() if default else "—"
                    else:
                        width = max(info.bits // 8, 1) * 2
                        val = f"0x{int(default) & ((1 << (info.bits or 8)) - 1):0{width}X}"
                    idx, sub = f"0x{var.index:04X}", f"{var.subindex:02X}"
                    catalog[key].append([
                        idx, sub, self._label(idx, sub, info.name, owner),
                        info.type_name, info.access, val, info.lo, info.hi,
                    ])
                    return

        for obj in od.values():
            if isinstance(obj, ODVariable):
                add_row(obj)
            else:  # record/array: emit each member
                for sub in sorted(getattr(obj, "subindices", {})):
                    member = obj.subindices[sub]
                    if isinstance(member, ODVariable):
                        add_row(member)

        groups = [{"key": k, "label": lbl, "range": f"0x{lo:04X}–0x{hi:04X}",
                   "count": len(catalog[k])} for k, lbl, lo, hi in group_defs if catalog[k]]
        catalog = {k: rows for k, rows in catalog.items() if rows}
        self._catalog_cache[file] = (mtime, (catalog, groups))
        return catalog, groups

    def _object_catalog(self) -> tuple[dict, list, str]:
        """Catalog of the selected device's EDS plus a hint that explains an
        empty catalog — no invented placeholder objects."""
        sel = self.sel_devices
        if not sel:
            return {}, [], ("select a device in the Devices box and a matching "
                            "EDS file in Setup to browse its object dictionary")
        eds = sel[0]["eds"]
        if eds in ("", "—"):
            return {}, [], (f"node {sel[0]['node']:02d} has no EDS file assigned — enable a "
                            "matching EDS file in Setup (it is assigned automatically once "
                            "its identity matches), or pick one via the device's ⋮ menu")
        built = self._catalog_from_eds(eds)
        if isinstance(built, str):
            return {}, [], built
        return built[0], built[1], ""

    def _load_symbols(self) -> SymbolTables:
        """Copy each plugin's packaged headers into ``<workspace>/symbols/
        <plugin>/``, then parse everything found there.

        Every start, over whatever is there. A header is part of the plugin
        the way its panels and its EDS are, and those are read from the
        package every start too — a copy of one of them that outranked the
        package meant the plugin's own author could edit a header, watch
        the panel beside it update, and find the dropdown those symbols
        fill still empty. That is what this did: seeded once and never
        again, so every workspace stayed the snapshot of the day it was
        made, and the way out of it was to know which of two folders to
        delete.

        A file no plugin ships is left alone, which is what the folder is
        for besides looking at: the headers of a firmware under test go in
        beside these under names of their own. Editing one of these copies
        does not survive a start — the plugin is where that edit belongs.

        Origins are per plugin directory, so two vendors' identically
        named tables stay apart instead of the winner depending on file
        order. What reads which of them is ``symbols_for``: a plugin's
        hooks, its own test cases and flows and the devices of its family
        read their own directory first, and the others only where they do
        not contradict it.

        Two installed plugins that define a name differently are two device
        families — the case ``symbols_for`` exists for, and no fault. That
        is said once, as an info line naming the plugins and counting the
        names, not once per name: with two families it was hundreds of red
        lines at every start about a state that needs nothing done. A
        plugin whose own headers contradict each other is another matter and
        is still reported name by name, since nothing can be scoped away
        there.

        A directory that no installed plugin owns any more — the plugin
        was uninstalled, the copy stayed behind, since the folder is
        somebody's — is still read, because a header of a firmware under
        test lives in the same place. Where it defines a name differently
        from another directory it says so, in one line: an installed
        plugin's own files are not affected by it (they read their own),
        but any other file has to say which directory it means.
        """
        for plugin in self.plugins:
            for src_dir in plugin.symbol_dirs():
                # a directory the plugin names and does not have is a
                # packaging fault, and one that copies nothing and says
                # nothing looks exactly like a firmware with no tables in it
                if not Path(src_dir).is_dir():
                    self.log(f"SYM  {plugin.name} names {src_dir} and there is no such "
                             f"directory — no headers to read", "emcy0")
                    continue
                dst_dir = self.symbols_dir / plugin.name
                dst_dir.mkdir(parents=True, exist_ok=True)
                for src in sorted(Path(src_dir).glob("*.h")):
                    dst = dst_dir / src.name
                    if not dst.exists() or dst.read_bytes() != src.read_bytes():
                        shutil.copy2(src, dst)
        origins = [(d.name, d) for d in sorted(self.symbols_dir.glob("*"))
                   if d.is_dir()] if self.symbols_dir.is_dir() else []
        tables = load_symbols(origins)
        if tables.by_name:
            self.log(f"SYM  {len(tables.by_name)} symbols in {len(tables.tables)} tables "
                     f"from {', '.join(o for o, _ in origins)}")
        for err in tables.errors:
            self.log(f"SYM  {err}", "emcy0")
        installed = {p.name for p in self.plugins}
        # two installed plugins that define a name differently are two device
        # families, and that is no fault: it is said once, not once per name
        families: dict[tuple[str, ...], int] = {}
        for syms in tables.ambiguous.values():
            own = [s for s in syms if s.origin in installed]
            if len({s.origin for s in own}) > 1 and len({s.value for s in own}) > 1:
                key = tuple(sorted({s.origin for s in own}))
                families[key] = families.get(key, 0) + 1
        for owners, count in sorted(families.items()):
            self.log(f"SYM  {' and '.join(owners)} define {count} name(s) differently — each "
                     f"plugin's devices, test cases and flows read its own headers; a file "
                     f"of your own needs <plugin>:NAME for those names")
        for origin, _directory in origins:
            if origin in installed:
                continue
            clashes = sum(1 for syms in tables.ambiguous.values()
                          if any(sym.origin == origin for sym in syms)
                          and any(sym.origin != origin for sym in syms))
            if clashes:
                self.log(f"SYM  symbols/{origin} belongs to no installed plugin and defines "
                         f"{clashes} name(s) differently from another directory — an installed "
                         f"plugin's own files and devices keep reading their own headers; any "
                         f"other file needs {origin}:NAME for those names", "emcy0")
        return tables

    def act_num_base(self, p: dict) -> None:
        """Hex or dec for every value shown. Persisted, because it is a
        reading habit rather than a per-session choice."""
        self.num_base = "dec" if self.num_base == "hex" else "hex"
        self.db.set("num_base", self.num_base)

    def act_symbols_reload(self, p: dict) -> None:
        """Take the headers again — the plugins' and whatever else is in the
        workspace directory — so neither dropping in the headers of a newer
        firmware nor editing a plugin's needs a restart."""
        self.symbols = self._load_symbols()
        # the names every view shows come from those tables (see _label),
        # so a reload that did not empty this would leave the old firmware
        # naming the objects of the new one. Its sibling memos go with it —
        # the manufacturer error names and the per-owner merges: nothing
        # worked out before a reload is to outlive it
        self._sym_labels.clear()
        self._mec_texts.clear()
        self._owner_cache.clear()
        self._catalog_cache.clear()
        self._load_testcases()

    def _value_view(self, catalog: dict) -> dict[str, dict]:
        """Per object key: the number in the chosen base, every reading of
        it for the tooltip, and the symbolic one where a plugin declared
        fields for it. Built here rather than in the frontend so parsing
        and formatting have exactly one home."""
        keys: dict[str, tuple[int, str]] = {}
        for rows in catalog.values():
            for row in rows:
                default = str(row[5])
                keys[f"{row[0]}:{row[1]}"] = (max(2, len(default.removeprefix("0x"))),
                                              default)
        for key in self.obj_vals:
            keys.setdefault(key, (2, ""))

        # loaded once for the whole table rather than per row: OdCache
        # stats the file on every call, and a catalog is a thousand rows
        # asked again on every tick
        dev = self.sel_devices[0] if self.sel_devices else None
        od = self._ods.load(dev["eds"]) if dev else None
        # read as the family of the device on screen reads it — once, not
        # per row: the table is a thousand of them asked again every tick
        owner = self._owner()
        symbols = self._symbols_of(owner)

        out: dict[str, dict] = {}
        for key, (width, default) in keys.items():
            # an object nobody has read yet still shows its EDS default, and
            # that has to follow the chosen base too — otherwise half the
            # table stays hex while the other half switches
            raw = self.obj_vals.get(key) or default
            if raw in (None, "", "—"):
                continue
            # the file's value, not the device's: nothing has been read or
            # seen for this object, and the page has to say so — a default
            # drawn like a reading is a number nobody measured
            from_file = not self.obj_vals.get(key)
            idx, _, sub = key.partition(":")
            want_i, want_s = _addr_int(idx), _addr_int(sub)
            info = object_info(od, want_i, want_s or 0) if want_i is not None else None
            # a device name is a word. The table used to read it as the
            # number its bytes happen to spell, in whichever base — and
            # neither reading of nineteen digits is the name
            if info is not None and info.is_text and (text := _hex_to_text(raw)):
                out[key] = {"txt": text, "alt": f"{text} · {raw}", "sym": "", "oor": False,
                            "dflt": from_file}
                continue
            try:
                value = int(str(raw), 16)
            except ValueError:
                continue  # string-typed object: leave it exactly as it is
            fields = self._fields_for(key, owner)
            # what the word *means* as a number. Hex stays the word as
            # stored — that is what a word is — while decimal is the
            # reading the EDS declares: 0xFE0C is -500 on an INTEGER16 and
            # 65036 on a UNSIGNED16, and only the file can say which
            dec = info.signed(value) if info is not None else value
            # what the number means beside the number itself: the symbolic
            # reading where a plugin declared fields, the physical one
            # where it declared a unit. Never both — a mode word is not
            # measured in anything, and a tension is not an enum
            quantity = self._unit_for(key, owner)
            meaning = describe(value, fields, symbols) if fields else ""
            if not meaning and quantity is not None:
                meaning = quantity.with_unit(raw, info.signed_bits if info else 0)
            out[key] = {
                "txt": format_number(value, "hex", width) if self.num_base == "hex"
                else str(dec),
                "alt": alternatives(value, fields, symbols, width, dec)
                + (f" · {meaning}" if quantity is not None and meaning else ""),
                "sym": meaning,
                # the EDS's own limits, checked against that same reading.
                # It used to be checked in the browser, against the text on
                # screen parsed as hex — so with the table in decimal a 500
                # was compared as 0x500, and the warning was about 1280
                "oor": info is not None and _out_of_range(dec, info.lo, info.hi),
                "dflt": from_file,
            }
        return out

    def _mirror_slots(self, eds: str) -> list[dict]:
        entry = next((e for e in self.db.eds_list() if e["file"] == eds), None)
        return entry["display_slots"] if entry else []

    def _mirror_data(self) -> dict | None:
        """Sidebar display-mirror panel for the selected device — only when
        its EDS declares slots (db.eds_set_display); no generic readout
        invented for devices that don't define one, since the panel mimics
        one specific machine family's own front-panel LCD.

        Values come from the same obj_vals cache Objects-page reads/writes
        already populate (falling back to the EDS default when never
        read), so writing the backing object anywhere updates the mirror
        too. act_mirror_refresh performs the actual SDO read into that
        cache — there is no periodic polling here.
        """
        sel = self.sel_devices
        if not sel:
            return None
        slots = self._mirror_slots(sel[0]["eds"])
        if not slots:
            return None
        od = self._ods.load(sel[0]["eds"])
        values = []
        for slot in slots:
            hexval = self.obj_vals.get(f"{slot['idx']}:{slot['sub']}")
            if hexval is None:
                var = find_var(od, int(slot["idx"], 16), int(slot["sub"] or "0", 16)) if od else None
                default = (var.value if var and var.value is not None else var.default) if var else None
                num = default if isinstance(default, (int, float)) else None
            else:
                try:
                    num = int(hexval, 16)
                except ValueError:
                    num = None
            values.append({"label": slot["label"], "value": "—" if num is None else str(num)})
        return {"node": sel[0]["node"], "values": values}

    def _panel_data(self) -> list[dict]:
        """Plugin-contributed sidebar panels for the selected device.

        The core knows nothing about which devices these apply to — that
        is the panel's own matches(). Same on-demand rule as the display
        mirror above: render() reads caches, and the bus is only touched
        by the plugin actions the panel's buttons dispatch.
        """
        sel = self.sel_devices
        if not sel or not self._device_panels:
            return []
        dev = sel[0]
        eds = next((e for e in self.db.eds_list() if e["file"] == dev["eds"]), None)
        panels = []
        for key, panel in self._device_panels:
            if key in self._panels_broken:
                continue
            try:
                data = panel.render(self, dev) if panel.matches(dev, eds) else None
            except Exception as exc:  # a broken panel must not break the snapshot
                self._panels_broken.add(key)
                self.log(f'PLG  panel "{key}" failed — hidden for this session ({exc})',
                         "emcy0")
                continue
            if data:
                panels.append({"key": key, "title": panel.title, "node": dev["node"]} | data)
        return panels

    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        sel = self.sel_devices
        first = sel[0] if sel else None
        demo = self.adapter == "demo"
        # before "sel" below is read: listing the library is what notices
        # that the selected file is gone, and repairs the selection
        fw_catalog = self._fw_catalog()
        catalog, obj_groups, obj_hint = self._object_catalog()
        eds_files = self._eds_rows()
        conflicts = self._eds_conflicts()
        winners = {ident: e["file"] for ident, e in self._eds_by_identity().items()}
        for e in eds_files:
            ident = normalize_identity(e["ident"])
            group = conflicts.get(ident, []) if e["enabled"] else []
            e["conflict"] = [f for f in group if f != e["file"]]
            e["conflictWin"] = bool(e["conflict"]) and winners.get(ident) == e["file"]
        return {
            "connected": self.connected,
            "version": VERSION,
            "workspace": self.workspace_name,
            "workspaces": {"list": self._workspace_names(),
                           "canSwitch": bool(self.workspaces_root and self.on_workspace_switch),
                           "folder": self.workspace_folder,
                           "data": self.data_folder, "dataNext": self.data_folder_next,
                           "dataFixed": self.data_fixed,
                           "settingsFile": str(usersettings.settings_file())},
            "busLoad": round(self.bus_load, 1),
            "errFrames": self.err_frames,
            "scanBusy": self.scan_busy,
            "adapter": self.adapter,
            "bitrate": self.bitrate,
            "channel": self.channel_for(self.adapter),
            "channelList": self.channel_list,
            "ownNodeId": self.own_node_id,
            "scanRange": list(self.scan_range),
            "sdoTimeoutMs": self.sdo_timeout_ms,
            "browse": self.browse,
            "adapters": self.adapter_cards,
            "ext": {
                "plugins": [p.name for p in self.plugins],
                "addressing": self.addressing.name if self.addressing else None,
                "canInstall": self.plugin_dir is not None,
                "installed": self._installed_plugin_packages(),
                "symbols": self.symbols.summary(),
            },
            "devices": self.devices,
            "logs": self.logs[-30:],
            "emcyNew": self.emcy_new,
            "eds": {"files": eds_files, "match": self._eds_matches()},
            "mc": self.mc | {"ref": self.mc_ref, "hbLost": sorted(self._hb_lost),
                             "teach": self.teach, "flows": self._addressing_flows(),
                             "flowNames": {f: head["name"] for f, head in self._flow_headers().items()},
                             "flowFrom": self._flow_origins(),
                             "procedures": self._flow_buttons()},
            "production": self._production_flows(),
            "paths": self.paths | {"eds": str(self.db.eds_dir)},
            "objects": {
                "catalog": catalog,
                "groups": obj_groups,
                "vals": self.obj_vals,
                "hint": obj_hint,
                "base": self.num_base,
                "fmt": self._value_view(catalog),
                "view": self.obj_view,
                "panel": self._panel_view() if self.obj_view == "panel" else None,
                "hasPanel": self._panel() is not None,
            },
            "mirror": self._mirror_data(),
            "psu": self._psu_data(),
            "panels": self._panel_data(),
            "favorites": {
                "rows": self._fav_view(),
                "lastDb": self.db.last_values_ts(first["sn"]) if first else None,
            },
            "raw": self.raw_rows,
            "sync": {"run": self.sync_run, "ms": self.sync_ms},
            "reportCount": self._report_count(),
            "pathsCustom": self.paths_custom,
            "tests": {
                "loading": self.tc_loading,
                # the last column is what act_run_start's DUT guard reads:
                # a case addressing its device by code carries its own
                # target and one with dut: none has none, only "selected"
                # needs one picked in the Devices box. The demo rows below are shorter and so read as
                # False, which is right — that catalog runs in sim mode
                # and never touches a device. After it, the family the
                # case is for ("" for every device's).
                "catalog": ([[tc.id, tc.name, ", ".join(tc.tools) or "—",
                              tc.est or "—", bool(tc.error), tc.grade, tc.variants,
                              tc.file, tc.error or "", tc.dut == "selected",
                              self._case_family(tc.file)]
                             for tc in sorted(self.testcases.values(), key=lambda t: t.id)]
                            if self.testcases
                            else [list(t) + ["", [], "", ""] for t in data.TESTS]
                            if demo and not self.tc_loading else []),
                #: what the two catalog filters can offer, from what is
                #: actually in the folder — an empty dropdown is better
                #: than one listing grades no case has
                "grades": sorted({tc.grade for tc in self.testcases.values() if tc.grade}),
                #: whose cases the list shows: the selected devices'
                #: families, null for everybody's
                "families": self._selected_families(),
                "variants": sorted({v for tc in self.testcases.values()
                                    for v in tc.variants}),
                # the demo's "previous run" lasts until a run starts here,
                # which clears the column as a run on real test cases does
                "lastRes": data.LAST_RESULTS
                           if not self.testcases and demo and not (self.running or self.results
                                                           or self.tc_loading)
                           else {},
                "runProg": self.run_prog,
                "manual": self.manual_prompt,
                "sel": sorted(self.test_sel),
                "running": self.running,
                "runOrder": self.run_order,
                "runIdx": self.run_idx,
                "results": self.results,
                "stopOnErr": self.stop_on_err,
                "toolFilter": self.tool_filter,
                "repeatCase": self.repeat_case,
                "repeatRun": self.repeat_run,
                "fileCount": len(self.testcases),
                "reports": self.reports or (list(data.SEED_REPORTS) if demo else []),
                "overview": self.overview,
                # only once the Result filter has asked for a window
                "history": self.test_history,
                "suites": sorted(self.suites),
                "activeSuite": self.active_suite,
            },
            "swdl": {
                "fw": fw_catalog,
                "folder": self.paths.get("fw", ""),
                "strategy": self._swdl.name,
                "vendor": not isinstance(self._swdl, SimSwdlStrategy),
                "sel": self.fw_sel,
                "mode": self.swdl_mode,
                "run": self.swdl_run,
                "done": self.swdl_done,
                "prog": {str(k): round(v) for k, v in self.swdl_prog.items()},
                "phase": {str(k): v for k, v in self.swdl_phase.items()},
                "err": {str(k): v for k, v in self.swdl_err.items()},
            },
            "trace": self._trace_snapshot(),
        }
