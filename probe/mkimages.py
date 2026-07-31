#!/usr/bin/env python3
"""Emit the patterned probe images for the i.MX93 serial-download corruption reproducer.

This script writes *only* the image payloads. You do not need this to reproduce the defect -
../probe.bin is prebuilt. This is only for changing the pattern, count or size.

What a probe image is
---------------------
An AHAB container carries a SHA-384 for every image it holds, which `imx-mkimage` computes and which
nothing verifies unless secure boot is on. The patched SPL (see ../spl/) checks them anyway, and the
check does not care whether an image is executable code. So a container of *synthetic*
non-executable images turns one boot into one verdict per image.

The "ramp" pattern
------------------
Every 8-byte word encodes its own address:

- high 32 bits: 0x5241 tag, then the container image index
- low  32 bits: the byte offset within the image, XORed with the index

So SPL can classify a damaged word rather than just flag it: displaced data decodes to a valid
address elsewhere, byte-level corruption to an invalid one, zero means never written, and anything
else is foreign - never in the stream at all. This defect produces foreign words, and SPL prints
them raw, which is how the leaked descriptor is read straight out of the payload.

The XOR mixing matters: an earlier version put the raw offset in the low half, which made adjacent
images differ in exactly one byte, so "a copy of the previous image" and "one byte per word wrong"
produced identical output and could not be told apart.

**Index numbering is important.** SPL computes the expected word from the image's index *in the
container*, so an image must be tagged with the position it will occupy. Image 0 is the stub (or a
BL31), so the first probe image is container index 1. Getting this off by one makes every word
decode as "a copy of image N-1 at the same offset", which looks exactly like whole-image duplication
and is not real - that mistake produced a whole false finding once.

Usage
-----
    ./mkimages.py --count 15 --size 512K --outdir images ./mkimages.py --count 15 --size 512K
    --outdir images --print-ap-args

`--print-ap-args` writes the `-ap FILE a55 ADDR` arguments for imx-mkimage on stdout, in container
order, which is what build-probe.sh consumes.
"""

import argparse
import pathlib
import struct
import sys

# Must match dump_ramp_damage() in ../spl/01-spl-verify-and-dump.patch.
RAMP_TAG = 0x5241
RAMP_MIX = 0x9E37_79B9

# Where images are told to load. Image 0 goes where BL31 normally does; the probe images go well
# clear of both the ROM's download buffer (0x88000000 + transfer size) and anything a real payload
# would use.
IMAGE0_LOAD_ADDR = 0x204E_0000
DEFAULT_DST_BASE = 0xA000_0000

# imx-mkimage pads every image up to this, and SPL hashes the padded length, so sizes must be a
# multiple of it or the hash covers bytes this script did not write.
IMAGE_PAD_ALIGN = 0x400

# NXP's imx-mkimage has a fixed 16-image max. Exceeding it is a hard error in that tool, so refuse
# here with a message that says what to do instead.
MAX_NUM_IMGS = 16

# AArch64 low-power spin, used as image 0.
WFI = 0xD503207F         # wfi
B_BACK_ONE = 0x17FFFFFF  # b .-4


def ramp_word(index, offset):
    hi = (RAMP_TAG << 16) | index
    lo = (offset ^ (index * RAMP_MIX)) & 0xFFFF_FFFF
    return (hi << 32) | lo


