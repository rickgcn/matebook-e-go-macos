#!/usr/bin/env bash
# Build from a Linux or Windows checkout, keeping all generated files on ext4.
set -euo pipefail
SOURCE=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
WORK=${XNU_WORK:-$HOME/build/xnu/kernel}
TOOLCHAIN=${XNU_TOOLCHAIN:-$HOME/toolchains/xnu}
if [[ $# != 3 ]]; then
  echo "Usage: $0 IPSW REFERENCE_EFI_ZIP NEW_EFI_ZIP" >&2
  exit 2
fi
IPSW=$(realpath "$1")
REFERENCE=$(realpath "$2")
OUTPUT=$(realpath -m "$3")
[[ -f $IPSW && -f $REFERENCE && ! -e $OUTPUT ]] || {
  echo "Check input files and choose a new output path" >&2
  exit 1
}
[[ -x $TOOLCHAIN/llvm/bin/clang ]] || {
  echo "Run tools/linux/setup-toolchain.py first" >&2
  exit 1
}
mkdir -p "$WORK"
WORK=$(realpath "$WORK")
[[ $WORK != /mnt/* && $WORK != *" "* ]] || {
  echo "Use a native Linux build path without spaces" >&2
  exit 1
}
exec 9>"$WORK/.lock"
flock -n 9 || { echo "Build directory busy" >&2; exit 1; }
cd "$SOURCE"
# Avoid mixing stale headers, archives or objects across input revisions.
ID=$(
  {
    find config drivers dts patches tools -type f ! -name '*.pyc' -print0 | sort -z | xargs -0 sha256sum
    sha256sum "$TOOLCHAIN"/{llvm/bin/clang,bin/iig,host/bin/ld}
  } | sha256sum | cut -c1-16
)
TREE="$WORK/$ID"
mkdir -p "$TREE/build" "$WORK"/{refs,ipsw,headers}
rsync -a --checksum --exclude=__pycache__ config drivers dts patches tools "$TREE/"
cd "$TREE"
for dir in refs build/ipsw build/headers; do
  [[ -L $dir ]] || ln -s "$WORK/${dir##*/}" "$dir"
done
source config/profile-26c91.env
echo "Build directory: $TREE"
bash tools/fetch-refs.sh --scope kernel
bash tools/linux/check-toolchain.sh
PATH="$TOOLCHAIN/bin:$PATH" python3 tools/fetch-ipsw-26c91.py --ipsw "$IPSW"
bash tools/build-xnu.sh
ARGS=$(python3 - <<'PY'
import tomllib
with open("config/unixnu.toml.example", "rb") as stream:
    entries = tomllib.load(stream)["entry"]
print(next(e["args"] for e in entries if e["type"] == "xnu"))
PY
)
bash tools/build-kc.sh --boot-args "$ARGS"
python3 tools/build-adt.py
python3 tools/linux/package-efi.py "$REFERENCE" "$OUTPUT" \
  --kernel "out/kernel/mach.development.$BOARD_NAME" \
  --trustcache "build/ipsw/$IPSW_BUILD/kernel.macho.trustcache"
