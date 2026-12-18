"""What plugin packages outside this repository are built against.

A plugin is delivered as a wheel and stays on a bench as it is, while the
core under it moves with every ``pip install --upgrade canopen-bench``. It
declares the range it was built for — ``canopen-bench>=1.0.x,<2``, see
docs/extending.md — and that declaration is all that stands between the
wheel and a core it has never run on. So within one major version the
names a plugin imports from ``canopen_bench`` have to stay importable, and
callable the way plugin code calls them. This file is that promise, as
tables.

It pins names and call shapes and nothing else. What the hooks *do* is
tested where the core uses them (test_plugins.py, test_families.py); what
is checked here is what breaks a wheel at import or at its first call — a
parameter renamed, a default dropped, a helper moved — and what no
behaviour test notices, because the caller is not in this repository.

The tables below were taken from plugin packages, this repository's own
and others outside it, by listing what they import, how they call it and
what they read. The exception is the hook table: that is
``canopen_bench/plugin.py`` as it stood when this file was written, set
down as it is — a snapshot, not computed, because a table computed from the
file it checks cannot fail.

A name with a leading underscore (``core._resolve``, ``mcp._device``) is in
the tables because plugin code imports it. From then on the underscore no
longer means free to change.

Calls and hooks are compared in opposite directions, on purpose. A plugin
calls the core, so the core may take more than before: a new parameter at
the end, with a default, and the call as the plugin writes it still binds.
The core calls a plugin's hooks, with the arguments it passes today — an
override written against today's signature breaks on a new parameter even
when that one has a default. So for a hook the list of names has to stay
exactly what it is, and a changed list is a failure.

When a test here fails
----------------------

* Keep the old name or the old parameter working: an alias, a default.
  That is the usual answer, and nothing in this file changes.
* An additive change needs no entry: a new optional parameter at the end,
  a new attribute, a new function. A new hook does — it needs its line in
  HOOKS, because from the moment it is released plugins may override it,
  and from then on the core has to keep calling it the way it does.
* A break on purpose is a version change in the first position, 2.0.0
  (CONTRIBUTING.md, "Versioning"), because plugins declare ``<2``. Only
  then does a table change, and in the same branch as that bump.
* An entry is added when a plugin package starts using something that is
  not listed yet.

What does not belong here is editing a table until the test passes. That
turns a break into a pass and leaves the wheel on the bench exactly where
it was.
"""
from __future__ import annotations

import importlib
import inspect
from typing import NoReturn

import pytest
from conftest import connect_and_scan, write_seed_eds_files

from canopen_bench.core import Bench
from canopen_bench.db import Db

#: the tail of every failure here, for whoever meets one without having read
#: the top of the file
RULES = ('Plugin packages outside this repository are built against this. "When a test here '
         'fails" in the docstring of tests/test_plugin_contract.py says what to do: keep the old '
         "name working, or make it a 2.0.0 — and do not change the table until the test passes.")


# -- the tables ---------------------------------------------------------------

#: Where plugin code imports from. A name with a leading underscore is here
#: because a plugin package reaches for it.
IMPORTS = {
    "canopen_bench": ("__version__",),
    "canopen_bench.plugin": ("AddressingProvider", "BenchPlugin", "DemoHook", "DevicePanel", "McpTool",
                             "StatsProvider", "StepType", "SwdlStrategy", "TraceDecoder"),
    "canopen_bench.symbols": ("SymbolError", "load_symbols", "parse_header"),
    "canopen_bench.values": ("Field",),
    "canopen_bench.eds_od": ("eds_text",),
    "canopen_bench.bus.interface": ("SdoResult",),
    "canopen_bench.mcp": ("_device", "_select", "device_command", "sdo_write"),
    "canopen_bench.core": ("_resolve",),
}

