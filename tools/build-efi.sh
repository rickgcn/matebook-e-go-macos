#!/usr/bin/env bash
# Build AArch64 UEFI boot components for gaokun3:
#   - UniXNU.efi (staged as EFI/BOOT/BOOTAA64.EFI)
#   - Patched DarwinBoot.efi (EL2 -> EL1 handoff with native PAC)
#   - slbounce.efi (built with SLBOUNCE_ALWAYS_SWITCH=1)
#
# Usage:
#   tools/build-efi.sh [-b DEBUG|RELEASE] [-t CLANGPDB|GCC]

set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=../config/profile-26c91.env
source "$ROOT/config/profile-26c91.env"

TARGET="${TARGET:-DEBUG}"
TOOLCHAIN="${TOOLCHAIN:-CLANGPDB}"
JOBS="${JOBS:-$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)}"

while getopts "b:t:h" opt; do
  case "$opt" in
    b) TARGET="$OPTARG" ;;
    t) TOOLCHAIN="$OPTARG" ;;
    h)
      sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) exit 1 ;;
  esac
done

EDK2="$ROOT/refs/mu_basecore"
UNIXNU_PKG="$ROOT/refs/unixnu-package/package"
DARWINBOOT_REF="$ROOT/refs/DarwinBoot"
SLBOUNCE_REF="$ROOT/refs/slbounce"

for dir in "$EDK2/MdePkg" "$UNIXNU_PKG/UniXNUPkg" "$DARWINBOOT_REF/DarwinBootPkg" "$SLBOUNCE_REF"; do
  if [ ! -d "$dir" ]; then
    echo "error: missing upstream checkout ($dir); run tools/fetch-refs.sh --scope efi first" >&2
    exit 1
  fi
done

if [ "$TOOLCHAIN" = "CLANGPDB" ] && [ -z "${CLANG_BIN:-}" ]; then
  if [ "$(uname -s)" = "Darwin" ]; then
    LLVM_PREFIX="${LLVM_PREFIX:-$(brew --prefix llvm)}"
    LLD_PREFIX="${LLD_PREFIX:-$(brew --prefix lld)}"
    TOOLS_DIR="$ROOT/build/clang-tools"
    mkdir -p "$TOOLS_DIR"
    for tool in clang llvm-lib llvm-rc; do
      ln -sf "$LLVM_PREFIX/bin/$tool" "$TOOLS_DIR/$tool"
    done
    ln -sf "$LLD_PREFIX/bin/lld-link" "$TOOLS_DIR/lld-link"
    export CLANG_BIN="$TOOLS_DIR/"
  else
    CLANG_PATH=$(command -v clang) || { echo "error: clang not found" >&2; exit 1; }
    export CLANG_BIN="$(dirname "$CLANG_PATH")/"
  fi
fi

# 1. Build UniXNU.efi (also builds EDK2 BaseTools when missing).
echo "== [1/3] Building UniXNU.efi ($TARGET / $TOOLCHAIN)"
UNIXNU_BUILD="$ROOT/build/unixnu-efi"
mkdir -p "$UNIXNU_BUILD"
UNIXNU_EDK2="$EDK2" UNIXNU_BUILD_DIR="$UNIXNU_BUILD" JOBS="$JOBS" \
  bash "$UNIXNU_PKG/build.sh" -b "$TARGET" -t "$TOOLCHAIN"

UNIXNU_EFI="$UNIXNU_BUILD/Build/Out/AARCH64-$TARGET/UniXNU.efi"
test -f "$UNIXNU_EFI"

# 2. Patch and build DarwinBoot.efi in an isolated working copy.
echo "== [2/3] Patching and building DarwinBoot.efi ($TARGET / $TOOLCHAIN)"
DB_SRC="$ROOT/build/darwinboot-src"
DB_WS="$ROOT/build/darwinboot-ws"
rm -rf "$DB_SRC"
mkdir -p "$DB_WS"
git clone --quiet --shared "$DARWINBOOT_REF" "$DB_SRC"

