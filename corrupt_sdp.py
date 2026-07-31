#!/usr/bin/env python3
"""Reproduce i.MX93 boot ROM serial-download corruption caused by a concurrent GET_DESCRIPTOR.

    ./corrupt_sdp.py              stream with GET_DESCRIPTOR requests   -> expect corruption
    ./corrupt_sdp.py --control    stream with none                      -> expect a clean image

See README.md

SPDX-License-Identifier: MIT
"""

import argparse
import glob
import os
import re
import struct
import sys
import threading
import time

try:
    import hid
    import serial
    import usb.core
except ImportError as e:
    sys.exit(f"{e}\n\n"
             "Install the dependencies first:\n"
             "    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt\n\n"
             "If pip succeeded and the import still fails, the underlying C library is missing\n"
             "rather than the binding: pyusb needs libusb-1.0 and hid needs libhidapi. See\n"
             "README.md for setup instructions.")

VID, PID = 0x1FC9, 0x014E

# One HID report is 1 byte of report ID plus 1020 bytes of payload. wMaxPacketSize on the boot ROM's
# interrupt OUT EP1 is 1021, so one report is exactly one USB packet.
REPORT_ID_DATA = 0x02
REPORT_PAYLOAD = 1020

GET_DESCRIPTOR = 0x06
DIR_IN_STANDARD_DEVICE = 0x80  # bmRequestType: device-to-host, standard, recipient device
CONTROL_TIMEOUT_MS = 1000

DESC_TYPES = {"device": 0x01, "config": 0x02, "string": 0x03, "interface": 0x04,
              "endpoint": 0x05, "bos": 0x0F, "hid": 0x21, "report": 0x22, "physical": 0x23}
DESC_NAMES = {v: k.upper() for k, v in DESC_TYPES.items()}

_T0 = time.monotonic()


def log(msg):
    print(f"[{time.monotonic() - _T0:7.3f}] {msg}", flush=True)


# ------------------------------------------------------------------ the corrupting influence


def get_descriptor(dev, dtype, index, langid, wlength):
    """One GET_DESCRIPTOR on endpoint zero.

    Deliberately a raw control transfer rather than usb.util.get_string: we want exactly one request
    per call with wLength under our control, and nothing inserting requests of its own.
    """
    windex = langid if (dtype == DESC_TYPES["string"] and index) else 0
    return dev.ctrl_transfer(DIR_IN_STANDARD_DEVICE, GET_DESCRIPTOR,
                             (dtype << 8) | index, windex, wlength, CONTROL_TIMEOUT_MS)


class DescriptorRequester(threading.Thread):
    """Issue GET_DESCRIPTOR at a fixed interval while the stream runs."""

    def __init__(self, dev, opt):
        super().__init__(daemon=True)
        self.dev, self.opt = dev, opt
        self.stop = threading.Event()
        self.ok = self.failed = 0
        self.last_len = None

    def run(self):
        if self.stop.wait(self.opt.start_delay_ms / 1000):
            return
        name = DESC_NAMES.get(self.opt.desc_type, hex(self.opt.desc_type))
        while not self.stop.wait(self.opt.interval_ms / 1000):
            try:
                data = get_descriptor(self.dev, self.opt.desc_type, self.opt.desc_index,
                                      self.opt.langid, self.opt.wlength)
            except usb.core.USBError as e:
                self.failed += 1
                if self.opt.verbose:
                    log(f"  GET_DESCRIPTOR({name}, {self.opt.desc_index}) failed: {e}")
                continue
            self.ok += 1
            self.last_len = len(data)
            if self.opt.verbose:
                head = " ".join(f"{b:02x}" for b in data[:16])
                log(f"  GET_DESCRIPTOR({name}, {self.opt.desc_index}) -> {len(data)} bytes: {head}"
                    f"{'...' if len(data) > 16 else ''}")


# ------------------------------------------------------------------ SPL's console


class SerialCapture(threading.Thread):
    """Record SPL's console while the boot runs."""

    def __init__(self, port, path, baud=115200):
        super().__init__(daemon=True)
        self.port, self.path, self.baud = port, path, baud
        self.stop = threading.Event()
        self.text = bytearray()
        self.error = None

    def run(self):
        try:
            with serial.Serial(self.port, self.baud, timeout=0.1) as ser, \
                 open(self.path, "wb", buffering=0) as fh:
                while not self.stop.is_set():
                    data = ser.read(4096)
                    if data:
                        self.text += data
                        fh.write(data)
        except Exception as e:
            self.error = e

    def decoded(self):
        return self.text.decode("utf-8", errors="replace").replace("\0", "")


