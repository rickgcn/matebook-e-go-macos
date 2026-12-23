#!/usr/bin/env bash
# Prelink the native 16 KiB XNU kernel against macOS 27.3.1 (26C91) mac17j kexts
# using standalone XnuPrelink/emit_prelink.py and re-seal the POST HMAC.
#
# Usage:
#   tools/build-kc.sh [--kernel PATH] [--prelinked PATH] [--roots PATH] [--output PATH] [--boot-args STR]

set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=../config/profile-26c91.env
source "$ROOT/config/profile-26c91.env"

KERNEL="$ROOT/out/kernel/mach.development.gaokun3"
PRELINKED="$ROOT/build/ipsw/$IPSW_BUILD/kernelcache.decompressed"
ROOTS_FILE="$ROOT/config/kc-keep-minimal.txt"
OUTPUT="$ROOT/out/payload/EFI/UniXNU/Payloads/kernel.macho"
BOOT_ARGS="-v vc-text=1 serial=0 smp=0 debug=0x14e"

while [ $# -gt 0 ]; do
  case "$1" in
    --kernel) KERNEL="$2"; shift 2 ;;
    --prelinked) PRELINKED="$2"; shift 2 ;;
    --roots) ROOTS_FILE="$2"; shift 2 ;;
    --output) OUTPUT="$2"; shift 2 ;;
    --boot-args) BOOT_ARGS="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

EMIT="$ROOT/refs/XnuPrelink/emit_prelink.py"
SEAL="$ROOT/tools/seal-kernel.py"

for f in "$KERNEL" "$PRELINKED" "$ROOTS_FILE" "$EMIT" "$SEAL"; do
  if [ ! -f "$f" ]; then
    echo "error: required input missing: $f" >&2
    exit 1
  fi
done

ACTUAL_SHA=$(shasum -a 256 "$PRELINKED" | awk '{print $1}')
if [ "$ACTUAL_SHA" != "$KERNELCACHE_SHA256" ]; then
  echo "error: $PRELINKED SHA-256 mismatch ($ACTUAL_SHA != $KERNELCACHE_SHA256)" >&2
  exit 1
fi

ROOT_ARGS=()
while IFS= read -r line; do
  line="${line%%#*}"
  line="$(echo "$line" | xargs)"
  [ -n "$line" ] || continue
  ROOT_ARGS+=(--root "$line")
done < "$ROOTS_FILE"

if [ "${#ROOT_ARGS[@]}" -eq 0 ]; then
  echo "error: no root kexts listed in $ROOTS_FILE" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUTPUT")"
TMP_DIR=$(mktemp -d "$(dirname "$OUTPUT")/.prelink.XXXXXX")
trap 'rm -rf "$TMP_DIR"' EXIT

CANDIDATE="$TMP_DIR/kernel.macho"
echo "== Running standalone XnuPrelink/emit_prelink.py (page-size=$XNU_PAGE_SIZE)"
python3 "$EMIT" \
  --kernel "$KERNEL" \
  --prelinked "$PRELINKED" \
  --slide=0 \
  --page-size "$XNU_PAGE_SIZE" \
  --early-security-init "$EARLY_SECURITY_INIT" \
  "${ROOT_ARGS[@]}" \
  --output "$CANDIDATE"

python3 "$SEAL" "$CANDIDATE" --kernel-args "$BOOT_ARGS"

mv -f "$CANDIDATE" "$OUTPUT"
if [ -f "${CANDIDATE%.macho}.json" ]; then
  mv -f "${CANDIDATE%.macho}.json" "${OUTPUT%.macho}.json"
fi

echo "== Prelinked kernel.macho ready: $OUTPUT"
shasum -a 256 "$OUTPUT"
