#!/usr/bin/env bash
# Check the host tools, target compiler and kernel pointer ABI together.
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
source "$ROOT/config/profile-26c91.env"
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
FAKEROOT="$BUILD/sdk"
source "$ROOT/tools/linux/environment.sh"
cd "$BUILD"
cat > test.c <<'EOF'
struct record { long number; void *pointer; };
const char *signature = __builtin_xnu_type_signature(struct record);
int compatible = __builtin_xnu_types_compatible(int, int);
int summary = __builtin_xnu_type_summary(struct record);
void * __ptrauth(2, 1, 123, "authenticates-null-values") field;
void clear(void) { field = 0; }
void *read_field(void) { return field; }
static void call(void) {}
void (*entry)(void) = call;
void start(void) { entry(); }
EOF
clang -O2 -mkernel -ffreestanding -S test.c -o test.s
grep -Eq '[[:space:]]pacda[[:space:]]' test.s
grep -Eq '[[:space:]](autda|ldraa)[[:space:]]' test.s
clang -O2 -mkernel -ffreestanding -c test.c -o test.o
xcrun ld -arch "$XNU_ARCH" -platform_version ios "$XNU_IOS_VERSION" "$UNIXNU_SDK_VERSION" \
  -static -pie -kernel -add_split_seg_info -e _start -image_base 0xfffffe0007004000 \
  -pagezero_size 0 test.o -o test
PYTHONPATH="$ROOT/refs/XnuPrelink" python3 - <<'PY'
from pathlib import Path
import struct
from kc_image import Image
image = Image(Path("test").read_bytes())
if struct.unpack_from("<I", image.data, 8)[0] != 0xC0000002:
    raise SystemExit("Incorrect arm64e kernel ABI")
if image.kind != 2 or not any(p[1] and p[3] for p in image.fixups().values()):
    raise SystemExit("Missing authenticated function pointer or type discriminator")
print("OK: XNU builtins, authenticated nulls and kernel fixups")
PY
