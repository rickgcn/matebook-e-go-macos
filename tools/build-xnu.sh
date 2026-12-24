#!/usr/bin/env bash
# Standalone native 16 KiB ARM64e XNU build script for gaokun3 (SC8280XP).
# Applies patches/xnu/*.patch directly to Apple xnu-12377.121.6, builds kernel
# headers, libfirehose_kernel, static component archives, and links the kernel.
#
# Usage:
#   tools/build-xnu.sh

set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=../config/profile-26c91.env
source "$ROOT/config/profile-26c91.env"

HOST_ARGS=()
REFS="$ROOT/refs"
BUILD="$ROOT/build"
XNU_SRC="$BUILD/xnu-src"
FAKEROOT="$BUILD/fakeroot"
OBJ_DIR="$BUILD/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837"

case "$(uname -s)" in
  Linux) source "$ROOT/tools/linux/environment.sh" ;;
  Darwin) JOBS="${JOBS:-$(sysctl -n hw.ncpu)}" ;;
  *) echo "Unsupported build host" >&2; exit 1 ;;
esac
HOST_ARGS+=("MAKEJOBS=-j$JOBS")

for req in xnu libplatform libdispatch AvailabilityVersions libpthread corecrypto-2023 ArmDTPlatform ArmCpu; do
  if [ ! -d "$REFS/$req/.git" ]; then
    echo "error: missing $REFS/$req; run tools/fetch-refs.sh --scope kernel first" >&2
    exit 1
  fi
done

for bindir in /opt/homebrew/opt/llvm/bin /opt/homebrew/opt/lld/bin /usr/local/opt/llvm/bin /usr/local/opt/lld/bin; do
  [ -d "$bindir" ] && export PATH="$bindir:$PATH"
done

export ZERO_AR_DATE=1