#: How plugin code calls them. Per entry: the name inside its module
#: (``Class.method`` for a method), the leading parameters a plugin passes
#: positionally — the names as the core has them, and the order is the
#: meaning — and the names it passes by keyword. The same method twice is
#: two ways of calling it.
CALLS = {
    "canopen_bench.core": [
        ("_resolve", ("value", "regs", "builtins"), ()),
        # on a Bench instance
        ("Bench.log", ("msg",), ()),
        ("Bench.log", ("msg", "type_"), ()),
        ("Bench.symbols_for", ("plugin",), ()),
        ("Bench.dispatch", ("action", "p"), ()),
        ("Bench.spawn", ("coro",), ()),
        ("Bench.remember", ("key", "value"), ()),       # as docs/extending.md shows it
        ("Bench.remember", ("key", "value", "node"), ()),
        ("Bench.device_value", ("key",), ()),
        ("Bench.fw_path", (), ()),
    ],
    "canopen_bench.eds_od": [
        ("eds_text", ("raw",), ()),
    ],
    "canopen_bench.mcp": [
        ("_device", ("b", "node"), ()),
        ("_select", ("b", "node"), ()),
        ("device_command", ("b", "a"), ()),
        ("sdo_write", ("b", "a"), ()),
    ],
    "canopen_bench.plugin": [
        ("McpTool", ("name", "description", "run", "params", "required"), ("read_only",)),
    ],
    "canopen_bench.symbols": [
        ("load_symbols", ("dirs",), ()),
        ("parse_header", ("text", "source"), ()),
        # what a hook is handed as ``symbols``
        ("SymbolTables.value", ("name",), ()),
        ("SymbolTables.name", ("table", "value"), ()),
    ],
    "canopen_bench.values": [
        ("Field", ("table",), ("table", "flags", "mask", "label", "shift")),
    ],
    "canopen_bench.bus.interface": [
        ("SdoResult", (), ("ok", "value", "abort")),
    ],
    # what ``AddressingProvider.new_session`` is handed
    "canopen_bench.db": [
        ("Db.get", ("key", "default"), ()),
        ("Db.set", ("key", "value"), ()),
    ],
    # what a ``DemoHook`` is handed as ``bus``
    "canopen_bench.bus.demo": [
        ("EdsDemoBus._read", ("node", "index", "sub"), ()),
        ("EdsDemoBus.device_nodes", (), ()),
        ("EdsDemoBus.emit_emcy", ("node", "code"), ()),
        ("EdsDemoBus.nmt_state", ("node",), ()),
        ("EdsDemoBus.profile", ("node",), ()),
        ("EdsDemoBus.queue_raw", ("cob", "data"), ()),
        ("EdsDemoBus.renumber", ("old", "new"), ()),
        ("EdsDemoBus.set_nmt", ("node", "state"), ()),
        ("EdsDemoBus.unconfigure", ("node",), ()),
        ("EdsDemoBus.unconfigured", (), ()),
        ("EdsDemoBus.wake", ("node",), ()),
    ],
}

#: What plugin code calls on a bus — ``bench.bus``, or the ``bus`` a step is
#: handed — written once for the three classes below.
BUS = [
    ("send_raw", ("cob", "data"), ()),
    ("send_frames", ("cob", "payloads", "stop", "gap"), ()),
    ("nmt", ("command", "node"), ()),
    ("sdo_read", ("node", "index", "sub", "timeout"), ()),
    ("sdo_write", ("node", "index", "sub", "value", "timeout"), ()),
    ("sdo_download", ("node", "index", "sub", "data", "progress", "timeout"), ("progress", "timeout")),
]

#: ``bench.bus`` is whichever of these the adapter calls for. A call that
#: binds on the interface and not on the class behind it still breaks the
#: wheel, on that adapter only — and nothing else in the suite would say so.
BUS_CLASSES = {
    "canopen_bench.bus.interface": "BusInterface",
    "canopen_bench.bus.canopen_bus": "CanopenBus",
    "canopen_bench.bus.demo": "EdsDemoBus",
}

#: What plugin code reads or writes on an instance. Looked for on a real one:
#: most of these are set in ``__init__``, which a class never shows.
ATTRIBUTES = {
    "Bench": ("bus", "connected", "demo", "devices", "emcy_seen", "obj_vals", "paths", "running",
              "scan_busy", "sel_devices", "swdl_done", "swdl_err", "swdl_mode", "swdl_phase",
              "swdl_prog", "swdl_run"),
    "EdsDemoBus": ("session",),
    "SymbolTables": ("tables", "descriptions"),
    "Symbol": ("name", "value", "table", "desc"),
    "SdoResult": ("ok", "value", "abort"),
}

