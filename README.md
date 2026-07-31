# i.MX93 Boot ROM: a GET_DESCRIPTOR during serial download silently corrupts the download

While the boot ROM API is receiving a boot image in serial-download mode, a standard
`GET_DESCRIPTOR` on endpoint zero makes the ROM write bytes of that descriptor **over the payload it
is downloading**. The transfer completes normally - no error, no stall, no indication of a problem -
but the image in DRAM has been corrupted.

The corrupt bytes in the received image appear to contain the descriptor minus the leading `bLength`
byte or, in some cases, most of the ROM's descriptor table. The behavior does not appear to be
specific to one descriptor. The symptoms could be explained by the ROM reusing the same buffer to
both receive the image and reply to the descriptor request.

`uuu` avoids this bug, perhaps unintentionally, by holding the device exclusively (unbinding the OS
HID driver) and only reading descriptors when a new device appears. However, anyone writing their
own flashing tool would likely run into this. Claiming the device exclusively is a privileged
operation (e.g. requires `sudo` on Mac) which is undesirable for a flashing tool. Unfortunately and
importantly, the `GET_DESCRIPTOR` requests need not come from the flashing software. Unless the
flashing tool is running privileged and has claimed exclusive access to the device, any process on
the machine can issue these requests on EP0 and corrupt the transfer. I hit this when an IDE plugin,
scanning USB devices periodically in a different process from the flasher, silently corrupted every
flash on that machine whenever the IDE was open.

While intentionally trying to corrupt images, I also found that at ~100 requests/second the OUT
endpoint stops responding altogether and the download aborts (`kIOReturnNotResponding`).

## The lack of an integrity check made this painful to find

Without secure boot enabled, there's no end-to-end image integrity check and the corrupted image is
executed. The substituted bytes land at random locations each time and mostly decode to valid ARM
instructions. So it does not present as a corrupt image; it presents as a program computing wrong
values into live registers, using wrong memory addresses, and branching to unexpected places,
intermittently and unreproducibly. I assumed it was a bug in our device software and it cost me a
lot of time to track down. For future devices, please consider adding end-to-end integrity
verification even when secure boot is not enabled.

## Steps to reproduce

My tests were done on a fresh FRDM i.MX 93 development board with both Mac and Linux hosts. Results
were replicated on a 2nd board with a 2nd Mac.

I've included a demo program that reproduces the issue. There's a host-side script
(`corrupt_sdp.py`) that sends a container of specially-patterned images (`probe.bin`) to the device
while also issuing a configurable stream of descriptor requests over EP0. A modified SPL
(`spl/u-boot-spl-ddr.bin`) checks the integrity of the received images. While a hash is sufficient
to detect corruption, the pattern in the image contents allows the SPL to report *which* bytes were
damaged. The SPL stops after the integrity check and does not continue the boot process. The
host-side script captures and parses the SPL UART output to summarize the result. It also saves that
output as `spl-console.log`.

The SPL was produced by applying the included patches atop the `lf-6.18.20-2.0.0` tag of
`uboot-imx`.

If you want to reproduce the included `probe.bin`, it was produced by running `build-probe.sh` from
within the `probe` directory. It includes the AHAB container, modified SPL, and 15x 512KiB synthetic
patterned test images.

**1. Install system dependencies**

```bash
# Debian/Ubuntu
sudo apt install libusb-1.0-0 libhidapi-hidraw0
# Fedora
sudo dnf install libusb1 hidapi
# macOS
brew install libusb hidapi
```

**2. Create a virtualenv and install the Python dependencies**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**3. Run the script**

Put the device in serial download mode, then :

```bash
.venv/bin/python corrupt_sdp.py --control    # no requests                 -- expect a clean image
.venv/bin/python corrupt_sdp.py              # GET_DESCRIPTOR every 200 ms -- expect corruption
```

The script output will tell you whether all images were delivered successfully or if corruption was
found:

```
SPL verified 16 images: 10 ok, 6 DAMAGED

  image7: 5 words wrong over 40 bytes, starting at 0x6d030
  image8: 5 words wrong over 40 bytes, starting at 0x78770
  ...

  the 33 bytes that replaced the payload:
    03 36 00 31 00 39 00 36 00 46 00 30 00 34 00 33 00 42 00 35 00 44 00 44 00 34 00 36 00 32 00 37 00
    as text: ".6.1.9.6.F.0.4.3.B.5.D.D.4.6.2.7."

  decoded: bDescriptorType 0x03 (STRING), text "6196F043B5DD4627"
  That is a USB string descriptor from the boot ROM, written over the boot image.
  bLength is absent, so the write began one byte into the descriptor.

REPRODUCED: the image in DRAM is not the image that was sent.
```

`corrupt_sdp.py` finds the SPL serial port itself (LPUART1 - on the FRDM board the debug USB-C
connector exposes it as a CDC device) and prompts you to power-cycle by hand unless the
`POWER_CYCLE` environment variable is set to a command that does it programmatically. `--uart`,
`--probe`, `--log` and `--timeout` override the rest.

No privilege needed on macOS. On Linux the data path is hidraw, so run as root or add:

```
# /etc/udev/rules.d/99-imx93-sdp.rules
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1fc9", ATTRS{idProduct}=="014e", MODE="0666"
SUBSYSTEM=="usb", ATTRS{idVendor}=="1fc9", ATTRS{idProduct}=="014e", MODE="0666"
```

To open the SPL serial port, you might also need to add yourself to the `tty` or `dialout` groups
depending what group your Linux distro assigns to new USB serial ports.

**Make sure nothing else on the machine is enumerating USB during the control arm** - any IDE or
device-monitoring daemon that polls will inject requests of its own. A 10-second packet capture on the
bus or a couple of clean `--control` runs should be enough of a sanity check.

