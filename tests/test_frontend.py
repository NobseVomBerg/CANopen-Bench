"""The frontend is a file the test suite otherwise never opens.

``static/app.js`` is a single ES module full of nested ``html`` template
literals. A missing closing backtick in one of them is a *parse* error:
the module never executes, the page renders nothing at all, and every
Python test still passes — which is exactly how one shipped. So the file
gets parsed here, by a real JavaScript parser, before anything else.

Node is used rather than a hand-written scanner because the file has
regex literals, and telling a regex from a division is the part of
JavaScript lexing that nobody gets right by hand. Absent Node this skips
on a developer machine, but never in CI: a guard that quietly skips in
the one place it matters is not a guard.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "canopen_bench" / "static"


def _node() -> str | None:
    return shutil.which("node")


def test_app_js_parses_as_an_es_module(tmp_path):
    node = _node()
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is missing in CI — the frontend would go unparsed")
        pytest.skip("node not installed")
    # --check needs the module extension to parse `import` at all
    target = tmp_path / "app.mjs"
    target.write_text((STATIC / "app.js").read_text(encoding="utf-8"), encoding="utf-8")
    done = subprocess.run([node, "--check", str(target)],
                          capture_output=True, text=True)
    assert done.returncode == 0, f"static/app.js does not parse:\n{done.stderr}"


def test_the_page_loads_the_module_it_is_served(tmp_path):
    """A parse guard on a file nothing imports would guard nothing."""
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'type="module" src="/static/app.js"' in index


def test_every_dropdown_goes_through_the_one_memoised_select():
    """Preact clears and rewrites ``option.value`` while diffing an
    ``<option>``'s text child, on every render, changed or not. The page
    re-renders on every state snapshot, so an open native dropdown is
    rebuilt ten times a second and Chromium throws the highlight back to
    the current selection — you cannot pick anything unless you click
    inside one tick.

    Returning the identical vnode while the options and the selection are
    unchanged makes Preact skip the subtree. This was fixed once per
    dropdown, which meant the next dropdown someone wrote started broken
    again — and it did, twice. So there is exactly one ``<select>`` in the
    file and everything else uses it.

    Nothing else in the suite would notice if a raw ``<select>`` came
    back: the file still parses, every Python test still passes, and that
    dropdown is simply unusable.
    """
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    assert src.count("<select") == 1, "a dropdown outside OptionSelect — see this docstring"
    start = src.index("function OptionSelect(")
    body = src[start:src.index("\nfunction ", start + 1)]
    assert "useMemo" in body
    # the options arrive as a fresh array every tick, so the dependency has
    # to compare their contents — the array itself never matches
    assert "JSON.stringify(options)" in body
    assert "[key," in body and "[options," not in body
    # …and the handler through a ref, or the memo pins the first render's
    # closure and the dropdown acts on state that has since moved on
    assert "useRef" in body and "pick.current" in body


def test_a_typed_number_is_decimal_unless_it_says_0x():
    """One rule for a number a person types, and the box says it. The base
    chip used to decide it too, so with the table in hex a typed 12345678
    came back as 0x12345678 — the same digits, a different number, and the
    hint beside it promised the opposite ("hex needs 0x").

    Both boxes take a number, so both carry the same sentence, and the
    chip is beside each of them rather than only above the table.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "hex needs 0x" not in app, "the old hint read as if it were the rule"
    assert "0x… for hex" in app and "otherwise decimal" in app
    assert "Typing is unaffected" in app     # the chip says what it does not do
    assert app.count("numberHint") == 3      # the definition and both boxes
    assert app.count("baseChip") == 3        # the definition and both headers


