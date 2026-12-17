// CANopen Bench frontend — every page and component, one file, no build step.
// Server (Starlette) owns all bench state; this file renders it and sends actions.
import { html, render, useState, useEffect, useLayoutEffect, useMemo, useRef } from '/static/vendor/preact-htm.module.js';

const MONO = "'IBM Plex Mono',monospace";

// Every button on the page goes through here, and for a long time none of
// them looked at the answer. An action the bench does not know comes back
// with a sentence saying so — and nothing showed it, so the click did
// nothing at all and the bench's own log stayed empty too, because the
// bench never accepted it. That is what a page newer than the server it
// came from looks like, and there was no way to tell it from a dead
// button. Refusals are held here and drawn above the state log.
const refusals = { text: '', listeners: new Set() };

function refused(text) {
  refusals.text = text;
  refusals.listeners.forEach((fn) => fn());
}

function send(action, params = {}) {
  return fetch('/api/action', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, params }),
  }).then(async (res) => {
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      refused(`${action} — ${body.error || 'refused (' + res.status + ')'}`);
    }
    return res;
  }, (err) => {
    // the bench is gone or restarting; the socket says so too, but a
    // button that did nothing has to say it where it was pressed
    refused(`${action} — the bench did not answer (${err})`);
  });
}

function ActionRefused() {
  const [, bump] = useState(0);
  useEffect(() => {
    const fn = () => bump((n) => n + 1);
    refusals.listeners.add(fn);
    return () => { refusals.listeners.delete(fn); };
  }, []);
  if (!refusals.text) return null;
  return html`
    <div style="flex:none;display:flex;align-items:center;gap:10px;padding:6px 18px;
                background:var(--red-soft);color:var(--red);font-size:11.5px;font-weight:600">
      <span>⚠ ${refusals.text}</span>
      <span class="hv" onClick=${() => refused('')} style="margin-left:auto;cursor:pointer;font-weight:400">dismiss</span>
    </div>`;
}

function useServerState() {
  const [st, setSt] = useState(null);
  useEffect(() => {
    let ws, alive = true;
    const later = () => { if (alive) setTimeout(connect, 1000); };
    // Ask over HTTP first, and open the WebSocket only once that answers.
    // Firefox makes a page wait longer after every WebSocket that failed
    // (RFC 6455 7.2.3, up to a minute), for the host and not for the tab:
    // a page that kept trying while the bench restarted sat on
    // "Connecting…" for seconds after the bench was back, reload or not.
    const connect = async () => {
      try {
        const res = await fetch('/api/state');
        if (!res.ok) throw new Error(res.status);
        const state = await res.json();
        if (!alive) return;
        setSt(state);
      } catch {
        return later();
      }
      ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
      ws.onmessage = (e) => {
        const m = JSON.parse(e.data);
        if (m.type === 'state') setSt(m.state);
      };
      ws.onclose = later;
      ws.onerror = () => ws.close();
    };
    connect();
    return () => { alive = false; if (ws) ws.close(); };
  }, []);
  return st;
}

// The one select element on this page. Every dropdown goes through here,
// and that is not tidiness — it is what makes a dropdown usable at all.
//
// Preact clears `option.value` while diffing an <option>'s text child and
// writes it back straight after, on every render, whether or not anything
// changed. This page re-renders on every state snapshot, ten times a
// second, so an open native popup is rebuilt under the pointer, and
// Chromium throws the highlight back to the current selection whenever
// its options are touched: you cannot pick anything unless you click
// inside one tick. Returning the identical vnode while the options and
// the selection are unchanged makes Preact skip the subtree by vnode
// identity, and the popup is left alone.
//
// Every dropdown in the app had this latent; they were fixed one at a
// time, which meant the next one written started broken again. Hence one
// component — a new dropdown gets the fix by using it, and a test keeps
// this the only select element in the file.
//
// `options` is [value, label] pairs. `onPick` goes through a ref: the
// memo would otherwise hold the first render's closure and act on stale
// state. The key compares the pairs by content, because the server sends
// a fresh array every tick and the array itself never matches.
function OptionSelect({ value, options, onPick, style, title, disabled }) {
  const pick = useRef(onPick);
  pick.current = onPick;
  const key = JSON.stringify(options);
  return useMemo(() => html`
    <select value=${value == null ? '' : String(value)} disabled=${!!disabled}
      onChange=${(e) => pick.current(e.target.value, e)}
      title=${title || ''} style=${style || ''}>
      ${options.map(([v, label]) => html`<option value=${v}>${label}</option>`)}
    </select>`, [key, value, style, title, disabled]);
}

// Input that holds the user's text while focused, syncs from the server otherwise,
// and commits on blur / Enter (the state snapshot re-renders every tick).
// After a commit the field keeps showing the typed text until the server echoes
// the new value — resyncing immediately would flash the stale value for the
// duration of the action round-trip. If the server never adopts the input
// (invalid text), the field reverts to the server value after a grace period.
function SyncInput({ value, onCommit, style, klass, title, placeholder, width, disabled }) {
  const [focused, setFocused] = useState(false);
  const [val, setVal] = useState(value ?? '');
  const refs = useRef({ prop: value, prev: value, holdUntil: 0, focused: false }).current;
  refs.prop = value;
  useEffect(() => {
    const changed = refs.prev !== value;
    refs.prev = value;
    if (focused) return;
    if (!changed && Date.now() < refs.holdUntil) return; // just committed: wait for the echo
    setVal(value ?? '');
  }, [value, focused]);
  return html`<input
    value=${val} title=${title} placeholder=${placeholder} class=${klass} style=${style} disabled=${disabled}
    onFocus=${() => { refs.focused = true; setFocused(true); }}
    onInput=${(e) => setVal(e.target.value)}
    onKeyDown=${(e) => { if (e.key === 'Enter') e.target.blur(); }}
    onBlur=${(e) => {
      refs.focused = false;
      setFocused(false);
      if (onCommit && e.target.value !== (value ?? '')) {
        refs.holdUntil = Date.now() + 1200;
        onCommit(e.target.value);
        setTimeout(() => { if (!refs.focused) { refs.holdUntil = 0; setVal(refs.prop ?? ''); } }, 1200);
      }
    }} />`;
}

const cbStyle = (on, extra = '') =>
  `width:13px;height:13px;border-radius:3px;border:1.5px solid ${on ? 'var(--acc)' : 'var(--inp)'};` +
  `background:${on ? 'var(--acc)' : 'transparent'};color:#fff;font-size:9px;display:grid;place-items:center;${extra}`;
const Cb = (on, extra) => html`<span style=${cbStyle(on, extra)}>${on ? '✓' : ''}</span>`;

const ledFor = (nmt) =>
  nmt === 'Operational' ? '#4ecb71' : nmt === 'Emergency' ? '#ff5252' : nmt === 'Stopped' ? '#98a1af' : '#e8b23a';

const PAGES = [['setup', 'ST', 'Setup'], ['objects', 'OB', 'Objects'], ['tests', 'TS', 'Tests'], ['swdl', 'DL', 'SWDL'], ['trace', 'TR', 'Trace']];
// The Production view is the bench at the end of a line: the procedures a
// vendor package ships (flows marked grade: production) on a page of their
// own, and none of the development pages somebody could wander into there.
const PROD_PAGES = [['setup', 'ST', 'Setup'], ['production', 'PR', 'Production'], ['swdl', 'DL', 'SWDL']];

const btn = {
  acc: 'border:1px solid var(--acc-bd);background:var(--acc-soft);color:var(--acc);font-weight:600;',
  ghost: 'border:1px solid var(--inp);color:var(--mid);font-weight:600;',
};

// One box on the Setup page. Written out once because four of them sit in
// two rows of a two-column grid and any difference between them reads as a
// mistake: the grid stretches a row's boxes to the taller of the pair, so
// the padding and the border have to agree or one looks misaligned against
// its neighbour. A column, so `margin-top:auto` on a box's last row puts it
// at the bottom instead of leaving the stretched height as a hole.
const BOX = 'background:var(--panel);border:1px solid var(--bd);border-radius:8px;'
  + 'padding:14px 16px;display:flex;flex-direction:column;gap:12px;min-width:0';

// One shape for every on/off control on the page: green while the thing is
// on, a faint red wash while it is not.
//
// The label says what the state *is*, never what a click would do. Half of
// these used to say the verb — "Disconnect", "Activate machine control" —
// and then had to colour the verb, which put green on the button that
// meant "not running" and red on the one that meant "running". Colour is a
// better place for state than a word is, so the word says the state too
// and `title` carries what the click does.
//
// Off is tinted rather than left plain because these are the controls a
// first-time user has to find, and the one they need is always the one that
// is off: a page where the interface is closed used to show that as the
// quietest thing on it. The wash is deliberately weak and its border and
// text stay neutral — `--red` at full strength means a fault (autosave
// failing to write), and an idle control is not a fault.
//
// `on == null` is a third state, not a synonym for off: the PSU output
// before anyone has read the supply. Unknown gets the plain treatment,
// since neither colour would be true.
const toggle = (on, label, act, title, extra = '') => html`
  <span class="hv-b" onClick=${act} title=${title}
    style="font-weight:600;font-size:12px;padding:5px 14px;border-radius:6px;cursor:pointer;white-space:nowrap;
      border:1px solid ${on ? 'var(--grn)' : on == null ? 'var(--inp)' : 'var(--off-bd)'};
      background:${on ? 'var(--grn)' : on == null ? 'transparent' : 'var(--off)'};
      color:${on ? '#fff' : 'var(--mid)'};${extra}">${label}</span>`;

// Bench power supply (canopen_bench/instruments): shown once one has been
// found. Channel count comes from the instrument — the same model line
// exists with one output and with two — so the row is drawn from the data,
// never from a fixed pair of boxes. Values are the supply's *set* values;
// the label says so, because a set voltage is not a measurement.
// What to call the instrument: what the label on its front says, which is
// the vendor and then the model. `*IDN?` answers both and the drivers used
// to drop the first field, so a bench with two supplies on it named them
// "DC605S" and "TOE8952-60" — model numbers, and no help at all to somebody
// looking for the grey one. Either half may be missing; the driver's own
// name stands in when both are.
const psuName = (psu) => [psu.vendor, psu.model].filter(Boolean).join(' ') || psu.name;

function PsuBox({ psu }) {
  const fieldStyle = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);font:11px ${MONO};border-radius:5px;padding:4px 7px;outline:none;width:64px`;
  const head = (t) => html`<span style="font-size:10.5px;color:var(--dim);font-weight:600">${t}</span>`;
  // A search that found nothing is still "no supply", so it belongs in this
  // box and not in the one below: that one is built for a supply that
  // answered, and without `found` it offered an output toggle and a refresh
  // for a device that is not there — while the one control that helps, the
  // search, was the one it left out. The only way back out was Release,
  // labelled as handing the port back, which is not what a reader looks for
  // when nothing was ever connected.
  if (!psu || !psu.found) {
    return html`
    <div style=${BOX}>
      <div style="font-weight:600;font-size:13px">Power supply</div>
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <span style="flex:none;font:600 10px ${MONO};background:var(--chip);color:var(--faint);padding:2px 8px;border-radius:9px">NONE</span>
        <span class="hv" onClick=${() => send('psu_search')} style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer;flex:none">Search…</span>
      </div>
      ${psu && psu.error && html`<div style="font-size:11px;color:var(--red)">${psu.error}</div>`}
      <div style="margin-top:auto;font-size:10.5px;color:var(--faint);line-height:1.5">
        A bench supply on a serial port, driven from here: set values, output on/off, and what the
        terminals actually measure. Only ports whose description a driver recognises are opened —
        a serial port might be the CAN adapter.</div>
    </div>`;
  }
  const on = psu.output;
  const name = psuName(psu);
  const measured = (psu.channels || []).some((c) => c.mvolt !== null && c.mvolt !== undefined);
  return html`
  <div style=${BOX}>
    ${''/* The heading carries what the supply *is* and, at the far right,
          the two things that switch: hand the port back, and the output.
          Right-aligned as a pair, so they sit where a box's actions sit
          everywhere else on the page rather than drifting with the length
          of a model name. The output is the one control here that changes
          the bench rather than a number, which is why it is up here and
          not filed between the rows of values. */}
    <div style="display:flex;align-items:center;gap:10px;min-width:0">
      <span style="font-weight:600;font-size:13px;flex:none">Power supply</span>
      <span title=${psu.raw || ''} style="flex:none;font:600 11px ${MONO};color:var(--tx)">${name}</span>
      <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font:10.5px ${MONO};color:var(--faint)">${psu.port}${psu.sn ? ` · SN ${psu.sn}` : ''}${psu.fw ? ` · ${psu.fw}` : ''}</span>
      <span style="flex:none;display:flex;align-items:center;gap:8px;margin-left:auto">
        <span class="hv" onClick=${() => send('psu_release')} title="Hand the serial port back to the system"
          style="${btn.ghost}font-size:11px;padding:4px 10px;border-radius:6px;cursor:pointer">Release</span>
        ${toggle(on, on === null || on === undefined ? '?' : on ? 'On' : 'Off',
          () => send('psu_output', { on: !on }),
          `The output is ${on === null || on === undefined ? 'in an unknown state' : on ? 'live' : 'off'} — click to turn it ${on ? 'off' : 'on'}`,
          'flex:none;')}
      </span>
    </div>
    ${psu.error && html`<div style="font-size:11px;color:var(--red)">${psu.error}</div>`}

    ${''/* about the box rather than about the supply — where it appears,
          not what it does — so it sits under the heading and out of the
          way of the two rows that carry volts */}
    <label onClick=${() => send('psu_sidebar_toggle')} title="A second, smaller box in the sidebar: the set values, output and a read — no port, no serial number, those stay here"
      style="display:flex;align-items:center;gap:7px;cursor:pointer;font-size:11.5px;color:var(--dim);align-self:flex-start">
      ${Cb(psu.sidebar, 'flex:none;')}Quick access</label>

    <div style="display:flex;gap:18px;flex-wrap:wrap;align-items:center">
      ${head('SET')}
      ${(psu.channels || []).map((c, i) => html`
        <div style="display:flex;align-items:center;gap:8px">
          ${(psu.channels || []).length > 1 ? head(`CH ${i + 1}`) : ''}
          <${SyncInput} value=${String(c.volt)} style=${fieldStyle} title=${`set voltage${c.limit ? ` · the supply reports a limit of ${c.limit} V` : ''}`}
            onCommit=${(v) => send('psu_set', { ch: i + 1, volt: v })} />
          <span style="font-size:11px;color:var(--dim)">V</span>
          <${SyncInput} value=${String(c.curr)} style=${fieldStyle} title="set current"
            onCommit=${(v) => send('psu_set', { ch: i + 1, curr: v })} />
          <span style="font-size:11px;color:var(--dim)">A</span>
        </div>`)}
    </div>

    ${''/* The read used to be a bare ⟳ beside the output toggle, where it
          read as something that acts on the output — a reset, a restart.
          It belongs to the numbers it fetches, so it stands directly
          after them, with a word saying what it does. Not pushed to the
          far edge either: at the end of a wide row it is a button on its
          own with nothing beside it, and nothing about it says which of
          the rows above it refreshes. */}
    <div style="margin-top:auto;display:flex;gap:18px;flex-wrap:wrap;align-items:center;
                border-top:1px solid var(--bd2);padding-top:9px">
      ${head('MEASURED')}
      ${measured
        ? (psu.channels || []).map((c, i) => html`
          <div style="display:flex;align-items:center;gap:8px">
            ${(psu.channels || []).length > 1 ? head(`CH ${i + 1}`) : ''}
            <span style="font:11px ${MONO};color:var(--tx)">${c.mvolt ?? '—'} V</span>
            <span style="font:11px ${MONO};color:var(--tx)">${c.mcurr ?? '—'} A</span>
          </div>`)
        : html`<span style="font-size:10.5px;color:var(--faint)">nothing read yet</span>`}
      <span class="hv" onClick=${() => send('psu_refresh')} title="Ask the supply for its set values and what the terminals measure — nothing here polls, so a knob turned on the instrument shows up when you ask"
        style="${btn.ghost}font-size:11px;padding:4px 10px;border-radius:6px;cursor:pointer;flex:none;white-space:nowrap">⟳ Read</span>
    </div>
  </div>`;
}

// The supply in the sidebar, when Setup says so: what a run needs to see
// without leaving the page it is watching. Set values, not measured ones —
// the refresh is there for somebody who turned a knob on the instrument and
// wants the bench to agree, and a knob moves a set value. Everything else
// about the supply (port, serial, firmware, Release) stays in Setup.
function psuBox(psu) {
  const chans = psu.channels || [];
  const on = psu.output;
  const fieldStyle = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);font:600 12px ${MONO};border-radius:4px;padding:2px 5px;outline:none;width:52px;text-align:right`;
  // The same set values the Setup box edits, and edited the same way: a
  // supply worth watching from here is one worth nudging from here, and
  // walking to Setup to change 57 V to 55 V is the walk this box exists
  // to save.
  const field = (c, i, key, unit) => html`
    <div style="display:flex;align-items:center;gap:4px">
      <${SyncInput} value=${String(c[key] ?? '')} style=${fieldStyle}
        title=${`set ${key === 'volt' ? 'voltage' : 'current'}${chans.length > 1 ? ` · channel ${i + 1}` : ''}`}
        onCommit=${(v) => send('psu_set', { ch: i + 1, [key]: v })} />
      <span style="font-size:10px;color:var(--dim);width:8px">${unit}</span>
    </div>`;
  // Two channels stand side by side, each with its volts over its amps; a
  // single channel has the room to put them next to each other instead.
  // Each column is left-aligned within itself but sits off the box edge —
  // a value pinned to the border reads as the start of the box rather than
  // the start of a column.
  const channel = (c, i) => html`
    <div style="min-width:0;display:flex;flex-direction:column;gap:4px">
      ${chans.length > 1 && html`<span style="font:600 9.5px ${MONO};color:var(--faint)">CH ${i + 1}</span>`}
      <div style="display:flex;${chans.length > 1 ? 'flex-direction:column;gap:4px' : 'align-items:center;gap:12px'}">
        ${field(c, i, 'volt', 'V')}${field(c, i, 'curr', 'A')}
      </div>
    </div>`;
  // The read stands in front of the values it fetches rather than up in
  // the header beside the output switch, where it read as something that
  // acts on the output. The chip shape is the output button's, so it still
  // says "button" without room for the word that says so in Setup.
  const read = html`
    <span class="hv-chip" onClick=${() => send('psu_refresh')}
      title="Ask the supply for its set values — nothing here polls, so a knob turned on the instrument shows up when you ask"
      style="flex:none;align-self:center;display:grid;place-items:center;width:22px;height:18px;border-radius:5px;cursor:pointer;font-size:11px;border:1px solid var(--inp);color:var(--dim)">⟳</span>`;
  return html`
  <div style="margin:8px 10px 0;background:var(--sb-box);border:1px solid var(--sb-bd);border-radius:8px;overflow:hidden">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;padding:7px 10px;border-bottom:1px solid var(--sb-bd)">
      <span style="font-weight:600;color:var(--tx);font-size:12px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${psuName(psu)}</span>
      <span class="hv-chip" onClick=${() => send('psu_output', { on: !on })}
        title=${`Output is ${on === null || on === undefined ? 'unknown' : on ? 'on' : 'off'} — click to turn it ${on ? 'off' : 'on'}`}
        style="flex:none;display:grid;place-items:center;width:22px;height:18px;border-radius:5px;cursor:pointer;font-size:11px;border:1px solid ${on ? 'var(--grn)' : on == null ? 'var(--inp)' : 'var(--off-bd)'};background:${on ? 'var(--grn)' : on == null ? 'transparent' : 'var(--off)'};color:${on ? '#fff' : 'var(--dim)'}">⏻</span>
    </div>
    ${psu.error
      ? html`<div style="padding:8px 10px;font-size:11px;color:var(--red)">${psu.error}</div>`
      : html`<div style="display:flex;align-items:center;gap:10px;padding:9px 8px">
          ${read}
          <div style="flex:1;min-width:0;display:flex;justify-content:space-around;gap:10px">${chans.map(channel)}</div>
        </div>`}
  </div>`;
}

// Plugin-contributed sidebar panel (canopen_bench/plugin.py, DevicePanel):
// a declarative box the core renders without knowing the device family it
// belongs to. Every part is optional — buttons without a canvas, LEDs
// alone, any combination.
const PANEL_SLOTS = [['tl', 'bl'], ['tr', 'br']];

// "fg"/"dim" resolve against the canvas foreground; anything else is a
// literal colour, because a physical display's own colours have no business
// following the page theme.
const panelInk = (c, fg) => (c === 'fg' || c === 'dim' || !c ? fg : c);
const panelOpacity = (c) => (c === 'dim' ? 0.38 : 1);

// a blinking element is a state of the device, not decoration — same
// vocabulary as an LED, so a panel says it once and means it everywhere
const panelAnim = (d) => (d.blink
  ? `animation:coPulse ${d.blink === 'fast' ? '.4s' : '1s'} infinite`
  : '');

const panelShape = (d, fg) => {
  const ink = panelInk(d.c, fg);
  const op = panelOpacity(d.c);
  const an = panelAnim(d);
  if (d.t === 'line') return html`<line x1=${d.p[0]} y1=${d.p[1]} x2=${d.p[2]} y2=${d.p[3]}
    stroke=${ink} stroke-width=${d.w || 1} stroke-linecap="round" opacity=${op} style=${an} />`;
  if (d.t === 'poly') return html`<polygon points=${d.p.join(' ')} opacity=${op} style=${an}
    fill=${d.fill ? ink : 'none'} stroke=${ink} stroke-width=${d.w || 1} />`;
  // "tl" squeezes the glyphs into exactly that width. A physical display
  // prints its legends into fixed cells, and the panel can only match that
  // if it can say so — font metrics are the browser's to pick, so a plugin
  // laying out a row by guessing them lands differently on another machine.
  if (d.t === 'text') {
    const fit = d.tl ? { textLength: d.tl, lengthAdjust: 'spacingAndGlyphs' } : {};
    return html`<text x=${d.x} y=${d.y} fill=${ink} opacity=${op} style=${an}
      font-size=${d.size || 9} font-family="IBM Plex Sans, sans-serif" ...${fit}>${d.s}</text>`;
  }
  return null;  // unknown primitive: skip it, never break the whole panel
};

// on: true lit · false dark · null NOT READABLE — a neutral ring, never
// the same as dark, so a missing capability can't read as a measurement
const panelLed = (l) => html`
  <span title=${l.title || ''} style="width:9px;height:9px;border-radius:50%;flex:none;
    background:${l.on ? l.c : 'transparent'};
    border:1.5px solid ${l.on === null ? 'var(--faint)' : l.c};
    opacity:${l.on === null ? 0.5 : 1};
    animation:${l.blink ? `coPulse ${l.blink === 'fast' ? '.4s' : '1s'} infinite` : 'none'}"></span>`;