#: The keys of a row of ``bench.devices`` that plugin code reads.
DEVICE_KEYS = ("node", "sn", "fw")

#: The group a wheel registers its plugin class under, in its own metadata.
ENTRY_POINT_GROUP = "canopen_bench.plugins"

#: The classes plugin code subclasses, and overrides the hooks of.
HOOK_BASES = ("AddressingProvider", "DemoHook", "TraceDecoder", "StatsProvider", "DevicePanel",
              "StepType", "SwdlStrategy", "BenchPlugin")

#: What the core calls on a plugin's subclass: base class, hook, the
#: parameters without ``self`` — exactly these, in this order — and whether
#: the hook is ``async``. One line per hook: a new one gets its line when it
#: is released.
HOOKS = [
    ("AddressingProvider", "new_session", ("db",), False),
    ("DemoHook", "on_raw_frame", ("bus", "cob", "data"), False),
    ("DemoHook", "press_button", ("bus",), False),
    ("DemoHook", "on_sdo_read", ("bus", "node", "index", "sub"), False),
    ("DemoHook", "on_sdo_write", ("bus", "node", "index", "sub", "value"), False),
    ("DemoHook", "on_sdo_download", ("bus", "node", "index", "sub", "data"), False),
    ("TraceDecoder", "decode", ("cob", "data"), False),
    ("StatsProvider", "observe", ("cob", "data"), False),
    ("StatsProvider", "render", ("bench",), False),
    ("StatsProvider", "reset", (), False),
    ("StatsProvider", "fresh", (), False),
    ("DevicePanel", "matches", ("dev", "eds"), False),
    ("DevicePanel", "shown", ("bench", "dev"), False),
    ("DevicePanel", "render", ("bench", "dev"), False),
    ("StepType", "validate", ("val",), False),
    ("StepType", "label", ("val",), False),
    ("StepType", "execute", ("bench", "bus", "node", "val", "regs", "builtins"), True),
    ("SwdlStrategy", "start", ("bench",), False),
    ("SwdlStrategy", "step", ("bench",), False),
    ("SwdlStrategy", "stop", ("bench",), False),
    ("BenchPlugin", "adapters", (), False),
    ("BenchPlugin", "adapter_backends", (), False),
    ("BenchPlugin", "seed_eds", (), False),
    ("BenchPlugin", "firmware", (), False),
    ("BenchPlugin", "describe_firmware", ("path",), False),
    ("BenchPlugin", "object_fields", ("symbols",), False),
    ("BenchPlugin", "object_units", ("symbols",), False),
    ("BenchPlugin", "describe_object", ("index", "sub", "symbols"), False),
    ("BenchPlugin", "symbol_dirs", (), False),
    ("BenchPlugin", "emcy_mec_text", ("mec",), False),
    ("BenchPlugin", "testcase_dirs", (), False),
    ("BenchPlugin", "flow_dirs", (), False),
    ("BenchPlugin", "addressing_provider", (), False),
    ("BenchPlugin", "demo_hooks", (), False),
    ("BenchPlugin", "trace_decoders", (), False),
    ("BenchPlugin", "stats_providers", (), False),
    ("BenchPlugin", "device_panels", (), False),
    ("BenchPlugin", "eds_dirs", (), False),
    ("BenchPlugin", "object_panels", (), False),
    ("BenchPlugin", "emcy_codes", (), False),
    ("BenchPlugin", "actions", ("bench",), False),
    ("BenchPlugin", "step_types", (), False),
    ("BenchPlugin", "swdl_strategy", (), False),
    ("BenchPlugin", "mcp_tools", (), False),
    ("BenchPlugin", "mcp_instructions", (), False),
]

#: The class attributes a plugin sets on its subclass, which have a default.
HOOK_ATTRIBUTES = [
    ("AddressingProvider", "name"),
    ("AddressingProvider", "flow"),
    ("DemoHook", "name"),
    ("TraceDecoder", "name"),
    ("StatsProvider", "key"),
    ("StatsProvider", "title"),
    ("DevicePanel", "key"),
    ("DevicePanel", "title"),
    ("StepType", "key"),
    ("SwdlStrategy", "name"),
    ("SwdlStrategy", "preferred_mode"),
    ("BenchPlugin", "name"),
]


# -- what the tests need ------------------------------------------------------