def test_the_trace_toolbar_offers_autosave():
    """Autosave has no visible effect on the page it runs on — the trace
    looks the same either way — so the chip is the only thing that says
    whether the record is being kept. Its state comes from the server
    (`trace.auto`), not from a local `useState`: a browser reloaded
    mid-run must not claim autosave is off while the file goes on
    growing.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "send('trace_autosave')" in app
    assert "s.trace.auto" in app
    assert "auto.on" in app and "auto.file" in app  # chip state and the open segment
    assert "ring buffer" in app                     # the tooltip says why it exists
    # and what it costs: a feature that quietly eats a disk for two weeks
    # has to say so where it is switched on, not only in the docs
    assert "14 days" in app and "2 GB clear" in app
    # …and a run left alone for months has to see at a glance that nothing
    # is reaching the disk — the chip goes red, it does not go quiet
    assert "auto.warn" in app and "never switches itself off" in app


def test_the_trace_asks_the_server_by_age_whichever_way_it_reads():
    """The table can read newest first or oldest first, but the record it
    reads is stored one way — oldest first — and the server counts a window
    back from the newest row. So the row index under the scrollbar is not
    the index to ask with: reading downwards, row 0 is the newest frame in
    one direction and the oldest in the other.

    `age` is that conversion, and it has to be what reaches the fetch and
    the slice. Hand either of them the scroll index instead and newest-first
    still looks perfect — the two are equal there — while oldest-first shows
    the frames from the wrong end of the record with entirely plausible
    timestamps on them. Nothing about that looks like a bug.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "cb-trace-asc" in app, "the direction is not remembered between visits"
    assert "const age = asc ?" in app, "no conversion from scroll index to age"
    assert "trace/rows?end=${end}" in app and "Math.max(0, age - OVERSCAN)" in app, \
        "the fetch does not go through age"
    assert "live.slice(age, age + count)" in app, "the snapshot slice does not"
    assert "live.slice(start" not in app, "a slice still uses the scroll index"


def test_the_run_box_keeps_its_height_whatever_the_step_line_says():
    """The step line under the progress bar updates several times a second
    and its text is a test case's own prose, so it wrapped to two lines on
    one step and back to one on the next — and the box, and everything
    below it in that column, moved with it. It reads as a flicker, on the
    one part of the screen somebody watches during a run.

    So the line is two lines tall whatever it says: `height` reserves the
    space, the clamp stops a third line from claiming more. Drop either and
    the jitter is back — the height alone lets long text overflow into the
    box, the clamp alone lets short text shrink it.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    line = next((ln for ln in app.splitlines() if "-webkit-line-clamp" in ln), "")
    assert line, "the step line no longer clamps — long text can grow the box"
    assert "height:3.4em" in line, (
        "the step line has no reserved height — short text shrinks the box")
    assert "-webkit-line-clamp:2" in line


def test_the_trace_table_places_rows_by_the_same_height_it_draws_them():
    """The table draws only the rows on screen and positions them by index
    rather than stacking them, because an hour of bus is 200k rows and no
    browser lays that out. That makes one number load-bearing: the height a
    row is given and the height it is placed by have to be the same
    constant. Two numbers there and the scroll position drifts away from
    the frames under it — silently, and worse the further you scroll.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "const ROW_H =" in app
    assert "height:${ROW_H}px" in app           # what a row is
    assert "top:${start * ROW_H}px" in app      # where it is put
    assert "height:${total * ROW_H}px" in app   # how long the scrollbar is
    assert "/api/trace/rows" in app             # and where rows past the snapshot come from


def test_the_panel_area_is_columns_rather_than_a_grid():
    """A grid puts the boxes in rows and makes every row as tall as the
    tallest box in it, so one long box leaves a hole beside it the same
    height. On a wide screen that hole is most of the screen, which is what
    the boxes-with-nothing-under-them looked like.

    Columns have no rows to align. The page column is two field columns
    wide, so a box asking for two gets the room a one-column box gives its
    rows — the other half of the same complaint. `cols` is the most a box
    uses, not a promise it keeps in a column too narrow to hold them: the
    inner grid falls back to fewer, rather than to squeezed labels.

    auto-fill inside the box, not auto-fit: auto-fit collapses a track
    nothing lands in, so a box's last row — and every row of a one-field
    box — stretched to the full width and put its value a hundred pixels
    right of the value above it.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "columns:${PANEL_COL}px" in app
    assert "break-inside:avoid" in app, "a box could be split across columns"
    assert "const PANEL_COL = 700" in app and "const FIELD_MIN = 300" in app
    assert "repeat(auto-fill,minmax(max(${FIELD_MIN}px" in app
    assert "grid-column:span" not in app, "the old row grid is still there"


def test_every_kind_of_value_in_a_box_ends_at_one_edge():
    """A staged number, a value only read, a checkbox and a dropdown are
    four different controls in one column, and they were four different
    widths — 78, 66, 110 and 126px. The Write column is reserved for the
    whole panel rather than per box: every box works out its own width, so
    per box left the boxes that write ending short of the boxes that do
    not."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "const VALUE_W = " in app
    assert app.count("${VALUE_W}px") >= 4, "input, read-only, flag and enum"
    assert "anyWrite=${panel.groups.some(" in app