function panelBox(p) {
  const fg = (p.canvas || {}).fg || '#1d2b14';
  const btns = p.buttons || [];
  const press = (b) => (e) => send(p.buttonAction, { node: p.node, btn: b.id, long: !!e.shiftKey });
  const column = (slots) => html`
    <div style="display:flex;flex-direction:column;gap:6px;justify-content:center">
      ${slots.map((slot) => btns.filter((b) => b.slot === slot).map((b) => html`
        <span class="hv-chip" onClick=${press(b)} title=${b.title || ''}
          style="width:23px;height:23px;display:grid;place-items:center;border:1px solid var(--inp);
                 border-radius:5px;color:var(--mid);font:600 12px 'IBM Plex Sans';cursor:pointer">${b.label}</span>`))}
    </div>`;

  return html`
  <div style="margin:0 10px 10px;background:var(--sb-box);border:1px solid var(--sb-bd);border-radius:8px;overflow:hidden">
    <div style="display:flex;justify-content:space-between;align-items:center;padding:7px 10px;border-bottom:1px solid var(--sb-bd)">
      <span style="font-weight:600;color:var(--tx);font-size:12px">${p.title} · Node ${String(p.node).padStart(2, '0')}</span>
      ${p.refresh && html`<span class="hv-white" title="Read the device — nothing here polls"
        onClick=${() => send(p.refresh, { node: p.node })} style="color:var(--faint);cursor:pointer">⟳</span>`}
    </div>
    <div style="display:flex;align-items:center;gap:6px;padding:8px 8px 4px">
      ${column(PANEL_SLOTS[0])}
      ${p.canvas && html`
        <svg viewBox=${`0 0 ${p.canvas.w} ${p.canvas.h}`} preserveAspectRatio="xMidYMid meet"
          style="flex:1;min-width:0;background:${p.canvas.bg || 'transparent'};border-radius:4px;
                 box-shadow:inset 0 2px 6px rgba(0,0,0,.35)">
          ${(p.canvas.draw || []).map((d) => panelShape(d, fg))}
        </svg>`}
      ${column(PANEL_SLOTS[1])}
    </div>
    ${p.caption && html`
      <div style="padding:0 10px 2px;text-align:center;font-size:10.5px;color:var(--dim)">${p.caption}</div>`}
    ${(p.leds || []).length > 0 && html`
      <div style="display:flex;gap:9px;justify-content:center;padding:4px 10px 9px">${p.leds.map(panelLed)}</div>`}
  </div>`;
}

// ---------------------------------------------------------------- sidebar --
// The tooltip of a device row in the sidebar: everything the row has no
// room for. The variant is a bare number to anyone who did not configure
// it, so the tooltip says what it is and where it was read — and gives a
// hex value in decimal as well, the way a variant is usually named.
function deviceTip(d, row) {
  const lines = [d.name];
  if (d.variant) {
    const hex = /^0x[0-9a-f]+$/i.test(d.variant);
    const value = hex ? `${d.variant} (= ${parseInt(d.variant, 16)})` : d.variant;
    const where = row && row.variant_index
      ? ` from object ${row.variant_index}:${row.variant_sub || '00'}` : '';
    lines.push(`Variant ${value}, read on scan${where} as set on the EDS entry`);
  }
  if (d.eds) lines.push(`EDS: ${d.eds}`);
  if (d.sn && d.sn !== '?') lines.push(`SN ${d.sn}`);
  return lines.join('\n');
}

function Sidebar({ s, ui, setUi }) {
  const selDevs = s.devices.filter((d) => d.sel);
  const adapterInfo = s.adapters.find((a) => a.key === s.adapter);
  const ifaceFoot = s.connected ? `${adapterInfo.foot} · ${s.bitrate} kbit/s` : 'interface offline';
  const mDev = s.connected ? s.devices.find((d) => d.node === ui.menuNode) : null;
  const closeMenu = () => setUi({ ...ui, menuNode: null, menuEds: false });
  const menuAct = (what) => () => { send('dev_menu', { node: mDev.node, what }); closeMenu(); };
  // device commands are per-EDS data (special functions like a vendor's
  // SuperUser) — chips, badges and menu entries render from the registry
  // a command marked development (a vendor's SuperUser, say) is not for
  // the bench at the end of a line: the Production view leaves it out
  const edsCmds = (file) => ((s.eds.files.find((e) => e.file === file) || {}).device_commands || [])
    .filter((c) => ui.view !== 'prod' || !c.development);
  const edsRow = (file) => s.eds.files.find((e) => e.file === file);
  const devCmds = Object.values(Object.fromEntries(
    s.devices.flatMap((d) => edsCmds(d.eds)).map((c) => [c.key, c])));
  const menuActions = mDev ? [
    { code: 'RST', label: 'Restart device', fg: 'var(--tx)', go: menuAct('restart') },
    { code: 'NMT', label: 'Set Operational', fg: 'var(--tx)', go: menuAct('op') },
    { code: 'NMT', label: 'Set Pre-Operational', fg: 'var(--tx)', go: menuAct('preop') },
    { code: 'NMT', label: 'Reset communication', fg: 'var(--tx)', go: menuAct('resetcomm') },
    ...edsCmds(mDev.eds).map((c) => ({
      code: c.badge || 'CMD',
      label: (mDev.cmds || {})[c.key] ? `Deactivate ${c.label}` : `Activate ${c.label}…`,
      fg: 'var(--su)',
      go: () => { send('dev_cmd', { node: mDev.node, key: c.key }); closeMenu(); },
    })),
    { code: 'EDS', label: `EDS: ${mDev.eds} · change…`, fg: 'var(--acc)', go: () => setUi({ ...ui, menuEds: true }) },
  ] : [];

  // what "change…" offers: every enabled EDS, the one this device's identity
  // names on top and marked, the one it has now ticked. Picked by name — it
  // used to step to the next file per click, and a second click to get past
  // a wrong one landed on whatever came after it
  const edsMatch = mDev ? (s.eds.match || {})[String(mDev.node)] : null;
  const edsChoices = mDev ? s.eds.files.filter((e) => e.enabled)
    .sort((a, b) => (b.file === edsMatch) - (a.file === edsMatch) || a.file.localeCompare(b.file)) : [];
  const pickEds = (file) => () => { send('dev_menu', { node: mDev.node, what: 'eds_set', file }); closeMenu(); };

  const nmtChip = (label, cmd, extra = '') => html`
    <span class='hv-chip'
      onClick=${() => send('nmt', { cmd })}
      style="font:600 10px 'IBM Plex Sans';border:1px solid var(--inp);color:var(--mid);padding:3px 8px;border-radius:5px;cursor:pointer;${extra}">${label}</span>`;
  const cmdChip = (c) => html`
    <span class='hv-su' title=${`Toggle ${c.label} on the selected devices`}
      onClick=${() => send('dev_cmd', { key: c.key })}
      style="font:600 10px 'IBM Plex Sans';border:1px solid var(--su);color:var(--su);padding:3px 8px;border-radius:5px;cursor:pointer">${c.label}</span>`;

  return html`
  <div style="width:238px;flex:none;background:var(--sb-bg);color:var(--mid);border-right:1px solid var(--sb-bd);display:flex;flex-direction:column;min-height:0">
    <div style="padding:14px 16px 12px;border-bottom:1px solid var(--sb-bd)">
      <div style="font-weight:700;font-size:14px;color:var(--tx);letter-spacing:.02em">CANopen Bench</div>
      <div style="font:11px ${MONO};color:var(--faint);margin-top:2px">v${s.version} · workspace: ${s.workspace}</div>
    </div>
    <div style="padding:10px 10px 6px;display:flex;flex-direction:column;gap:2px">
      ${(ui.view === 'prod' ? PROD_PAGES : PAGES).map(([key, code, label]) => {
        const on = ui.page === key;
        return html`
        <div class=${on ? '' : 'hv-nav'} onClick=${() => setUi({ ...ui, page: key })}
          style="display:flex;align-items:center;gap:9px;padding:7px 10px;border-radius:6px;cursor:pointer;background:${on ? 'var(--acc)' : 'transparent'};color:${on ? '#fff' : 'var(--dim)'};font-weight:${on ? 600 : 400}">
          <span style="font:600 9px ${MONO};width:22px;height:16px;display:grid;place-items:center;border:1.5px solid currentColor;border-radius:3px;flex:none;opacity:.85">${code}</span>${label}
        </div>`;
      })}
    </div>

    ${s.psu && s.psu.sidebar && psuBox(s.psu)}

    <div style="margin:8px 10px;background:var(--sb-box);border:1px solid var(--sb-bd);border-radius:8px;overflow:visible;position:relative">
      <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 10px;border-bottom:1px solid var(--sb-bd)">
        <span style="font-weight:600;color:var(--tx);font-size:12px">Devices <span style="font:10.5px ${MONO};color:var(--faint)">${s.connected ? `${selDevs.length}/${s.devices.length} sel` : '—'}</span></span>
        <span class="hv-scan" onClick=${() => send('scan')}
          style="font:600 10.5px 'IBM Plex Sans';background:var(--acc);color:#fff;padding:3px 10px;border-radius:5px;cursor:pointer">${s.scanBusy ? '…' : 'Scan'}</span>
      </div>
      <div style="display:flex;flex-direction:column;min-height:34px">
        ${!s.connected && html`<div style="padding:10px;color:var(--faint);font-size:11.5px">Connect the interface, then scan.</div>`}
        ${s.connected && s.devices.map((d) => {
          const tip = deviceTip(d, edsRow(d.eds));
          return html`
          <div class="hv-dk" style="display:flex;align-items:center;gap:8px;padding:6px 8px 6px 10px;background:${d.sel ? 'var(--sb-sel)' : 'transparent'};cursor:pointer">
            <span onClick=${() => send('dev_toggle', { node: d.node })}
              style="width:12px;height:12px;border-radius:3px;border:1.5px solid ${d.sel ? 'var(--acc)' : 'var(--inp)'};background:${d.sel ? 'var(--acc)' : 'transparent'};flex:none;display:grid;place-items:center;color:#fff;font-size:9px">${d.sel ? '✓' : ''}</span>
            <span onClick=${() => send('dev_toggle', { node: d.node })} style="font:11px ${MONO};color:var(--acc);width:3ch;flex:none">${String(d.node).padStart(2, '0')}</span>
            <span onClick=${() => send('dev_toggle', { node: d.node })} title=${tip} style="color:${d.sel ? 'var(--tx)' : 'var(--mid)'};flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:${d.sel ? 600 : 400}">${d.name}</span>
            ${edsCmds(d.eds).filter((c) => (d.cmds || {})[c.key]).map((c) => html`<span title=${c.label} style="flex:none;font:600 8.5px ${MONO};background:var(--su-soft);color:var(--su);padding:1px 4px;border-radius:3px">${c.badge || c.key.toUpperCase()}</span>`)}
            <span title=${d.nmt} style="width:7px;height:7px;border-radius:50%;background:${ledFor(d.nmt)};flex:none;animation:${d.nmt === 'Emergency' ? 'coPulse 1s infinite' : 'none'}"></span>
            <span class="hv-white" onClick=${() => setUi({ ...ui, menuNode: ui.menuNode === d.node ? null : d.node, menuEds: false })}
              style="flex:none;color:var(--faint);padding:0 3px;cursor:pointer;font-weight:700">⋮</span>
          </div>`;
        })}
      </div>
      <div style="padding:8px 10px;border-top:1px solid var(--sb-bd);display:flex;flex-wrap:wrap;gap:5px">
        ${nmtChip('Op', 'start')}${nmtChip('Pre-Op', 'preop')}${nmtChip('Stop', 'stop')}${nmtChip('Reset', 'reset')}${devCmds.map(cmdChip)}
      </div>
      ${mDev && html`
        <div style="position:absolute;left:6px;right:6px;top:38px;z-index:30;background:var(--sb-menu);border:1px solid var(--sb-bd);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.25);overflow:hidden">
          <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 12px;border-bottom:1px solid var(--sb-bd);font-weight:600;color:var(--tx);font-size:12px">
            Node ${String(mDev.node).padStart(2, '0')} · ${mDev.name} · SN ${mDev.sn}
            <span class="hv-white" onClick=${closeMenu} style="cursor:pointer;color:var(--faint);padding:0 2px">✕</span>
          </div>
          ${ui.menuEds ? html`
            <div class="hv-mrow" onClick=${() => setUi({ ...ui, menuEds: false })}
              style="padding:6px 12px;cursor:pointer;color:var(--faint);font-size:11px">‹ back</div>
            <div style="max-height:50vh;overflow:auto">
              ${edsChoices.map((e) => html`
              <div class="hv-mrow" onClick=${pickEds(e.file)}
                title=${e.file === edsMatch ? 'the EDS file this device\'s identity names' : ''}
                style="padding:6px 12px;cursor:pointer;font-size:12px;display:flex;gap:8px;align-items:center;color:var(--tx)">
                <span style="width:12px;flex:none;color:var(--acc)">${e.file === mDev.eds ? '✓' : ''}</span>
                <span style="flex:1;min-width:0">
                  <div style="font:11.5px ${MONO};overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${e.file}</div>
                  <div style="font-size:10.5px;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${e.dev}${e.ident ? ' · ' + e.ident : ''}</div>
                </span>
                ${e.file === edsMatch && html`<span style="font:600 9.5px ${MONO};color:var(--grn);background:var(--grn-soft);padding:1px 6px;border-radius:4px;flex:none">identity</span>`}
              </div>`)}
              ${!edsChoices.length && html`<div style="padding:8px 12px;color:var(--faint);font-size:11.5px">No enabled EDS files — enable one in Setup.</div>`}
            </div>`
          : menuActions.map((a) => html`
            <div class="hv-mrow" onClick=${a.go} style="padding:7px 12px;cursor:pointer;color:${a.fg};font-size:12px;display:flex;gap:8px;align-items:center">
              <span style="font:600 9px ${MONO};color:var(--faint);width:30px">${a.code}</span>${a.label}
            </div>`)}
        </div>`}
    </div>

    ${s.mirror && html`
    <div style="margin:0 10px 10px;background:var(--sb-box);border:1px solid var(--sb-bd);border-radius:8px;overflow:hidden">
      <div style="display:flex;justify-content:space-between;align-items:center;padding:7px 10px;border-bottom:1px solid var(--sb-bd)">
        <span style="font-weight:600;color:var(--tx);font-size:12px">Display · Node ${String(s.mirror.node).padStart(2, '0')}</span>
        <span class="hv-white" onClick=${() => send('mirror_refresh')} style="color:var(--faint);cursor:pointer">⟳</span>
      </div>
      <div style="margin:8px 10px 10px;background:#9fb98a;border-radius:4px;padding:8px 10px;color:#1d2b14;font:600 13px ${MONO};box-shadow:inset 0 2px 6px rgba(0,0,0,.35)">
        <div style="display:flex;justify-content:space-between;font-size:9.5px;font-weight:500">${s.mirror.values.map((v) => html`<span>${v.label}</span>`)}</div>
        <div style="display:flex;justify-content:space-between;font-size:20px;letter-spacing:.06em">${s.mirror.values.map((v) => html`<span>${v.value}</span>`)}</div>
      </div>
    </div>`}

    ${(s.panels || []).map(panelBox)}
    <div class=${ui.page === 'about' ? '' : 'hv-nav'} onClick=${() => setUi({ ...ui, page: 'about' })}
      style="margin:auto 10px 0;display:flex;align-items:center;gap:8px;padding:7px 10px;border-radius:6px;cursor:pointer;background:${ui.page === 'about' ? 'var(--acc)' : 'transparent'};color:${ui.page === 'about' ? '#fff' : 'var(--dim)'};font-size:12px">
      <span style="font:600 9px ${MONO};width:22px;height:16px;display:grid;place-items:center;border:1.5px solid currentColor;border-radius:3px;flex:none;opacity:.85">i</span>About
    </div>
    <div style="padding:10px 16px;border-top:1px solid var(--sb-bd);margin-top:8px;font:10.5px ${MONO};color:var(--faint);line-height:1.6">${ifaceFoot}<br/>${s.connected ? html`bus load ${s.busLoad.toFixed(1)}% · <span style="color:${s.errFrames ? 'var(--red)' : 'inherit'}">err ${s.errFrames}</span>` : '—'}</div>
  </div>`;
}

// ------------------------------------------------------------------ about --
function AboutPage() {
  const h = (t) => html`<div style="font-weight:600;font-size:12.5px;color:var(--tx);margin-top:4px">${t}</div>`;
  const link = (href, label) => html`<a href=${href} target="_blank" rel="noopener">${label || href}</a>`;
  return html`
  <div style="flex:1;overflow:auto;padding:16px 18px;display:grid;align-content:start">
    <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:18px 20px;max-width:640px;display:flex;flex-direction:column;gap:10px;font-size:12px;color:var(--mid);line-height:1.7">
      <div style="font-weight:700;font-size:15px;color:var(--tx)">CANopen Bench</div>
      <div>Web tool to test and control CANopen devices on a bench — scan, object access,
        system tests, firmware download and a live CAN trace, driven by the devices' EDS files.</div>
      ${h('Highlights')}
      <ul style="margin:0;padding-left:18px">
        <li>Scan with identity read (0x1018) and automatic EDS assignment</li>
        <li>Object dictionary browser with favorites, RAW SDO and last-known values</li>
        <li>Declarative system test cases (YAML) with reports and suites</li>
        <li>Trace with class filters, capture save/load and µs timestamps</li>
        <li>Demo mode without hardware; vendor features as extension packages</li>
      </ul>
      ${h('Documentation')}
      <ul style="margin:0;padding-left:18px">
        <li><span style="font-family:${MONO}">README.md</span> — what the tool does</li>
        <li><span style="font-family:${MONO}">IMPLEMENTATION.md</span> — architecture</li>
        <li><span style="font-family:${MONO}">docs/ablaeufe/</span> — operational sequences + test-case format</li>
        <li><span style="font-family:${MONO}">docs/extending.md</span> — writing plugin packages</li>
        <li><span style="font-family:${MONO}">examples/</span> — EDS + test-case examples</li>
      </ul>
      ${h('Author')}
      <div>Created by NobseVomBerg · ${link('https://unsix.de', 'unsix.de')} ·
        ${link('https://github.com/NobseVomBerg/CANopen-Bench', 'GitHub repository')}</div>
      ${h('License')}
      <div>Core application: MIT. Vendor extension packages: proprietary.</div>
    </div>
  </div>`;
}

// EDS row's variant-object config: index:sub to read on scan + value->label map.
function VariantEditor({ e, onClose }) {
  const [index, setIndex] = useState(e.variant_index || '');
  const [sub, setSub] = useState(e.variant_sub || '');
  const [pairs, setPairs] = useState(Object.entries(e.variant_map || {}));
  const fieldStyle = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);font:11px ${MONO};border-radius:5px;padding:4px 7px;outline:none`;

  const commit = (idx, sb, prs) => {
    const map = {};
    prs.forEach(([k, v]) => { if (k) map[k] = v; });
    send('eds_variant', { file: e.file, index: idx, sub: sb, map });
  };
  const updatePair = (i, key, val) => {
    const next = pairs.map((p, pi) => (pi === i ? [key, val] : p));
    setPairs(next);
    commit(index, sub, next);
  };

  return html`
  <div style="padding:10px 11px;border-bottom:1px solid var(--bd2);background:var(--panel2);display:flex;flex-direction:column;gap:8px">
    <div style="font-size:10.5px;color:var(--dim);font-weight:600">VARIANT OBJECT
      <span style="font-weight:400;color:var(--faint)">· read on scan, mapped value → label shown per device · empty index = not tracked</span>
    </div>
    <div style="display:flex;gap:8px;align-items:center">
      <${SyncInput} value=${index} onCommit=${(v) => { setIndex(v); commit(v, sub, pairs); }} placeholder="0x2000" style="${fieldStyle}width:80px" />
      <span style="color:var(--faint)">:</span>
      <${SyncInput} value=${sub} onCommit=${(v) => { setSub(v); commit(index, v, pairs); }} placeholder="00" style="${fieldStyle}width:50px" />
    </div>
    ${pairs.map(([k, v], i) => html`
      <div style="display:flex;gap:8px;align-items:center">
        <${SyncInput} value=${k} onCommit=${(nv) => updatePair(i, nv, v)} placeholder="0x00" style="${fieldStyle}width:80px;color:var(--acc)" />
        <span style="color:var(--faint)">→</span>
        <${SyncInput} value=${v} onCommit=${(nv) => updatePair(i, k, nv)} placeholder="label" style="${fieldStyle}flex:1;font-family:'IBM Plex Sans'" />
        <span class="hv" onClick=${() => { const next = pairs.filter((_, pi) => pi !== i); setPairs(next); commit(index, sub, next); }}
          style="color:var(--faint);cursor:pointer;padding:2px 6px">✕</span>
      </div>`)}
    <div style="display:flex;gap:14px">
      <span class="hv" onClick=${() => setPairs([...pairs, ['', '']])} style="color:var(--acc);font-weight:600;font-size:11px;cursor:pointer">+ add value mapping</span>
      <span class="hv" onClick=${onClose} style="color:var(--faint);font-size:11px;cursor:pointer;margin-left:auto">Close</span>
    </div>
  </div>`;
}