def ramp(nbytes, index):
    return b"".join(struct.pack("<Q", ramp_word(index, j * 8))
                    for j in range(nbytes // 8))


def splitmix64(state):
    while True:
        state = (state + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        yield z ^ (z >> 31)


def junk(nbytes, seed):
    gen = splitmix64(seed)
    return b"".join(struct.pack("<Q", next(gen)) for _ in range(nbytes // 8))


def spin_stub(nbytes):
    pair = struct.pack("<II", WFI, B_BACK_ONE)
    return (pair * (nbytes // len(pair) + 1))[:nbytes]


def parse_size(text):
    unit = text[-1].upper()
    if unit == "K":
        return int(text[:-1], 0) * 1024
    if unit == "M":
        return int(text[:-1], 0) * 1024 * 1024
    return int(text, 0)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=15,
                    help="number of probe images, excluding image 0 (default 15)")
    ap.add_argument("--size", default="512K",
                    help="size of each probe image (default 512K). What the reproducer needs is a "
                         "stream long enough to contain several descriptor requests, so with a "
                         "16-image cap prefer fewer, larger images")
    ap.add_argument("--pattern", choices=("ramp", "junk"), default="ramp",
                    help="ramp (default) lets SPL name where a damaged word came from")
    ap.add_argument("--dst-base", type=lambda s: int(s, 0), default=DEFAULT_DST_BASE,
                    help=f"load address of the first probe image (default {DEFAULT_DST_BASE:#x})")
    ap.add_argument("--seed", type=lambda s: int(s, 0), default=0x1234_5678,
                    help="PRNG seed for --pattern junk")
    ap.add_argument("--image0", type=pathlib.Path, default=None,
                    help="file to use as container image 0 (e.g. a real bl31.bin). Default is a "
                         "1 KiB spin stub, so no second-stage binary is needed")
    ap.add_argument("--outdir", type=pathlib.Path, default=pathlib.Path("images"))
    ap.add_argument("--print-ap-args", action="store_true",
                    help="print the '-ap FILE a55 ADDR' arguments for imx-mkimage, in container "
                         "order, instead of a human-readable summary")
    args = ap.parse_args()

    size = parse_size(args.size)
    if size % IMAGE_PAD_ALIGN or size == 0:
        raise SystemExit(f"--size must be a non-zero multiple of {IMAGE_PAD_ALIGN}")

    total_images = args.count + 1
    if total_images > MAX_NUM_IMGS:
        raise SystemExit(
            f"{total_images} container images ({args.count} probes + image 0) exceeds "
            f"imx-mkimage's MAX_NUM_IMGS = {MAX_NUM_IMGS}.\n"
            f"Use fewer, larger images - the reproducer needs total stream length, not image "
            f"count. For example --count {MAX_NUM_IMGS - 1} --size "
            f"{(args.count * size) // (MAX_NUM_IMGS - 1) // 1024}K keeps the same total.")

    args.outdir.mkdir(parents=True, exist_ok=True)

    entries = []  # (path, load_addr)

    if args.image0:
        image0 = args.image0.read_bytes()
        p0 = args.outdir / args.image0.name
        if p0.resolve() != args.image0.resolve():
            p0.write_bytes(image0)
    else:
        p0 = args.outdir / "image00-stub.bin"
        p0.write_bytes(spin_stub(IMAGE_PAD_ALIGN))
    entries.append((p0, IMAGE0_LOAD_ADDR))

    dst = args.dst_base
    for i in range(args.count):
        index = i + 1  # container index; see the note on numbering above
        data = ramp(size, index) if args.pattern == "ramp" else junk(size, args.seed + i)
        path = args.outdir / f"image{index:02d}-{args.pattern}.bin"
        path.write_bytes(data)
        entries.append((path, dst))
        dst += size

    # Summary on stderr, machine-readable arguments on stdout, so build-probe.sh can capture the
    # latter from a single run rather than generating 7.5 MiB of images twice.
    out = sys.stderr if args.print_ap_args else sys.stdout
    print(f"wrote {len(entries)} images to {args.outdir}/", file=out)
    print(f"  image 0: {p0.name} ({p0.stat().st_size} B) -> {IMAGE0_LOAD_ADDR:#x}"
          + ("" if args.image0 else "   [spin stub, no BL31 needed]"), file=out)
    print(f"  {args.count} x {size} B {args.pattern} images -> "
          f"{args.dst_base:#x}..{dst:#x}", file=out)
    print(f"  probe payload: {args.count * size / 1048576:.2f} MiB, "
          f"{args.count + 1} verdicts per boot", file=out)
    print(f"  at ~2.4 MiB/s that is a ~{args.count * size / 1048576 / 2.4:.1f} s stream", file=out)

    if args.print_ap_args:
        for path, load in entries:
            print(f"-ap {path} a55 {load:#x}")
    else:
        print("\nAssemble with build-probe.sh, which passes these to NXP's imx-mkimage.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