def test_a_unit_is_part_of_the_name_rather_than_a_column():
    """A column of its own is reserved for the whole page, so it was empty
    in every box that has no unit — and there it read as a gap left open
    between a value and its Write button rather than as a column nothing
    landed in. In the label it costs nothing where there is no unit."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "`${f.label} (${f.unit})`" in app
    assert "width:32px;flex:none\">${f.unit}" not in app, "the unit column is back"


def test_the_panel_view_leaves_the_favorites_out():
    """Favorites are the table's companion — a shortlist pulled out of a
    long list. The panel is already a shortlist somebody wrote down, and on
    this page width is what the boxes are short of."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert app.count("view !== 'panel' && html`") == 2   # divider and column


def test_a_value_nobody_can_write_is_not_offered_as_a_dropdown():
    """A select on a read-only object opens, offers the device's other
    states, and picking one changes neither the device nor the page. The
    name is shown the way a read-only number shows its number."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "if (!f.rw) {" in app, "the enum branch does not split on writability"
    # …and a pick from the one that is writable says which lane it was:
    # several can sit on one object, and the address alone would stage
    # whichever the core happened to list first
    assert "lane: f.lane" in app


def test_a_write_only_field_has_no_read_button():
    """The SDO could only abort. A button whose one outcome is an error in
    the log is worse than no button — and the column it sat in stays, so
    the labels of a box still line up."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "f.wo" in app, "the panel row does not ask whether the object can be read"
    assert "write-only, nothing to read" in app


def test_a_value_is_not_dimmed_for_being_a_minute_old():
    """Age belongs in the tooltip, which says it in words. Fading the
    number instead makes every box that has not just been read look like
    it is failing at something, and a bench reads a value once."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "panelAge" not in app
    assert "panelWhen" in app, "the tooltip is where age is still said"


def test_the_result_filter_is_a_chip_and_not_a_third_verb():
    """The toolbar means "narrow it down, then select what is left" — the
    chips filter, `all`/`none` select. Red cases are a filter, so `all`
    after it is the selection, and it composes with Variant and Category
    instead of a verb deciding for itself which variant's failures it
    meant."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'label="Result"' in app
    assert "const RESULT_WINDOWS" in app and "'failed · last run'" in app
    # …and it asks the server for the window it is on rather than only for
    # the one just picked: a chip that survived a restart of the server, a
    # reconnect or a trip to another page showed an empty list until the
    # window was picked a second time, which reads as "nothing failed"
    assert "send('tests_history', { window: wanted })" in app
    # …and every window comes from the server, "last run" included: it read
    # this session's verdicts once, which are cleared when a run starts
    assert "t.results" not in app.split("const verdicts")[1].split("\n")[0]
    assert "if (!wanted || loaded === wanted) return undefined;" in app
    # …and the other side of the same window: the cases without a run in
    # it, out of the server's `ran` list — never out of the newest verdict,
    # which may be a SKIP over a run earlier in the window
    assert "'not run · 30 d'" in app and "history.ran" in app
    assert "due ? current && !ran.has(id) : RED.has(verdicts[id])" in app


def test_a_skipped_case_is_not_a_failed_one():
    """FAIL and ERROR are red; SKIP is not. Selecting a case nobody ran to
    "run the failures" would put it back for no reason."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "const RED = new Set(['FAIL', 'ERROR'])" in app


def test_a_report_is_read_through_the_bench_and_its_path_is_copyable():
    """Two controls, because neither can be both. A browser refuses to
    follow a link to file:// from a page it was served over http — it says
    nothing, the click just dies — so reading a report goes through the
    route, and the address bar says localhost. The path is what somebody
    wants for the other things (Explorer, a mail, a ticket), so it sits
    beside the name as its own click.

    Tried the other way round once: the href was the file's own address
    and the click asked the bench to open it. On a bench whose desktop did
    not oblige, that was a link that did nothing at all."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    link = app.split("function ReportLink")[1].split("\n\n")[0]
    assert "'/api/report/' + encodeURIComponent(name)" in link
    assert "copyText(path)" in link, "the path is not copyable beside it"
    assert "joinPath(dir, name)" in link, "the tooltip no longer says where the file is"
    assert "file:///" not in app, "a file:// link cannot be followed from this page"


def test_an_action_the_bench_refuses_says_so():
    """Every button goes through one `send`, and for a long time none of
    them looked at the answer. An action the bench does not know comes
    back with a sentence saying so — and nothing showed it, so the click
    did nothing at all *and* the bench's log stayed empty, because the
    bench never accepted it. A page newer than its server looked exactly
    like a dead button."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    send = app.split("function send(")[1].split("\nfunction ")[0]
    assert "res.ok" in send, "send() ignores the answer again"
    assert "refused(" in send
    assert "the bench did not answer" in send   # …and a request that never arrived
    assert "<${ActionRefused} />" in app, "the strip is not drawn anywhere"


def test_an_eds_default_is_drawn_as_one():
    """The table shows the file's default for an object nobody has read or
    seen, and after a device switch that is most of the table. Drawn like
    a reading, a default is a number nobody measured — so it is grey and
    slanted, and the tooltip says which it is. The panel's tooltip knows
    the third origin too: a value restored from the workspace db is not
    one that was "read just now"."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "fmt[key].dflt" in app
    assert "EDS default — not read from this device" in app
    assert app.count("${defaultStyle(key)}") == 4, "both tables, both kinds of cell"
    assert "restored from the workspace db" in app


def test_a_plugin_stats_block_is_drawn_from_what_the_server_sent():
    """The core draws a plugin's block and knows nothing about it: every
    cell is a string the plugin formatted, and the only thing said about a
    column is whether it holds numbers. So the renderer may read nothing
    out of a cell — and must survive a block without note, fields or
    title, since all three are optional."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "<${StatsBlock} b=${b} />" in app, "blocks are not drawn anywhere"
    assert "(st.blocks || [])" in app, "a server without blocks must still render"
    block = app.split("function StatsBlock(")[1].split("\nfunction ")[0]
    assert "(b.fields || [])" in block and "(b.tables || [])" in block
    assert "c.align === 'r'" in block, "a column of numbers is not right-aligned"
    assert "${r[i] || ''}" in block, "a row shorter than its columns breaks the grid"


def test_the_stats_view_scrolls_instead_of_squashing_its_boxes():
    """The Stats view is a flex column that scrolls. Its children shrink by
    default, and a shrunk box with overflow:hidden does not scroll — it
    cuts its rows off. That is how adding the plugin block below the
    COB-ID table left that table standing as a header with nothing under
    it: at 800 px of window the card was 2 px tall around 120 px of rows.
    Every direct child of that column has to keep its own height."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "const NONE = 'flex:0 0 auto;'" in app
    stats = app.split("function TraceStats(")[1].split("\nfunction ")[0]
    assert stats.count("${NONE}") == 4, "cards, by-class, COB table, footnote"
    block = app.split("function StatsBlock(")[1].split("\nfunction ")[0]
    assert "NONE + 'background" in block, "a block would squash its neighbours"
    assert "${NONE}border:1px solid" in block, "and its own tables would be cut off"


def test_a_block_control_dispatches_the_plugin_action():
    """The button says what it is for and the plugin says what it does:
    the core sends the action name it was given with the button's id, the
    same blind forwarding a device panel's buttons get."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    block = app.split("function StatsBlock(")[1].split("\nfunction ")[0]
    assert "send(b.action, { id: c.id })" in block
    assert "b.action && (b.controls || []).length > 0" in block, "no action, no buttons"


def test_the_stats_view_says_when_it_is_reading_a_capture():
    """The whole view switches with the trace panel, so it has to say so:
    the same four cards showing a file's numbers and this session's are
    indistinguishable otherwise. Bus load is the one that cannot come from
    a file at all — a capture carries no bitrate to measure it against."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    stats = app.split("function TraceStats(")[1].split("\nfunction ")[0]
    assert "const of = st.of || ''" in stats
    assert "not measured for a capture" in stats
    assert "These numbers are the open capture" in stats
    assert "${of ? 'in the capture' : 'since connect'}" in stats


def test_the_swdl_page_can_stop_what_it_started():
    """Only while something is running: a Stop that would do nothing is a
    button somebody presses, sees nothing happen, and stops believing."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "send('swdl_stop')" in swdl
    assert "${w.run && html`<span" in swdl, "the Stop button is not tied to a running download"