// ------------------------------------------------------------------ setup --
function SetupPage({ s }) {
  const inputStyle = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:6px;padding:6px 9px;font:12px ${MONO};outline:none`;
  const label = (t) => html`<div style="font-size:11px;color:var(--dim);font-weight:600;margin-bottom:5px">${t}</div>`;
  const mc = s.mc;
  const [openVariant, setOpenVariant] = useState(null);
  const handleEdsFile = (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    // the file's own bytes, not readAsText: that decodes as UTF-8, and an
    // EDS is an INI file written on Windows often enough that an umlaut in
    // a parameter name would arrive as a replacement character — and be
    // written to disk that way, with the original on the far side of it
    reader.onload = () => send('eds_upload',
      { filename: file.name, content: String(reader.result).split(',')[1] || '' });
    reader.readAsDataURL(file);
    ev.target.value = '';
  };
  const handlePluginFile = (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const b64 = (reader.result.split(',')[1]) || '';
      send('plugin_install', { filename: file.name, content: b64 });
    };
    reader.readAsDataURL(file);  // data: URL — base64 payload after the comma
    ev.target.value = '';
  };
  // one folder per line: its name, the path, Browse, and what is in it.
  // Locked, the field shows the folder without letting it be edited, and
  // Browse says why it does nothing. Indented, it is one inside the workspace
  const ownFolder = "The workspace's own subfolder — tick 'custom folders' to choose another";
  const rowLabel = (text, indent) => html`
    <span style="width:${indent ? 98 : 110}px;flex:none;font-size:11px;color:var(--dim);font-weight:600">${text}</span>`;
  const rowNote = (note, warn) => html`
    <span title=${note} style="flex:2 1 0;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font:10.5px ${MONO};color:${warn ? 'var(--amb)' : 'var(--faint)'}">${note}</span>`;
  const folderRow = ({ label, which, value, note, warn, locked, why, title, indent }) => html`
    <div style="display:flex;align-items:center;gap:8px;${indent ? 'padding-left:12px;' : ''}" title=${title}>
      ${rowLabel(label, indent)}
      <${SyncInput} value=${value || ''} disabled=${locked} title=${locked ? why : ''}
        onCommit=${(v) => send('set_path', { which, value: v })} style="flex:3 1 0;min-width:120px;${inputStyle};${locked ? 'opacity:.65' : ''}" />
      <span class=${locked ? '' : 'hv'} title=${locked ? why : ''} onClick=${() => { if (!locked) send('browse_open', { which }); }}
        style="${btn.ghost}font-size:11.5px;padding:6px 12px;border-radius:6px;white-space:nowrap;cursor:${locked ? 'not-allowed;opacity:.45' : 'pointer'}">Browse…</span>
      ${rowNote(note, warn)}
    </div>`;
  const mcOpt = (key, text, note) => html`
    <label onClick=${() => send('mc_opt', { key })} style="display:flex;align-items:center;gap:8px;cursor:pointer">
      ${Cb(mc[key], 'flex:none;')}${text} ${note && html`<span style="color:var(--faint)">${note}</span>`}
    </label>`;
  // Whose a procedure is: the plugins that ship its flow file (several
  // where a family's plugins share it), the bench itself ("" from the
  // server), or nobody — a file only this workspace has.
  const flowName = (file) => mc.flowNames?.[file] || file;
  const flowFrom = (file) => {
    const from = mc.flowFrom?.[file] || [];
    const plugins = from.filter((name) => name);
    if (plugins.length) {
      return { tag: plugins.join(' · '), own: true,
        title: plugins.length > 1
          ? `Comes with the plugins ${plugins.map((name) => `"${name}"`).join(', ')} — a procedure for their devices`
          : `Comes with the plugin "${plugins[0]}" — a procedure for that plugin's devices` };
    }
    if (from.length) return { tag: 'core', own: false, title: 'Comes with the bench itself — standard CANopen, for any device that implements it' };
    return { tag: 'workspace', own: false, title: 'A file of this workspace only — no installed package ships it' };
  };

  return html`
  <div style="flex:1;overflow:auto;padding:16px 18px;display:flex;flex-wrap:wrap;gap:14px;align-items:flex-start;align-content:flex-start;min-height:0">
    ${''/* two columns that stack their boxes each on its own, so a tall box
          on one side leaves no gap on the other; one column where the page
          is too narrow for two */}
    <div style="flex:1 1 560px;min-width:0;display:flex;flex-direction:column;gap:14px">
      <div style=${BOX}>
        <div style="font-weight:600;font-size:13px">Bus interface</div>
        <!-- grid, not a wrapping flex row: with flex-grow a card that wraps into
             a row of its own stretches across the full panel, so the adapters
             end up different sizes. Equal columns keep every card the same. -->
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px">
          ${s.adapters.map((a) => {
            const on = s.adapter === a.key;
            return html`
            <div class="hv-bd" onClick=${() => send('set_adapter', { adapter: a.key })}
              style="min-width:0;border:1px solid ${on ? 'var(--acc)' : 'var(--bd)'};background:${on ? 'var(--acc-soft)' : 'var(--panel)'};border-radius:7px;padding:9px 11px;cursor:pointer">
              <div style="font-weight:600;font-size:12px;color:${on ? 'var(--acc)' : 'var(--tx)'}">${a.label}</div>
              <div style="font:10.5px ${MONO};color:var(--dim);margin-top:2px">${a.sub}</div>
              <div style="font:10px ${MONO};color:var(--faint);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${a.driver || ''}</div>
            </div>`;
          })}
        </div>
        <div style="display:flex;gap:24px">
          <div>
            ${label('BITRATE')}
            <div style="display:flex;gap:6px">
              ${['125', '250', '500', '1000'].map((b) => {
                const on = s.bitrate === b;
                return html`<span onClick=${() => send('set_bitrate', { bitrate: b })}
                  style="border:1px solid ${on ? 'var(--acc)' : 'var(--inp)'};background:${on ? 'var(--acc-soft)' : 'transparent'};color:${on ? 'var(--acc)' : 'var(--mid)'};font:600 11.5px ${MONO};padding:5px 12px;border-radius:6px;cursor:pointer">${b === '1000' ? '1 M' : b + ' k'}</span>`;
              })}
            </div>
          </div>
          ${s.adapter !== 'demo' && html`
          <div title="Which channel of this adapter to open — empty uses the backend's default. Takes effect on the next connect.">
            ${label('CHANNEL')}
            <div style="display:flex;gap:6px;align-items:center">
              <${SyncInput} value=${s.channel || ''} placeholder="default"
                onCommit=${(v) => send('set_channel', { channel: v })}
                style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:5px 8px;font:11.5px ${MONO};width:${Math.max(64, 18 + 7.2 * (s.channel || '').length)}px;outline:none;text-align:center" />
              <span class="hv" onClick=${() => send('detect_channels')} title="ask the driver what is attached"
                style="${btn.ghost}font-size:11px;padding:5px 11px;border-radius:6px;cursor:pointer;white-space:nowrap">Detect</span>
            </div>
            ${(s.channelList.adapter === s.adapter ? s.channelList.rows : []).map((c) => html`
              <div class="hv" onClick=${() => send('set_channel', { channel: c.value })}
                title="use this channel"
                style="margin-top:4px;padding:3px 7px;border-radius:5px;cursor:pointer;font:10.5px ${MONO};color:${s.channel === c.value ? 'var(--acc)' : 'var(--faint)'}">
                ${c.label}
              </div>`)}
          </div>`}
          <div title="Cyclic SYNC frames (COB 0x080) — devices with synchronous TPDOs only transmit while a SYNC producer runs">
            ${label('SYNC PRODUCER')}
            <div style="display:flex;gap:8px;align-items:center">
              ${toggle(s.sync.run, s.sync.run ? 'On' : 'Off', () => send('sync_toggle'),
                `The bench is ${s.sync.run ? 'sending' : 'not sending'} SYNC — click to turn it ${s.sync.run ? 'off' : 'on'}`)}
              <span style="font-size:11px;color:var(--dim)">every</span>
              <${SyncInput} value=${String(s.sync.ms)} onCommit=${(v) => send('set_sync_ms', { ms: v })}
                style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:5px 8px;font:11.5px ${MONO};width:52px;outline:none;text-align:right" />
              <span style="font-size:11px;color:var(--dim)">ms</span>
            </div>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px">
          <label style="font-size:11px;color:var(--dim);font-weight:600;display:flex;flex-direction:column;gap:4px">ADDRESS RANGE (NODE-ID)
            <${SyncInput} value=${`${s.scanRange[0]} – ${s.scanRange[1]}`} title="Node-ID range of this bus: addressing (teach) assigns IDs up to the upper end, and the scan probes exactly this range — e.g. 1 – 32 (a single number means just that node)"
              onCommit=${(v) => { const m = v.match(/^\s*(\d+)(?:\D+(\d+))?\s*$/); if (m) send('set_scan_range', { from: +m[1], to: +(m[2] ?? m[1]) }); }} style=${inputStyle} />
          </label>
          <label title="How long an SDO transfer waits for each answer, for every device (50 – 10000 ms)" style="font-size:11px;color:var(--dim);font-weight:600;display:flex;flex-direction:column;gap:4px">SDO TIMEOUT (MS)
            <${SyncInput} value=${String(s.sdoTimeoutMs)} onCommit=${(v) => send('set_sdo_timeout', { ms: v })} style=${inputStyle} />
          </label>
          <label title="This tool's own CANopen node-ID as bus master, typically 126 or 127 — kept out of the auto-addressing range" style="font-size:11px;color:var(--dim);font-weight:600;display:flex;flex-direction:column;gap:4px">OWN NODE-ID
            <${SyncInput} value=${String(s.ownNodeId)} onCommit=${(v) => send('set_own_node_id', { node_id: v })} style=${inputStyle} />
          </label>
        </div>
      </div>

      <${PsuBox} psu=${s.psu} />

      ${''/* Every addressing procedure is a flow file, the vendor's or the
            core's, and each row says whose: the frames in a vendor's file
            are for that vendor's devices. A row has one thing to press.
            Which procedure machine control falls back on is a choice of
            its own and sits with machine control's options — beside a
            button that runs the row, a mark for it read as "select, then
            run". A flow with a `button:` header runs once and adopts
            nothing; the others address the whole range. */}
      <div style="${BOX}padding:14px 16px;display:flex;flex-direction:column;gap:12px">
        <div style="display:flex;align-items:center;gap:10px">
          <span style="font-weight:600;font-size:13px">Addressing</span>
          <span style="font-size:10.5px;color:var(--faint)">each procedure is a flow file · the tag names the package it comes from, and so whose devices it is for</span>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px">
          ${[...(mc.flows || []).map((file) => ({ file, act: () => send('mc_readdress', { file }), label: 'Address bus',
                title: 'Addresses across the whole address range (Bus interface) and adopts the freshly addressed bus as the expected state' })),
             ...(mc.procedures || []).map((proc) => ({ file: proc.file, act: () => send('mc_procedure', { file: proc.file }), label: 'Run once',
                title: `${proc.label}: runs the procedure in ${proc.file} once — no session is distributed and nothing is adopted` }))].map((row) => {
            const from = flowFrom(row.file);
            return html`
            <div style="display:flex;align-items:center;gap:10px;border:1px solid var(--bd2);border-radius:7px;padding:6px 10px">
              <span style="flex:1;min-width:0;font-size:12px;color:var(--tx)">${flowName(row.file)}</span>
              <span title=${from.title} style="flex:none;font-size:10.5px;font-weight:600;color:${from.own ? 'var(--acc)' : 'var(--dim)'};border:1px solid ${from.own ? 'var(--acc-bd)' : 'var(--bd2)'};border-radius:9px;padding:1px 8px;white-space:nowrap">${from.tag}</span>
              <span style="flex:none;font:10.5px ${MONO};color:var(--faint)">${row.file}</span>
              <span class="hv" onClick=${row.act} title=${row.title}
                style="${btn.ghost}flex:none;min-width:78px;text-align:center;font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer;white-space:nowrap">${row.label}</span>
            </div>`;
          })}
        </div>
        ${mc.teach && html`
        <div style="border:1px solid var(--acc-bd);background:var(--acc-soft);border-radius:6px;padding:8px 10px;display:flex;flex-direction:column;gap:6px">
          <div style="font-size:11.5px;color:var(--acc);font-weight:600">${mc.teach.name || 'Addressing'} ${mc.teach.step}/${mc.teach.of} — ${mc.teach.text}</div>
          <div style="display:flex;gap:8px">
            ${s.adapter === 'demo' && html`<span class="hv-b" onClick=${() => send('demo_press')} style="${btn.acc}font-size:11px;padding:4px 10px;border-radius:5px;cursor:pointer">Simulate button press</span>`}
            <span class="hv" onClick=${() => send('mc_teach_abort')} style="border:1px solid var(--inp);color:var(--red);font-weight:600;font-size:11px;padding:4px 10px;border-radius:5px;cursor:pointer">Abort</span>
          </div>
        </div>`}
        ${!(s.ext?.addressing) && html`<div style="font-size:10.5px;color:var(--faint);line-height:1.4">Standard LSS only (untested on real hardware) — vendor procedures like button-teach and their session identities ship as plugin packages.</div>`}
      </div>

      <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:12px">
        <div style="display:flex;align-items:center;gap:10px">
          <span style="font-weight:600;font-size:13px">Machine control</span>
          <span style="font-size:10.5px;color:var(--faint)">tool acts as CANopen master · checks the bus against the expected state</span>
          ${toggle(mc.enabled, 'Machine Control', () => send('mc_toggle'),
            `Machine Control is ${mc.enabled ? 'active — the bench acts as CANopen master. Click to hand that back' : 'inactive. Click to let the bench act as CANopen master'}`,
            'margin-left:auto;')}
        </div>
        <div style="display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px">
          <div style="border:1px solid var(--bd2);border-radius:7px;padding:10px 12px;display:flex;flex-direction:column;gap:6px;font-size:12px">
            <div style="display:flex;justify-content:space-between;color:var(--mid)"><span>Expected state</span><span style="font:600 11px ${MONO};color:${mc.ref ? 'var(--tx)' : 'var(--faint)'}">${mc.ref ? `${mc.ref.expected} device(s) · ${mc.ref.adopted || ''}` : 'not adopted yet'}</span></div>
            <div style="display:flex;justify-content:space-between;color:var(--mid)"><span>Session-ID</span><span style="font:600 11px ${MONO};color:${mc.session ? 'var(--acc)' : 'var(--faint)'}" title=${mc.session ? '' : 'distributed by the next addressing run — needs an addressing provider (vendor plugin)'}>${mc.session || '—'}</span></div>
            <div style="display:flex;justify-content:space-between;color:var(--mid)"><span>Devices</span><span style="font:600 11px ${MONO};color:${mc.last ? 'var(--tx)' : 'var(--faint)'}">${mc.last ? `${mc.found} / ${mc.expected} found` : '—'}</span></div>
            <div style="display:flex;justify-content:space-between;color:var(--mid)"><span>Last check</span><span style="font:600 11px ${MONO};color:var(--faint)">${mc.last || '—'}</span></div>
            <span class="hv" onClick=${() => send('mc_adopt')} title="Store the scanned devices, their EDS assignments and the session-ID as the expected state — stored in the workspace, verified by Scan & verify"
              style="${btn.ghost}font-size:11px;padding:5px 10px;border-radius:6px;cursor:pointer;text-align:center;margin-top:2px">⟲ Adopt current state as expected</span>
          </div>
          <div style="border:1px solid var(--bd2);border-radius:7px;padding:10px 12px;display:flex;flex-direction:column;gap:8px">
            <div style="display:flex;gap:8px">
              <span class="hv-b" onClick=${() => send('mc_verify')} style="${btn.acc}font-size:11.5px;padding:6px 14px;border-radius:6px;cursor:pointer">${mc.busy ? 'Scanning…' : '⌕ Scan & verify'}</span>
            </div>
            ${mc.last
              ? html`<div style="font-size:11.5px;color:${mc.result === 'ok' ? 'var(--grn)' : 'var(--red)'};line-height:1.5">${mc.result === 'ok' ? '✓ Expected state valid — all devices found, EDS assignments match.' : '⚠ Mismatch — devices missing or wrong EDS assignment.'}</div>`
              : html`<div style="font-size:11.5px;color:var(--faint);line-height:1.5">No verification yet — adopt an expected state, then Scan & verify.</div>`}
            <div style="font-size:10.5px;color:var(--faint);line-height:1.5">Verification: a fresh scan must find every expected device with its assigned EDS. On mismatch the bus is re-addressed${mc.autoReaddr ? ' automatically' : ' after confirmation'}.</div>
            ${mc.enabled && mc.ref && html`
              <div style="font-size:11.5px;line-height:1.5;color:${mc.hbLost.length ? 'var(--red)' : 'var(--faint)'}">
                ${mc.hbLost.length
                  ? `⚠ Heartbeat lost — node${mc.hbLost.length > 1 ? 's' : ''} ${mc.hbLost.map((n) => String(n).padStart(2, '0')).join(', ')}`
                  : `♥ Heartbeat monitoring — watching ${Object.keys(mc.ref.assignments || {}).length} device(s), timeout ${mc.hbTimeoutMs} ms`}
              </div>`}
          </div>
          <div style="border:1px solid var(--bd2);border-radius:7px;padding:10px 12px;grid-column:1/-1;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:9px 14px;font-size:12px;color:var(--mid)">
            ${mcOpt('autoStart', 'Restore machine control state at startup', '(last on/off state is remembered · off = always start deactivated)')}
            ${mcOpt('autoReaddr', 'Auto re-address when verification fails', '(default)')}
            ${mcOpt('scanStart', 'Scan & verify on server start', '')}
            <div style="display:flex;align-items:center;gap:8px" title="How long a monitored device may stay silent before Machine Control logs a heartbeat-lost alert">
              <span style="font-size:11px;color:var(--dim)">Heartbeat timeout</span>
              <${SyncInput} value=${String(mc.hbTimeoutMs)} onCommit=${(v) => send('mc_set_hb_timeout', { ms: v })}
                style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:4px 7px;font:11.5px ${MONO};width:64px;outline:none;text-align:right" />
              <span style="font-size:11px;color:var(--dim)">ms</span>
            </div>
            <div style="grid-column:1/-1;display:flex;align-items:center;gap:8px"
              title="The procedure machine control addresses the bus with when a verification fails — by itself with auto re-address on, after confirmation otherwise. Any procedure can address the bus now from the Addressing box, whichever is chosen here.">
              <span style="font-size:11px;color:var(--dim);white-space:nowrap">Re-address with</span>
              <${OptionSelect} value=${mc.teachFlow}
                options=${(mc.flows || []).map((file) => [file, `${flowName(file)} — ${flowFrom(file).tag}`])}
                onPick=${(file) => send('mc_flow', { file })}
                style="flex:1;min-width:0;border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:4px 7px;font-size:11.5px;outline:none" />
            </div>
          </div>
        </div>
      </div>
    </div>
    <div style="flex:1 1 560px;min-width:0;display:flex;flex-direction:column;gap:14px">
      <div style=${BOX}>
        <div style="display:flex;align-items:center;gap:10px;min-width:0">
          <span style="font-weight:600;font-size:13px;flex:none">Extensions</span>
          ${(s.ext?.plugins || []).length
            ? html`<span style="flex:none;font:600 10px ${MONO};background:var(--grn-soft);color:var(--grn);padding:2px 8px;border-radius:9px">${s.ext.plugins.length} PLUGIN${s.ext.plugins.length > 1 ? 'S' : ''}</span>
                   <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font:600 11px ${MONO};color:var(--tx)">${s.ext.plugins.join(' · ')}</span>`
            : html`<span style="flex:none;font:600 10px ${MONO};background:var(--chip);color:var(--faint);padding:2px 8px;border-radius:9px">NONE</span>`}
        </div>
        ${''/* the sentence on its own line rather than trailing the names: at
              half the page's width it was the part that got ellipsed away, and
              it is the part that says what a plugin actually does here */}
        <div style="font-size:10.5px;color:var(--faint);line-height:1.5">
          ${(s.ext?.plugins || []).length
            ? 'Vendor packages loaded — their adapters, addressing procedures, EDS seeds and panels are active.'
            : 'Vendor-specific features — addressing procedures & session identities, special adapters, SWDL protocols — ship as separately installed plugin packages.'}
        </div>
        ${!!s.ext?.installed?.length && html`
          <div style="display:flex;flex-direction:column;border:1px solid var(--bd2);border-radius:7px;overflow:hidden">
            ${s.ext.installed.map((pkg) => html`
              <div style="display:flex;align-items:center;gap:10px;padding:6px 11px;border-bottom:1px solid var(--bd2);font-size:11.5px">
                <span style="font:600 11px ${MONO};color:var(--tx)">${pkg.name}</span>
                <span style="font:10.5px ${MONO};color:var(--faint)">v${pkg.version}</span>
                <span style="margin-left:auto;color:var(--faint)">installed package</span>
                <span class="hv" onClick=${() => send('plugin_remove', { pkg: pkg.name })} title="remove this package"
                  style="color:var(--faint);cursor:pointer">✕</span>
              </div>`)}
          </div>`}
        ${s.ext?.canInstall && html`
          <div style="margin-top:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap;
                      border-top:1px solid var(--bd2);padding-top:9px">
            <input type="file" id="plugin-file-input" accept=".whl" style="display:none" onChange=${handlePluginFile} />
            <span class="hv" onClick=${() => document.getElementById('plugin-file-input').click()}
              style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer;white-space:nowrap;flex:none">+ Install plugin…</span>
            <span style="flex:1;min-width:180px;font-size:10.5px;color:var(--faint);line-height:1.5">A plugin package (.whl) — extracted and activated immediately, no restart. Plugins are executable code: only install packages from a source you trust.</span>
          </div>`}
      </div>

      <div style="${BOX}padding:14px 16px;display:flex;flex-direction:column;gap:8px">
        <span style="font-weight:600;font-size:13px;margin-bottom:4px">Folders</span>
        ${s.workspaces.data && folderRow({ label: 'DATA FOLDER', which: 'data', value: s.workspaces.dataNext,
            locked: s.workspaces.dataFixed, why: 'Named by --data for this start (a second bench, Docker) — not changed here',
            warn: s.workspaces.dataNext !== s.workspaces.data,
            note: s.workspaces.dataFixed ? 'set by --data for this start'
              : s.workspaces.dataNext !== s.workspaces.data ? `from the next start on — now ${s.workspaces.data}`
              : 'the workspaces are its subfolders',
            title: `Where the workspaces live, each a subfolder. Remembered per user in ${s.workspaces.settingsFile}, so the bench finds it wherever it is started from.` })}
        ${s.workspaces.canSwitch && html`
        <div style="display:flex;align-items:center;gap:8px"
          title=${`A subfolder of the data folder (${s.workspaces.folder}) with its own db, EDS files, machine-control state, test config and captures. Switching disconnects the bus.`}>
          ${rowLabel('WORKSPACE')}
          <${OptionSelect} value=${s.workspace}
            options=${s.workspaces.list.map((w) => [w, w])}
            style=${`flex:3 1 0;min-width:120px;${inputStyle}`}
            onPick=${(name, e) => {
              // put the box back by hand, and at once: it names the workspace
              // that is open until the switch has happened, and the memo returns
              // the identical vnode while `value` is unchanged — a declined
              // switch would leave the new name showing over the old workspace
              e.target.value = s.workspace;
              if (!name || name === s.workspace) return;
              ask({ title: 'Switch workspace', ok: 'Switch',
                    text: `Switch to workspace "${name}"? The bus will be disconnected.` })
                .then((yes) => { if (yes) send('workspace_switch', { name }); });
            }} />
          <span class="hv" onClick=${() => ask({
              title: 'New workspace', input: '', placeholder: 'name', ok: 'Create',
              text: 'The bench switches to it at once — the bus will be disconnected.',
              note: 'letters, digits, space and . _ - only',
            }).then((name) => { if (name) send('workspace_create', { name }); })}
            style="${btn.ghost}font-size:11.5px;padding:6px 12px;border-radius:6px;cursor:pointer;white-space:nowrap">＋ New…</span>
          ${rowNote('own db, EDS, test config, captures')}
        </div>`}
        <div style="display:flex;align-items:center;gap:8px;margin-top:4px">
          <span style="font-size:10.5px;color:var(--faint);white-space:nowrap">in the workspace</span>
          <span style="flex:1;border-top:1px solid var(--bd2)"></span>
          <label onClick=${() => send('paths_custom', { on: !s.pathsCustom })}
            title="Off, these are the workspace's own subfolders and cannot be changed by accident"
            style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:11.5px;color:var(--mid);white-space:nowrap">${Cb(s.pathsCustom, 'flex:none;')}custom folders</label>
        </div>
        ${folderRow({ label: 'TESTCASES', which: 'tc', value: s.paths.tc, locked: !s.pathsCustom, why: ownFolder, indent: true,
            note: `${s.tests.fileCount} test case file${s.tests.fileCount === 1 ? '' : 's'}` })}
        ${folderRow({ label: 'RESULTS', which: 'res', value: s.paths.res, locked: !s.pathsCustom, why: ownFolder, indent: true,
            note: `${s.reportCount} report${s.reportCount === 1 ? '' : 's'}` })}
        ${folderRow({ label: 'FIRMWARE', which: 'fw', value: s.paths.fw, locked: !s.pathsCustom, why: ownFolder, indent: true,
            note: 'listed on the SWDL page',
            title: 'The folder the SWDL page lists firmware files from — often the build output folder of the firmware project. What each file is comes from the extension that knows the format.' })}
        ${folderRow({ label: 'EDS', which: 'eds', value: s.paths.eds, locked: !s.pathsCustom, why: ownFolder, indent: true,
            note: `${s.eds.files.length} EDS file${s.eds.files.length === 1 ? '' : 's'}`,
            title: 'The registered EDS files — with custom folders, e.g. a pool shared between workspaces' })}
      </div>

      <div style=${BOX}>
        <div style="font-weight:600;font-size:13px">EDS files</div>
        <div style="font-size:11px;color:var(--dim);font-weight:600">DEVICE PROFILES <span style="font-weight:400;color:var(--faint)">· active files are matched to devices on scan via Identity (0x1018)</span></div>
        <input type="file" id="eds-file-input" accept=".eds,.dcf" style="display:none" onChange=${handleEdsFile} />
        <div style="display:flex;flex-direction:column;border:1px solid var(--bd2);border-radius:7px;overflow:hidden">
          ${s.eds.files.map((e) => {
            const on = e.enabled;
            const used = s.devices.filter((d) => d.eds === e.file).length;
            const hasVariant = !!e.variant_index;
            // a row for a state of a device: chosen over the plain row of its
            // identity while the device answers this value (core: _eds_for)
            const cond = (w) => `${w.index}:${w.sub || '00'}${w.value === undefined || w.value === '' ? ' answers' : ` = ${w.value}`}`;
            const when = e.when && e.when.index ? cond(e.when) : '';
            const also = (e.also || []).filter((a) => a.ident && a.when && a.when.index)
              .map((a) => `${a.ident} where ${cond(a.when)}`).join('; ');
            const conflict = (e.conflict || []).length > 0;
            const conflictTitle = conflict
              ? `Identity conflict — same identity as ${e.conflict.join(', ')}. The newest file wins when matching devices${e.conflictWin ? ': this one' : ' — this file is shadowed'}.`
              : '';
            return html`
            <div>
            <div class="hv" onClick=${() => send('eds_toggle', { file: e.file })}
              style="display:grid;grid-template-columns:13px 1fr 48px 76px 100px 60px 40px 18px 18px;align-items:center;gap:10px;padding:8px 11px;border-bottom:1px solid var(--bd2);background:${on ? 'var(--sel)' : 'transparent'};cursor:pointer">
              ${Cb(on)}
              <span style="font:11.5px ${MONO};color:var(--tx);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${e.file}</span>
              <span onClick=${(ev) => ev.stopPropagation()}>
                <${SyncInput} value=${e.code || '?'} onCommit=${(v) => send('eds_code', { file: e.file, code: v })}
                  title="Shortcode used in setup filenames"
                  style="border:1px solid var(--inp);background:var(--panel);color:var(--acc);font:600 10.5px ${MONO};border-radius:4px;padding:3px 5px;width:100%;box-sizing:border-box;text-align:center;outline:none" />
              </span>
              <span style="font-size:11px;color:var(--dim)">${e.dev}</span>
              <span title=${(conflict ? conflictTitle : when ? `Identity match: vendor · product code, and ${when} — a state of the device that answers with the same identity (its bootloader, say), looked at again after every boot-up` : 'Identity match: vendor · product code') + (also ? `. Also takes ${also} — a device answering as that product and still this one` : '')} style="font:10.5px ${MONO};color:${conflict ? 'var(--amb)' : when || also ? 'var(--acc)' : 'var(--faint)'}">${e.ident}${when ? ' ⇄' : ''}${also ? ' +' : ''}</span>
              <span onClick=${(ev) => { ev.stopPropagation(); setOpenVariant(openVariant === e.file ? null : e.file); }}
                title="Configure per-device variant identification object"
                style="font:10.5px ${MONO};color:${hasVariant ? 'var(--acc)' : 'var(--faint)'};cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${hasVariant ? `${e.variant_index}:${e.variant_sub || '00'}` : 'variant…'}</span>
              <span style="font:10.5px ${MONO};color:${used ? 'var(--grn)' : 'var(--faint)'};text-align:right">${used ? used + ' dev' : ''}</span>
              <span title=${conflictTitle} style="color:var(--amb);font-size:11px;text-align:center">${conflict ? '⚠' : ''}</span>
              <span onClick=${(ev) => { ev.stopPropagation(); send('eds_remove', { file: e.file }); }}
                title="Remove EDS file" class="hv" style="color:var(--faint);cursor:pointer;text-align:center">✕</span>
            </div>
            ${openVariant === e.file && html`<${VariantEditor} e=${e} onClose=${() => setOpenVariant(null)} />`}
            </div>`;
          })}
          <div class="hv" onClick=${() => document.getElementById('eds-file-input').click()}
            style="padding:8px 11px;color:var(--acc);font-weight:600;font-size:11.5px;cursor:pointer">+ Add EDS file…</div>
        </div>
      </div>
    </div>
  </div>`;
}

// ---------------------------------------------------------------- objects --
// Whether a value is outside the EDS's LowLimit/HighLimit is decided
// core-side and arrives as `oor` (canopen_bench/core.py, _value_view) — the
// same place that decides what the number *is*. This used to be worked out
// here, by parsing the text on screen as hex: with the table switched to
// decimal a 500 was read as 0x500, and the warning was about 1280.
//
// It is a hint either way, not an enforced bound: real hardware is the one
// that gets to accept or abort a write, so it only ever colors the displayed
// value and never blocks Read/Write.

// Panel view of the object area: a device's values as named boxes instead
// of a numeric table, described by a file a plugin ships
// (canopen_bench/panelspec.py). Everything shown here is formatted core-side
// — scale, unit and digits belong to the field that declares them, and
// formatting them a second time here is how the two readings drift apart.
//
// Boxes are read on demand, never on a timer: per field (⟳), per box, or
// every box that is open. Folding one away is what says "not interested",
// so a page-wide read skips it.
// How old a value is and where it came from. A number a PDO carried past
// three minutes ago must not look like a reading taken just now, so it
// fades: full strength while it is fresh, then down to a third. The
// tooltip says it in words, because a shade is a hint and not a fact.
const panelWhen = (f) => ((f.alt ? f.alt + ' · ' : '') + (!f.src ? 'not read yet'
  : f.src === 'db' ? 'last known value, restored from the workspace db — not read this session'
  : `${f.src === 'bus' ? 'seen on the bus' : 'read'} ${f.age < 1 ? 'just now'
    : f.age < 60 ? Math.round(f.age) + ' s ago'
    : Math.round(f.age / 60) + ' min ago'}`));

// One page column is two field columns wide, so a box asking for two gets
// the room a one-column box gives its rows — that was the whole complaint.
// Wider would mean fewer columns and more scrolling; narrower squeezes the
// labels again.
const PANEL_COL = 700;
//: what one field column needs for ⟳, label, value, unit and Write
const FIELD_MIN = 300;
//: and how far it may stretch. In a column wide enough for two field
//: columns but not for two boxes, one cell gets 600px and the label —
//: the part that grows — pulls its value half a screen away from it.
//: The slack goes to the right edge of the box instead, where nothing
//: has to be read across it.
const FIELD_MAX = 520;
//: one height for every row, whatever it holds. A checkbox is lower than
//: an input and a dropdown is not quite as high as either, and a box that
//: fills its columns downwards balances on the sum: a pixel more or less
//: in one row moved a value from one column to the other.
const CELL_H = 22;
const CELL = `display:flex;align-items:center;gap:8px;min-width:0;max-width:${FIELD_MAX}px;height:${CELL_H}px;box-sizing:border-box`;
//: one width for every value in a box, whatever kind it is — a staged
//: number, a value only read, a checkbox, a dropdown. They used to be
//: 78, 66, 110 and 126 px wide, and the two that are not numbers also
//: skipped the unit column, so a row with a dropdown ended 40px further
//: right than the row above it. A column of values that does not line up
//: reads as a column of mistakes.
const VALUE_W = 92;
//: how far a dropdown may grow past that. It sizes to its longest option
//: — the firmware's own names, which are not short — and every pixel it
//: takes comes off the label beside it
const ENUM_MAX = 170;

//: every row a box draws — its values, and the readings hung under the
//: ones that are a word assembled out of several
const everyRow = (g) => g.fields.flatMap((f) => [f, ...(f.parts || [])]);

function PanelBox({ g, busy, anyWrite }) {
  // The unit and Write columns are reserved for the whole panel, not per
  // box: a page where the boxes with a unit end 40px short of the boxes
  // without one reads as a page of lists that were laid out separately —
  // and it is, since every box works out its own width. It costs 92px of
  // label in the worst case, out of a cell that is a fixed 520px wide, so
  // there is room for it now. There was not when the cells sized
  // themselves and this was per box.
  // a box that fills its columns downwards is a column layout rather than
  // a grid, and there a row gap is the cell's own margin. break-inside so
  // a cell is never split across the fold
  const down = g.flow === 'columns';
  const cellStyle = down ? `${CELL};break-inside:avoid;margin-bottom:2px` : CELL;
  const cell = (f, part, style) => {
    // The unit rides in the label — "Working (cN)" — rather than in a
    // column of its own after the value. Reserved for the whole page, that
    // column was empty in every box that has no unit at all, and there it
    // read as a gap somebody forgot to close between the value and its
    // Write button. In the label it costs nothing where there is no unit,
    // and it is next to the name of the thing it belongs to.
    const named = f.unit ? `${f.label} (${f.unit})` : f.label;
    // The address, then what the device calls the object, then what this
    // box calls the row. A label is the first thing a narrow window cuts
    // off — and the row it cut is often one of several on one object, so
    // the address alone does not say which one it was.
    const who = [`${f.idx}:${f.sub}`, f.name, f.name === f.label ? '' : f.label]
      .filter(Boolean).join(' · ');
    // No ⟳ where the EDS says write-only: that read can only abort, and a
    // button whose one outcome is an error in the log is worse than no
    // button. A part has none either — it is bits of the row above it, and
    // that row's ⟳ already fetches them. The column stays, empty, so the
    // labels of a box still line up — and it keeps the hover in reach,
    // since that is what says which object a row is.
    // The same glyph either way, invisible where there is nothing to ask:
    // a placeholder of some guessed width put every row that has no ⟳ four
    // pixels left of the rows that have one, in a box whose whole point is
    // that the labels line up. Transparent rather than hidden, so the
    // hover still says which object the row is.
    const quiet = part || f.wo;
    const head = html`
      <span class=${quiet ? '' : 'hv-acc'}
        onClick=${quiet ? null : () => send('obj_read', { idx: f.idx, sub: f.sub })}
        title=${quiet ? (part ? who : `${who} — write-only, nothing to read`)
                      : `read ${who} now`}
        style="color:${quiet ? 'transparent' : 'var(--faint)'};flex:none;${quiet ? '' : 'cursor:pointer'}">⟳</span>
      <span title=${who}
        style="flex:1;min-width:0;color:${part ? 'var(--dim)' : 'var(--mid)'};font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${named}</span>`;
    // A part has no Write of its own: the object is written whole, so the
    // row that owns it carries the one button that sends it. Four Writes
    // under one register said the bits could go one at a time, and they
    // cannot. The column stays reserved, so the controls still line up.
    // The same button either way, hidden where the row does not write:
    // a placeholder of some guessed width is a guess about a font, and
    // 44px against the 50.33 "Write" actually measures put every row that
    // cannot write six pixels right of the rows that can. Hidden rather
    // than transparent — there is nothing to hover on a button that is
    // not there.
    const writes = f.rw && !part;
    const writeBtn = writes || anyWrite ? html`
      <span class=${writes ? 'hv' : ''}
        onClick=${writes ? () => send('obj_write', { idx: f.idx, sub: f.sub }) : null}
        title=${writes ? 'write the staged value to every selected device' : ''}
        style="${btn.ghost}font-size:10.5px;padding:2px 8px;border-radius:4px;flex:none;${writes ? 'cursor:pointer' : 'visibility:hidden'}">Write</span>`
      : '';
    // A named value and a single bit are the same object underneath, so both
    // stage the way a number does: the change lands in the value, Write
    // sends it. Neither may drop what it does not own — the core folds them
    // into the value last read (Bench._panel_stage_part).
    // Every kind of value ends at the same edge, and the unit column is
    // reserved for all of them. A dropdown is the one that may reach
    // further left — it has to hold the firmware's own names — but its
    // right edge is the others'.
    if (f.widget === 'enum') {
      // A dropdown on a value nobody can write is a control that does
      // nothing: it opens, it offers the device's other states, and
      // picking one changes neither the device nor the page. Read-only
      // shows the name the same way a read-only number shows its number.
      const chosen = (f.options || []).find((o) => o[0] === f.val);
      if (!f.rw) {
        return html`
          <div style=${style || cellStyle}>
            ${head}
            <span title=${panelWhen(f)}
              style="font:600 12px ${MONO};color:${f.val ? 'var(--acc)' : 'var(--faint)'};background:var(--chip);padding:2px 7px;border-radius:4px;min-width:${VALUE_W}px;max-width:${ENUM_MAX}px;box-sizing:border-box;text-align:right;flex:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${chosen ? chosen[1] : (f.val || '—')}</span>
              ${writeBtn}
          </div>`;
      }
      return html`
        <div style=${style || cellStyle}>
          ${head}
          <${OptionSelect} value=${f.val} options=${f.options}
            style=${`border:1px solid var(--inp);background:var(--panel);color:var(--acc);border-radius:4px;padding:2px 4px;font:11px ${MONO};min-width:${VALUE_W}px;max-width:${ENUM_MAX}px;outline:none;flex:none`}
            onPick=${(v) => send('panel_set', { idx: f.idx, sub: f.sub, lane: f.lane, val: v })} />
          ${writeBtn}
        </div>`;
    }
    if (f.widget === 'flag') {
      return html`
        <div style=${style || cellStyle}>
          ${head}
          <span onClick=${() => f.rw && send('panel_set', { idx: f.idx, sub: f.sub, bit: f.bit, on: !f.on })}
            title=${`bit ${f.bit} of ${f.idx}:${f.sub}`}
            style="width:${VALUE_W}px;flex:none;display:flex;justify-content:flex-end">
            <span style="width:15px;height:15px;border-radius:4px;display:grid;place-items:center;font-size:10px;cursor:${f.rw ? 'pointer' : 'default'};border:1px solid ${f.on ? 'var(--acc-bd)' : 'var(--inp)'};background:${f.on ? 'var(--acc-soft)' : 'var(--panel)'};color:var(--acc)">${f.on ? '✓' : ''}</span>
          </span>
          ${writeBtn}
        </div>`;
    }
    return html`
      <div style=${style || cellStyle}>
        ${head}
        ${f.rw ? html`
          <${SyncInput} value=${f.val} title=${panelWhen(f) + ' · type to stage a new one, Write sends it'}
            onCommit=${(v) => send('panel_set', { idx: f.idx, sub: f.sub, val: v })}
            style="border:1px solid var(--inp);background:var(--panel);color:${f.val ? 'var(--acc)' : 'var(--tx)'};border-radius:4px;padding:2px 7px;font:600 12px ${MONO};width:${VALUE_W}px;box-sizing:border-box;outline:none;text-align:right;flex:none" />
          ${writeBtn}`
        : html`
          ${''/* min-width, not width: a serial number is twelve digits and
                a device name is a word, and neither fits the width a
                number needs. Growing leftward keeps the right edge where
                every other value has it — the same room a dropdown takes
                for the firmware's own names. */}
          <span title=${panelWhen(f)}
            style="font:600 12px ${MONO};color:${f.val ? 'var(--acc)' : 'var(--faint)'};background:var(--chip);padding:2px 7px;border-radius:4px;min-width:${VALUE_W}px;max-width:${ENUM_MAX}px;box-sizing:border-box;text-align:right;flex:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${f.val || '—'}</span>
          ${writeBtn}`}
      </div>`;
  };
  // A value assembled out of several is one cell, not several: the row
  // that owns the object, then its readings under it, indented and hung
  // off a hairline. The indent is the weakest signal that says "these
  // belong to that" — which is the point. A second border inside a box
  // that already sits in a column inside a border reads as a mistake in
  // the layout, and the parts' values would leave the edge every other
  // value in the box ends at.
  // In a grid it has to say how many rows it is, or it takes one and the
  // column beside it keeps a hole as tall as the group. `dense` then lets
  // the values after it fill that column instead of starting below the
  // group — without it the box balances no better for knowing the height.
  const block = (f) => (f.parts && f.parts.length ? html`
    <div style="${down ? 'break-inside:avoid;margin-bottom:2px;' : `grid-row:span ${1 + f.parts.length};`}display:flex;flex-direction:column;gap:2px;min-width:0;max-width:${FIELD_MAX}px">
      ${cell(f, false, CELL)}
      ${''/* 8px in, and the hairline where the ⟳ of the row above it is.
            Enough to say "these belong to that" and little enough to keep
            the labels in one flush column. It is not left to the ⟳ alone
            to say it: the same construction fits a write-only register,
            and there the row above has no ⟳ to hang the group off. */}
      ${f.parts.map((p) => cell(p, true,
        `${CELL};padding-left:3px;margin-left:4px;border-left:1px solid var(--bd)`))}
    </div>` : cell(f));
  // break-inside, because the page is a column layout rather than a grid:
  // a grid aligns rows, so one tall box leaves a hole beside it as high as
  // itself. Columns pack top to bottom and have no rows to align.
  return html`
    <div style="break-inside:avoid;-webkit-column-break-inside:avoid;width:100%;margin-bottom:12px;border:1px solid var(--bd);border-radius:8px;overflow:hidden;background:var(--panel)">
      <div style="display:flex;align-items:center;gap:8px;padding:8px 12px;background:var(--panel2);border-bottom:${g.open ? '1px solid var(--bd2)' : 'none'}">
        <span class="hv" onClick=${() => send('panel_fold', { group: g.title })}
          title=${g.open ? 'fold this box away' : 'unfold'}
          style="cursor:pointer;font-weight:600;font-size:12px;flex:1;min-width:0;display:flex;align-items:center;gap:7px">
          <span style="color:var(--faint);font-size:10px">${g.open ? '▾' : '▸'}</span>${g.title}
        </span>
        <span style="font:10px ${MONO};color:var(--faint)">${everyRow(g).length}</span>
        ${g.open && html`
          <span class="hv-b" onClick=${() => !busy && send('panel_read', { group: g.title })}
            title="read every value in this box"
            style="${btn.acc}font-size:10.5px;padding:2px 9px;border-radius:4px;cursor:${busy ? 'default' : 'pointer'};opacity:${busy ? 0.5 : 1}">Read</span>`}
      </div>
      ${g.open && html`
        ${''/* Two ways to fill the same columns, and the file says which.
              Across (the default) is a grid: auto-fill, not auto-fit —
              auto-fit collapses a track nothing lands in, so the last row
              of an odd-numbered box, and every row of a one-field box,
              stretched to the full width and put its value a hundred
              pixels right of the value above it. The empty track stays,
              and every cell in every box is the same width.

              Downwards is a column layout, which is the only one that
              actually balances: the first half of the values goes down
              the left column and the rest down the right, so inserting a
              value moves the ones below it and leaves the other column
              alone. Both narrow the same way — column-width is the same
              floor the grid's minmax has, so a page too narrow for two
              columns gets one either way. */}
        <div style=${down
            ? `column-count:${g.cols};column-width:${FIELD_MIN}px;column-gap:18px;padding:8px 12px 8px`
            : `display:grid;grid-auto-flow:row dense;grid-template-columns:repeat(auto-fill,minmax(max(${FIELD_MIN}px, calc((100% - ${(g.cols - 1) * 18}px) / ${g.cols})),1fr));gap:2px 18px;padding:8px 12px 10px`}>
          ${g.fields.map(block)}
        </div>`}
    </div>`;
}

