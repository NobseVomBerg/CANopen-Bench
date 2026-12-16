# SPDX-License-Identifier: MIT
"""``can.BusABC`` implementation for the CPC-USB/ARM7, driven directly over
native USB bulk transfers via pyusb — no vendor DLL, no COM-port framing.

On Windows the device must be bound to the libusb-win32 driver instead of
the vendor's. A one-time step with `Zadig <https://zadig.akeo.ie/>`_ (select
the CPC-USB device, driver = libusb-win32) does this and installs the
``libusb0.dll`` pyusb talks to. WinUSB does not work for this adapter: its
device descriptor says it is 20 bytes long where USB says 18, and both
libusb 1.0 (from 1.0.24) and Windows' own winusb.dll refuse the device for
it. Seen on two adapters (device release 1.00) in 2026-12.
"""
from __future__ import annotations

import logging
import sys
from typing import Any

import can
import usb.core
import usb.util
from can.exceptions import CanInitializationError, CanOperationError

from . import protocol as p

logger = logging.getLogger(__name__)


#: what libusb-win32 returns for a transfer that timed out; pyusb's libusb0
#: backend passes it on as a plain USBError on Windows
_LIBUSB0_TIMEOUT = -116


def _usb_backend():
    """The pyusb backend that reaches the adapter: libusb-win32 on Windows
    (see the module docstring), else libusb 1.0 — from the libusb-package
    wheel where it is installed, otherwise None, which leaves pyusb to its
    own search for the system's."""
    if sys.platform == "win32":
        import usb.backend.libusb0

        backend = usb.backend.libusb0.get_backend()
        if backend is None:
            raise CanInitializationError(
                "libusb0.dll not found. Bind the CPC-USB to the libusb-win32 driver "
                "with Zadig; that installs it."
            )
        return backend
    try:
        import libusb_package
    except ImportError:
        return None
    return libusb_package.get_libusb1_backend()


# Adapters this process has open, (USB bus, address) -> serial number. Under
# WinUSB a device can be opened only once, even within one process, so an
# adapter that is open cannot be asked for its number again.
_OPEN: dict[tuple[int, int], str | None] = {}


def _find_all(**filters: Any) -> list:
    try:
        return list(
            usb.core.find(
                find_all=True,
                backend=_usb_backend(),
                idVendor=p.VENDOR_ID,
                idProduct=p.PRODUCT_ID_ARM7,
                **filters,
            )
        )
    except usb.core.NoBackendError as exc:
        raise CanInitializationError(
            "pyusb finds no libusb: install the system's libusb-1.0."
        ) from exc


def _serial_of(dev) -> tuple[str | None, bool]:
    """``(serial, asked)``: ``asked`` is False when the adapter could not be
    asked (typically open in another program), True when the answer stands,
    including "has no serial number". Releases nothing itself."""
    key = (dev.bus, dev.address)
    if key in _OPEN:
        return _OPEN[key], True
    if not dev.iSerialNumber:
        return None, True
    try:
        return usb.util.get_string(dev, dev.iSerialNumber).strip(), True
    except (usb.core.USBError, NotImplementedError, ValueError):
        return None, False


def _release(dev) -> None:
    # get_string opens the device and pyusb keeps it open; an adapter we only
    # asked must be free for other programs again. Ours stay open.
    if (dev.bus, dev.address) not in _OPEN:
        usb.util.dispose_resources(dev)


