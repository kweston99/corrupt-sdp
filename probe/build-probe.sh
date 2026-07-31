#!/bin/bash
# Assemble a probe container using imx-mkimage.
#
# The two mkimage_imx8 invocations and the append step below are lifted from NXP's
# iMX93/soc.mak `flash_singleboot` target and its `append_container` macro.
#
#   container 1:  AHAB firmware + the DDR-training SPL
#   container 2:  image 0 (spin stub or BL31) + the probe images
#   append:       container 2 at the next 1 KiB boundary after container 1
#
# Usage: build-probe.sh [mkimages.py options...]
#
#   MKIMAGE   path to a built mkimage_imx8       (default: ./mkimage_imx8)
#   AHAB      the ELE/AHAB firmware container    (default: ./mx93a1-ahab-container.img)
#   SPL       the *patched* DDR-training SPL     (default: ../spl/u-boot-spl-ddr.bin)
#   OUT       output flash image                 (default: ../probe.bin)
#
# Anything else on the command line is forwarded to mkimages.py, so:
#   ./build-probe.sh --count 15 --size 512K
set -eu

HERE="$(cd "$(dirname "$0")" && pwd)"
MKIMAGE="${MKIMAGE:-$HERE/mkimage_imx8}"
AHAB="${AHAB:-$HERE/mx93a1-ahab-container.img}"
SPL="${SPL:-$HERE/../spl/u-boot-spl-ddr.bin}"
OUT="${OUT:-$HERE/../probe.bin}"
IMAGES="${IMAGES:-$HERE/images}"

# From iMX93/soc.mak.
SPL_LOAD_ADDR=0x2049A000

for f in "$MKIMAGE" "$AHAB" "$SPL"; do
    [ -r "$f" ] || { echo "missing: $f" >&2; exit 1; }
done
[ -x "$MKIMAGE" ] || { echo "$MKIMAGE is not executable - build it first (see README)" >&2; exit 1; }

AP_ARGS=()
while IFS= read -r line; do
    AP_ARGS+=($line)
done < <(python3 "$HERE/mkimages.py" --outdir "$IMAGES" --print-ap-args "$@")
[ ${#AP_ARGS[@]} -gt 0 ] || { echo "mkimages.py produced no images" >&2; exit 1; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Container 1: AHAB firmware with SPL appended. `-append` places the prebuilt ELE container ahead of
# the one being built, which is what makes this the *first* container in the image.
#
# mkimage_imx8 shells out to dd internally and is chatty on stderr, so both streams go to a log that
# is shown only if it fails.
if ! "$MKIMAGE" -soc IMX9 -append "$AHAB" -c \
        -ap "$SPL" a55 "$SPL_LOAD_ADDR" \
        -out "$work/container1.bin" > "$work/mkimage1.log" 2>&1; then
    echo "container 1 failed:" >&2; cat "$work/mkimage1.log" >&2; exit 1
fi

# Container 2: image 0 plus every probe image, in order. The order matters - SPL derives each
# image's expected ramp word from its index in this container.
if ! "$MKIMAGE" -soc IMX9 -c ${AP_ARGS[*]} -out "$work/container2.bin" \
        > "$work/mkimage2.log" 2>&1; then
    echo "container 2 failed:" >&2; cat "$work/mkimage2.log" >&2; exit 1
fi

# Append container 2 at the next 1 KiB boundary, exactly as soc.mak's append_container does with a
# page argument of 1.
cp "$work/container1.bin" "$OUT"
c1_size=$(wc -c < "$OUT" | tr -d ' ')
psize=1024
pad_blocks=$(( (c1_size + psize - 1) / psize ))
dd if="$work/container2.bin" of="$OUT" bs=1K seek="$pad_blocks" conv=notrunc status=none

# The streamer checks for tag 0x87 at offset 3 and a signature block tagged 0x90 at the offset named
# by the u16 at offset 12. Fail here rather than after wasting a boot.
python3 - "$OUT" <<'EOF'
import pathlib, sys
b = pathlib.Path(sys.argv[1]).read_bytes()
sig = int.from_bytes(b[12:14], "little")
assert b[3] == 0x87, f"byte 3 is {b[3]:#04x}, expected the 0x87 container tag"
assert b[sig + 3] == 0x90, f"no 0x90 signature block at {sig:#x}"
print(f"{sys.argv[1]}: {len(b)} bytes ({len(b) / 1048576:.2f} MiB), AHAB container verified")
EOF

echo "container 2 appended at $((pad_blocks * psize)) bytes (container 1 was $c1_size)"