function ObjectsPage({ s, ui, setUi }) {
  // favorites panel width: user-resizable via the divider, persisted
  const [favW, setFavW] = useState(() => Math.min(640, Math.max(240, parseInt(localStorage.getItem('cb-fav-w') || '340', 10) || 340)));
  const dragFav = (e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = favW;
    const move = (ev) => {
      const w = Math.min(640, Math.max(240, startW + (startX - ev.clientX)));
      setFavW(w);
      localStorage.setItem('cb-fav-w', String(w));
    };
    const up = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up); };
    window.addEventListener('mousemove', move);
    window.addEventListener('mouseup', up);
  };
  const selDevs = s.devices.filter((d) => d.sel);
  const mirrorNode = selDevs[0] ? String(selDevs[0].node).padStart(2, '0') : '—';
  const vals = s.objects.vals;
  // the area to show: the one picked, while this EDS has it; otherwise the
  // first manufacturer block, which is what the page has always opened on,
  // else the first area there is. Areas are only those the EDS has objects
  // in, so a key picked on another device can name nothing here.
  const groups = s.objects.groups;
  const groupKey = (groups.find((g) => g.key === ui.objGroup)
    || groups.find((g) => g.key.startsWith('manu')) || groups[0] || {}).key;
  const raw = s.raw;
  // fixed columns must leave room for star+Read+Write (last col); NAME is
  // the only flexible one and may wrap long identifiers inside its cell
  const cols = '62px 30px minmax(120px,1fr) 40px 34px minmax(200px,260px) 146px';
  // the row has no headline, so each field names itself on hover
  const rawTitle = { i: 'Index', s: 'SubIndex', l: 'Length (bytes)', v: 'Value' };
  const rawInp = (r, ri, field, width) => html`
    <${SyncInput} value=${r[field]} title=${rawTitle[field]} onCommit=${(v) => send('raw_update', { row: ri, field, value: v })}
      style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:5px 8px;font:11.5px ${MONO};width:${width}px;outline:none" />`;

  const fav = s.favorites;
  const favKeys = new Set(fav.rows.map((r) => r.idx + ':' + r.sub));
  const plotSel = s.trace.plot.sel || [];
  const plotKeys = new Set(plotSel.map((r) => r.idx + ':' + r.sub));
  const plotFull = plotSel.length >= 4;
  // the star and the plot wave of a row: big enough to hit, and a line
  // height of their own so that they do not make the row taller
  const ROW_ICON = 'font-size:17px;line-height:16px;';
  const plotIcon = (idx, sub) => {
    const key = idx + ':' + sub;
    const on = plotKeys.has(key);
    return html`
      <span onClick=${() => send('plot_toggle', { idx, sub })}
        title=${on ? 'remove from signal plot' : plotFull ? 'signal plot full (4 max) — remove one first' : 'add to signal plot'}
        style="cursor:${!on && plotFull ? 'default' : 'pointer'};color:${on ? 'var(--amb)' : plotFull ? 'var(--bd2)' : 'var(--faint)'};font-weight:${on ? 700 : 400};display:inline-block;width:13px;text-align:center;${ROW_ICON}">∿</span>`;
  };
  // Values are formatted core-side (canopen_bench/values.py) so parsing and
  // display have one home: `txt` in the chosen base, `alt` every reading of
  // it for the tooltip, `sym` the symbolic one where a plugin declared
  // fields. The raw number never disappears behind a name.
  const fmt = s.objects.fmt || {};
  const shownValue = (key, fallback) => (fmt[key] ? fmt[key].txt : fallback);
  // An object nobody has read or seen shows the EDS's default, and it
  // has to look like one: a file's number drawn like a reading is a
  // number nobody measured. Grey and slanted, and the tooltip says it
  // in words — after a device switch that is most of the table.
  const isDefault = (key) => !!(fmt[key] && fmt[key].dflt);
  const valueTitle = (key, fallback) => (fmt[key]
    ? (isDefault(key) ? 'EDS default — not read from this device · ' : '') + fmt[key].alt
    : fallback);
  const defaultStyle = (key) => (isDefault(key) ? 'font-style:italic;color:var(--faint);' : '');

  // What a person types is read one way and one way only: 0x makes it
  // hex, anything else is decimal (values.py, parse_value). The chip
  // below changes what the *table* shows and nothing about that — it
  // used to decide both, so with the table in hex a typed 12345678 came
  // back as 0x12345678: the same digits, a different number.
  const numberHint = ' · a number (0x… for hex, 0b… for binary, otherwise decimal) or a symbol name'
    + ' — a minus where the EDS declares the object signed';
  const baseChip = html`
    <span class="hv-chip" onClick=${() => send('num_base')}
      title="show values as hex or decimal — the other reading stays in the tooltip. Typing is unaffected: 0x… is hex, bare digits are decimal"
      style="font:600 9px ${MONO};border:1px solid var(--inp);color:var(--acc);padding:1px 5px;border-radius:4px;cursor:pointer;letter-spacing:.04em">${(s.objects.base || 'hex').toUpperCase()}</span>`;

  const accByKey = {};
  for (const rows of Object.values(s.objects.catalog)) {
    for (const r of rows) accByKey[r[0] + ':' + r[1]] = r[4];
  }
  const favPanel = html`
    <div style="border:1px solid var(--bd);border-radius:8px;overflow:hidden">
      <div style="padding:8px 12px;font-weight:600;font-size:12px;border-bottom:1px solid var(--bd2);background:var(--panel2);display:flex;align-items:center;gap:8px">
        <span style="flex:1">${fav.rows.length} object${fav.rows.length === 1 ? '' : 's'}</span>
        ${baseChip}
      </div>
      ${fav.rows.length ? fav.rows.map(({ idx, sub, label }) => {
        const key = idx + ':' + sub;
        const cur = vals[key];
        const favAcc = accByKey[key] || 'ro';
        const writable = favAcc !== 'ro';
        return html`
        <div style="display:flex;align-items:center;gap:8px;padding:6px 12px;border-bottom:1px solid var(--bd2)">
          ${favAcc !== 'wo' ? html`
            <span class="hv-acc" onClick=${() => send('fav_read', { idx, sub })} title="read now" style="color:var(--faint);cursor:pointer">⟳</span>`
          : html`<span title="write-only — cannot be read" style="color:var(--faint);opacity:.35">⟳</span>`}
          <span style="font:10.5px ${MONO};color:var(--acc)">${idx}:${sub}</span>
          <span style="flex:1;min-width:0;color:var(--mid);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${label || '—'}</span>
          ${writable ? html`
            <${SyncInput} value=${shownValue(key, cur ?? '')}
              title=${valueTitle(key, 'staged value — Write sends it') + numberHint}
              onCommit=${(v) => send('obj_set', { idx, sub, val: v })}
              style="border:1px solid var(--inp);background:var(--panel);color:${cur ? 'var(--acc)' : 'var(--tx)'};${defaultStyle(key)}border-radius:4px;padding:2px 7px;font:600 12px ${MONO};width:86px;outline:none;text-align:right" />
            <span class="hv" onClick=${() => send('obj_write', { idx, sub })} title="write the staged value to every selected device"
              style="${btn.ghost}font-size:10.5px;padding:2px 8px;border-radius:4px;cursor:pointer">Write</span>`
          : html`
            <span title=${valueTitle(key, '')} style="font:600 12px ${MONO};color:${cur ? 'var(--acc)' : 'var(--tx)'};${defaultStyle(key)}background:var(--chip);padding:2px 9px;border-radius:4px;min-width:44px;text-align:right">${shownValue(key, cur ?? '—')}</span>`}
          ${plotIcon(idx, sub)}
          <span class="hv" onClick=${() => send('fav_toggle', { idx, sub })} title="remove favorite" style="color:var(--faint);cursor:pointer">✕</span>
        </div>`;
      }) : html`<div style="padding:10px 12px;font-size:11px;color:var(--faint)">no favorites yet — click ☆ in the object table</div>`}
    </div>`;

  const favNote = selDevs[0]
    ? `last known values · SN ${selDevs[0].sn} · from workspace db${s.favorites.lastDb ? ' (' + s.favorites.lastDb + ')' : ''}`
    : 'select a device to restore last known values (matched via 0x1018:04 serial number)';

  // The object area shows one of two things: the numeric table, or the
  // panel a plugin describes for this device. The switch only appears
  // where there is something to switch to — a chip that can never do
  // anything is worse than no chip.
  const panel = s.objects.panel;
  const view = panel ? 'panel' : 'table';
  const viewChip = ([key, label]) => {
    const on = view === key;
    const dead = key === 'panel' && !s.objects.hasPanel;
    return html`
      <span class=${on || dead ? '' : 'hv'} onClick=${() => !dead && send('obj_view', { view: key })}
        title=${dead ? 'no panel describes this device — panels come from a plugin (docs/panel-format.md)' : ''}
        style="flex:1;text-align:center;padding:4px 0;border-radius:5px;cursor:${dead ? 'default' : 'pointer'};font:600 11px 'IBM Plex Sans';border:1px solid ${on ? 'var(--acc-bd)' : 'var(--inp)'};background:${on ? 'var(--acc-soft)' : 'transparent'};color:${dead ? 'var(--faint)' : on ? 'var(--acc)' : 'var(--mid)'}">${label}</span>`;
  };
  // Shown whenever a device is: a switch that only appears once something
  // matches is a feature nobody can find, and "no panel for this device"
  // then looks exactly like "the update did not install".
  const viewSwitch = selDevs.length > 0 && html`
    <div style="display:flex;gap:4px;padding-bottom:6px;margin-bottom:2px;border-bottom:1px solid var(--bd2)">
      ${[['table', 'Table'], ['panel', 'Panel']].map(viewChip)}
    </div>`;

  const panelArea = panel && [
    html`
      <div style="display:flex;align-items:center;gap:10px;padding:7px 14px;border-bottom:1px solid var(--bd);background:var(--panel)">
        <span style="font:600 10.5px 'IBM Plex Sans';color:var(--dim);text-transform:uppercase;letter-spacing:.05em">${panel.name}</span>
        <span style="font:10px ${MONO};color:var(--faint)">values are read on request — nothing here polls the device</span>
        <span style="margin-left:auto;font:10px ${MONO};color:var(--faint)">node ${mirrorNode}</span>
        <span class="hv-b" onClick=${() => !panel.busy && send('panel_read', {})}
          title="read every value in every open box"
          style="${btn.acc}font-size:10.5px;padding:3px 10px;border-radius:5px;cursor:${panel.busy ? 'default' : 'pointer'};opacity:${panel.busy ? 0.5 : 1}">${panel.busy ? '⟳ reading…' : '⟳ Read all open'}</span>
      </div>`,
    html`
      ${''/* Columns, not a grid. A grid puts the boxes in rows and makes
             every row as tall as the tallest box in it, so one long box
             leaves a hole beside it the same height — which on a wide
             screen is most of the screen. Columns have no rows to align:
             each box starts where the one above it ended. */}
      <div style="flex:1;min-height:0;overflow:auto;padding:12px 14px">
        <div style="columns:${PANEL_COL}px;column-gap:12px">
          ${''/* the reserved Write column counts the parts too: a button
                inside one is a column every other row in every other box
                has to leave room for, the same as any row's */}
          ${panel.groups.map((g) => html`<${PanelBox} g=${g} busy=${panel.busy}
            anyWrite=${panel.groups.some((x) => everyRow(x).some((f) => f.rw))} />`)}
        </div>
      </div>`,
  ];

  return html`
  <div style="flex:1;display:flex;min-height:0">
    <div style="width:200px;flex:none;border-right:1px solid var(--bd);background:var(--panel);display:flex;flex-direction:column;padding:12px 10px;gap:4px">
      ${viewSwitch}
      ${view === 'panel' && panel.groups.map((g) => html`
        <div class="hv" onClick=${() => send('panel_fold', { group: g.title })}
          title=${g.open ? 'fold this box away' : 'unfold this box'}
          style="display:flex;align-items:center;gap:7px;padding:7px 10px;border-radius:6px;cursor:pointer;font-size:12px;color:${g.open ? 'var(--tx)' : 'var(--faint)'}">
          <span style="color:var(--faint);font-size:10px">${g.open ? '▾' : '▸'}</span>
          <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${g.title}</span>
          <span style="font:10px ${MONO};color:var(--faint)">${everyRow(g).length}</span>
        </div>`)}
      ${view !== 'panel' && !s.objects.groups.length && html`
        <div style="font-size:11px;color:var(--faint);line-height:1.5;padding:4px">${s.objects.hint}</div>`}
      ${view !== 'panel' && s.objects.groups.map((g) => {
        const on = groupKey === g.key;
        return html`
        <div class=${on ? '' : 'hv'} onClick=${() => setUi({ ...ui, objGroup: g.key })}
          style="padding:8px 10px;border-radius:6px;cursor:pointer;background:${on ? 'var(--acc-soft)' : 'transparent'}">
          <div style="display:flex;justify-content:space-between;font-weight:600;font-size:12px;color:${on ? 'var(--acc)' : 'var(--tx)'}">${g.label}<span style="color:var(--faint);font-weight:400">${g.count}</span></div>
          <div style="font:10px ${MONO};color:var(--faint);margin-top:1px">${g.range}</div>
        </div>`;
      })}
    </div>

    <div style="flex:1;min-width:0;display:flex;flex-direction:column;background:var(--panel2)">
      ${view === 'panel' ? panelArea : html`
      <div style="display:grid;grid-template-columns:${cols};padding:7px 0 7px 14px;border-bottom:1px solid var(--bd);font:600 10.5px 'IBM Plex Sans';color:var(--dim);text-transform:uppercase;letter-spacing:.05em;background:var(--panel)">
        <span>Index</span><span>Sub</span><span>Name</span><span>Type</span><span>Acc</span>
        <span style="display:flex;align-items:center;gap:6px">Value
          ${baseChip}
        </span><span></span>
      </div>
      <div style="flex:1;min-height:0;overflow:auto">
        ${!s.objects.groups.length && html`
          <div style="padding:26px 18px;text-align:center;font-size:12px;color:var(--faint)">${s.objects.hint}</div>`}
        ${(s.objects.catalog[groupKey] || []).map(([idx, sub, name, type, acc, val, min, max]) => {
          const key = idx + ':' + sub;
          const cur = vals[key];
          const shown = shownValue(key, cur ?? val);
          const sym = (fmt[key] || {}).sym;
          const oor = !!(fmt[key] || {}).oor;
          const rangeHint = (min != null || max != null) ? ` (EDS range ${min ?? '−∞'}…${max ?? '∞'})` : '';
          return html`
          <div style="display:grid;grid-template-columns:${cols};align-items:center;padding:5px 0 5px 14px;border-bottom:1px solid var(--bd2)">
            <span style="font:11.5px ${MONO};color:var(--acc)">${idx}</span>
            <span style="font:11.5px ${MONO};color:var(--faint)">${sub}</span>
            <span style="color:var(--tx);min-width:0;overflow-wrap:anywhere;padding-right:8px">${name}</span>
            <span style="font:10.5px ${MONO};color:var(--faint)">${type}</span>
            <span style="font:10.5px ${MONO};color:${acc === 'ro' ? 'var(--faint)' : acc === 'wo' ? 'var(--amb)' : 'var(--grn)'}">${acc}</span>
            ${acc !== 'ro' ? html`
              <span style="display:flex;align-items:center;gap:6px;min-width:0;padding-right:10px">
                <${SyncInput} value=${shown} title=${valueTitle(key, shown) + numberHint + rangeHint}
                  onCommit=${(v) => send('obj_set', { idx, sub, val: v })}
                  style="border:1px solid ${oor ? 'var(--amb)' : 'var(--inp)'};background:var(--panel);color:${cur ? 'var(--acc)' : 'var(--tx)'};${defaultStyle(key)}border-radius:5px;padding:3px 7px;font:11.5px ${MONO};width:82px;outline:none;flex:none" />
                ${sym && html`<span title=${valueTitle(key, shown)} style="font-size:10.5px;color:var(--dim);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${sym}</span>`}
              </span>`
            : html`
              <span title=${valueTitle(key, shown) + rangeHint} style="font:11.5px ${MONO};font-weight:${oor ? 600 : 400};color:${oor ? 'var(--amb)' : (cur ? 'var(--acc)' : 'var(--tx)')};${defaultStyle(key)}padding-right:10px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${shown}${sym ? html`<span style="color:var(--dim);font-family:'IBM Plex Sans';font-size:10.5px"> ${sym}</span>` : ''}</span>`}
            <span style="display:flex;gap:5px;align-items:center;padding-right:12px">
              <span onClick=${() => send('fav_toggle', { idx, sub })} title="favorite"
                style="cursor:pointer;color:${favKeys.has(key) ? 'var(--amb, #d97706)' : 'var(--faint)'};${ROW_ICON}">${favKeys.has(key) ? '★' : '☆'}</span>
              ${plotIcon(idx, sub)}
              ${acc !== 'wo' && html`<span class="hv-b" onClick=${() => send('obj_read', { idx, sub })} style="${btn.acc}font-size:10.5px;padding:2px 9px;border-radius:4px;cursor:pointer">Read</span>`}
              ${acc !== 'ro' && html`<span class="hv" onClick=${() => send('obj_write', { idx, sub })} style="${btn.ghost}font-size:10.5px;padding:2px 9px;border-radius:4px;cursor:pointer">Write</span>`}
            </span>
          </div>`;
        })}
      </div>`}
      ${''/* the RAW box belongs to both views: it is the same page's
             free-hand end, and a panel that hid it would send someone
             back to the table for one SDO */}
      <div style="flex:none;border-top:1px solid var(--bd);background:var(--panel);padding:8px 14px 10px;display:flex;flex-direction:column;gap:6px">
        <div style="display:flex;align-items:center;gap:8px">
          <span style="font-weight:600;font-size:11px;color:var(--dim)">RAW SDO · PDO · NMT</span>
          <span style="font:10px ${MONO};color:var(--faint)">autosaved · restored on next start</span>
          <span style="margin-left:auto;font:10.5px ${MONO};color:${selDevs[0] ? 'var(--faint)' : 'var(--amb)'}" title="used when a row's NODE field is empty">${selDevs[0] ? `default target: node ${mirrorNode}` : 'no target — tick a device or fill NODE'}</span>
          <span class="hv" onClick=${() => send('raw_remove')} style="width:20px;height:20px;display:grid;place-items:center;border:1px solid var(--inp);border-radius:4px;color:var(--mid);cursor:pointer;font-weight:700">−</span>
          <span style="font:600 11px ${MONO};color:var(--mid)">${raw.length}</span>
          <span class="hv" onClick=${() => send('raw_add')} style="width:20px;height:20px;display:grid;place-items:center;border:1px solid var(--inp);border-radius:4px;color:var(--mid);cursor:pointer;font-weight:700">+</span>
        </div>
        ${raw.map((r, ri) => {
          const type = r.type || 'sdo';
          // a filled NODE beats the header's default target, so the field says so —
          // except on an NMT row, where empty means all nodes and its title says that
          const own = String(r.node || '').trim();
          const selStyle = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:4px 5px;font:11px ${MONO};outline:none`;
          const rawSel = (field, value, options, width) => html`
            <${OptionSelect} value=${value} options=${options} style=${`${selStyle};width:${width}px`}
              onPick=${(v) => send('raw_update', { row: ri, field, value: v })} />`;
          const sendBtn = html`<span class="hv-b" onClick=${() => send('raw_send', { row: ri })} style="${btn.acc}font-size:11px;padding:5px 12px;border-radius:5px;cursor:pointer">Send</span>`;
          return html`
          <div style="display:flex;align-items:center;gap:8px">
            ${rawSel('type', type, [['sdo', 'SDO'], ['pdo', 'PDO'], ['nmt', 'NMT']], 58)}
            <${SyncInput} value=${r.node || ''}
              title=${own && type !== 'nmt'
                ? `this row goes to node ${own}, whichever device is ticked — empty the field to follow the selected device`
                : `node-id for this row — empty = selected device${type === 'nmt' ? ', 0/empty = all nodes' : ''}`}
              placeholder=${type === 'nmt' ? 'all' : mirrorNode}
              onCommit=${(v) => send('raw_update', { row: ri, field: 'node', value: v })}
              style="border:1px solid ${own ? 'var(--acc)' : 'var(--inp)'};background:var(--panel);color:${own ? 'var(--acc)' : 'var(--tx)'};border-radius:5px;padding:5px 8px;font:11.5px ${MONO};width:36px;outline:none;text-align:center" />
            ${type === 'sdo' && html`
              ${rawInp(r, ri, 'i', 64)}${rawInp(r, ri, 's', 34)}${rawInp(r, ri, 'l', 28)}${rawInp(r, ri, 'v', 110)}
              <span class="hv-b" onClick=${() => send('raw_read', { row: ri })} style="${btn.acc}font-size:11px;padding:5px 12px;border-radius:5px;cursor:pointer">Read</span>
              <span class="hv" onClick=${() => send('raw_write', { row: ri })} style="${btn.ghost}font-size:11px;padding:5px 12px;border-radius:5px;cursor:pointer">Write</span>`}
            ${type === 'pdo' && html`
              ${rawSel('pdo', r.pdo || 'RxPDO1',
                ['RxPDO1', 'RxPDO2', 'RxPDO3', 'RxPDO4', 'TxPDO1', 'TxPDO2', 'TxPDO3', 'TxPDO4'].map((x) => [x, x]), 86)}
              <${SyncInput} value=${r.data || ''} placeholder="data bytes, e.g. 01 A0 00 FF" title="up to 8 hex bytes"
                onCommit=${(v) => send('raw_update', { row: ri, field: 'data', value: v })}
                style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:5px 8px;font:11.5px ${MONO};width:246px;outline:none" />
              ${sendBtn}
              <${SyncInput} value=${r.cyc || '100'} title="cycle time in ms for cyclic sending (⟳)"
                onCommit=${(v) => send('raw_update', { row: ri, field: 'cyc', value: v })}
                style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:5px 6px;font:11.5px ${MONO};width:42px;outline:none;text-align:right" />
              <span style="font:10px ${MONO};color:var(--faint)">ms</span>
              <span class="hv" onClick=${() => send('raw_cycle', { row: ri })}
                title="send this frame cyclically — e.g. to feed a device's RPDO like the machine's PLC would"
                style="white-space:nowrap;border:1px solid ${r.run ? 'var(--acc)' : 'var(--inp)'};background:${r.run ? 'var(--acc-soft)' : 'transparent'};color:${r.run ? 'var(--acc)' : 'var(--mid)'};font:600 11px ${MONO};padding:5px 10px;border-radius:5px;cursor:pointer">${r.run ? '⟳ on' : '⟳ off'}</span>`}
            ${type === 'nmt' && html`
              ${rawSel('cmd', r.cmd || 'start',
                [['start', 'Start (Operational)'], ['preop', 'Pre-Operational'], ['stop', 'Stop'],
                 ['reset', 'Reset node'], ['resetcomm', 'Reset communication']], 176)}
              ${sendBtn}`}
          </div>`;
        })}
      </div>
    </div>

    ${''/* Favorites are the table's companion — a shortlist pulled out of a
           long list. The panel is already a shortlist somebody wrote down,
           and on this page width is what the boxes are short of. */}
    ${view !== 'panel' && html`
    <div class="vdrag" onMouseDown=${dragFav} title="drag to resize the favorites panel"
      style="flex:none;width:5px;cursor:col-resize;background:var(--bd)"></div>`}
    ${view !== 'panel' && html`
    <div style="width:${favW}px;flex:none;background:var(--panel);overflow:auto;padding:14px 14px;display:flex;flex-direction:column;gap:12px">
      <div style="display:flex;justify-content:space-between;align-items:baseline"><span style="font-weight:600;font-size:13px">Favorites</span><span style="font-size:10px;color:var(--faint)">auto-saved in the workspace</span></div>
      <div style="font:10px ${MONO};color:var(--faint);line-height:1.5">${favNote}</div>
      ${favPanel}
      <span class="hv-b" onClick=${() => send('fav_read_all')} style="text-align:center;${btn.acc}font-size:11.5px;padding:7px 0;border-radius:6px;cursor:pointer">⟳ Read all favorites</span>
    </div>`}
  </div>`;
}

// ------------------------------------------------------------------ tests --
// A catalog filter, offering only what the folder actually contains — a
// dropdown listing grades or variants no case has is a filter that can
// only ever empty the list.
//: What the Result filter offers, all of it out of the results folder —
//: the only thing that remembers a run at all. "run" is the last run that
//: finished, whenever that was; the rest are spans of days.
//: [value, label] for the Result chip. The value is the window the
//: server is asked for — "run" or a number of days — with a leading "!"
//: for the other side of the answer: "!30" is every case *without* a run
//: in the last 30 days, the ones that are due. Same request either way;
//: which side of it a row falls on is decided where the list is built.
const RESULT_WINDOWS = [['run', 'failed · last run'], ['1', 'failed · 1 d'],
                        ['7', 'failed · 7 d'], ['30', 'failed · 30 d'],
                        ['!30', 'not run · 30 d']];
const resultWindow = (v) => (v || '').replace(/^!/, '');
const notRunMode = (v) => (v || '').startsWith('!');

//: FAIL and ERROR are both red; SKIP is not. A case nobody ran is not a
//: case that went wrong, and selecting it to "run the failures" would put
//: it back for no reason.
const RED = new Set(['FAIL', 'ERROR']);

function FilterChip({ label, value, options, empty, onPick }) {
  const active = !!value;
  return html`
    <span style="display:flex;align-items:center;gap:5px;border:1px solid ${active ? 'var(--acc)' : 'var(--inp)'};background:${active ? 'var(--acc-soft)' : 'transparent'};border-radius:6px;padding:4px 8px;color:${active ? 'var(--acc)' : 'var(--mid)'}">
      <span style="font-size:12px">${label}:</span>
      <${OptionSelect} value=${value} onPick=${onPick}
        disabled=${!options.length}
        title=${options.length ? '' : `no case in this folder declares a ${label.toLowerCase()}`}
        style=${`background:transparent;color:inherit;border:0;font:600 12px 'IBM Plex Sans';outline:none;cursor:${options.length ? 'pointer' : 'default'}`}
        ${''/* a plain string is its own label, which is what a list of
              variants or categories is; a [value, label] pair is for the
              ones whose label says more than the value does */}
        options=${[['', empty], ...options.map((o) => (Array.isArray(o) ? o : [o, o]))]} />
    </span>`;
}

function TestsPage({ s, ui, setUi }) {
  const t = s.tests;
  const resDir = (s.paths || {}).res || '';
  const filter = (ui.testFilter || '').toLowerCase();
  // "" means no restriction for both dropdowns. A case with no variants
  // declared runs on every variant, so it stays visible under any choice —
  // hiding it would suggest it does not apply, which is the opposite.
  // Red in the window the chip names — every one of them out of the
  // results folder, "last run" included, and only once that is the window
  // actually loaded: otherwise the list would show one tick of the
  // previous window's answer, which is a wrong list rather than a slow
  // one. "last run" used to read this session's verdicts instead, which
  // are cleared when a run starts: pressing Start emptied the list and
  // let the rows back in one at a time as they failed again.
  const history = t.history || {};
  const wanted = resultWindow(ui.resultFilter);
  const due = notRunMode(ui.resultFilter);
  const loaded = String(history.window || '');
  const current = !!wanted && loaded === wanted;
  const verdicts = current ? (history.verdicts || {}) : {};
  // The other side of the same answer: the cases the window has no run
  // of. Out of `ran`, not out of `verdicts` — the newest verdict of a
  // case may be a SKIP over a PASS earlier in the window, and a case that
  // was only ever skipped has not run at all. Nothing loaded means
  // nothing shown, as for the red ones: every row "due" for one tick is
  // a wrong list, not a slow one.
  const ran = new Set(current ? (history.ran || []) : []);
  // The window the chip names has to be the window that is loaded, and
  // picking it was the only thing that ever asked for it. A chip left on
  // "failed · 1 d" while the server restarted came back to an empty list,
  // which reads as "nothing failed" and took a detour through another
  // window to correct. So the window is asked for whenever it is not the
  // one loaded — the pick included, which is now the same path as every
  // other way of getting here.
  const asked = useRef({ want: '', at: 0 });
  useEffect(() => {
    if (!wanted || loaded === wanted) return undefined;
    // …but not twice in a breath: a server that cannot read the folder
    // answers nothing, and two browsers on different windows overwrite
    // each other's, so asking again waits out a pause. Waits, rather
    // than skips — a request dropped here is one nothing would send
    // again, and that is the empty list this whole effect is about.
    const wait = asked.current.want === wanted
      ? Math.max(0, 5000 - (Date.now() - asked.current.at)) : 0;
    const timer = setTimeout(() => {
      asked.current = { want: wanted, at: Date.now() };
      send('tests_history', { window: wanted });
    }, wait);
    return () => clearTimeout(timer);
  }, [wanted, loaded]);
  // a family's cases are listed for that family's devices: with a device of
  // another one selected they are not what anybody is about to run. Cases of
  // no family, and every case while nothing is selected, are always there.
  const shown = t.catalog
    .filter((r) => !t.families || !r[10] || t.families.includes(r[10]))
    .filter(([id]) => !ui.resultFilter || (due ? current && !ran.has(id) : RED.has(verdicts[id])))
    .filter(([, , tools]) => t.toolFilter || tools === '—')
    .filter(([, , , , , grade]) => !ui.gradeFilter || grade === ui.gradeFilter)
    .filter(([, , , , , , variants]) => !ui.variantFilter || !variants.length
      || variants.includes(ui.variantFilter))
    .filter(([id, name]) => !filter || id.includes(filter) || name.toLowerCase().includes(filter));
  const selIds = shown.map((x) => x[0]).filter((id) => t.sel.includes(id));
  // a run needs a DUT only where a selected case asks for the one picked
  // in the Devices box; a case that names its device by code brings its
  // own, and one without a device (dut: none) or the demo catalog needs
  // none at all. Same rule the server
  // refuses on, so the button stops promising a run that cannot start.
  const selDevs = s.devices.filter((d) => d.sel);
  const dutMissing = !selDevs.length
    && shown.some((r) => t.sel.includes(r[0]) && r[9]);
  const runningId = t.running ? t.runOrder[t.runIdx] : null;
  const total = t.runOrder.length;
  const runLog = t.runOrder
    .slice(0, t.runIdx + (t.running ? 0 : 1))
    .filter((id) => t.results[id])
    .slice(-4)
    .map((id) => ({
      line: `${id} ${t.results[id]} · ${(t.catalog.find((x) => x[0] === id) || [])[3]}`,
      fg: t.results[id] === 'FAIL' || t.results[id] === 'ERROR' ? 'var(--red)' : 'var(--dim)',
    }));
  if (t.running && runningId) runLog.push({ line: runningId + ' running…', fg: 'var(--acc)' });
  const anyFail = Object.values(t.results).includes('FAIL');
  // runIdx counts cases *finished*, so during the first case it is 0 —
  // "0 / 4" next to "Running 0010" reads as if nothing had started. While
  // a run is on, the counter names the case being worked on instead. The
  // bar folds in that case's own step progress: a case with a hundred
  // steps otherwise leaves the bar parked for minutes, which is what a
  // stuck run looks like.
  const runAt = Math.min(t.running ? t.runIdx + 1 : t.runIdx, total);
  const within = t.running && t.runProg && t.runProg.of > 0
    ? Math.min(1, t.runProg.step / t.runProg.of) : 0;
  const runFrac = total ? Math.min(1, (t.runIdx + within) / total) : 0;
  // every column is capped and clipped: a broken file's "id" is its whole
  // filename, which used to run straight through the next two columns
  const cols = '34px 72px minmax(160px,1fr) 110px 90px 76px 28px';
  const cell = 'min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
  const repInp = (which, value) => html`
    <${SyncInput} value=${String(value)} onCommit=${(v) => send('set_repeat', { which, n: parseInt(v, 10) || 1 })}
      style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:6px;padding:4px 8px;font:12px ${MONO};text-align:right;outline:none" />`;

  return html`
  <div style="flex:none;background:var(--panel);border-bottom:1px solid var(--bd);display:flex;align-items:center;gap:8px;padding:9px 18px">
    <${FilterChip} label="Variant" value=${ui.variantFilter || ''} options=${t.variants || []}
      empty="all" onPick=${(v) => setUi({ ...ui, variantFilter: v })} />
    <${FilterChip} label="Category" value=${ui.gradeFilter || ''} options=${t.grades || []}
      empty="all" onPick=${(v) => setUi({ ...ui, gradeFilter: v })} />
    ${''/* Which cases are red, over a window. A filter rather than a
          third verb beside all/none: this toolbar already means "narrow
          it down, then select what is left", so `all` after this one is
          the selection — and it shows what it is about to select before
          anything is selected. It also composes with Variant and
          Category, which a verb would have had to decide for itself.
          A window on the chip asks the server for it: the results folder
          is the only thing that remembers past runs, and reading it in
          every snapshot to serve a filter nobody has turned on would be
          the whole folder, every tick. */}
    <${FilterChip} label="Result" value=${ui.resultFilter || ''} options=${RESULT_WINDOWS}
      empty="all" onPick=${(v) => setUi({ ...ui, resultFilter: v })} />
    <span onClick=${() => send('tool_filter_toggle')}
      style="border:1px solid ${t.toolFilter ? 'var(--acc)' : 'var(--inp)'};background:${t.toolFilter ? 'var(--acc-soft)' : 'transparent'};border-radius:6px;padding:5px 9px;color:${t.toolFilter ? 'var(--acc)' : 'var(--mid)'};font-weight:600;cursor:pointer">Tool: PSU ${t.toolFilter ? '✓' : '✕'}</span>
    <input placeholder="⌕ Filter test cases…" value=${ui.testFilter || ''} onInput=${(e) => setUi({ ...ui, testFilter: e.target.value })}
      style="border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:6px;padding:5px 10px;width:170px;outline:none;font:12px 'IBM Plex Sans'" />
    <span style="width:10px"></span>
    <span onClick=${() => send('tests_all', { ids: shown.map((r) => r[0]) })} style="font-size:11px;color:var(--acc);font-weight:600;cursor:pointer">all</span>
    <span onClick=${() => send('tests_none')} style="font-size:11px;color:var(--acc);font-weight:600;cursor:pointer">none</span>
    <span style="flex:1"></span>
    <span onClick=${() => send('tc_rescan')} title="Re-read the TestCases folder — after editing a YAML, without restarting"
      style="font-size:11px;color:var(--acc);font-weight:600;cursor:pointer;margin-right:12px">↻ reload</span>
    <span style="font:10.5px ${MONO};color:var(--faint)">${shown.length} of ${t.catalog.length}</span>
  </div>
  <div style="flex:1;display:flex;min-height:0">
    <div style="flex:1;min-width:0;display:flex;flex-direction:column">
      <div style="display:grid;grid-template-columns:${cols};padding:7px 0;border-bottom:1px solid var(--bd);font:600 10.5px 'IBM Plex Sans';color:var(--dim);text-transform:uppercase;letter-spacing:.05em;background:var(--panel2)">
        <span></span><span>ID</span><span>Test case</span><span>Tools</span><span>Result</span><span style="text-align:right">Ø time</span><span></span>
      </div>
      <div style="flex:1;min-height:0;overflow:auto">
        ${!t.catalog.length && t.loading && html`
          <div style="padding:30px 24px;text-align:center;color:var(--faint);font-size:12px;line-height:1.8">
            <div style="font-weight:600;color:var(--mid)">Reading the test cases…</div>
          </div>`}
        ${!t.catalog.length && !t.loading && html`
          <div style="padding:30px 24px;text-align:center;color:var(--faint);font-size:12px;line-height:1.8">
            <div style="font-weight:600;color:var(--mid)">No test cases found</div>
            <div>TestCases folder: <span style="font-family:${MONO}">${s.paths.tc}</span></div>
            <div>Test cases are YAML files (<span style="font-family:${MONO}">${'TC<id>_<name>.yaml'}</span>) —
              format spec: <span style="font-family:${MONO}">docs/ablaeufe/testfall-format.md</span> ·
              ready-to-copy examples: <span style="font-family:${MONO}">examples/testcases/</span></div>
          </div>`}
        ${shown.map(([id, name, tools, time, err, , , file, errMsg]) => {
          const sel = t.sel.includes(id);
          const res = t.results[id] || t.lastRes[id] || '—';
          const isRun = id === runningId;
          return html`
          <div class=${err ? '' : 'hv'} onClick=${err ? null : () => send('test_toggle', { id })}
            style="display:grid;grid-template-columns:${cols};align-items:center;padding:6px 0;border-bottom:1px solid var(--bd2);background:${isRun ? 'var(--acc-soft)' : sel ? 'var(--sel)' : 'transparent'};cursor:${err ? 'default' : 'pointer'};opacity:${err ? '.8' : '1'}">
            <span style="display:grid;place-items:center">${err ? html`<span style="color:var(--red);font-weight:700">!</span>` : Cb(sel)}</span>
            <span style="${cell};font:11.5px ${MONO};color:${err ? 'var(--red)' : 'var(--acc)'}" title=${id}>${err ? '—' : id}</span>
            ${err
              ? html`<span style="min-width:0;color:var(--red)" title=${`${file}\n${errMsg}`}>
                  <div style="font:11px ${MONO};overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${file}</div>
                  <div style="font-size:11px;opacity:.85;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${errMsg || 'schema error'}</div>
                </span>`
              : html`<span style="${cell};color:var(--tx)" title=${name}>${name}</span>`}
            <span style="${cell};font:10.5px ${MONO};color:var(--faint)">${err ? '' : tools}</span>
            <span style="${cell};font-weight:600;font-size:11px;color:${isRun ? 'var(--acc)' : res === 'PASS' ? 'var(--grn)' : res === 'FAIL' || res === 'ERROR' ? 'var(--red)' : 'var(--faint)'}">${err ? '' : isRun ? 'RUN…' : res}</span>
            <span style="${cell};text-align:right;font:11px ${MONO};color:var(--faint)">${err ? '' : time}</span>
            <span class="hv-white" title="Open in the system's editor"
              onClick=${(e) => { e.stopPropagation(); send('tc_open', { id }); }}
              style="text-align:center;color:var(--faint);cursor:pointer;font-size:12px">✎</span>
          </div>`;
        })}
      </div>
      <div style="flex:none;padding:8px 18px;border-top:1px solid var(--bd);background:var(--panel2);display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:11.5px;color:var(--dim)">
        <span><b style="color:var(--tx)">${shown.length}</b> shown</span><span><b style="color:var(--tx)">${selIds.length}</b> selected</span>
        <span onClick=${() => ask({
            title: 'Save suite', input: t.activeSuite || '', placeholder: 'suite name', ok: 'Save',
            // the whole selection is saved, filtered out or not — which the
            // footer's "selected" count, being the shown ones, does not say
            text: `The ${t.sel.length} selected test case(s)${t.sel.length > selIds.length
              ? ` — ${t.sel.length - selIds.length} of them hidden by the filters —` : ''} and the run configuration, under one name.`,
            note: 'a suite of the same name is replaced',
          }).then((name) => { if (name) send('suite_save', { name }); })}
          style="margin-left:auto;color:var(--acc);font-weight:600;cursor:pointer">save suite</span>
        ${t.suites.map((name) => {
          const on = t.activeSuite === name;
          return html`<span onClick=${() => send('suite_load', { name })}
            style="border:1px solid ${on ? 'var(--acc)' : 'var(--inp)'};background:${on ? 'var(--acc-soft)' : 'transparent'};color:${on ? 'var(--acc)' : 'var(--mid)'};font:600 10.5px 'IBM Plex Sans';padding:2px 9px;border-radius:9px;cursor:pointer">${name}${on ? html`<b onClick=${(e) => { e.stopPropagation(); send('suite_delete', { name }); }} style="margin-left:5px;cursor:pointer">✕</b>` : ''}</span>`;
        })}
        ${!t.suites.length && html`<span style="color:var(--faint)">no suites saved</span>`}
      </div>
    </div>
    <div style="width:300px;flex:none;border-left:1px solid var(--bd);background:var(--panel);display:flex;flex-direction:column;padding:14px 16px;gap:12px;overflow:auto">
      <div style="font-weight:600;font-size:13px">Run configuration</div>
      <div style="display:grid;grid-template-columns:1fr 64px;gap:8px;align-items:center;font-size:12px;color:var(--mid)">
        <span>Repeat test case</span>${repInp('case', t.repeatCase)}
        <span>Repeat run</span>${repInp('run', t.repeatRun)}
      </div>
      <label onClick=${() => send('stop_err_toggle')} style="display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mid);cursor:pointer">${Cb(t.stopOnErr)}Stop on error</label>
      <div style="display:flex;gap:8px">
        <span class="hv-b" onClick=${() => send('run_start', { ids: shown.map((r) => r[0]) })}
          style="flex:1;text-align:center;background:${t.running || !selIds.length || dutMissing ? 'var(--faint)' : 'var(--grn)'};color:#fff;font-weight:600;padding:8px 0;border-radius:7px;cursor:pointer">${t.running ? 'Running…' : `▶ Start ${selIds.length} tests`}</span>
        <span class="hv" onClick=${() => send('run_stop')} style="border:1px solid var(--inp);color:${t.running ? 'var(--red)' : 'var(--faint)'};font-weight:600;padding:8px 12px;border-radius:7px;cursor:pointer">■</span>
      </div>
      ${t.manual && html`<${OperatorPrompt} p=${t.manual} />`}
      <div style="border:1px solid var(--bd);border-radius:8px;padding:10px 12px;background:var(--panel2)">
        <div style="display:flex;justify-content:space-between;font-size:11.5px;color:var(--mid);margin-bottom:6px">
          <span>${t.running ? 'Running ' + runningId : total ? 'Idle — last run' : 'Idle'}</span>
          <span>${total ? runAt + ' / ' + total : '—'}</span>
        </div>
        <div style="height:6px;border-radius:3px;background:var(--bd);overflow:hidden"><span style="display:block;width:${Math.round(100 * runFrac)}%;height:100%;background:${anyFail ? 'var(--red)' : 'var(--acc)'};transition:width .4s"></span></div>
        <!-- Every line in here has a height that does not depend on what it
             says, because this box sits above the report list and anything
             it does to its own height, it does to the whole column.
             The step line changes several times a second and its text is a
             case's own prose — one step wraps to two lines, the next does
             not, and the box grew and shrank in time with the run. So it is
             two lines tall whatever it says: room for the long ones,
             reserved for the short ones. The case lines above it are single
             lines with an ellipsis for the same reason. Both keep the whole
             text in the title attribute, which is where it is readable
             anyway — this is a 10.5px column, not somewhere to read a
             sentence. -->
        <div style="margin-top:8px;font:10.5px ${MONO};color:var(--dim);line-height:1.7;min-height:56px">
          ${(runLog.length ? runLog : [{ line: 'no run yet — select tests and press Start', fg: 'var(--faint)' }]).map((r) => html`
            <div title=${r.line} style="color:${r.fg};${cell}">${r.line}</div>`)}
          ${t.runProg && (() => {
            const line = `TEST ${t.runProg.tid} step ${t.runProg.step}/${t.runProg.of}  ${t.runProg.text}`;
            return html`<div title=${line}
              style="color:var(--acc);height:3.4em;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden">${line}</div>`;
          })()}
        </div>
      </div>
      <div style="font-weight:600;font-size:13px;margin-top:2px">Recent reports</div>
      <div style="display:flex;flex-direction:column;gap:6px;font-size:11.5px">
        ${t.reports.map((rp) => html`
          <span style="display:flex;justify-content:space-between;color:var(--mid)">${rp.file ? html`<${ReportLink} name=${rp.file} dir=${resDir} />` : html`<span>${rp.name}</span>`}<span style="color:${rp.ok ? 'var(--grn)' : 'var(--red)'};font-weight:600">${rp.score}</span></span>`)}
      </div>
      <${ResultsPath} dir=${resDir} />
      <${OverviewBox} ov=${t.overview} dir=${resDir} />
    </div>
  </div>`;
}

// The run is stopped, waiting for the person at the bench. Four shapes,
// one box: confirm ("done / abort"), ask ("yes / no / cancel" — where no
// is a verdict about the device, not an aborted run), adjust, which
// reads an object, lets it be corrected, and writes it back, and wait,
// which has no OK: it goes by itself when the device answers.
const promptBtn = 'font-weight:600;padding:6px 12px;border-radius:6px;cursor:pointer;text-align:center';

function OperatorPrompt({ p, what }) {
  const [val, setVal] = useState(p.value ?? '');
  const kind = p.kind || 'confirm';
  const key = `${p.tid}:${p.index || ''}:${p.sub || ''}:${p.text || ''}`;
  useEffect(() => setVal(p.value ?? ''), [key]);
  return html`
  <div style="border:1px solid var(--acc-bd);border-radius:8px;padding:10px 12px;background:var(--acc-soft)">
    <div style="font-size:10.5px;color:var(--acc);font-weight:700;letter-spacing:.05em;margin-bottom:4px">
      ${kind === 'ask' ? 'QUESTION' : kind === 'adjust' ? 'ADJUST' : 'OPERATOR ACTION'} · ${what || `TEST ${p.tid}`}
    </div>
    ${p.title && html`<div style="font-size:12.5px;color:var(--tx);font-weight:600">${p.title}</div>`}
    <div style="font-size:12.5px;color:var(--tx);margin-bottom:8px">${p.text}</div>
    ${kind === 'adjust' && html`
      <div style="display:flex;gap:8px;align-items:center">
        <span style="font:11px ${MONO};color:var(--dim);flex:none">${p.index}:${p.sub}</span>
        <input value=${val} onInput=${(e) => setVal(e.target.value)}
          style="flex:1;min-width:0;background:var(--bg);color:var(--tx);border:1px solid var(--inp);border-radius:6px;font:12px ${MONO};padding:4px 8px" />
      </div>
      <div style="font-size:10.5px;color:var(--faint);margin:3px 0 8px 0">0x… is hex, anything else decimal</div>`}
    <div style="display:flex;gap:8px">
      ${kind === 'confirm' && html`
        <span class="hv-b" onClick=${() => send('manual_confirm')} style="flex:1;${promptBtn};background:var(--grn);color:#fff">Done ✓</span>
        <span class="hv" onClick=${() => send('manual_abort')} style="${promptBtn};border:1px solid var(--inp);color:var(--red)">Abort</span>`}
      ${kind === 'ask' && html`
        <span class="hv-b" onClick=${() => send('manual_answer', { choice: 'ok' })} style="flex:1;${promptBtn};background:var(--grn);color:#fff">Yes</span>
        <span class="hv-b" onClick=${() => send('manual_answer', { choice: 'no' })} style="flex:1;${promptBtn};background:var(--red);color:#fff">No</span>
        <span class="hv" onClick=${() => send('manual_answer', { choice: 'cancel' })} style="${promptBtn};border:1px solid var(--inp);color:var(--mid)">Cancel</span>`}
      ${kind === 'wait' && html`
        <span style="flex:1;align-self:center;font-size:11px;color:var(--faint)">Closes by itself when the device answers.</span>
        <span class="hv" onClick=${() => send('manual_abort')} style="${promptBtn};border:1px solid var(--inp);color:var(--red)">Abort</span>`}
      ${kind === 'adjust' && html`
        <span class="hv-b" onClick=${() => send('manual_answer', { choice: 'ok', value: val })} style="flex:1;${promptBtn};background:var(--grn);color:#fff">Write ✓</span>
        <span class="hv" onClick=${() => send('manual_answer', { choice: 'cancel' })} style="${promptBtn};border:1px solid var(--inp);color:var(--mid)">Cancel</span>`}
    </div>
  </div>`;
}

// A report file, opened in its own tab. Underlined accent text with a
// pointer cursor and no handler is not "not clickable yet" — it is a
// promise the page does not keep, and the run it names is a file somebody
// wants to read. The server hands the results folder out under one prefix
// so the links inside a summary reach its per-case pages.
//
// The href stays http even though the file is usually on this very disk:
// a browser refuses to follow a file:// link from an http page, so that
// version of "no server needed" would be the dead link all over again —
// and when the bench runs on another machine, a local path is simply the
// wrong answer. The path goes in the tooltip instead, where it costs
// nothing and answers "where is this thing when the bench is off".
// The name opens the report, the ⧉ beside it copies where the file is.
//
// Two controls because no one of them can be both. A browser will not
// follow a link to file:// from a page it was served over http — it
// refuses without a word — so a click has to go through this server, and
// the address bar then says localhost. What somebody wants the path for
// is the other things: pasting it into Explorer, a mail, a ticket. So
// the click reads the report and the ⧉ hands over the path, which also
// works while this page is open on another machine, where nothing local
// could be opened at all.
function ReportLink({ name, dir }) {
  const [done, setDone] = useState(false);
  const path = dir ? joinPath(dir, name) : name;
  return html`
    <span style="display:flex;align-items:center;gap:6px;min-width:0">
      <a href=${'/api/report/' + encodeURIComponent(name)} target="_blank" rel="noopener"
        title=${dir ? `${path}\n\nopens through the bench — a browser will not open a local file from a page it was served. ⧉ copies the path`
                    : 'open ' + name}
        style="color:var(--acc);text-decoration:underline;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${name}</a>
      ${!!dir && html`
        <span class="hv-white" onClick=${() => copyText(path).then(() => {
          setDone(true);
          setTimeout(() => setDone(false), 1400);
        })} title=${`copy ${path}`}
          style="flex:none;font-size:11px;color:var(--faint);cursor:pointer">${done ? '✓' : '⧉'}</span>`}
    </span>`;
}

// Separator taken from the folder itself rather than from the browser:
// the path was configured on the machine running the bench, and that is
// not necessarily this one.
const joinPath = (dir, name) =>
  dir ? dir.replace(/[\\/]+$/, '') + (dir.includes('\\') ? '\\' : '/') + name : name;

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const ta = document.createElement('textarea');   // plain http on a LAN address
  ta.value = text;
  ta.style.cssText = 'position:fixed;opacity:0';
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); } finally { ta.remove(); }
  return Promise.resolve();
}

// Where the reports actually are. A run leaves standalone HTML behind —
// relative links between the pages, one stylesheet beside them — so the
// folder is all anyone needs to read a run back with the bench stopped.
// Clicking copies it, because the next step is pasting it into a file
// manager, not reading it out loud.
function ResultsPath({ dir }) {
  const [done, setDone] = useState(false);
  if (!dir) return null;
  // shortened from the left: the tail is the part that identifies the
  // folder, and a wrapped absolute path costs three lines of a 300px panel
  const short = dir.length > 36 ? '…' + dir.slice(-35) : dir;
  return html`
    <span class="hv-white" onClick=${() => copyText(dir).then(() => {
      setDone(true);
      setTimeout(() => setDone(false), 1400);
    })}
      title=${`${dir}\n\nclick to copy — the reports are ordinary files and open from this folder without the bench running`}
      style="font:10px ${MONO};color:var(--faint);cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">
      ${done ? '✓ path copied' : short}
    </span>`;
}

// Across runs, by hardware variant. Written on request, not after every
// run: it reads the whole results folder, and most runs are one more data
// point in a picture nobody is looking at right now.
function OverviewBox({ ov, dir }) {
  const [days, setDays] = useState(7);
  return html`
    <div style="font-weight:600;font-size:13px;margin-top:6px;display:flex;justify-content:space-between;align-items:baseline">
      Overview by variant
      <span style="display:flex;gap:6px;align-items:baseline;font-weight:400">
        <span style="font-size:10.5px;color:var(--faint)">last</span>
        <${OptionSelect} value=${String(days)} onPick=${(v) => setDays(Number(v))}
          style=${`background:var(--bg);color:var(--tx);border:1px solid var(--bd);border-radius:5px;font:11px ${MONO};padding:1px 3px`}
          options=${[1, 2, 3, 5, 7, 10, 14, 30].map((d) => [String(d), `${d} d`])} />
        <span class="hv" onClick=${() => send('report_overview', { days })}
          style="font-size:10.5px;color:var(--acc);font-weight:600;cursor:pointer">create →</span>
      </span>
    </div>
    <div style="font-size:11.5px;color:var(--mid);display:flex;flex-direction:column;gap:4px">
      ${!ov && html`<span style="color:var(--faint)">not created yet — the file lands beside the reports</span>`}
      ${ov && html`
        <span style="display:flex;justify-content:space-between">
          <${ReportLink} name=${ov.name} dir=${dir} />
          <span style="color:var(--faint);font:10.5px ${MONO}">${ov.runs} run${ov.runs === 1 ? '' : 's'} · ${ov.days} d</span>
        </span>
        ${ov.variants.length === 0 && html`<span style="color:var(--faint)">no runs in that window</span>`}
        ${ov.variants.map((v) => html`
          <span style="display:flex;justify-content:space-between;font:10.5px ${MONO}">
            <span>${v.key}</span>
            <span style="color:var(--faint)">${v.passed}/${v.of} · <span style="color:${v.verdict === 'PASS' ? 'var(--grn)' : v.verdict === 'FAIL' ? 'var(--red)' : 'var(--amb)'};font-weight:600">${v.verdict}</span></span>
          </span>`)}`}
    </div>`;
}

// ------------------------------------------------------------------- swdl --
function SwdlPage({ s }) {
  const selDevs = s.devices.filter((d) => d.sel);
  const w = s.swdl;
  const fwInput = useRef(null);
  // the file's own bytes, like the EDS upload and for a harder reason: a
  // firmware image is binary, and readAsText would hand over whatever a
  // UTF-8 decoder made of the bytes it did not recognise
  const sendFw = (file) => {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => send('fw_upload',
      { filename: file.name, content: String(reader.result).split(',')[1] || '' });
    reader.readAsDataURL(file);
  };
  if (s.adapter !== 'demo' && !w.vendor) {
    return html`
    <div style="flex:1;overflow:auto;padding:16px 18px;display:grid;align-content:start">
      <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:16px 18px;max-width:640px;display:flex;flex-direction:column;gap:10px">
        <div style="font-weight:600;font-size:13px">Firmware download — vendor-specific</div>
        <div style="font-size:12px;color:var(--mid);line-height:1.7">
          CANopen has no complete firmware-update standard. CiA 302-3 only defines a generic
          program-download framework (objects <span style="font-family:${MONO}">0x1F50</span>/<span style="font-family:${MONO}">0x1F51</span>) —
          the actual bootloader protocol, image format, erase/verify sequence and timing are
          manufacturer-specific.
        </div>
        <div style="font-size:12px;color:var(--mid);line-height:1.7">
          Device support therefore ships as a <b>vendor extension package</b> for this tool.
          No download protocol is installed for the current setup — contact the developer
          (see the <b>About</b> page, bottom left) to get one built for your devices.
        </div>
      </div>
    </div>`;
  }
  const errs = w.err || {};
  const phases = w.phase || {};
  // the selection is a file name; what to call it is the entry's own word
  // for itself, so a row does not read "v acme_1.2.3.fwpkg"
  const selEntry = w.fw.find((f) => f.file === w.sel);
  const selLabel = (selEntry && selEntry.ver) || w.sel;
  const failed = selDevs.filter((d) => errs[String(d.node)]).length;
  const ready = selDevs.filter((d) => !errs[String(d.node)] && (w.prog[String(d.node)] || 0) >= 100).length;
  const counts = `${ready}/${selDevs.length} done${failed ? ` · ${failed} failed` : ''}`;
  // "done" is the run being over, not it having gone well — the errors say which
  const status = w.done && !failed ? 'all targets verified ✓'
    : w.done ? `finished with errors — ${counts}`
    : w.run || failed ? counts
    : `${selDevs.length} target(s) · v${selLabel}`;
  // One row as tall as the page, and neither card taller than that row, so
  // each long list scrolls inside itself. Grown to its content instead, the
  // row carried the page down with it: a long firmware folder took Start
  // and the progress out of view while a file was picked from the bottom of
  // it, and enough targets did the same to the mode switch and Start below
  // them. Everything else in a card keeps its size — only the two lists
  // give way. The page still scrolls as a whole if a window is too short
  // for even that.
  return html`
  <div style="flex:1;overflow:auto;padding:16px 18px;display:grid;grid-template-columns:1fr 1.2fr;grid-template-rows:minmax(0,1fr);gap:14px;align-items:start;min-height:0">
    <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:12px;max-height:100%;min-height:0;box-sizing:border-box">
      <div style="font-weight:600;font-size:13px">Firmware library</div>
      <!-- the input stays beside the zone, not inside it: a click on the
           input bubbles back to whatever contains it, and a drop zone that
           opens the file picker would then reopen it from its own click -->
      <input ref=${fwInput} type="file" style="display:none"
        onChange=${(e) => { sendFw(e.target.files[0]); e.target.value = ''; }} />
      <div class="hv-drop" onClick=${() => fwInput.current && fwInput.current.click()}
        onDragOver=${(e) => e.preventDefault()}
        onDrop=${(e) => { e.preventDefault(); sendFw(e.dataTransfer.files[0]); }}
        style="border:1.5px dashed var(--inp);border-radius:8px;padding:18px;text-align:center;color:var(--faint);font-size:12px;cursor:pointer">
        Drop a firmware file here, or click to choose — it is copied into the folder below
      </div>
      ${''/* the one child allowed below its content height: the title,
            drop zone and folder line keep theirs, and only the list gives
            way and scrolls */}
      <div style="display:flex;flex-direction:column;border:1px solid var(--bd2);border-radius:7px;overflow-x:hidden;overflow-y:auto;min-height:0">
        ${w.fw.map((f) => {
          const on = w.sel === f.file;
          // a file no installed extension recognises is listed, because a
          // file that is in the folder and not on the page asks a question
          // about three things at once — but it cannot be picked: what the
          // bench would do with those bytes is nobody's to say
          const unknown = f.known === false;
          // only a row with a file behind it can be deleted, and not the
          // one a running download is reading. Asked first: the folder is
          // often the firmware project's build output, and what goes is
          // gone from the disk, not from a list
          const canDelete = f.disk && !(w.run && on);
          const del = (ev) => {
            ev.stopPropagation();
            ask({ title: 'Delete firmware file', ok: 'Delete', danger: true, detail: w.folder,
                  text: `Delete "${f.file}" from the firmware folder? The file is removed from the disk.` })
              .then((yes) => { if (yes) send('fw_delete', { file: f.file }); });
          };
          return html`
          <div class=${unknown ? '' : 'hv'} onClick=${unknown ? null : () => send('swdl_fw', { file: f.file })}
            title=${unknown ? 'no installed extension knows this format' : f.file}
            style="display:flex;align-items:center;gap:10px;padding:8px 11px;border-bottom:1px solid var(--bd2);background:${on ? 'var(--sel)' : 'transparent'};cursor:${unknown ? 'not-allowed' : 'pointer'}">
            <span style="width:12px;height:12px;border-radius:50%;border:1.5px solid ${on ? 'var(--acc)' : 'var(--inp)'};display:grid;place-items:center;flex:none;opacity:${unknown ? '.4' : '1'}"><span style="width:6px;height:6px;border-radius:50%;background:${on ? 'var(--acc)' : 'transparent'}"></span></span>
            <span style="font:11.5px ${MONO};flex:1;color:${unknown ? 'var(--faint)' : 'var(--tx)'}">${f.ver || f.file}</span>
            ${f.tag && html`<span style="font:600 10.5px ${MONO};color:${f.tag === 'latest' ? 'var(--grn)' : 'var(--dim)'};background:${f.tag === 'latest' ? 'var(--grn-soft)' : 'var(--chip)'};padding:1px 7px;border-radius:4px">${f.tag}</span>`}
            <span style="font:10.5px ${MONO};color:var(--faint)">${f.meta}</span>
            ${''/* the column stays where there is no ✕, so the meta
                  text of every row ends in the same place */}
            <span class="${canDelete ? 'hv' : ''}" onClick=${canDelete ? del : null}
              title=${canDelete ? 'Delete this file from the firmware folder' : ''}
              style="width:14px;flex:none;text-align:center;color:var(--faint);cursor:${canDelete ? 'pointer' : 'default'}">${canDelete ? '✕' : ''}</span>
          </div>`;
        })}
        ${!w.fw.length && html`<div style="padding:14px;text-align:center;color:var(--faint);font-size:12px">No firmware files in the folder.</div>`}
      </div>
      <div style="display:flex;flex-direction:column;gap:3px">
        <span style="font-size:10.5px;color:var(--faint)">The files in this folder — what each one is comes from the extension that knows the format.</span>
        <span style="font:10.5px ${MONO};color:var(--faint)">${w.folder}</span>
      </div>
    </div>

    <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:12px;max-height:100%;min-height:0;box-sizing:border-box">
      <div style="font-weight:600;font-size:13px">Download</div>
      <div style="font-size:11px;color:var(--dim);font-weight:600">TARGETS <span style="font-weight:400;color:var(--faint)">· selection from Devices box</span></div>
      ${!selDevs.length && html`<div style="border:1px solid var(--bd2);border-radius:7px;padding:14px;color:var(--faint);font-size:12px">No devices selected — tick target devices in the Devices box on the left.</div>`}
      ${''/* the targets give way, and nothing else here: the mode switch,
            Start and the line counting done and failed stay in view —
            that line is the whole run at a glance while the list
            scrolls */}
      <div style="display:flex;flex-direction:column;gap:8px;min-height:0;overflow-x:hidden;overflow-y:auto">
        ${selDevs.map((d) => {
          const p = Math.round(w.prog[String(d.node)] || 0);
          const err = errs[String(d.node)];
          const phase = phases[String(d.node)];
          const done = !err && p >= 100;
          return html`
          <div style="border:1px solid var(--bd2);border-radius:7px;padding:9px 12px">
            <div style="display:flex;align-items:center;gap:10px">
              <span style="font:600 12px ${MONO};color:var(--acc)">${String(d.node).padStart(2, '0')}</span>
              <span style="font-weight:600;flex:1">${d.name}</span>
              <span style="font:11px ${MONO};color:var(--faint)">v${d.fw} → v${selLabel}</span>
              <span style="font-weight:600;font-size:11px;color:${err ? 'var(--red)' : done ? 'var(--grn)' : p > 0 ? 'var(--acc)' : 'var(--faint)'}">${err ? 'FAILED' : done ? 'DONE ✓' : p > 0 ? p + '%' : w.run ? 'queued' : 'ready'}</span>
            </div>
            <div style="height:5px;border-radius:3px;background:var(--bd);overflow:hidden;margin-top:7px"><span style="display:block;width:${p}%;height:100%;background:${err ? 'var(--red)' : done ? 'var(--grn)' : 'var(--acc)'};transition:width .4s"></span></div>
            ${err ? html`<div style="font-size:10.5px;color:var(--red);margin-top:6px">${err}</div>`
              : phase && html`<div style="font-size:10.5px;color:var(--faint);margin-top:6px">${phase}</div>`}
          </div>`;
        })}
      </div>
      <div style="display:flex;gap:8px">
        <div onClick=${() => send('swdl_mode', { mode: 'sdo' })} style="flex:1;border:1px solid ${w.mode === 'sdo' ? 'var(--acc)' : 'var(--bd)'};background:${w.mode === 'sdo' ? 'var(--acc-soft)' : 'transparent'};border-radius:7px;padding:9px 11px;cursor:pointer">
          <div style="font-weight:600;font-size:12px">SDO · serial</div><div style="font-size:10.5px;color:var(--dim);margin-top:2px">One device after another. Safe, works in any NMT state.</div>
        </div>
        <div onClick=${() => send('swdl_mode', { mode: 'pdo' })} style="flex:1;border:1px solid ${w.mode === 'pdo' ? 'var(--acc)' : 'var(--bd)'};background:${w.mode === 'pdo' ? 'var(--acc-soft)' : 'transparent'};border-radius:7px;padding:9px 11px;cursor:pointer">
          <div style="font-weight:600;font-size:12px">PDO · parallel</div><div style="font-size:10.5px;color:var(--dim);margin-top:2px">Block transfer to all targets simultaneously. Fast.</div>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:12px">
        <span class="hv-b" onClick=${() => send('swdl_start')} style="background:${w.run || !selDevs.length ? 'var(--faint)' : 'var(--acc)'};color:#fff;font-weight:600;padding:8px 22px;border-radius:7px;cursor:pointer">${w.run ? 'Downloading…' : '⇩ Start download'}</span>
        ${w.run && html`<span class="hv" onClick=${() => send('swdl_stop')} style="border:1px solid var(--inp);color:var(--red);font-weight:600;padding:8px 14px;border-radius:7px;cursor:pointer">■ Stop</span>`}
        <span style="font:11px ${MONO};color:var(--dim)">${status}</span>
      </div>
    </div>
  </div>`;
}

// ------------------------------------------------------------------ trace --
function fmtSize(bytes) {
  return bytes < 1048576 ? `${Math.round(bytes / 1024)} kB` : `${(bytes / 1048576).toFixed(1)} MB`;
}

function fmtSpan(sec) {
  const m = Math.floor(sec / 60);
  return m ? `${m}m ${Math.round(sec % 60)}s` : `${Math.round(sec)}s`;
}

function Sparkline({ vals, w = 220, h = 40 }) {
  const max = Math.max(0.1, ...vals);
  const pts = vals.map((v, i) => `${((i / Math.max(1, vals.length - 1)) * w).toFixed(1)},${(h - 2 - (v / max) * (h - 6)).toFixed(1)}`).join(' ');
  return html`
  <svg width=${w} height=${h} style="display:block">
    <polyline points=${pts} fill="none" stroke="var(--acc)" stroke-width="1.5" />
  </svg>`;
}

// -------------------------------------------------------------- signal plot --
const PLOT_COLORS = ['var(--acc)', 'var(--grn)', 'var(--amb)', 'var(--red)'];

function TracePlot({ plot, connected }) {
  const sel = plot.sel || [];
  const series = plot.series || {};
  if (!connected) return html`<div style="flex:1;display:grid;place-items:center;color:var(--faint);font-size:12.5px">offline — connect to plot signals</div>`;
  if (!sel.length) return html`
    <div style="flex:1;display:grid;place-items:center;text-align:center;color:var(--faint);font-size:12.5px;line-height:1.7">
      no signals selected<br/>click the <span style="font-family:${MONO}">∿</span> icon next to an object in Objects or Favorites to plot it
    </div>`;
  const lines = sel.map((r, i) => {
    const key = `${r.idx}:${r.sub}`;
    return { key, label: r.label || key, color: PLOT_COLORS[i % PLOT_COLORS.length], pts: series[key] || [] };
  });
  const allT = lines.flatMap((l) => l.pts.map((p) => p[0]));
  const tMax = allT.length ? Math.max(...allT) : 0;
  const tMin = allT.length ? Math.min(...allT) : 0;
  const span = Math.max(0.001, tMax - tMin);
  const W = 900, H = 280;
  return html`
  <div style="flex:1;min-height:0;overflow:auto;background:var(--panel2);padding:14px 18px;display:flex;flex-direction:column;gap:12px">
    <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:12px 14px">
      ${allT.length
        ? html`
          <svg viewBox="0 0 ${W} ${H}" style="display:block;width:100%;height:${H}px">
            <line x1="0" y1=${H - 0.5} x2=${W} y2=${H - 0.5} stroke="var(--bd)" stroke-width="1" />
            ${lines.map((l) => {
              if (l.pts.length < 2) return '';
              const vals = l.pts.map((p) => p[1]);
              const vMin = Math.min(...vals), vMax = Math.max(...vals);
              const vSpan = Math.max(1e-9, vMax - vMin);
              const pts = l.pts.map((p) => {
                const x = ((p[0] - tMin) / span) * W;
                const y = H - 6 - ((p[1] - vMin) / vSpan) * (H - 12);
                return `${x.toFixed(1)},${y.toFixed(1)}`;
              }).join(' ');
              return html`<polyline points=${pts} fill="none" stroke=${l.color} stroke-width="1.75" />`;
            })}
          </svg>`
        : html`<div style="height:${H}px;display:grid;place-items:center;color:var(--faint);font-size:12px">waiting for the first sample…</div>`}
      ${allT.length > 0 && html`<div style="text-align:right;font:10.5px ${MONO};color:var(--faint);margin-top:4px">span ${fmtSpan(span)}</div>`}
    </div>
    <div style="display:flex;flex-direction:column;gap:6px">
      ${lines.map((l) => {
        const last = l.pts.length ? l.pts[l.pts.length - 1][1] : null;
        const vals = l.pts.map((p) => p[1]);
        const range = vals.length ? `${Math.min(...vals)} … ${Math.max(...vals)}` : '—';
        return html`
        <div style="display:flex;align-items:center;gap:10px;padding:7px 12px;background:var(--panel);border:1px solid var(--bd);border-radius:7px">
          <span style="width:10px;height:10px;border-radius:50%;background:${l.color};flex:none"></span>
          <span style="font:10.5px ${MONO};color:var(--acc);flex:none">${l.key}</span>
          <span style="flex:1;min-width:0;color:var(--mid);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${l.label}</span>
          <span style="font:600 12px ${MONO};color:var(--tx)">${last ?? '—'}</span>
          <span style="font:10.5px ${MONO};color:var(--faint);min-width:120px;text-align:right">${range}</span>
          <span class="hv" onClick=${() => send('plot_toggle', { idx: l.key.split(':')[0], sub: l.key.split(':')[1] })} title="remove from plot"
            style="color:var(--faint);cursor:pointer">✕</span>
        </div>`;
      })}
    </div>
    <div style="display:flex;justify-content:space-between;align-items:center">
      <span style="font-size:10.5px;color:var(--faint)">Each line auto-scaled to its own min/max — shapes, not absolute heights, are comparable across signals. Pausing the trace freezes sampling.</span>
      <span class="hv" onClick=${() => send('plot_clear')} style="${btn.ghost}font-size:11px;padding:4px 10px;border-radius:6px;cursor:pointer">Clear all</span>
    </div>
  </div>`;
}

// A block of numbers a plugin measured off the bus (BenchPlugin.stats_providers).
// The core draws it and knows nothing about it: every cell arrives as a string
// the plugin has already formatted, unit included, and the only thing said about
// a column is whether it holds numbers. Anything the server did not send is
// simply absent here — never a broken block.
const NONE = 'flex:0 0 auto;';

function blockCols(cols) {
  return 'minmax(120px,2fr)' + ' minmax(70px,1fr)'.repeat(Math.max(0, cols.length - 1));
}

function StatsBlock({ b }) {
  // NONE keeps a child of a scrolling flex column at its own height: the
  // default is to shrink, and a shrunk box with overflow:hidden does not
  // scroll — it cuts its rows off and leaves the header standing alone
  const card = NONE + 'background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:11px 14px;display:flex;flex-direction:column;gap:8px';
  const lbl = 'font:600 10px ' + MONO + ';color:var(--faint);letter-spacing:.08em';
  const head = 'gap:0 12px;padding:5px 12px;border-bottom:1px solid var(--bd);font:600 10px ' + MONO + ';color:var(--faint);letter-spacing:.08em';
  return html`
  <div style="${card}">
    <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap">
      <span style="${lbl}">${(b.title || '').toUpperCase()}</span>
      ${b.note && html`<span style="font:10.5px ${MONO};color:var(--dim)">${b.note}</span>`}
      ${b.action && (b.controls || []).length > 0 && html`
      <span style="margin-left:auto;display:flex;gap:6px">
        ${b.controls.map((c) => html`
        <span class="hv-chip" onClick=${() => send(b.action, { id: c.id })} title=${c.title || ''}
          style="${btn.ghost}padding:2px 9px;border-radius:5px;font:600 10.5px ${MONO};cursor:pointer">${c.label}</span>`)}
      </span>`}
    </div>
    ${(b.fields || []).length > 0 && html`
    <div style="display:flex;flex-wrap:wrap;gap:4px 20px">
      ${b.fields.map((f) => html`
      <span style="font:11px ${MONO};color:var(--dim)">${f.label} <b style="color:var(--tx)">${f.value}</b>${f.hint ? html`<span style="color:var(--faint)"> · ${f.hint}</span>` : ''}</span>`)}
    </div>`}
    ${(b.tables || []).map((t) => { const cols = blockCols(t.cols); return html`
    <div style="${NONE}border:1px solid var(--bd);border-radius:6px;overflow:hidden">
      ${t.title && html`<div style="${head}">${t.title}</div>`}
      <div style="display:grid;grid-template-columns:${cols};${head}">
        ${t.cols.map((c) => html`<span style="${c.align === 'r' ? 'text-align:right' : ''}">${c.label}</span>`)}
      </div>
      ${t.rows.map((r) => html`
      <div style="display:grid;grid-template-columns:${cols};gap:0 12px;padding:3px 12px;border-bottom:1px solid var(--bd2);font:11px ${MONO};color:var(--mid)">
        ${t.cols.map((c, i) => html`<span style="${c.align === 'r' ? 'text-align:right;color:var(--tx)' : 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap'}">${r[i] || ''}</span>`)}
      </div>`)}
    </div>`; })}
  </div>`;
}

function TraceStats({ st, connected }) {
  if (!connected) return html`<div style="flex:1;display:grid;place-items:center;color:var(--faint);font-size:12.5px">offline — connect to collect statistics</div>`;
  if (!st || !st.total) return html`<div style="flex:1;display:grid;place-items:center;color:var(--faint);font-size:12.5px">no frames observed yet</div>`;
  const card = 'background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:11px 14px;display:flex;flex-direction:column;gap:4px';
  const lbl = 'font:600 10px ' + MONO + ';color:var(--faint);letter-spacing:.08em';
  const big = 'font:600 20px ' + MONO + ';color:var(--tx)';
  const load = st.loadHist.length ? st.loadHist[st.loadHist.length - 1] : 0;
  const peak = st.loadHist.length ? Math.max(...st.loadHist) : 0;
  // A capture describes itself: the whole view switched with the trace
  // panel, so say which file it is reading — and do not draw a bus load
  // for it, since a file carries no bitrate to measure one against.
  const of = st.of || '';
  const clsOrder = ['NMT', 'SDO', 'PDO', 'EMCY', 'HB', 'other'];
  const cols = '70px minmax(200px,1fr) 56px 90px 80px minmax(140px,300px)';
  return html`
  <div style="flex:1;min-height:0;overflow:auto;background:var(--panel2);padding:14px 18px;display:flex;flex-direction:column;gap:12px">
    <div style="${NONE}display:grid;grid-template-columns:repeat(4,minmax(170px,1fr));gap:12px">
      <div style="${card}">
        <span style="${lbl}">BUS LOAD${of ? '' : ' · last 60 s'}</span>
        ${of ? html`
        <span style="${big};color:var(--faint)">—</span>
        <span style="font:10.5px ${MONO};color:var(--faint)">not measured for a capture</span>` : html`
        <div style="display:flex;align-items:flex-end;gap:12px">
          <span style="${big}">${load.toFixed(1)}%</span>
          <span style="font:10.5px ${MONO};color:var(--faint);padding-bottom:3px">peak ${peak.toFixed(1)}%</span>
        </div>
        <${Sparkline} vals=${st.loadHist.length ? st.loadHist : [0]} />`}
      </div>
      <div style="${card}">
        <span style="${lbl}">FRAMES</span>
        <span style="${big}">${st.total.toLocaleString('en')}</span>
        <span style="font:10.5px ${MONO};color:var(--dim)">${st.rate}/s · ${of ? 'over' : 'observed'} ${fmtSpan(st.span)}</span>
      </div>
      <div style="${card}">
        <span style="${lbl}">ERROR FRAMES</span>
        <span style="${big};color:${st.err ? 'var(--red)' : 'var(--grn)'}">${st.err}</span>
        <span style="font:10.5px ${MONO};color:var(--faint)">${of ? 'in the capture' : 'since connect'}</span>
      </div>
      <div style="${card}">
        <span style="${lbl}">COB-IDS</span>
        <span style="${big}">${st.cobs.length + st.restCobs}</span>
        <span style="font:10.5px ${MONO};color:var(--faint)">distinct identifiers</span>
      </div>
    </div>
    <div style="${NONE}display:flex;gap:8px;align-items:center">
      <span style="${lbl}">BY CLASS</span>
      ${clsOrder.filter((c) => st.classes[c]).map((c) => html`
        <span style="border:1px solid var(--bd);background:var(--panel);color:var(--mid);font:600 10.5px ${MONO};padding:3px 10px;border-radius:9px">${c} <b style="color:var(--tx)">${st.classes[c].toLocaleString('en')}</b></span>`)}
    </div>
    <div style="${NONE}background:var(--panel);border:1px solid var(--bd);border-radius:8px;overflow:hidden">
      <div style="display:grid;grid-template-columns:${cols};gap:0 12px;padding:7px 14px;border-bottom:1px solid var(--bd);font:600 10px ${MONO};color:var(--faint);letter-spacing:.08em">
        <span>COB-ID</span><span>DECODED</span><span>CLASS</span><span style="text-align:right">COUNT</span><span style="text-align:right">FRAMES/S</span><span>SHARE</span>
      </div>
      ${st.cobs.map((r) => { const share = st.total ? 100 * r.n / st.total : 0; return html`
      <div style="display:grid;grid-template-columns:${cols};gap:0 12px;padding:4px 14px;border-bottom:1px solid var(--bd2);font:11px ${MONO};color:var(--mid);align-items:center">
        <span style="color:var(--acc)">${r.cob}</span>
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${r.dec}</span>
        <span style="color:${r.cls === 'EMCY' ? 'var(--red)' : 'var(--dim)'}">${r.cls || '—'}</span>
        <span style="text-align:right;color:var(--tx)">${r.n.toLocaleString('en')}</span>
        <span style="text-align:right">${r.rate ? r.rate.toFixed(1) : '—'}</span>
        <span style="display:flex;align-items:center;gap:8px">
          <span style="flex:1;height:5px;border-radius:3px;background:var(--bd);overflow:hidden"><span style="display:block;width:${share.toFixed(1)}%;height:100%;background:${r.cls === 'EMCY' ? 'var(--red)' : 'var(--acc)'}"></span></span>
          <span style="width:44px;text-align:right;color:var(--dim)">${share < 0.1 && share > 0 ? '<0.1' : share.toFixed(1)}%</span>
        </span>
      </div>`; })}
      ${st.restCobs > 0 && html`
      <div style="padding:6px 14px;font:10.5px ${MONO};color:var(--faint)">… + ${st.restCobs} more COB-IDs (${st.restN.toLocaleString('en')} frames)</div>`}
    </div>
    ${(st.blocks || []).map((b) => html`<${StatsBlock} b=${b} />`)}
    <div style="${NONE}font-size:10.5px;color:var(--faint)">${of
      ? html`These numbers are the open capture <b style="color:var(--dim)">${of}</b>, counted once when it was opened — not this session. Resume the trace to measure the bus again.`
      : 'Counters run since connect or trace clear; frames/s over the last 5 s. Pausing the trace holds the view — the record underneath, and these numbers with it, go on.'}</div>
  </div>`;
}

// One trace row is exactly this tall, border included. The number is not
// cosmetic: the table below places rows by index rather than by stacking
// them, so this constant and the row's own style have to agree or the
// scroll position drifts away from what is on screen. Hence the fixed
// height and the single-line cells — a row that could wrap would break it.
const ROW_H = 21;
const OVERSCAN = 8;   // rows drawn beyond the viewport, so a flick doesn't show gaps

// The trace table: newest at the top by default, and only what is on
// screen in the DOM.
//
// Newest first because this is a live record. Reading downwards used to
// mean the interesting end was off the bottom and ran further away with
// every frame; the operator's job was to keep scrolling. Upside down, the
// newest frame is where the eye already is, and scrolling down is going
// back in time — which is what "rewind" means anyway.
//
// Oldest first is still a click away in the TIME header, because reading
// a sequence is the other half of the job: a handshake, a boot-up, a test
// case's own frames read forwards, the way they happened. Neither order
// is the right one for both, so the column says which one is on.
//
// Only the direction of the *view* turns over. The record underneath is
// one order — oldest first, the way it was recorded — and every index
// here is converted into that order before anything is fetched or sliced.
// Two orders in the data would be two records to keep straight.
//
// Only the visible rows exist: an hour of bus is 200k of them and no
// browser lays that out. The scrollbar is a spacer of the full height and
// the drawn rows are placed at the offset the scroll position asks for.
//
// Where the rows come from is deliberately split. The newest TRACE_VIEW of
// them ride along in the state snapshot, so the live end — where the panel
// sits almost all the time — needs no request at all and updates at the
// tick rate. Anything older is fetched for the window actually being
// looked at, and not cached: the record is still growing and, once the
// ring is full, still being trimmed at the far end, so a cached page's
// meaning changes underneath it. One small request per scroll is cheaper
// than being wrong about which frames these are.
function TraceTable({ s, cols, fmtTime }) {
  const box = useRef(null);
  const head = useRef(null);
  const [first, setFirst] = useState(0);   // index of the top drawn row, in view order
  const [view, setView] = useState(600);   // viewport height in px
  const [page, setPage] = useState({ end: -1, rows: [] });
  const [asc, setAsc] = useState(localStorage.getItem('cb-trace-asc') === '1');
  const total = s.trace.match;
  // the snapshot sends rows oldest-first, the order everything server-side
  // works in; the panel is the only place that wants them the other way
  const live = useMemo(() => (s.trace.rows || []).slice().reverse(), [s.trace.rows]);
  // parked at the live end? Oldest first puts that end at the bottom, and
  // an operator sitting there is watching the bus rather than reading a
  // page of it — the view has to keep up on its own. Read off the scroll
  // position as it happens, because by the time rows have arrived the
  // element is already taller and the question cannot be asked any more.
  const atEnd = useRef(true);

  const measure = () => {
    const el = box.current;
    if (!el) return;
    setView(el.clientHeight);
    const headH = head.current ? head.current.offsetHeight : 0;
    setFirst(Math.max(0, Math.floor((el.scrollTop - headH) / ROW_H)));
    atEnd.current = el.scrollHeight - el.scrollTop - el.clientHeight < ROW_H;
  };

  // Flipping the order lands on the live end either way — top when the
  // newest row is the first one, bottom when it is the last. Anything else
  // drops the operator into whatever frames happen to sit at that scroll
  // offset, which after a flip is the opposite end of the record.
  const flip = () => {
    const next = !asc;
    setAsc(next);
    localStorage.setItem('cb-trace-asc', next ? '1' : '0');
    const el = box.current;
    if (el) el.scrollTop = next ? el.scrollHeight : 0;
  };
  useEffect(() => {
    const el = box.current;
    if (!el || !window.ResizeObserver) return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Frames arriving push the whole list down by one row each — newest
  // first, where they land above everything already drawn. Left alone that
  // walks whatever is being read off the bottom of the screen, so the
  // scroll position follows by the same amount and the frames under the
  // eye stay put. Only away from the live end: at the top there is nothing
  // to hold still, and the new rows are the point.
  //
  // Oldest first they land at the bottom instead and move nothing, so
  // there is nothing to correct — except for an operator parked at that
  // end, who has to be carried along or the live view stops being live.
  const prevTotal = useRef(total);
  useLayoutEffect(() => {
    const el = box.current;
    const grew = total - prevTotal.current;
    prevTotal.current = total;
    if (!el || grew <= 0) return;
    if (asc) { if (atEnd.current) el.scrollTop = el.scrollHeight; }
    else if (el.scrollTop > 0) el.scrollTop += grew * ROW_H;
  }, [total, asc]);

  const count = Math.min(total, Math.ceil(view / ROW_H) + OVERSCAN);
  // the source can shrink under a scroll position — a capture closed, the
  // trace cleared — and the browser only corrects scrollTop on its own next
  // frame, so the index is clamped here rather than trusted
  const start = Math.min(first, Math.max(0, total - count));
  // the same window counted the way the record is stored: rows back from
  // the newest one. Reading down the screen is going forwards in time or
  // backwards depending on the option, but "how far from the live end"
  // means one thing, and it is the only thing asked of the server.
  const age = asc ? Math.max(0, total - start - count) : start;
  const covered = age + count <= live.length;   // still inside the snapshot's window

  useEffect(() => {
    if (covered) return;
    const end = Math.max(0, age - OVERSCAN);
    const n = Math.min(2000, count + 2 * OVERSCAN);
    let alive = true;
    fetch(`/api/trace/rows?end=${end}&n=${n}`)
      .then((r) => r.json())
      .then((d) => { if (alive) setPage(d); })
      .catch(() => {});   // a dropped request just leaves the last window up
    return () => { alive = false; };
  }, [covered, age, count, total, s.trace.loaded]);

  // A page that does not reach the current position draws nothing until the
  // next one lands. Twenty milliseconds of blank is a gap the eye reads as
  // loading; rows from the wrong offset are timestamps that quietly lie.
  const off = age - page.end;
  const window_ = covered ? live.slice(age, age + count)
    : off >= 0 ? page.rows.slice(off, off + count) : [];
  const rows = asc ? window_.slice().reverse() : window_;

  return html`
  <div ref=${box} onScroll=${measure} style="flex:1;min-height:0;overflow:auto;background:var(--panel2)">
    <div ref=${head} style="display:grid;grid-template-columns:${cols};padding:6px 0 6px 18px;border-bottom:1px solid var(--bd);font:600 10px ${MONO};color:var(--faint);letter-spacing:.08em;position:sticky;top:0;z-index:1;background:var(--panel)">
      <span class="hv-acc" onClick=${flip} style="cursor:pointer;width:fit-content"
        title=${asc ? 'Oldest first — the frames in the order they happened. Click for newest first.'
                    : 'Newest first — the live end at the top. Click for oldest first.'}
        >TIME <span style="color:var(--acc)">${asc ? '↑' : '↓'}</span></span
      ><span>DIR</span><span>COB-ID</span><span>LEN</span><span>DATA</span><span>DECODED</span><span>OBJECT</span><span>DEC</span>
    </div>
    <div style="height:${total * ROW_H}px;position:relative">
      <div style="position:absolute;left:0;right:0;top:${start * ROW_H}px">
        ${rows.map((r) => { const pdoN = r.cls === 'PDO' ? (r.dec.match(/PDO([1-4])/) || [])[1] : null;
          const bg = r.cls === 'EMCY' ? 'var(--red-soft)' : pdoN ? `var(--pdo${pdoN})` : 'transparent';
          const cell = 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap'; return html`
          <div style="display:grid;grid-template-columns:${cols};height:${ROW_H}px;box-sizing:border-box;line-height:${ROW_H - 1}px;padding-left:18px;border-bottom:1px solid var(--bd2);font:11px ${MONO};background:${bg};color:${r.flag === 'red' ? 'var(--red)' : 'var(--mid)'}">
            <span style="color:var(--faint);${cell}">${fmtTime(r.time)}</span><span style=${cell}>${r.dir}</span><span style="color:var(--acc);${cell}">${r.cob}</span><span style=${cell}>${r.len}</span>${r.cls === 'SDO' && r.flag !== 'red' && r.data.length > 12
              ? html`<span style=${cell}>${r.data.slice(0, 12)}<span style="color:var(--hl);font-weight:600">${r.data.slice(12)}</span></span>`
              : html`<span style=${cell}>${r.data}</span>`}<span style=${cell} title=${r.dec}>${r.dec}</span><span style="color:var(--hl);${cell}" title=${r.obj || ''}>${r.obj || ''}</span><span title=${r.val || ''} style="color:${(r.val || '').startsWith('abort') ? 'var(--red)' : 'var(--acc)'};${cell}">${r.val || ''}</span>
          </div>`; })}
      </div>
    </div>
  </div>`;
}

function TracePage({ s }) {
  const [usTime, setUsTime] = useState(localStorage.getItem('cb-us-time') === '1');
  const [view, setView] = useState(localStorage.getItem('cb-trace-view') || 'trace');
  const setViewMode = (v) => { setView(v); localStorage.setItem('cb-trace-view', v); };
  const toggleUs = () => { const n = !usTime; setUsTime(n); localStorage.setItem('cb-us-time', n ? '1' : '0'); };
  // rows carry 6 decimals ("HH:MM:SS.ffffff"); ms mode cuts the last three.
  // Older captures may hold ms-only stamps — those render as-is either way.
  const fmtTime = (t) => (!usTime && t && t.length === 15) ? t.slice(0, 12) : t;
  // The last column takes the slack instead of leaving it at the right
  // edge of the window: it is where an abort says why it aborted, and
  // "abort 0x05040000 SDO protocol timed out — no answer" cut to 92px is
  // the number without the half that explains it. Nothing else on the row
  // grows, so the columns before it stay where the eye expects them.
  const cols = `${usTime ? '124px' : '96px'} 38px 60px 32px 200px 200px minmax(260px,420px) minmax(92px,1fr)`;
  const hide = s.trace.hide || [];
  const toggle = (f) => send('trace_filter', { hide: hide.includes(f) ? hide.filter((x) => x !== f) : [...hide, f] });
  const saved = s.trace.saved || [];
  const auto = s.trace.auto || {};
  const handleImportFile = (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const b64 = (reader.result.split(',')[1]) || '';
      send('trace_import', { filename: file.name, fmt: 'candump', data: b64 });
    };
    reader.readAsDataURL(file);
    ev.target.value = '';
  };
  return html`
  <!-- Two bands, split by what the controls are for: the first acts on the
       record and its capture files, the second says how it is being looked
       at. In one row they were a dozen unrelated controls in a line, and
       even on a wide screen the eye had to read all of them to find the
       one it wanted; on a narrow one flex shrank each button until its own
       label broke in two ("⤓" over "Save").
       Not a right-hand column like Objects and Tests have: those carry
       *content* you work with while the page is open (favorites, the case
       list). This is momentary controls, and a permanent column would
       spend 300 px of width — on the widest table in the app, whose
       OBJECT column is the first thing to lose it — on chips that get
       touched once a session. Two bands cost one row of frames off a
       table that scrolls anyway. -->
  <div style="flex:none;background:var(--panel);border-bottom:1px solid var(--bd)">
  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:9px 18px 8px;white-space:nowrap">
    <span onClick=${() => send('trace_toggle')} style="${btn.acc}font-size:11.5px;padding:5px 14px;border-radius:6px;cursor:pointer">${s.trace.paused ? '▶ Resume' : '❚❚ Pause'}</span>
    <span class="hv" onClick=${() => send('trace_clear')} style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer">Clear</span>
    <span class="hv" onClick=${() => send('trace_save')} style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer">⤓ Save</span>
    <!-- Green while it is on, a faint red wash while it is off, like every
         other on/off control here. Full red beats both while auto.warn is
         set: autosave is still on and still trying, but nothing is reaching
         the disk, and that has to be visible on an unattended run rather
         than only in the log. That is why off is a wash with a neutral
         border and neutral text and the fault is saturated throughout —
         two states that both lean red have to be told apart at a glance. -->
    <span onClick=${() => send('trace_autosave')}
      title=${`Autosave: write every recorded frame to a capture file as it arrives, unfiltered. The trace in memory is a ring buffer, so on a long run the beginning is gone by the time anything is worth looking at. A new file starts on connect. Autosaved captures are kept for 14 days — less if the disk gets tight: the bench keeps 2 GB clear and drops the oldest early. It never switches itself off; if it cannot write it waits, shows why here, and carries on the moment it can. Every removal is in the state log.${auto.file ? `\n\nwriting to ${auto.file}` : ''}`}
      style="border:1px solid ${auto.warn ? 'var(--red)' : auto.on ? 'var(--grn)' : 'var(--off-bd)'};background:${auto.warn ? 'var(--red-soft)' : auto.on ? 'var(--grn)' : 'var(--off)'};color:${auto.warn ? 'var(--red)' : auto.on ? '#fff' : 'var(--mid)'};font:600 10.5px ${MONO};padding:4px 10px;border-radius:9px;cursor:pointer;white-space:nowrap">${auto.on ? '⏺' : '⭘'} autosave${auto.warn ? ` · ${auto.warn}` : auto.on && auto.file ? ` · ${fmtSize(auto.bytes || 0)}` : ''}</span>
    ${saved.length > 0 && html`
      <${OptionSelect} value=${''}
        style=${`border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:4px 6px;font:11px ${MONO};outline:none;max-width:240px`}
        options=${[['', '⤒ Load capture…'],
                   ...saved.map((f) => [f.file, `${f.file} · ${f.live ? 'recording' : fmtSize(f.size)}`])]}
        onPick=${(file, e) => { if (file) send('trace_load', { file }); e.target.value = ''; }} />`}
    ${s.trace.loaded && html`
      <span style="font:11px ${MONO};color:var(--acc)">📼 ${s.trace.loaded}</span>
      <span class="hv" onClick=${() => send('trace_del_saved', { file: s.trace.loaded })} title="delete this capture file"
        style="${btn.ghost}font-size:11.5px;padding:5px 8px;border-radius:6px;cursor:pointer">✕</span>`}
    <span style="width:1px;height:18px;background:var(--bd)"></span>
    <a class="hv" href="/api/trace/export.csv" title="export the filtered trace as CSV"
      style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer;text-decoration:none">⤓ CSV</a>
    <a class="hv" href="/api/trace/export/candump" title="export the filtered trace as a SocketCAN candump -l log"
      style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer;text-decoration:none">⤓ candump</a>
    <input type="file" id="trace-import-input" accept=".log,.txt,.asc" style="display:none" onChange=${handleImportFile} />
    <span class="hv" onClick=${() => document.getElementById('trace-import-input').click()} title="import a SocketCAN candump -l log file"
      style="${btn.ghost}font-size:11.5px;padding:5px 12px;border-radius:6px;cursor:pointer">⤒ Import…</span>
  </div>
  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:7px 18px 9px;border-top:1px solid var(--bd2);white-space:nowrap">
    ${[['trace', 'Trace'], ['stats', 'Stats'], ['plot', 'Plot']].map(([v, label]) => { const on = view === v; return html`
      <span onClick=${() => setViewMode(v)}
        style="border:1px solid ${on ? 'var(--acc-bd)' : 'var(--inp)'};background:${on ? 'var(--acc-soft)' : 'transparent'};color:${on ? 'var(--acc)' : 'var(--mid)'};font:600 10.5px ${MONO};padding:3px 10px;border-radius:9px;cursor:pointer">${label}${v === 'plot' && (s.trace.plot.sel || []).length ? ` (${s.trace.plot.sel.length})` : ''}</span>`; })}
    <span style="width:1px;height:18px;background:var(--bd)"></span>
    <span style="font-size:11px;color:var(--dim);font-weight:600">SHOW</span>
    ${['NMT', 'SDO', 'PDO', 'EMCY', 'HB'].map((f) => { const off = hide.includes(f); return html`
      <span onClick=${() => toggle(f)}
        style="border:1px solid ${off ? 'var(--inp)' : 'var(--acc-bd)'};background:${off ? 'transparent' : 'var(--acc-soft)'};color:${off ? 'var(--faint)' : 'var(--acc)'};font:600 10.5px ${MONO};padding:3px 9px;border-radius:9px;cursor:pointer">${f}</span>`; })}
    <span onClick=${() => send('trace_devfilter')} title="Show frames from all devices or only from the devices selected in the Devices box — broadcast frames (NMT, SYNC) are always shown"
      style="border:1px solid ${s.trace.devSel ? 'var(--acc-bd)' : 'var(--inp)'};background:${s.trace.devSel ? 'var(--acc-soft)' : 'transparent'};color:${s.trace.devSel ? 'var(--acc)' : 'var(--mid)'};font:600 10.5px ${MONO};padding:3px 10px;border-radius:9px;cursor:pointer">dev: ${s.trace.devSel ? 'selected' : 'all'}</span>
    <span style="width:1px;height:18px;background:var(--bd)"></span>
    <span onClick=${toggleUs} title="Timestamp resolution: milliseconds / microseconds"
      style="border:1px solid ${usTime ? 'var(--acc-bd)' : 'var(--inp)'};background:${usTime ? 'var(--acc-soft)' : 'transparent'};color:${usTime ? 'var(--acc)' : 'var(--mid)'};font:600 10.5px ${MONO};padding:3px 10px;border-radius:9px;cursor:pointer">${usTime ? 'µs' : 'ms'}</span>
    <span style="margin-left:auto;font:11px ${MONO};color:var(--faint)">${s.connected ? `${s.trace.match} / ${s.trace.total} frames` : 'offline'}</span>
  </div>
  </div>
  ${view === 'stats' && html`<${TraceStats} st=${s.trace.stats} connected=${s.connected} />`}
  ${view === 'plot' && html`<${TracePlot} plot=${s.trace.plot} connected=${s.connected} />`}
  ${view === 'trace' && html`<${TraceTable} s=${s} cols=${cols} fmtTime=${fmtTime} />`}`;
}

// The tool's own confirm and prompt boxes. The browser's cannot be used:
// from the second one on, Chrome and Edge offer to stop the page asking —
// and once that is ticked, every later question is answered "no" without
// being shown, until the site's permissions are reset. A ✕ that deletes
// nothing, a workspace that will not switch, a suite that is not saved,
// and nothing on screen to say why. So the page asks with a box of its
// own, drawn like the folder picker below, and the answer is a promise:
//
//   ask({ title, text, detail?, ok?, danger? })              -> true | false
//   ask({ title, text?, input: '', placeholder?, note?, ok? }) -> text | null
//
// Client state, unlike the folder picker's: it is the operator who clicked
// who is asked, not every browser open on the bench. One question at a
// time — a second one answers the first with "no".
const dialogs = { open: null, seq: 0, listeners: new Set() };

function ask(opts) {
  return new Promise((resolve) => {
    if (dialogs.open) dialogs.open.answer(false);
    const prompting = typeof opts.input === 'string';
    const d = {
      ...opts,
      prompting,
      id: ++dialogs.seq,
      answer: (yes, value) => {
        if (dialogs.open !== d) return;   // answered already
        dialogs.open = null;
        dialogs.listeners.forEach((fn) => fn());
        resolve(prompting ? (yes ? value : null) : !!yes);
      },
    };
    dialogs.open = d;
    dialogs.listeners.forEach((fn) => fn());
  });
}

function AskDialog() {
  const [, bump] = useState(0);
  useEffect(() => {
    const fn = () => bump((n) => n + 1);
    dialogs.listeners.add(fn);
    return () => { dialogs.listeners.delete(fn); };
  }, []);
  const d = dialogs.open;
  // keyed, so every question starts from its own text and focus
  return d ? html`<${AskBox} key=${d.id} d=${d} />` : null;
}

function AskBox({ d }) {
  const [val, setVal] = useState(d.prompting ? d.input : '');
  const current = useRef(val);
  current.current = val;
  const field = useRef(null);
  const down = useRef(false);
  const ok = () => {
    const text = current.current.trim();
    if (d.prompting && !text) return;   // an empty name is no answer
    d.answer(true, text);
  };
  useEffect(() => {
    // the field has the keyboard at once, its text selected, as the
    // browser's own box had it
    if (field.current) {
      field.current.focus();
      field.current.select();
    }
    // Enter answers yes, Escape no — caught before anything else on the
    // page sees the key, so a page's own shortcuts stay out of it
    const onKey = (e) => {
      if (e.key === 'Escape') d.answer(false);
      else if (e.key === 'Enter') ok();
      else return;
      e.preventDefault();
      e.stopPropagation();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, []);
  const empty = d.prompting && !val.trim();
  // A click beside the box is "no", like the folder picker's — but only one
  // that started there: selecting text in the field and letting go outside
  // it is a click on the backdrop too, and must not throw the name away.
  return html`
  <div onMouseDown=${(e) => { down.current = e.target === e.currentTarget; }}
    onClick=${(e) => { if (down.current && e.target === e.currentTarget) d.answer(false); }}
    style="position:fixed;inset:0;background:rgba(10,14,20,.4);z-index:90;display:grid;place-items:center">
    <div role="dialog" aria-modal="true" aria-label=${d.title}
      style="width:440px;max-width:calc(100vw - 32px);background:var(--panel);border:1px solid var(--bd);border-radius:10px;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.3)">
      <div style="padding:11px 14px;border-bottom:1px solid var(--bd);font-weight:600;font-size:12.5px;color:var(--tx)">${d.title}</div>
      <div style="padding:12px 14px;display:flex;flex-direction:column;gap:9px">
        ${d.text && html`<div style="font-size:12px;color:var(--tx);line-height:1.5;overflow-wrap:anywhere">${d.text}</div>`}
        ${d.detail && html`<div style="font:11px ${MONO};color:var(--mid);overflow-wrap:anywhere">${d.detail}</div>`}
        ${d.prompting && html`
          <input ref=${field} value=${val} placeholder=${d.placeholder || ''}
            onInput=${(e) => setVal(e.target.value)}
            style="border:1px solid var(--inp);background:var(--bg);color:var(--tx);border-radius:6px;padding:6px 9px;font:12px ${MONO};outline:none" />`}
        ${d.note && html`<div style="font-size:10.5px;color:var(--faint)">${d.note}</div>`}
      </div>
      <div style="display:flex;gap:8px;justify-content:flex-end;padding:10px 14px;border-top:1px solid var(--bd)">
        <span class="hv" onClick=${() => d.answer(false)} style="${btn.ghost}font-size:11.5px;padding:6px 14px;border-radius:6px;cursor:pointer">Cancel</span>
        <span class=${empty ? '' : 'hv-b'} onClick=${ok}
          style="background:${d.danger ? 'var(--red)' : 'var(--acc)'};color:#fff;font-weight:600;font-size:11.5px;padding:6px 14px;border-radius:6px;cursor:${empty ? 'default' : 'pointer'};opacity:${empty ? '.45' : '1'}">${d.ok || 'OK'}</span>
      </div>
    </div>
  </div>`;
}

// server-side directory picker behind the Browse… buttons: the browser can't
// open a native dialog for paths on the server, so the tool renders its own
function BrowseDialog({ b }) {
  return html`
  <div onClick=${() => send('browse_close')} style="position:fixed;inset:0;background:rgba(10,14,20,.4);z-index:80;display:grid;place-items:center">
    <div onClick=${(e) => e.stopPropagation()} style="width:440px;max-height:72vh;background:var(--panel);border:1px solid var(--bd);border-radius:10px;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.3)">
      <div style="padding:11px 14px;border-bottom:1px solid var(--bd);font-weight:600;font-size:12.5px;color:var(--tx)">Select ${({ tc: 'TestCases', res: 'Results', eds: 'EDS' })[b.which] || b.which} folder</div>
      <div style="padding:8px 14px;font:11px ${MONO};color:var(--mid);border-bottom:1px solid var(--bd2);overflow-wrap:anywhere">${b.path}</div>
      <div style="flex:1;min-height:140px;overflow:auto;padding:4px 0">
        ${b.hasParent && html`<div class="hv" onClick=${() => send('browse_nav', { dir: '..' })} style="padding:6px 14px;cursor:pointer;font:11.5px ${MONO};color:var(--faint)">↰ ..</div>`}
        ${b.error && html`<div style="padding:10px 14px;color:var(--red);font-size:11.5px">${b.error}</div>`}
        ${b.dirs.map((d) => html`<div class="hv" onClick=${() => send('browse_nav', { dir: d })} style="padding:6px 14px;cursor:pointer;font:11.5px ${MONO};color:var(--tx)">▸ ${d}</div>`)}
        ${!b.error && !b.dirs.length && html`<div style="padding:10px 14px;color:var(--faint);font-size:11.5px">no subfolders</div>`}
      </div>
      <div style="display:flex;gap:8px;justify-content:flex-end;padding:10px 14px;border-top:1px solid var(--bd)">
        <span class="hv" onClick=${() => send('browse_close')} style="${btn.ghost}font-size:11.5px;padding:6px 14px;border-radius:6px;cursor:pointer">Cancel</span>
        <span class="hv-b" onClick=${() => send('browse_select')} style="background:var(--acc);color:#fff;font-weight:600;font-size:11.5px;padding:6px 14px;border-radius:6px;cursor:pointer">Select this folder</span>
      </div>
    </div>
  </div>`;
}

// -------------------------------------------------------------------- app --
// The procedures marked grade: production, each with the firmware files it
// asks for and a Start button. The column on the right is the person at the
// bench's: what the procedure asks of them, how far it is, and the prompt
// when it waits for them — the same box the Tests page shows.
function ProductionPage({ s }) {
  const procs = s.production || [];
  const run = s.mc.teach && s.mc.teach.file ? s.mc.teach : null;
  const files = (s.swdl.fw || []).filter((f) => f.known && f.disk).map((f) => [f.file, f.file]);
  const sel = `border:1px solid var(--inp);background:var(--panel);color:var(--tx);border-radius:5px;padding:4px 8px;font:12px ${MONO};outline:none;flex:1;min-width:0`;
  const downloads = run && s.swdl.run ? Object.keys(s.swdl.prog) : [];
  return html`
  <div style="flex:1;display:flex;min-height:0">
    <div style="flex:1;overflow:auto;padding:16px 18px;display:flex;flex-direction:column;gap:14px">
      ${!procs.length && html`<div style="color:var(--faint);font-size:12px;line-height:1.5">No production procedures installed. A vendor package brings them as flow files marked <span style="font-family:${MONO}">grade: production</span>.</div>`}
      ${procs.map((p) => {
        const missing = p.inputs.filter((i) => !i.value).map((i) => i.label);
        const why = !s.connected ? 'connect the interface first'
          : s.mc.teach || s.scanBusy || s.tests.running || s.swdl.run ? 'the bench is busy'
          : missing.length ? `choose ${missing.join(', ')} first` : '';
        return html`
        <div style="background:var(--panel);border:1px solid var(--bd);border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:10px">
          <div style="display:flex;align-items:center;gap:10px">
            <span style="font-weight:600;font-size:13px">${p.name}</span>
            <span style="font:10.5px ${MONO};color:var(--faint)">${p.file}</span>
            ${p.last && html`<span style="margin-left:auto;font-size:11.5px;font-weight:600;color:${p.last.ok ? 'var(--grn)' : 'var(--red)'}">${p.last.ok ? '✓' : '⚠'} ${p.last.text}</span>`}
          </div>
          ${p.inputs.map((i) => html`
            <div style="display:flex;align-items:center;gap:10px">
              <span style="width:130px;flex:none;font-size:11px;color:var(--dim);font-weight:600">${i.label}</span>
              <${OptionSelect} value=${i.value} options=${[['', '— choose a file —'], ...files]} style=${sel}
                onPick=${(v) => send('flow_input', { file: p.file, name: i.name, value: v })} />
            </div>`)}
          <div style="display:flex;align-items:center;gap:10px">
            <span class="hv-b" onClick=${() => !why && send('flow_run', { file: p.file })} title=${why || `Runs ${p.file}`}
              style="background:${why ? 'var(--faint)' : 'var(--grn)'};color:#fff;font-weight:600;padding:8px 22px;border-radius:7px;cursor:pointer">▶ Start</span>
            ${why && html`<span style="font-size:11px;color:var(--faint)">${why}</span>`}
          </div>
        </div>`;
      })}
    </div>
    <div style="width:300px;flex:none;border-left:1px solid var(--bd);background:var(--panel);display:flex;flex-direction:column;padding:14px 16px;gap:12px;overflow:auto">
      <div style="font-weight:600;font-size:13px">${run ? run.name : 'Instructions'}</div>
      ${s.tests.manual && html`<${OperatorPrompt} p=${s.tests.manual} what=${run ? run.name : ''} />`}
      ${run ? html`
        ${run.say && html`<div style="font-size:14px;font-weight:600;line-height:1.4">${run.say}</div>`}
        <div style="border:1px solid var(--bd);border-radius:8px;padding:10px 12px;background:var(--panel2);display:flex;flex-direction:column;gap:6px">
          <div style="display:flex;justify-content:space-between;font-size:11.5px;color:var(--mid)"><span>step</span><span>${run.step} / ${run.of}</span></div>
          <div style="height:6px;border-radius:3px;background:var(--bd);overflow:hidden"><span style="display:block;width:${run.of ? Math.round(100 * run.step / run.of) : 0}%;height:100%;background:var(--acc);transition:width .4s"></span></div>
          <div title=${run.text} style="font:10.5px ${MONO};color:var(--dim);line-height:1.6;min-height:34px;overflow:hidden">${run.text}</div>
          ${downloads.map((n) => html`
            <div style="font:10.5px ${MONO};color:var(--mid)">node ${String(n).padStart(2, '0')} · ${s.swdl.phase[n] || 'download'} · ${s.swdl.prog[n]} %</div>
            <div style="height:4px;border-radius:2px;background:var(--bd);overflow:hidden"><span style="display:block;width:${s.swdl.prog[n]}%;height:100%;background:var(--grn)"></span></div>`)}
        </div>
        <span class="hv" onClick=${() => send('mc_teach_abort')} style="border:1px solid var(--inp);color:var(--red);font-weight:600;padding:6px 12px;border-radius:7px;cursor:pointer;text-align:center">■ Abort</span>`
      : procs.map((p) => p.desc && html`
        <div style="display:flex;flex-direction:column;gap:4px">
          ${procs.length > 1 && html`<div style="font-size:11px;color:var(--dim);font-weight:600">${p.name}</div>`}
          <div style="font-size:12px;color:var(--mid);line-height:1.55;white-space:pre-line">${p.desc}</div>
        </div>`)}
    </div>
  </div>`;
}

function App() {
  const s = useServerState();
  const view = localStorage.getItem('cb-view') === 'prod' ? 'prod' : 'dev';
  const [ui, setUi] = useState({
    view,
    page: view === 'prod' ? 'production' : 'setup',
    theme: localStorage.getItem('cb-theme') || 'light',
    menuNode: null,
    menuEds: false,
    logOpen: true,
    objGroup: 'manu',
    testFilter: '',
    resultFilter: '',
  });
  useEffect(() => { localStorage.setItem('cb-theme', ui.theme); }, [ui.theme]);
  useEffect(() => { localStorage.setItem('cb-view', ui.view); }, [ui.view]);
  const setView = (v) => setUi({ ...ui, view: v,
    page: v === 'prod' ? 'production' : ui.page === 'production' ? 'setup' : ui.page });

  if (!s) {
    return html`<div style="height:100vh;display:grid;place-items:center;background:#f5f6f8;color:#7a8494;font:13px 'IBM Plex Sans',system-ui,sans-serif">Connecting to CANopen Bench server…</div>`;
  }

  const dark = ui.theme === 'dark';
  const selDevs = s.devices.filter((d) => d.sel);
  const edsCur = selDevs[0] ? selDevs[0].eds : 'no device selected';
  const adapterInfo = s.adapters.find((a) => a.key === s.adapter);
  const titles = {
    setup: ['Setup', 'workspace · interface · machine control'],
    production: ['Production', 'procedures from the installed packages'],
    objects: ['Object Access', 'EDS: ' + edsCur],
    tests: ['System Tests', s.tests.activeSuite ? 'suite: ' + s.tests.activeSuite : 'no suite loaded'],
    swdl: ['Software Download', 'SDO serial · PDO parallel'],
    trace: ['CAN Trace', s.connected ? 'live' : 'offline'],
    about: ['About', 'project · docs · license'],
  };
  const logFg = { emcy: 'var(--red)', emcy0: 'var(--red)', nmt: 'var(--acc)', test: 'var(--amb)' };
  const logs = s.logs.slice(-30).reverse();

  return html`
  <div data-theme=${ui.theme} style="display:flex;height:100vh;min-height:780px;min-width:1400px;background:var(--bg);color:var(--tx);font-size:12.5px">
    <${Sidebar} s=${s} ui=${ui} setUi=${setUi} />
    <div style="flex:1;display:flex;flex-direction:column;min-width:0;min-height:0">
      <div style="height:52px;flex:none;background:var(--panel);border-bottom:1px solid var(--bd);display:flex;align-items:center;gap:14px;padding:0 18px">
        <span style="font-weight:600;font-size:14px">${titles[ui.page][0]}</span>
        <span style="font:11px ${MONO};color:var(--dim);background:var(--chip);padding:3px 8px;border-radius:5px">${titles[ui.page][1]}</span>
        <div style="margin-left:auto;display:flex;align-items:center;gap:12px">
          ${(() => {
            const cycRows = (s.raw || []).filter((r) => r.run).length;
            const parts = [];
            if (cycRows) parts.push(`${cycRows} cyclic row${cycRows > 1 ? 's' : ''}`);
            if (s.sync.run) parts.push(`SYNC every ${s.sync.ms} ms`);
            if (!parts.length) return '';
            return html`<span class="hv" onClick=${() => setUi({ ...ui, view: cycRows ? 'dev' : ui.view, page: cycRows ? 'objects' : 'setup' })}
              title="Cyclic transmit active: ${parts.join(' · ')} — runs server-side until stopped or the bus disconnects. Click to open the controls."
              style="white-space:nowrap;border:1px solid var(--acc-bd);background:var(--acc-soft);color:var(--acc);font:600 10.5px ${MONO};padding:4px 10px;border-radius:9px;cursor:pointer">⟳ TX ${parts.join(' · ')}</span>`;
          })()}
          <span style="display:flex;border:1px solid var(--inp);border-radius:6px;overflow:hidden;font:600 11px 'IBM Plex Sans'">
            ${[['dev', 'Development'], ['prod', 'Production']].map(([v, label]) => html`
              <span class=${ui.view === v ? '' : 'hv'} onClick=${() => ui.view !== v && setView(v)}
                title=${v === 'prod' ? 'The production procedures, without Objects, Tests and Trace' : 'Every page'}
                style="padding:5px 10px;cursor:pointer;background:${ui.view === v ? 'var(--acc)' : 'transparent'};color:${ui.view === v ? '#fff' : 'var(--mid)'}">${label}</span>`)}
          </span>
          <span class="hv" onClick=${() => setUi({ ...ui, theme: dark ? 'light' : 'dark' })} title="Toggle theme"
            style="width:28px;height:28px;display:grid;place-items:center;border:1px solid var(--inp);border-radius:6px;cursor:pointer;color:var(--mid);font-size:13px">${dark ? '☀' : '☾'}</span>
          ${toggle(s.connected, s.connected ? 'Connected' : 'Disconnected', () => send('connect_toggle'),
            s.connected ? `${adapterInfo.iface} is open — click to close it and release the adapter`
                        : `${adapterInfo.iface} is closed — click to open it`)}
        </div>
      </div>

      ${ui.page === 'production' && html`<${ProductionPage} s=${s} />`}
      ${ui.page === 'setup' && html`<${SetupPage} s=${s} />`}
      ${ui.page === 'objects' && html`<${ObjectsPage} s=${s} ui=${ui} setUi=${setUi} />`}
      ${ui.page === 'tests' && html`<${TestsPage} s=${s} ui=${ui} setUi=${setUi} />`}
      ${ui.page === 'swdl' && html`<${SwdlPage} s=${s} />`}
      ${ui.page === 'trace' && html`<${TracePage} s=${s} />`}
      ${ui.page === 'about' && html`<${AboutPage} />`}
      ${s.browse && html`<${BrowseDialog} b=${s.browse} />`}
      <${AskDialog} />

      <${ActionRefused} />
      <div style="flex:none;border-top:1px solid var(--bd);background:var(--panel);display:flex;flex-direction:column">
        <div class="hv" onClick=${() => setUi({ ...ui, logOpen: !ui.logOpen })} style="display:flex;align-items:center;gap:10px;padding:6px 18px;cursor:pointer">
          <span style="font-weight:600;font-size:11.5px">State log</span>
          ${s.emcyNew > 0 && html`<span onClick=${(e) => { e.stopPropagation(); send('emcy_ack'); }}
            style="font-weight:600;font-size:10.5px;background:var(--red-soft);color:var(--red);padding:2px 8px;border-radius:9px">EMCY ${s.emcyNew} new · ack</span>`}
          <span style="margin-left:auto;color:var(--faint);font-size:11px">${ui.logOpen ? 'collapse ▾' : 'expand ▴'}</span>
        </div>
        ${ui.logOpen && html`
          <div style="height:96px;overflow:auto;padding:2px 18px 8px;font:11px ${MONO};line-height:1.75;border-top:1px solid var(--bd2)">
            ${logs.map((l) => html`<div style="color:${logFg[l.type] || 'var(--mid)'}">${l.t}  ${l.msg}</div>`)}
          </div>`}
      </div>
    </div>
  </div>`;
}

render(html`<${App} />`, document.getElementById('app'));