def test_a_failed_node_is_not_a_node_stuck_at_some_percent():
    """A bar standing at 40 % reads as a download still going. The row
    says FAILED, the bar turns red and the reason stands under it — all
    three off the one thing the server sent about that node."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "const errs = w.err || {}" in swdl, "a server without errors must still render"
    assert "const err = errs[String(d.node)]" in swdl
    assert "'FAILED'" in swdl
    assert "${err ? 'var(--red)'" in swdl, "the bar of a failed node keeps its colour"
    assert "const done = !err && p >= 100" in swdl, "a failed node at 100 % would read as done"


def test_the_swdl_page_says_what_a_node_is_busy_with():
    """Minutes of a bar moving without a word for what is happening is
    where somebody pulls the plug during an erase."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "const phases = w.phase || {}" in swdl
    assert "const phase = phases[String(d.node)]" in swdl
    assert ": phase && html`<div" in swdl, "the phase line is not drawn under the bar"


def test_a_finished_download_is_not_the_same_as_a_good_one():
    """``done`` says the run is over. Whether it went well is what the
    error count says, so the line reads the counts and not the flag."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "'all targets verified ✓'" in swdl
    assert "finished with errors" in swdl
    assert "${failed ? ` · ${failed} failed` : ''}" in swdl


def test_the_drop_zone_actually_takes_a_file():
    """It looked like a drop zone for a year and was a rectangle with
    text in it. Both ways in are wired now — dragging a file onto it and
    clicking it — because a drop zone that only reacts to a drag is one
    half of the people never getting a file in."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "onDrop=" in swdl and "onDragOver=" in swdl
    assert "e.dataTransfer.files[0]" in swdl
    assert 'type="file"' in swdl and "fwInput.current.click()" in swdl
    assert "send('fw_upload'," in swdl
    assert "readAsDataURL" in swdl, "an image read as text is an image rewritten"
    assert ".bin" not in swdl and ".hex" not in swdl, \
        "the page must not name a firmware format — the core knows none"