def find_uart():
    """Locate the board's debug serial port.

    The bridge usually exposes more than one CDC interface and only one carries LPUART1, so name
    every candidate. A wrong guess is loud rather than silent: the capture comes up empty and this
    script says so instead of reporting a clean boot.
    """
    found = sorted(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/ttyACM*")
                   + glob.glob("/dev/ttyUSB*"))
    if not found:
        return None
    if len(found) > 1:
        log(f"serial candidates: {' '.join(found)} - using {found[0]} (override with --uart)")
    return found[0]


# ------------------------------------------------------------------ the main download stream


def stream(device, img, opt):
    nreports = -(-len(img) // REPORT_PAYLOAD)
    log(f"streaming {len(img)} bytes ({len(img) / 1048576:.2f} MiB) as {nreports} reports "
        f"via the OS HID driver")

    start = time.monotonic()
    for n in range(nreports):
        chunk = img[n * REPORT_PAYLOAD:(n + 1) * REPORT_PAYLOAD]
        # A short final chunk still goes out as a full-size report: the report size is fixed by the
        # HID descriptor, and the ROM takes the length it wants from the container header.
        report = bytes([REPORT_ID_DATA]) + chunk.ljust(REPORT_PAYLOAD, b"\0")
        try:
            device.write(report)
        except Exception as e:
            print(f"\nSTREAM ABORTED at report {n} of {nreports}: {e}", file=sys.stderr)
            print("""
This may be the second, distinct symptom rather than a host bug: at a high enough request rate the
OUT endpoint stops responding entirely instead of merely corrupting the payload. An aborted download
yields no per-image verdicts, since SPL never receives a complete image. Use a lower rate
(--interval-ms 200 gave one damaged image per request on our board), or keep the rate and let the
download establish itself first with --start-delay-ms 1500.""", file=sys.stderr)
            return False
        if opt.report_delay_us and (n + 1) % opt.delay_every == 0:
            time.sleep(opt.report_delay_us / 1e6)

    elapsed = time.monotonic() - start
    log(f"sent {nreports} reports in {elapsed:.3f} s ({len(img) / 1048576 / elapsed:.2f} MiB/s)")
    return True


# ------------------------------------------------------------------ the verdict


def report_verdict(text):
    """Decode SPL's console output. Returns True if corruption was seen, None if unscoreable."""
    summary = re.findall(r"PROBE-COMPLETE images=(\d+) ok=(\d+) bad=(\d+)", text)
    if not summary:
        print("SPL printed no PROBE-COMPLETE line. Either the capture was truncated, or the SPL in")
        print("this probe is not the patched one. Full console output is in the log.")
        return None
    total, ok, bad = (int(x) for x in summary[-1])
    if ok + bad != total:
        print(f"SPL reported {ok}+{bad} verdicts for {total} images - the capture is incomplete, so")
        print("this boot must not be scored.")
        return None

    print(f"SPL verified {total} images: {ok} ok, {bad} DAMAGED")

    for img, nbad, first, span in re.findall(
            r"RAMP-EXTENT image(\d+): (\d+) of \d+ words bad, offsets (0x[0-9a-f]+)"
            r"\.\.0x[0-9a-f]+ \(span (\d+) bytes\)", text):
        print(f"\n  image{img}: {nbad} words wrong over {span} bytes, starting at {first}")

    # The bytes SPL reports are a USB descriptor. Printing them as text is the point: it is what
    # shows the payload was overwritten with ROM descriptor state rather than merely being wrong.
    odd = re.findall(r"off 0x[0-9a-f]+\s+got (0x[0-9a-f]{16})\s+want 0x[0-9a-f]{16}\s+\w+", text)
    if odd:
        raw = b"".join(int(g, 16).to_bytes(8, "little") for g in odd)
        # 33 bytes: a string descriptor is 34 (bLength + bDescriptorType + 32 of UTF-16LE) and
        # bLength is never written.
        desc = raw[:33]
        printable = "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in desc)
        print(f"\n  the {len(desc)} bytes that replaced the payload:")
        print("    " + " ".join(f"{b:02x}" for b in desc))
        print(f'    as text: "{printable}"')
        if desc[:1] == b"\x03":
            # 0x03 is bDescriptorType = STRING; bytes 1..32 are 16 UTF-16LE characters.
            s = "".join(chr(b) for b in desc[1:33:2] if 0x20 <= b < 0x7F)
            print(f'\n  decoded: bDescriptorType 0x03 (STRING), text "{s}"')
            print("  That is a USB string descriptor from the boot ROM, written over the boot image.")
            print("  bLength is absent, so the write began one byte into the descriptor.")

    print()
    if bad:
        print("REPRODUCED: the image in DRAM is not the image that was sent.")
    else:
        print("Clean - every image arrived intact. With --control that is the expected result;")
        print("without it, check that nothing else on the host is enumerating USB.")
    return bad > 0


def list_descriptors(dev, langid):
    """Show what the device serves, so --desc-index can be chosen from fact.

    Run this only with the board in serial-download mode. On a booted or halted board the host
    answers some indices from its own cache and others time out, which looks like a device serving a
    strange subset of descriptors.
    """
    try:
        dd = bytes(get_descriptor(dev, DESC_TYPES["device"], 0, 0, 18))
        idv, idp = struct.unpack_from("<HH", dd, 8)
        print(f"device descriptor: idVendor {idv:04x} idProduct {idp:04x}")
        print(f"  iManufacturer {dd[14]}  iProduct {dd[15]}  iSerialNumber {dd[16]}"
              + ("   <- no standard serial string" if dd[16] == 0 else ""))
    except usb.core.USBError as e:
        print(f"device descriptor: {e}")

    print(f"\nstring descriptors (langid 0x{langid:04x}):")
    for i in range(9):
        try:
            d = bytes(get_descriptor(dev, DESC_TYPES["string"], i, langid, 4096))
        except usb.core.USBError as e:
            print(f"  index {i}: {e}")
            continue
        text = "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in d[2::2])
        print(f'  index {i}: {len(d)} bytes  bLength {d[0]} '
              f'bDescriptorType 0x{d[1]:02x}  "{text}"')

    print("\nother descriptors:")
    for name in ("device", "config", "bos"):
        try:
            d = get_descriptor(dev, DESC_TYPES[name], 0, 0, 4096)
            print(f"  {name:<7} {len(d)} bytes")
        except usb.core.USBError as e:
            print(f"  {name:<7} {e}")


# ------------------------------------------------------------------ main


def desc_type(value):
    if value in DESC_TYPES:
        return DESC_TYPES[value]
    try:
        return int(value, 0)  # also accept a raw number, for a vendor descriptor
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"unknown descriptor type {value!r}; use one of {', '.join(DESC_TYPES)} or a number")