for patch in "$ROOT"/patches/efi/*.patch; do
  [ -f "$patch" ] || continue
  echo "   applying $(basename "$patch")"
  git -C "$DB_SRC" apply --check "$patch"
  git -C "$DB_SRC" apply "$patch"
done

export WORKSPACE="$DB_WS"
export PACKAGES_PATH="$DB_SRC:$UNIXNU_PKG:$EDK2"
export EDK_TOOLS_PATH="$EDK2/BaseTools"
export CONF_PATH="$UNIXNU_BUILD/Build/Conf"
export PYTHON_COMMAND="${PYTHON_COMMAND:-python3}"
export PATH="$EDK_TOOLS_PATH/BinWrappers/PosixLike:$EDK_TOOLS_PATH/Source/C/bin:$PATH"

if [ "$TOOLCHAIN" = "GCC" ] || [ "$TOOLCHAIN" = "GCC5" ]; then
  if [ "$(uname -m)" != "aarch64" ]; then
    export GCC_AARCH64_PREFIX="${GCC_AARCH64_PREFIX:-aarch64-linux-gnu-}"
    export GCC5_AARCH64_PREFIX="$GCC_AARCH64_PREFIX"
  fi
fi

(
  cd "$DB_WS"
  build -p DarwinBootPkg/DarwinBoot.dsc -a AARCH64 -b "$TARGET" -t "$TOOLCHAIN" -n "$JOBS"
)

DARWINBOOT_EFI="$DB_WS/build/DarwinBoot/${TARGET}_${TOOLCHAIN}/AARCH64/DarwinBoot.efi"
test -f "$DARWINBOOT_EFI"

# 3. Build slbounce.efi with SLBOUNCE_ALWAYS_SWITCH=1 in an isolated copy.
echo "== [3/3] Building slbounce.efi (SLBOUNCE_ALWAYS_SWITCH=1)"
SL_SRC="$ROOT/build/slbounce-src"
rm -rf "$SL_SRC"
cp -a "$SLBOUNCE_REF" "$SL_SRC"
make -C "$SL_SRC" -j"$JOBS" \
  CROSS_COMPILE="${SLBOUNCE_CROSS_COMPILE:-aarch64-linux-gnu-}" \
  SLBOUNCE_ALWAYS_SWITCH=1 \
  "$SL_SRC/out/slbounce.efi"

SLBOUNCE_EFI="$SL_SRC/out/slbounce.efi"
test -f "$SLBOUNCE_EFI"

# Stage ESP-ready EFI directory layout.
OUT_DIR="$ROOT/out/efi"
rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR/EFI/BOOT" "$OUT_DIR/EFI/UniXNU/Drivers" "$OUT_DIR/EFI/UniXNU/Payloads"

cp "$UNIXNU_EFI" "$OUT_DIR/EFI/BOOT/BOOTAA64.EFI"
cp "$DARWINBOOT_EFI" "$OUT_DIR/EFI/UniXNU/Drivers/DarwinBoot.efi"
cp "$SLBOUNCE_EFI" "$OUT_DIR/EFI/UniXNU/Drivers/slbounce.efi"
cp "$ROOT/config/unixnu.toml.example" "$OUT_DIR/EFI/UniXNU/unixnu.toml"

(
  cd "$OUT_DIR"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum \
      EFI/BOOT/BOOTAA64.EFI \
      EFI/UniXNU/Drivers/DarwinBoot.efi \
      EFI/UniXNU/Drivers/slbounce.efi \
      EFI/UniXNU/unixnu.toml > SHA256SUMS.txt
  else
    shasum -a 256 \
      EFI/BOOT/BOOTAA64.EFI \
      EFI/UniXNU/Drivers/DarwinBoot.efi \
      EFI/UniXNU/Drivers/slbounce.efi \
      EFI/UniXNU/unixnu.toml > SHA256SUMS.txt
  fi
)

echo "== EFI outputs staged in $OUT_DIR"
cat "$OUT_DIR/SHA256SUMS.txt"