# 1. Prepare and patch build/xnu-src from our self-contained patches/xnu/*.patch.
PATCHES=("$ROOT"/patches/xnu/*.patch)
if [[ $(uname -s) == Linux ]]; then
  PATCHES+=("$ROOT"/patches/linux/*.patch)
fi
PATCH_DIGEST=$(python3 - "$XNU_COMMIT" "${PATCHES[@]}" <<'PY'
import hashlib, sys
from pathlib import Path
h = hashlib.sha256(sys.argv[1].encode())
for p in map(Path, sys.argv[2:]):
    h.update(p.name.encode())
    h.update(p.read_bytes())
print(h.hexdigest())
PY
)

PATCH_STAMP="$BUILD/xnu-patches.sha256"
if [ ! -d "$XNU_SRC/.git" ] || [ "$(cat "$PATCH_STAMP" 2>/dev/null || true)" != "$PATCH_DIGEST" ]; then
  echo "== [1/6] Preparing patched XNU source tree ($XNU_TAG)"
  rm -rf "$XNU_SRC"
  mkdir -p "$BUILD"
  git clone --quiet --shared --no-checkout "$REFS/xnu" "$XNU_SRC"
  git -C "$XNU_SRC" checkout --quiet --detach "$XNU_COMMIT"
  for patch in "${PATCHES[@]}"; do
    git -C "$XNU_SRC" apply "$patch"
  done
  printf '%s\n' "$PATCH_DIGEST" > "$PATCH_STAMP"
else
  echo "== [1/6] Reusing cached patched XNU source tree"
fi

# Restore omitted EXTERNAL_HEADERS/TrustCache/*.h from Apple's xnu-8796.101.5 tag.
TRUSTCACHE_DIR="$XNU_SRC/EXTERNAL_HEADERS/TrustCache"
TRUSTCACHE_CACHE="$BUILD/headers/$XNU_TRUSTCACHE_TAG/TrustCache"
if [ ! -f "$TRUSTCACHE_DIR/API.h" ] && [ -f "$TRUSTCACHE_CACHE/API.h" ]; then
  mkdir -p "$TRUSTCACHE_DIR"
  cp "$TRUSTCACHE_CACHE"/*.h "$TRUSTCACHE_DIR/"
fi
if [ ! -f "$TRUSTCACHE_DIR/API.h" ]; then
  echo "== Restoring EXTERNAL_HEADERS/TrustCache from $XNU_TRUSTCACHE_TAG"
  python3 - "$TRUSTCACHE_DIR" "$XNU_TRUSTCACHE_TAG" <<'PY'
import json, os, sys, tarfile, urllib.error, urllib.parse, urllib.request
from pathlib import Path

dest = Path(sys.argv[1])
tag = sys.argv[2]
token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')

def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': 'gaokun3-xnu-headers'})
    if token and urllib.parse.urlsplit(url).hostname in ('api.github.com', 'raw.githubusercontent.com'):
        req.add_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()

dest.mkdir(parents=True, exist_ok=True)
api = f'https://api.github.com/repos/apple-oss-distributions/xnu/contents/EXTERNAL_HEADERS/TrustCache?ref={urllib.parse.quote(tag, safe="")}'
try:
    entries = json.loads(fetch(api))
    for item in entries:
        if item.get('type') == 'file' and item['name'].endswith('.h'):
            (dest / item['name']).write_bytes(fetch(item['download_url']))
except urllib.error.HTTPError:
    tar_path = dest.parent / f'.{tag}.tar.gz'
    tar_path.write_bytes(fetch(f'https://codeload.github.com/apple-oss-distributions/xnu/tar.gz/refs/tags/{urllib.parse.quote(tag, safe="")}'))
    try:
        with tarfile.open(tar_path, 'r:gz') as tf:
            for member in tf:
                rel = member.name.partition('/')[2]
                if member.isfile() and rel.startswith('EXTERNAL_HEADERS/TrustCache/') and rel.endswith('.h'):
                    (dest / Path(rel).name).write_bytes(tf.extractfile(member).read())
    finally:
        tar_path.unlink(missing_ok=True)
PY
  mkdir -p "$TRUSTCACHE_CACHE"
  cp "$TRUSTCACHE_DIR"/*.h "$TRUSTCACHE_CACHE/"
fi

# 2. Build AvailabilityVersions and populate fakeroot SDK headers.
echo "== [2/6] Preparing AvailabilityVersions and fakeroot headers"
mkdir -p "$FAKEROOT/usr/local/include/kernel" "$FAKEROOT/usr/local/include/os" "$BUILD/xnu/obj/EXPORT_HDRS/libsa"

if [ ! -x "$FAKEROOT/usr/local/libexec/availability.pl" ]; then
  make -C "$REFS/AvailabilityVersions" install -j"$JOBS" \
    OBJROOT="$BUILD/availability" SYMROOT="$BUILD/availability" DSTROOT="$FAKEROOT" \
    CMAKE="$(command -v cmake)" NINJA="$(command -v ninja)"
fi

export XNU_AVAILABILITY_PL="$FAKEROOT/usr/local/libexec/availability.pl"
export KERNEL_SDKROOT="$FAKEROOT"

mkdir -p "$FAKEROOT/usr/local/include" "$FAKEROOT/System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders/platform"
cp -R "$REFS/libplatform/include/." "$FAKEROOT/usr/local/include/"
cp -R "$REFS/libplatform/private/." "$FAKEROOT/usr/local/include/"
cp -R "$REFS/libplatform/private/platform/." "$FAKEROOT/System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders/platform/"

for hdr in "$REFS"/libdispatch/os/*.h; do
  out="$FAKEROOT/usr/local/include/os/$(basename "$hdr")"
  unifdef -DKERNEL=1 -DOS_FIREHOSE_SPI=1 -DOS_VOUCHER_ACTIVITY_SPI_TYPES=1 -UOS_VOUCHER_ACTIVITY_SPI \
    "$hdr" > "$out.tmp" || [ $? -eq 1 ]
  if [ ! -f "$out" ] || ! cmp -s "$out.tmp" "$out"; then
    mv "$out.tmp" "$out"
  else
    rm -f "$out.tmp"
  fi
done

if [ ! -f "$FAKEROOT/.xnu-$XNU_VERSION-headers" ]; then
  make -C "$XNU_SRC" installhdrs "${HOST_ARGS[@]}" \
    SDKROOT=macosx ARCH_CONFIGS=ARM64 MACHINE_CONFIGS=BCM2837 KERNEL_CONFIGS=DEVELOPMENT \
    RC_DARWIN_KERNEL_VERSION="$XNU_DARWIN_VERSION" RC_ProjectSourceVersion="$XNU_VERSION" \
    OBJROOT="$BUILD/xnu/obj" SYMROOT="$BUILD/xnu/sym" DSTROOT="$FAKEROOT"
  touch "$FAKEROOT/.xnu-$XNU_VERSION-headers"
fi

if [[ $(uname -s) == Linux ]]; then
  source "$ROOT/tools/linux/runtime.sh"
else
# 3. Build libfirehose_kernel.a from libdispatch.
if [ ! -f "$FAKEROOT/usr/local/lib/kernel/libfirehose_kernel.a" ]; then
  echo "== [3/6] Building libfirehose_kernel.a"
  DISPATCH_SRC="$BUILD/libdispatch-src"
  rm -rf "$DISPATCH_SRC"
  git clone --quiet --shared "$REFS/libdispatch" "$DISPATCH_SRC"
  python3 - "$DISPATCH_SRC/xcodeconfig/libfirehose_kernel.xcconfig" "$XNU_SRC" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
xnu_ext = str(Path(sys.argv[2]) / 'EXTERNAL_HEADERS')
s = p.read_text()
s = s.replace('$(SDKROOT)/System/Library/Frameworks/Kernel.framework', '$(FAKEROOT_DIR)/System/Library/Frameworks/Kernel.framework')
s = s.replace('$(SDKROOT)/usr/local/include', '$(FAKEROOT_DIR)/usr/local/include')
lines = s.splitlines()
for i, line in enumerate(lines):
    if line.startswith('HEADER_SEARCH_PATHS =') and '$(SDKROOT)/usr/include' not in line:
        lines[i] += f' $(SDKROOT)/usr/include $(FAKEROOT_DIR)/usr/local/include {xnu_ext}'
p.write_text('\n'.join(lines) + '\n')
PY
  xcodebuild install -project "$DISPATCH_SRC/libdispatch.xcodeproj" \
    -target libfirehose_kernel -configuration Release -sdk iphoneos -jobs "$JOBS" \
    ARCHS="$XNU_ARCH" VALID_ARCHS="$XNU_ARCH" ONLY_ACTIVE_ARCH=NO IPHONEOS_DEPLOYMENT_TARGET="$XNU_IOS_VERSION" \
    CODE_SIGNING_ALLOWED=NO GCC_TREAT_WARNINGS_AS_ERRORS=NO \
    OBJROOT="$BUILD/firehose/obj" SYMROOT="$BUILD/firehose/sym" \
    DSTROOT="$FAKEROOT" FAKEROOT_DIR="$FAKEROOT"
  if [ -f "$FAKEROOT/usr/local/lib/kernel/liblibfirehose_kernel.a" ]; then
    cp "$FAKEROOT/usr/local/lib/kernel/liblibfirehose_kernel.a" "$FAKEROOT/usr/local/lib/kernel/libfirehose_kernel.a"
  fi
fi

fi

# Shared XNU make invocation for 16 KiB ARM64e macOS target.
EXTRA_CFLAGS="-Wno-reserved-identifier -Wno-pre-c11-compat -Wno-missing-designated-field-initializers -Wno-suggest-override -Wno-unnecessary-virtual-specifier -Wno-suggest-destructor-override -Wno-ms-bitfield-padding -DXNU_ARM64_16K_PAGES=1 -DXNU_NATIVE_PAN=1 -DXNU_SOURCE_CORECRYPTO14=1"

if [[ $(uname -s) == Linux ]]; then
  EXTRA_CFLAGS+=" -Wno-shadow-header -Wno-unsafe-buffer-usage -Wno-lifetime-safety-intra-tu-suggestions -Wno-lifetime-safety-intra-tu-constructor-suggestions"
fi

run_xnu_make() {
  make -C "$XNU_SRC" build "${HOST_ARGS[@]}" \
    SDKROOT=iphoneos ARCH_CONFIGS=ARM64 MACHINE_CONFIGS=BCM2837 KERNEL_CONFIGS=DEVELOPMENT \
    ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG="$XNU_ARCH" \
    ARM64_LARGE_MEMORY=1 \
    ARM64_LINK_ADDR=0xfffffe0007004000 ARM64_PLKSEG_ADDR=0xfffffe0004004000 \
    DEPLOYMENT_TARGET_FLAGS="-miphoneos-version-min=$XNU_IOS_VERSION -DXNU_TARGET_OS_OSX" \
    DEPLOYMENT_LINKER_FLAGS="-Wl,-ios_version_min,$XNU_IOS_VERSION" \
    RC_DARWIN_KERNEL_VERSION="$XNU_DARWIN_VERSION" RC_ProjectSourceVersion="$XNU_VERSION" \
    BUILD_LTO=0 BOUND_CHECKS=0 UBSAN_MINIMAL_RUNTIME=DEBUG BUILD_WERROR=0 \
    XNU_KERNEL_CHAINED_FIXUPS=1 \
    CFLAGS_EXTRA="$EXTRA_CFLAGS" \
    copyio.o_CFLAGS_ADD=-march=armv8.1-a \
    pcb.o_CFLAGS_ADD=-march=armv8.1-a \
    platform_tests.o_CFLAGS_ADD=-march=armv8.1-a \
    pe_init.o_CFLAGS_ADD=-DXNU_DT_PANIC_REGION=0 \
    OBJROOT="$BUILD/xnu/ios-obj" SYMROOT="$BUILD/xnu/ios-sym" DSTROOT="$BUILD/xnu/ios-dst" \
    "$@"
}

# 4. Pass 1: compile XNU objects to emit compile records and link.filelist.
if [ ! -f "$OBJ_DIR/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json" ] || \
   [ ! -f "$OBJ_DIR/osfmk/DEVELOPMENT/prng_random.o.json" ] || \
   [ ! -f "$OBJ_DIR/link.filelist" ]; then
  echo "== [4/6] XNU object compilation pass (generating compile records)"
  set +e
  run_xnu_make
  PASS1_RC=$?
  set -e
  if [ "$PASS1_RC" -ne 0 ]; then
    if [ ! -f "$OBJ_DIR/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json" ] || [ ! -f "$OBJ_DIR/link.filelist" ]; then
      echo "error: XNU pass 1 failed before generating compile records" >&2
      exit "$PASS1_RC"
    fi
  fi
fi

# 5. Build static kernel archives (corecrypto-14, libpthread-kernel, ArmDTPlatform, ArmCpu).
echo "== [5/6] Building kernel component archives"
python3 "$ROOT/tools/build-archives.py"

CRYPTO_ARCHIVE="$BUILD/archives/corecrypto-2023/libcorecrypto_kernel_noasm-namespaced.a"
PTHREAD_ARCHIVE="$BUILD/archives/libpthread/libpthread_kernel.a"
ARMDT_ARCHIVE="$BUILD/archives/armdt-platform/libArmDTPlatform.a"
ARMCPU_ARCHIVE="$BUILD/archives/armcpu/libArmCpu.a"

for a in "$CRYPTO_ARCHIVE" "$PTHREAD_ARCHIVE" "$ARMDT_ARCHIVE" "$ARMCPU_ARCHIVE"; do
  test -f "$a"
done

# 6. Pass 2: link final 16 KiB kernel and populate source crypto POST HMAC.
echo "== [6/6] Linking final 16 KiB XNU kernel"
KERNEL_ARCHIVES="-L$FAKEROOT/usr/local/lib/kernel -lfirehose_kernel $CRYPTO_ARCHIVE -Wl,-force_load,$ARMDT_ARCHIVE -Wl,-force_load,$ARMCPU_ARCHIVE -Wl,-force_load,$PTHREAD_ARCHIVE"
KERNEL_DEPS="$CRYPTO_ARCHIVE $ARMDT_ARCHIVE $ARMCPU_ARCHIVE $PTHREAD_ARCHIVE"

run_xnu_make \
  "LD_KERNEL_ARCHIVES=$KERNEL_ARCHIVES" \
  "XNU_EXTERNAL_KERNEL_ARCHIVES=$KERNEL_DEPS"

KERNEL_OUT="$ROOT/out/kernel/mach.development.gaokun3"
mkdir -p "$(dirname "$KERNEL_OUT")"

if [ -f "$OBJ_DIR/mach.development.bcm2837.unstripped.noctf" ]; then
  cp "$OBJ_DIR/mach.development.bcm2837.unstripped.noctf" "$KERNEL_OUT"
elif [ -f "$OBJ_DIR/mach.development.bcm2837.unstripped" ]; then
  cp "$OBJ_DIR/mach.development.bcm2837.unstripped" "$KERNEL_OUT"
else
  echo "error: built kernel binary not found under $OBJ_DIR" >&2
  exit 1
fi

python3 "$ROOT/tools/seal-kernel.py" "$KERNEL_OUT"

echo "== Native 16 KiB kernel ready: $KERNEL_OUT"
shasum -a 256 "$KERNEL_OUT"