def main():
    ap = argparse.ArgumentParser(
        description="Reproduce i.MX93 serial-download corruption via a concurrent GET_DESCRIPTOR.",
        epilog="See README.md for the measured behaviour and the descriptor sweep.")
    ap.add_argument("--control", action="store_true",
                    help="issue no descriptor requests; expect a clean image")
    ap.add_argument("--probe", default="probe.bin", help="image to stream (default probe.bin)")
    ap.add_argument("--uart", help="SPL's console device (default: autodetected)")
    ap.add_argument("--log", default="spl-console.log", help="where to write SPL's console output")
    ap.add_argument("--timeout", type=float, default=60,
                    help="seconds to wait for SPL to finish (default 60)")
    ap.add_argument("--interval-ms", type=float, default=200,
                    help="ms between descriptor requests (default 200)")
    ap.add_argument("--start-delay-ms", type=float, default=1500,
                    help="hold off this long after the stream starts (default 1500)")
    ap.add_argument("--desc-type", type=desc_type, default=DESC_TYPES["string"],
                    help=f"{'|'.join(DESC_TYPES)} or a raw number (default string)")
    ap.add_argument("--desc-index", type=lambda s: int(s, 0), default=4,
                    help="descriptor index (default 4 - the SoC UID string on i.MX93)")
    ap.add_argument("--langid", type=lambda s: int(s, 0), default=0x0409,
                    help="language ID for string descriptors (default 0x0409)")
    ap.add_argument("--wlength", type=lambda s: int(s, 0), default=4096,
                    help="wLength to request (default 4096; the device returns what it has)")
    ap.add_argument("--report-delay-us", type=float, default=0,
                    help="pause this long after a report, to pace the stream")
    ap.add_argument("--delay-every", type=int, default=1,
                    help="apply that pause only every Nth report")
    ap.add_argument("--no-capture", action="store_true",
                    help="do not read SPL's console; just stream and exit")
    ap.add_argument("--list-descriptors", action="store_true",
                    help="dump what the device serves, and exit")
    ap.add_argument("--verbose", "-v", action="store_true")
    opt = ap.parse_args()

    if opt.control:
        opt.interval_ms = 0
    if opt.delay_every < 1:
        ap.error("--delay-every must be >= 1")

    if opt.list_descriptors:
        dev = usb.core.find(idVendor=VID, idProduct=PID)
        if dev is None:
            sys.exit(f"no {VID:04x}:{PID:04x} found - put the board in serial-download mode")
        list_descriptors(dev, opt.langid)
        return 0

    try:
        with open(opt.probe, "rb") as f:
            img = f.read()
    except OSError as e:
        sys.exit(f"cannot read {opt.probe}: {e}")
    # Sanity check this really is an AHAB container: tag 0x87 at offset 3.
    if len(img) < 32 or img[3] != 0x87:
        sys.exit(f"{opt.probe} does not look like an AHAB container "
                 f"(byte 3 is 0x{img[3]:02x}, expected 0x87)")

    uart = opt.uart or (None if opt.no_capture else find_uart())
    if not opt.no_capture and not uart:
        sys.exit("no serial port found for SPL's console. Connect the board's debug USB-C port, or\n"
                 "pass --uart /dev/... explicitly, or --no-capture to skip reading it.")

    print(f"probe:   {opt.probe} ({len(img) / 1048576:.2f} MiB)")
    print(f"arm:     {'control - no descriptor requests' if opt.control else f'GET_DESCRIPTOR({DESC_NAMES.get(opt.desc_type, opt.desc_type)}, index {opt.desc_index}) every {opt.interval_ms:g} ms'}")
    if uart:
        print(f"console: {uart}")
    print()

    # Power-cycle into serial-download mode. POWER_CYCLE lets a rig do it programmatically; without
    # it, ask, because streaming to a board that has already booted produces an unscoreable run that
    # looks like a tool failure.
    cycle = os.environ.get("POWER_CYCLE")
    if cycle:
        os.system(f"{cycle} >/dev/null 2>&1")
    else:
        input("Power-cycle the board into serial-download mode, then press Enter: ")

    # Open the requester handle *after* the cycle: the device re-enumerates, so a handle acquired
    # earlier is stale and every control transfer through it fails. That failure is quiet - the run
    # completes and reports a clean image - so it would read as "the bug did not reproduce".
    dev = None
    for _ in range(20):
        dev = usb.core.find(idVendor=VID, idProduct=PID)
        if dev is not None and (not uart or os.path.exists(uart)):
            break
        time.sleep(1)
    if dev is None:
        sys.exit(f"no {VID:04x}:{PID:04x} after the power cycle - is the board in "
                 "serial-download mode?")

    capture = None
    if uart:
        capture = SerialCapture(uart, opt.log)
        capture.start()
        time.sleep(1)  # let the port open before anything is streamed into it
        if capture.error:
            sys.exit(f"cannot read {uart}: {capture.error}")

    try:
        device = hid.Device(VID, PID)
    except Exception as e:  # noqa: BLE001 - hid's exception type varies between versions
        sys.exit(f"cannot open {VID:04x}:{PID:04x} as a HID device: {e}\n"
                 "On Linux the data path is hidraw: run as root or install the udev rule from\n"
                 "README.md. On macOS no privilege is needed - if this fails, check that nothing\n"
                 "else has captured the device exclusively.")

    requester = None
    if opt.interval_ms > 0:
        requester = DescriptorRequester(dev, opt)
        requester.start()

    try:
        ok = stream(device, img, opt)
    finally:
        if requester:
            requester.stop.set()
            requester.join(timeout=CONTROL_TIMEOUT_MS / 1000 + 1)
        device.close()

    if requester:
        log(f"descriptor requests issued: {requester.ok} ok, {requester.failed} failed")
        if requester.ok == 0 and requester.failed:
            print(f"\nAll {requester.failed} descriptor requests failed, so this run tested nothing -"
                  " it is not\na clean result. The board may not have been in serial-download mode,"
                  " or the handle\nwent stale across a re-enumeration.", file=sys.stderr)
            return 1
    else:
        log("descriptor requests issued: 0")

    if not capture:
        return 0 if ok else 1

    # SPL prints a verdict per image, then PROBE-COMPLETE, then halts. Stop as soon as that appears
    # rather than waiting out the whole window.
    if ok:
        deadline = time.monotonic() + opt.timeout
        while time.monotonic() < deadline:
            if "PROBE-COMPLETE" in capture.decoded():
                break
            time.sleep(0.25)
    capture.stop.set()
    capture.join(timeout=2)

    print()
    if capture.error:
        sys.exit(f"reading {uart} failed: {capture.error}")
    if not ok:
        return 1
    if not capture.text:
        print(f"the stream completed but no console output was captured.", file=sys.stderr)
        print(f"Check that {uart} is the port carrying LPUART1.", file=sys.stderr)
        return 1

    verdict = report_verdict(capture.decoded())
    print(f"\nfull console output: {opt.log}")
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
