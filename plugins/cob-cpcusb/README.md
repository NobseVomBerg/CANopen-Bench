# cob-cpcusb

CPC-USB/ARM7 adapter support for [canopen-bench](https://github.com/NobseVomBerg/CANopen-Bench): a python-can
backend plus the bench's adapter-card UI, in one package. It registers
two entry points — a `can.interface` driver for any python-can user, and
a `canopen_bench.plugins` adapter card for the bench specifically.

**This is a separate distribution.** It shares the canopen-bench
repository but not its package: own `pyproject.toml`, own version, own
tests. `pip install canopen-bench` brings it along as a dependency; on
its own it is a python-can backend that needs no bench. It is also the
worked reference for what a plugin package looks like.

## Protocol

The adapter's USB protocol — identifiers, endpoints, transfer framing,
message types, SJA1000 register semantics, bit timing and the required
initialization order — is documented in [`PROTOCOL.md`](https://github.com/NobseVomBerg/CANopen-Bench/blob/main/plugins/cob-cpcusb/PROTOCOL.md).
That interface data was read off the mainline Linux driver
`drivers/net/can/usb/ems_usb.c` (© 2004–2009 EMS Dr. Thomas Wuensche),
which is its only public verified description. The implementation here
is a pyusb/libusb userspace driver against that protocol; none of the
kernel driver's own machinery (URB handling, sk_buff/netdev integration,
the Linux CAN error-frame state machine, TX queue and echo handling) has
a counterpart in it.

## License

**MIT**, see `LICENSE` — same as the canopen-bench core.

This package was GPL-2.0-only until `decode_bulk_packet` was
reimplemented against `PROTOCOL.md`; that one function had followed the
kernel driver's control flow rather than just its protocol facts. The
reasoning, and what remains in common, is written up in
[`PROTOCOL.md`](https://github.com/NobseVomBerg/CANopen-Bench/blob/main/plugins/cob-cpcusb/PROTOCOL.md#provenance-and-licensing).

## Install

```bash
pip install cob-cpcusb
pip install -e ./plugins/cob-cpcusb     # or editable, from a clone's root
```

The driver needs only python-can and pyusb:

```python
import can
bus = can.Bus(interface="cpcusb", bitrate=250_000)
```

The adapter card shows up in canopen-bench (1.x) once both are installed;
pip does not bring the bench along.

On Windows the adapter must be bound to the **libusb-win32** driver once —
a [Zadig](https://zadig.akeo.ie/) step (select the CPC-USB device, driver
= libusb-win32), which also installs the `libusb0.dll` pyusb talks to.
Not WinUSB: neither libusb 1.0 nor Windows' own WinUSB library opens this
adapter (see `PROTOCOL.md`, "USB identity and endpoints"). On Linux and
macOS pyusb needs the system's libusb-1.0 (`apt install libusb-1.0-0`,
`brew install libusb`).

## More than one adapter

Each adapter has a serial number, and `serial` opens that one; without
it the first adapter found is opened.

```python
can.detect_available_configs("cpcusb")   # [{'interface': 'cpcusb', 'serial': '8060069'}, …]
bus = can.Bus(interface="cpcusb", serial="8060069", bitrate=500_000)
```

`serial` is text or a number and is compared as text. The number is the
adapter's, so it stays the same in another USB socket and after a
restart. Two programs can hold one adapter each. An adapter another
program has open is refused with "is in use", and a serial number that
is not attached with the ones that are. In canopen-bench (from 1.0.208),
Detect on the Setup page lists the adapters and the channel field keeps
the choice as `serial=<number>`.

Run on Windows with two adapters (2026-12): a bench scan through one
while a second program holds the other, and two programs with one
adapter each, opened in both orders.

## What's in here

- `cob_cpcusb/bus.py` — `can.BusABC` implementation, driven over
  native USB bulk transfers (no vendor DLL, no COM-port framing)
- `cob_cpcusb/plugin.py` — the bench-side adapter card
  (`BenchPlugin.adapters()` / `adapter_backends()`)
- `cob_cpcusb/protocol.py` — CPC-USB wire protocol constants/framing

Both halves ship in one package deliberately: the adapter card is
meaningless without the driver it points at, and vice versa.

## Tests

```bash
pip install -e .[dev]
pytest tests/
```