def test_the_firmware_list_picks_a_file_and_refuses_the_ones_nobody_knows():
    """The selection is a file name now, not a version — several files in
    a build folder can carry the same version. A row no extension
    recognises is listed (the file *is* there) and cannot be picked."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "send('swdl_fw', { file: f.file })" in swdl
    assert "const on = w.sel === f.file" in swdl
    assert "const unknown = f.known === false" in swdl
    assert "onClick=${unknown ? null :" in swdl, "an unknown row must not be selectable"
    assert "cursor:${unknown ? 'not-allowed'" in swdl
    assert "title=${unknown ? 'no installed extension knows this format'" in swdl
    assert "${f.ver || f.file}" in swdl, "an unknown file still shows its name"
    assert "${w.folder}" in swdl, "the page has to say which folder it is listing"


def test_a_firmware_file_has_a_delete_that_asks_first():
    """The folder is often the firmware project's build output, and the
    file goes off the disk — so the ✕ asks, names the folder, and does
    not also select the row it sits in."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    swdl = app.split("function SwdlPage(")[1].split("\nfunction ")[0]
    assert "send('fw_delete', { file: f.file })" in swdl
    assert "const canDelete = f.disk && !(w.run && on)" in swdl, \
        "no ✕ on an entry without a file, nor on the one being downloaded"
    delete = swdl.split("const del = ")[1].split("};")[0]
    assert "ev.stopPropagation()" in delete, "a click on ✕ must not select the row"
    assert "ask({" in delete and "detail: w.folder" in delete
    assert "danger: true" in delete, "a delete off the disk says so in red"
    assert "if (yes) send('fw_delete'" in delete


# -- the page asks with its own dialog, never with the browser's ---------------

def test_the_page_never_asks_with_the_browsers_own_boxes():
    """From the second one on, Chrome and Edge offer to stop a page asking,
    and once that is ticked every later confirm is a silent "no" and every
    prompt a silent nothing — until the site's permissions are reset. A
    delete that deletes nothing and a workspace that will not switch, with
    nothing on screen to say why. Every question goes through ``ask``."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert re.findall(r"\b(?:confirm|prompt|alert)\(", app) == []
    for call in ("send('workspace_switch'", "send('workspace_create'",
                 "send('suite_save'", "send('fw_delete'"):
        before = app.split(call)[0]
        assert "ask({" in before[-900:], f"{call} is not behind ask()"
    # mounted once, beside the folder picker it is drawn like
    assert app.count("<${AskDialog} />") == 1
    assert "<${BrowseDialog} b=${s.browse} />`}\n      <${AskDialog} />" in app


def test_the_dialog_answers_from_the_keyboard_and_not_from_a_stray_release():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    box = app.split("function AskBox(")[1].split("\nfunction ")[0]
    # Enter is yes and Escape is no, caught before the page's own handlers
    assert "if (e.key === 'Escape') d.answer(false);" in box
    assert "else if (e.key === 'Enter') ok();" in box
    assert "window.addEventListener('keydown', onKey, true)" in box
    assert "window.removeEventListener('keydown', onKey, true)" in box
    # a click beside the box is no, but only one that also started there —
    # selecting the name and letting go outside the field is not a cancel
    assert "down.current = e.target === e.currentTarget" in box
    assert "if (down.current && e.target === e.currentTarget) d.answer(false)" in box
    # an empty name is no answer, and the field has the keyboard at once
    assert "if (d.prompting && !text) return;" in box
    assert "field.current.focus();" in box and "field.current.select();" in box


def test_ask_answers_once_and_a_second_question_answers_the_first(tmp_path):
    """Run the store itself, not a reading of it: a confirm resolves to a
    boolean, a prompt to its text or null, an answer counts once, and a
    question asked while another is open answers that one with no."""
    node = _node()
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is missing in CI — the dialog store would go untested")
        pytest.skip("node not installed")
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    store = "const dialogs = " + app.split("const dialogs = ")[1].split("\nfunction AskDialog")[0]
    script = tmp_path / "ask.mjs"
    script.write_text(store + """
const seen = [];
dialogs.listeners.add(() => seen.push(dialogs.open ? dialogs.open.id : null));
const out = {};
const yes = ask({ title: 'a', text: 'x' });
dialogs.open.answer(true);
dialogs.open && dialogs.open.answer(false);
out.yes = await yes;
const name = ask({ title: 'b', input: 'old' });
dialogs.open.answer(true, 'new');
out.name = await name;
const first = ask({ title: 'c', input: '' });
const second = ask({ title: 'd', text: 'y' });
out.first = await first;
out.openAfterSecond = dialogs.open && dialogs.open.title;
dialogs.open.answer(false);
out.second = await second;
const late = dialogs.open;
out.closed = late === null;
out.seen = seen;
console.log(JSON.stringify(out));
""", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["yes"] is True, "a confirm answers a boolean"
    assert out["name"] == "new", "a prompt answers its text"
    assert out["first"] is None, "a question asked over another answers that one with no"
    assert out["openAfterSecond"] == "d"
    assert out["second"] is False and out["closed"] is True
    assert out["seen"] == [1, None, 2, None, 3, None, 4, None]


# -- a device row in the sidebar -----------------------------------------------

def test_a_device_row_keeps_its_columns():
    """A row whose columns move with what it shows reads as uneven: the list
    of devices is read down a column, and the eye lands on the names. A
    three-digit node, a long name and a badge must not shift the rest.

    So the node has a width of its own (three characters, not twenty pixels
    that node 127 overflows), the name is cut short with an ellipsis instead
    of pushing the right side along, and what the row has no room for is the
    name's tooltip rather than a chip that only some rows have.
    """
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    side = app.split("function Sidebar(")[1].split("\nfunction ")[0]
    assert "Variant (auto-detected on scan)" not in side, "the variant chip is back"
    node = next((ln for ln in side.splitlines()
                 if "${String(d.node).padStart(2, '0')}</span>" in ln), "")
    assert "width:3ch;flex:none" in node, "the node column is not three characters wide"
    name = next((ln for ln in side.splitlines() if "${d.name}</span>" in ln), "")
    assert "min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" in name, \
        "a long name is not cut short, it pushes the right side"
    assert "title=${tip}" in name, "what the row leaves out is not on the name"
    assert "const tip = deviceTip(d, edsRow(d.eds))" in side


def test_the_device_tooltip_says_what_the_variant_is(tmp_path):
    """The variant left the row for the tooltip. A bare 0x0334 means nothing
    to anyone who did not configure it, so the tooltip says it is the
    variant, which object it was read from and — for a hex value — what that
    is in decimal, the way a variant is usually named. Run the function
    itself, not a reading of it."""
    node = _node()
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is missing in CI — the device tooltip would go untested")
        pytest.skip("node not installed")
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    # up to and including the first line that is exactly `}` — its own end
    tip = "function deviceTip(" + app.split("function deviceTip(")[1].split("\n}\n")[0] + "\n}\n"
    script = tmp_path / "tip.mjs"
    script.write_text(tip + """
console.log(JSON.stringify([
  deviceTip({ name: 'A very long device name', variant: '0x0334', eds: 'x.eds', sn: '123' },
            { variant_index: '0x4000', variant_sub: '0x01' }),
  deviceTip({ name: 'B', variant: 'V2', eds: 'y.eds', sn: '?' },
            { variant_index: '', variant_sub: '' }),
  deviceTip({ name: 'C', variant: '', eds: '', sn: '' }, undefined),
]));
""", encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    hexed, label, bare = json.loads(done.stdout)
    assert hexed.split("\n") == [
        "A very long device name",
        "Variant 0x0334 (= 820), read on scan from object 0x4000:0x01 as set on the EDS entry",
        "EDS: x.eds",
        "SN 123",
    ], "a hex variant is given in decimal as well, with the object it was read from"
    assert label.split("\n") == [
        "B",
        "Variant V2, read on scan as set on the EDS entry",
        "EDS: y.eds",
    ], "a label has no decimal, an unconfigured row no object, and '?' is no serial number"
    assert bare == "C", "a device with nothing more to say gets its name and nothing else"


def test_the_page_asks_over_http_before_it_opens_the_websocket():
    """Firefox makes a page wait after every WebSocket that failed, longer
    each time and for the host rather than the tab. A page that kept
    trying while the bench restarted sat on "Connecting…" for seconds
    after the bench was back (5 s measured after half a minute down), and
    a reload did not help. A fetch that fails costs nothing of the kind,
    so the retry asks with one and opens the WebSocket once it answers."""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    hook = app.split("function useServerState()")[1].split("\nfunction ")[0]
    assert hook.index("fetch('/api/state')") < hook.index("new WebSocket(")
    assert "setSt(state)" in hook, "the answer is not shown before the WebSocket is there"
    assert "return later();" in hook.split("new WebSocket(")[0], "a bench that is down gets a WebSocket anyway"