### Adjustment knobs

- `--desc-type`/`--desc-index` chooses which descriptor is requested
- `--interval-ms` sets the request rate
- `--start-delay-ms` delays the initial request
- `--report-delay-us`/`--delay-every` pace the stream
- `--no-capture` skips reading the console if you would rather watch it yourself
- `--list-descriptors` dumps what the device serves, which is how to pick an index. Run that only with
the board in serial-download mode: on a booted or halted board the host answers some indices from its
own cache and others time out, which looks like a device serving a strange subset

## What's in the binary

The probe binary is a container of many synthetic (non-executable) images. Each image uses a byte
pattern where every 8-byte word encodes its own address, allowing SPL to differentiate between
displaced data (copied from somewhere else in the container), byte-level corruption, and totally
foreign data. This defect produces foreign words, and SPL prints them raw.

- `probe/mkimages.py` creates the patterned images
- `probe/build-probe.sh` uses `mkimage_imx8` (stock from NXP) to assemble them into the container

## What a damaged image looks like

Example SPL output:

```
*** SPL: IMAGE15 HASH MISMATCH ***
    dst 0xa0700000 size 0x80000 - the image in DRAM is not the image that was built
    container 8328de921299bfec6f3976c928b47bc62f093ea11377374f3979646b2a882e34c837a9beedfb010fa2637b458db332e5
    loaded    9c874ae08e1301d24fe640fe8c50a127b7ef81ff37ed84a8fca10e3b447013727f8495f7d219067fe7d1254f4a9c83bc
    src 0x88702400 (invalidated before hashing)
    source    9c874ae08e1301d24fe640fe8c50a127b7ef81ff37ed84a8fca10e3b447013727f8495f7d219067fe7d1254f4a9c83bc
    => SOURCE BAD, DESTINATION BAD
    RAMP-EXTENT image15: 5 of 65536 words bad, offsets 0x30bc0..0x30be0 (span 40 bytes)
    RAMP-CLASS  image15: zero 0 copy 0 shifted 0 garbled 1 foreign 4
      off 0x30bc0  got 0x3600390031003603  want 0x5241000f45432a17  foreign
      off 0x30bc8  got 0x3300340030004600  want 0x5241000f45432a1f  foreign
      off 0x30bd0  got 0x4400440035004200  want 0x5241000f45432a07  foreign
      off 0x30bd8  got 0x3700320036003400  want 0x5241000f45432a0f  foreign
      off 0x30be0  got 0x5241000f45432a00  want 0x5241000f45432a37  garbled
```

The `corrupt_sdp.py` script will interpret that output and decode the foreign words for you:

```
  the 33 bytes that replaced the payload:
    03 36 00 31 00 39 00 36 00 46 00 30 00 34 00 33 00 42 00 35 00 44 00 44 00 34 00 36 00 32 00 37 00
    as text: ".6.1.9.6.F.0.4.3.B.5.D.D.4.6.2.7."

  decoded: bDescriptorType 0x03 (STRING), text "6196F043B5DD4627"
  That is a USB string descriptor from the boot ROM, written over the boot image.
  bLength is absent, so the write began one byte into the descriptor.
```

The leading `0x03` byte is `bDescriptorType = STRING` and the text is `6196F043B5DD4627` - this
board's SoC UID, string index 4. That is 33 bytes where a full descriptor is 34, so `bLength` was
not written. The fifth word confirms the boundary: its own correct tag and image index
(`0x5241000f`, image 15) with only the lowest byte clobbered to `0x00`.

## Other observations

A GET_DESCRIPTOR request is necessary but not sufficient - depending on timing, not every request
results in a corruption.

At ~100 requests/s the download aborts instead, yielding no verdicts since SPL never gets a complete
image. Use a lower rate, or `--start-delay-ms`.

I tried the below descriptors at 200ms intervals (8 requests). I repeated the test at 50ms (30
requests) for strings 1, 2 and 4. This was done with a different probe containing 60 128 KiB images.

| descriptor | length | damaged/60 (8 req) | (30 req) | bytes written over the payload |
| --- | --- | --- | --- | --- |
| string 4, SoC UID | 34 | 7 | 26 | 33 - the descriptor minus `bLength` |
| string 0, language table | 4 | 6 | - | 3 - likewise |
| **device** | 18 | 6 | - | **~62 - the descriptor AND the table after it** |
| **config** | 41 | 4 | - | **~64 - likewise** |
| string 1, manufacturer | 58 | 0 | 0 | none (maybe cached on host?) |
| string 2, product | 30 | 0 | 0 | none (maybe cached on host?) |
| string 3 (stalls) | - | 0 | - | no request completed; uninformative |

Asked for the 18-byte device descriptor, the ROM wrote 62 bytes - the whole enumeration set,
contiguous:

```
01 00 02 00 00 00 40 c9 1f 4e 01 01 00 01 02 00 01   device descriptor, bLength (0x12) missing
0a 06 00 02 00 00 00 40 01 00                        device_qualifier
09 02 22 00 01 01 00 c0 05                           configuration
09 04 00 00 02 03 00 00 00                           interface, bInterfaceClass 3 (HID)
09 21 10 01 00 01 22 4c 00                           HID descriptor
07 05 01 03 40 00 01  /  07 05 81 03 40 00 01        endpoints, wMaxPacketSize 0x0040
```

The `config` descriptor leaked from its own position onward, past the endpoints into string 0 and
then string 1 (`3a 03 4e 00 58 00 50 00 ...` = `bLength` 58, STRING, `"NXP..."`).

## Contact

Kevin Weston
kevin@osdyne.com