def _refuse(message: str) -> NoReturn:
    """Fail with the message and nothing else: the traceback of a test about
    names says where the test is, which is not what anybody has to find."""
    pytest.fail(f"{message}\n\n{RULES}", pytrace=False)


def _find(module: str, qualname: str):
    """What ``module.qualname`` names, or a failure that says which entry is gone."""
    try:
        found = importlib.import_module(module)
        for part in qualname.split("."):
            found = getattr(found, part)
    except (ImportError, AttributeError) as exc:
        reason = str(exc)
    else:
        return found
    _refuse(f"plugin packages use {module}.{qualname}, and it cannot be found: {reason}")


def _parameters(func) -> list[inspect.Parameter]:
    """The parameters a caller sees. A method taken from its class has ``self``
    first, and nobody passes that."""
    params = list(inspect.signature(func).parameters.values())
    return params[1:] if params and params[0].name == "self" else params


def _breaks(func, positional, keywords) -> list[str]:
    """Why a call written the way the table says plugins write it would not
    bind to ``func``, as sentences; nothing when it binds.

    The leading parameters carry the recorded names in the recorded order and
    can be passed positionally, every recorded keyword can be passed by
    keyword, and everything else has a default — an unrecorded parameter
    without one is an argument the plugin's call does not pass.
    """
    params = _parameters(func)
    lead = params[:len(positional)]
    why = []
    names = tuple(p.name for p in lead)
    if names != tuple(positional):
        why.append(f"its leading parameters are ({', '.join(names)}), plugins pass "
                   f"({', '.join(positional)}) positionally")
    why += [f"{p.name} is {p.kind.description} now, plugins pass it positionally"
            for p in lead if p.kind not in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    by_name = {p.name: p for p in params}
    takes_any = any(p.kind is p.VAR_KEYWORD for p in params)
    for name in keywords:
        param = by_name.get(name)
        if param is None:
            if not takes_any:
                why.append(f"there is no parameter {name}, plugins pass it by keyword")
        elif param.kind not in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY):
            why.append(f"{name} is {param.kind.description} now, plugins pass it by keyword")
    recorded = {*positional, *keywords}
    why += [f"{p.name} has no default, and the call as plugins write it does not pass it"
            for p in params[len(positional):]
            if p.name not in recorded and p.default is p.empty
            and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    return why


def _call_text(qualname: str, positional, keywords) -> str:
    """An entry the way it reads at the call, with ``;`` between what is
    passed positionally and what by keyword: ``Field(table; mask=, flags=)``."""
    args = ", ".join(positional)
    named = ", ".join(f"{name}=" for name in keywords)
    return f"{qualname}({args}{'; ' if args and named else ''}{named})"


def _calls():
    """CALLS and BUS as one list of test parameters, each named by its call."""
    rows = [(module, qualname, positional, keywords)
            for module, entries in CALLS.items() for qualname, positional, keywords in entries]
    rows += [(module, f"{cls}.{qualname}", positional, keywords)
             for module, cls in BUS_CLASSES.items() for qualname, positional, keywords in BUS]
    return [pytest.param(*row, id=f"{row[0].rsplit('.', 1)[-1]}.{_call_text(*row[1:])}") for row in rows]


def _literal(names) -> str:
    """A tuple of names as the table writes it, to paste into the table."""
    return "(" + ", ".join(f'"{name}"' for name in names) + ("," if len(names) == 1 else "") + ")"


def _def(is_async: bool) -> str:
    return "async def" if is_async else "def"


#: a header as plugin code meets one — an enum, read by the functions the
#: plugin calls itself
HEADER = """\
/// @brief The keys of an invented panel
typedef enum eKey {
    eKey_Up,    //!< goes up
    eKey_Down,
} eKey;
"""


@pytest.fixture()
def bench(tmp_path):
    return Bench(Db(tmp_path / "test.db"))  # default adapter: demo


@pytest.fixture()
def instances(bench, tmp_path):
    """One real instance of each thing ATTRIBUTES names."""
    from canopen_bench.bus.demo import EdsDemoBus
    from canopen_bench.bus.interface import SdoResult
    from canopen_bench.symbols import load_symbols, parse_header

    folder = tmp_path / "headers"
    folder.mkdir()
    (folder / "keys.h").write_text(HEADER, encoding="utf-8")
    symbols, errors = parse_header(HEADER, "acme/keys.h")
    assert symbols and not errors, f"the sample header does not parse: {errors}"
    assert isinstance(bench.bus, EdsDemoBus), "a bench on the demo adapter has no demo bus"
    return {"Bench": bench,
            "EdsDemoBus": bench.bus,
            "SymbolTables": load_symbols([("acme", folder)]),
            "Symbol": symbols[0],
            "SdoResult": SdoResult(ok=True)}


# -- imports and calls ----------------------------------------------------------

@pytest.mark.parametrize(("module", "name"),
                         [pytest.param(module, name, id=f"{module}:{name}")
                          for module, names in IMPORTS.items() for name in names])
def test_every_name_plugins_import_is_still_importable(module, name):
    _find(module, name)


@pytest.mark.parametrize(("module", "qualname", "positional", "keywords"), _calls())
def test_a_call_as_plugins_write_it_still_binds(module, qualname, positional, keywords):
    why = _breaks(_find(module, qualname), positional, keywords)
    if why:
        _refuse(f"plugin packages call {module}.{_call_text(qualname, positional, keywords)} "
                "and the call no longer binds:\n  - " + "\n  - ".join(why))


@pytest.mark.parametrize(("changed", "still_binds"), [
    pytest.param(lambda a, b, c=None: 0, True, id="unchanged"),
    pytest.param(lambda a, b, c=None, d=0: 0, True, id="a parameter with a default added at the end"),
    pytest.param(lambda a, b, **extra: 0, True, id="the keyword taken by **kwargs"),
    pytest.param(lambda a, bee, c=None: 0, False, id="a leading parameter renamed"),
    pytest.param(lambda b, a, c=None: 0, False, id="two leading parameters swapped"),
    pytest.param(lambda a, b, d, c=None: 0, False, id="a parameter without a default added"),
    pytest.param(lambda a, *, b, c=None: 0, False, id="a leading parameter made keyword-only"),
    pytest.param(lambda a, b, see=None: 0, False, id="a parameter passed by keyword renamed"),
    pytest.param(lambda a: 0, False, id="a leading parameter gone"),
])
def test_the_binding_check_notices_what_breaks_a_call(changed, still_binds):
    """The check is worth exactly as much as its rules, so each one is held
    against a change that breaks it — and against the changes that must not
    count as one, since a check that fails on an additive change is a check
    somebody edits the table to get past."""
    assert (not _breaks(changed, ("a", "b"), ("c",))) is still_binds


# -- instances ----------------------------------------------------------------

@pytest.mark.parametrize(("owner", "name"),
                         [pytest.param(owner, name, id=f"{owner}.{name}")
                          for owner, names in ATTRIBUTES.items() for name in names])
def test_an_attribute_plugins_read_is_still_there(instances, owner, name):
    if not hasattr(instances[owner], name):
        _refuse(f"plugin packages use {owner}.{name}, and an instance no longer has it")


def _assign_session(bus):
    bus.session = bytes([1, 2, 3])
    assert bus.session == bytes([1, 2, 3])


#: what plugin code does with these beyond looking at them, as the code
#: reads. A mapping that stops being one, a deque that stops being
#: reversible, an attribute that stops taking an assignment — each breaks at
#: the first line that does it.
USES = [
    ("Bench", 'bench.paths.get("fw", "")', lambda bench: bench.paths.get("fw", "")),
    ("Bench", "bench.obj_vals.pop(key, None)", lambda bench: bench.obj_vals.pop("0x2007:01", None)),
    ("Bench", "reversed(bench.emcy_seen)", lambda bench: list(reversed(bench.emcy_seen))),
    ("EdsDemoBus", "bus.session = bytes(data)", _assign_session),
]


@pytest.mark.parametrize(("owner", "code", "use"), USES, ids=[code for _, code, _ in USES])
def test_an_attribute_still_takes_what_plugins_do_with_it(instances, owner, code, use):
    try:
        use(instances[owner])
    except Exception as exc:
        raised = f"{type(exc).__name__}: {exc}"
    else:
        return
    _refuse(f"plugin packages do {code}, and it now raises {raised}")


def test_a_scanned_device_still_carries_the_keys_plugins_read(bench):
    write_seed_eds_files(bench)  # the demo bus makes devices from EDS files
    connect_and_scan(bench)
    assert bench.devices, "the demo scan found no device, so there is no row to look at"
    lacking = sorted({key for device in bench.devices for key in DEVICE_KEYS if key not in device})
    if lacking:
        _refuse(f"plugin packages read {', '.join(DEVICE_KEYS)} from a row of bench.devices; "
                f"after a scan the rows have no {', '.join(lacking)}")


def test_the_entry_point_group_is_still_the_one_wheels_register_under():
    """The one name nothing imports: a wheel carries it in its own metadata.
    A different one raises no error anywhere — every installed plugin is
    simply not found, and the bench starts as if it had never been there."""
    looks_under = _find("canopen_bench.plugin", "ENTRY_POINT_GROUP")
    if looks_under != ENTRY_POINT_GROUP:
        _refuse(f"wheels register their plugin under {ENTRY_POINT_GROUP!r}, and the bench now looks "
                f"under {looks_under!r} — no installed plugin would be found")


# -- hooks ----------------------------------------------------------------------

@pytest.mark.parametrize(("base", "hook", "params", "is_async"),
                         [pytest.param(*row, id=f"{row[0]}.{row[1]}") for row in HOOKS])
def test_a_hook_is_still_called_with_what_overrides_are_written_for(base, hook, params, is_async):
    """The core calls an override with these arguments, and an override that
    was written for today's list takes no other. A new parameter with a
    default does not help: it is the core that would pass it."""
    func = getattr(_find("canopen_bench.plugin", base), hook, None)
    if func is None:
        _refuse(f"{base}.{hook} is a hook plugin packages override, and the class has no such method")
    why = []
    names = tuple(p.name for p in _parameters(func))
    if names != params:
        why.append(f"it takes ({', '.join(names)}), overrides are written for ({', '.join(params)})")
    if inspect.iscoroutinefunction(func) != is_async:
        why.append(f"overrides are written as {_def(is_async)}, and it is {_def(not is_async)} now")
    if why:
        _refuse(f"the core calls {base}.{hook} on a plugin's subclass, and:\n  - " + "\n  - ".join(why))


@pytest.mark.parametrize(("base", "name"),
                         [pytest.param(*row, id=f"{row[0]}.{row[1]}") for row in HOOK_ATTRIBUTES])
def test_a_class_attribute_plugins_set_is_still_there(base, name):
    if not hasattr(_find("canopen_bench.plugin", base), name):
        _refuse(f"plugin packages set {base}.{name} on their subclass, and the class no longer has it")


def test_the_hook_table_lists_every_public_method_of_the_base_classes():
    """Mirror of the check in test_repo_hygiene.py for the hook table of
    docs/extending.md. A hook that was released and has no line here can be
    changed without a test noticing, and by then there is a plugin that
    overrides it. The class attributes a plugin sets are held to the same."""
    listed = {(base, hook) for base, hook, _, _ in HOOKS}
    hooks, attributes = [], []  # (name, the line that would list it)
    for base in HOOK_BASES:
        cls = _find("canopen_bench.plugin", base)
        for name in vars(cls):
            if name.startswith("_"):
                continue
            func = getattr(cls, name)
            if callable(func) and (base, name) not in listed:
                params = _literal([p.name for p in _parameters(func)])
                hooks.append((f"{base}.{name}",
                              f'    ("{base}", "{name}", {params}, {inspect.iscoroutinefunction(func)}),'))
            elif not callable(func) and (base, name) not in HOOK_ATTRIBUTES:
                attributes.append((f"{base}.{name}", f'    ("{base}", "{name}"),'))
    if hooks or attributes:
        sections = []
        if hooks:
            sections.append("add to HOOKS:\n" + "\n".join(line for _, line in hooks))
        if attributes:
            sections.append("add to HOOK_ATTRIBUTES:\n" + "\n".join(line for _, line in attributes))
        _refuse("no line in the table at the top of tests/test_plugin_contract.py for "
                + ", ".join(name for name, _ in hooks + attributes) + ". A public method or attribute of "
                "a hook base class is one plugins may override from the moment it is released, and from "
                "then on the core has to keep calling it the way it does.\n\n" + "\n\n".join(sections))