class CpcUsbBus(can.BusABC):
    """One instance per attached CPC-USB/ARM7 adapter.

    :param channel: informational only (there is currently one supported
        product, identified purely by USB vendor/product ID); accepted for
        interface-uniformity with other python-can backends.
    :param bitrate: CAN bus bitrate in bit/s.
    :param serial: the adapter's USB serial number; without it the first
        adapter found is opened, as before.
    :param bus: restrict device lookup to this USB bus number.
    :param address: restrict device lookup to this USB device address.
    """

    def __init__(
        self,
        channel: Any = None,
        bitrate: int = 500_000,
        serial: str | int | None = None,
        bus: int | None = None,
        address: int | None = None,
        **kwargs: Any,
    ) -> None:
        filters: dict[str, Any] = {}
        if bus is not None:
            filters["bus"] = bus
        if address is not None:
            filters["address"] = address

        devs = _find_all(**filters)
        if not devs:
            raise CanInitializationError(
                "No CPC-USB/ARM7 found (USB vendor 0x12D6 / product 0x0444). "
                "On Windows, bind the device to libusb-win32 with Zadig first."
            )

        wanted = None if serial is None else str(serial).strip()
        name = "CPC-USB/ARM7"
        if wanted is None:
            dev = devs[0]
        else:
            dev = self._pick(devs, wanted)
            name += f" (serial number {wanted})"
        if (dev.bus, dev.address) in _OPEN:
            raise CanInitializationError(f"{name} is already open in this program.")

        try:
            # an adapter another program has open is configured already, and
            # configuring it again would be done to that program's connection
            try:
                dev.get_active_configuration()
            except usb.core.USBError:
                dev.set_configuration()
        except usb.core.USBError as exc:
            _release(dev)
            raise CanInitializationError(f"Could not configure {name}: {exc}") from exc
        try:
            # claimed here rather than by pyusb at the first write: this is
            # where an adapter in use says so
            usb.util.claim_interface(dev, 0)
        except usb.core.USBError as exc:
            _release(dev)
            text = f"{name} is in use: another program has it open."
            if sys.platform != "win32":
                text += (
                    " On Linux also: the kernel's ems_usb driver holds it,"
                    " or this user may not open it."
                )
            raise CanInitializationError(text) from exc

        try:
            self._init_device(dev, wanted, channel, bitrate, kwargs)
        except BaseException:
            _release(dev)
            raise
        _OPEN[(dev.bus, dev.address)] = self.serial

    @staticmethod
    def _pick(devs: list, wanted: str):
        """The first adapter whose serial number is ``wanted``; the others are
        released again."""
        chosen = None
        seen: list[tuple[str | None, bool]] = []
        try:
            for d in devs:
                sn, asked = _serial_of(d)
                seen.append((sn, asked))
                if asked and sn == wanted:
                    chosen = d
                    break
        finally:
            for d in devs:
                if d is not chosen:
                    _release(d)
        if chosen is not None:
            return chosen
        found = sorted(f"'{sn}'" for sn, asked in seen if asked and sn is not None)
        text = f"No CPC-USB/ARM7 with serial number '{wanted}'. Found: {', '.join(found) or 'none'}."
        unasked = sum(1 for _, asked in seen if not asked)
        if unasked:
            text += f" {unasked} more cannot be asked: open in another program."
        nameless = sum(1 for sn, asked in seen if asked and sn is None)
        if nameless:
            text += f" {nameless} without a serial number."
        raise CanInitializationError(text)

    def _init_device(self, dev, wanted: str | None, channel: Any, bitrate: int, kwargs: dict) -> None:
        self._dev = dev
        self.serial: str | None = wanted if wanted is not None else _serial_of(dev)[0]
        self.channel_info = str(channel) if channel is not None else "CPC-USB/ARM7"
        self._can_protocol = can.CanProtocol.CAN_20
        self._rx_queue: list[p.RxMessage] = []

        # Bring the SJA1000 controller up: reset -> configure bit-timing -> enable
        # RX notifications -> normal mode. The order is the controller's, not a
        # choice — bit timing only latches while in reset (PROTOCOL.md).
        self._write_mode(p.SJA1000_MOD_RESET)
        btr0, btr1 = p.bitrate_to_btr(bitrate)
        self._write_mode(p.SJA1000_MOD_RESET, btr0=btr0, btr1=btr1)

        for control_value in (
            p.CONTR_CAN_MESSAGE | p.CONTR_CONT_ON,
            p.CONTR_CAN_STATE | p.CONTR_CONT_ON,
            p.CONTR_BUS_ERROR | p.CONTR_CONT_ON,
        ):
            self._bulk_write(p.encode_control_cmd(control_value))

        self._write_mode(p.SJA1000_MOD_NORMAL, btr0=btr0, btr1=btr1)

        super().__init__(channel=channel, **kwargs)

    @staticmethod
    def _detect_available_configs() -> list[dict]:
        """python-can's ``can.detect_available_configs("cpcusb")``. Adapters
        without a readable serial number (none, or open in another program)
        are left out - without one there is nothing to name them by."""
        try:
            devs = _find_all()
        except CanInitializationError:
            return []
        configs = []
        for dev in devs:
            sn, _ = _serial_of(dev)
            if sn:
                configs.append({"interface": "cpcusb", "serial": sn})
            _release(dev)
        return configs

    # -- low level ------------------------------------------------------------
    def _bulk_write(self, buf: bytes) -> None:
        try:
            self._dev.write(p.BULK_EP_OUT, buf, timeout=1000)
        except usb.core.USBError as exc:
            raise CanOperationError(f"CPC-USB bulk write failed: {exc}") from exc

    def _write_mode(self, mode: int, *, btr0: int = 0, btr1: int = 0) -> None:
        self._bulk_write(p.encode_can_params(mode=mode, btr0=btr0, btr1=btr1))

    # -- python-can BusABC interface -------------------------------------------
    def send(self, msg: can.Message, timeout: float | None = None) -> None:
        frame = p.encode_can_frame(
            msg.arbitration_id,
            bytes(msg.data),
            msg.dlc,
            is_extended=msg.is_extended_id,
            is_remote=msg.is_remote_frame,
        )
        self._bulk_write(frame)

    def _recv_internal(self, timeout: float | None) -> tuple[can.Message | None, bool]:
        if not self._rx_queue:
            timeout_ms = 1 if not timeout else max(1, round(timeout * 1000))
            try:
                raw = self._dev.read(p.BULK_EP_IN, p.RX_BUFFER_SIZE, timeout=timeout_ms)
            except usb.core.USBTimeoutError:
                return None, False
            except usb.core.USBError as exc:
                if exc.backend_error_code == _LIBUSB0_TIMEOUT:
                    return None, False
                raise CanOperationError(f"CPC-USB bulk read failed: {exc}") from exc
            self._rx_queue.extend(p.decode_bulk_packet(bytes(raw)))

        while self._rx_queue:
            item = self._rx_queue.pop(0)
            if isinstance(item, p.RxCanFrame):
                return (
                    can.Message(
                        arbitration_id=item.arbitration_id,
                        data=item.data,
                        dlc=item.dlc,
                        is_extended_id=item.is_extended,
                        is_remote_frame=item.is_remote,
                        channel=self.channel_info,
                    ),
                    False,
                )
            # CAN-state / bus-error / overrun notifications: log and keep polling.
            logger.debug("CPC-USB status message: %r", item)

        return None, False

    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        try:
            self._write_mode(p.SJA1000_MOD_RESET)
        except CanOperationError:
            pass
        _OPEN.pop((self._dev.bus, self._dev.address), None)
        usb.util.dispose_resources(self._dev)
        super().shutdown()
