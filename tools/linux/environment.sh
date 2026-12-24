# Linux build environment. This file is sourced by build-xnu.sh.
TOOLCHAIN="${XNU_TOOLCHAIN:-$HOME/toolchains/xnu}"
export LC_ALL=C
export PATH="$TOOLCHAIN/bin:$TOOLCHAIN/host/bin:$PATH"
export PYTHONPATH="$TOOLCHAIN/python${PYTHONPATH:+:$PYTHONPATH}"
export XNU_TOOLCHAIN_BIN="$TOOLCHAIN/bin $TOOLCHAIN/host/bin"
export HOST_CC="$TOOLCHAIN/host/bin/xnu-host-cc" MIGCOM="$TOOLCHAIN/host/libexec/migcom"
export PLATFORM=iPhoneOS
export UNIXNU_SDKROOT="${XNU_SDKROOT:-$FAKEROOT}"
export UNIXNU_SDK_VERSION=26.5
export UNIXNU_PLATFORM_PATH="$BUILD/Platforms/iPhoneOS.platform"
export CROSS_CLANG="${CROSS_CLANG:-$TOOLCHAIN/llvm/bin/clang}"
export DARWIN_TRIPLE="$XNU_ARCH-apple-ios$XNU_IOS_VERSION"
# The generic arm64e target uses Apple A12 (ARMv8.3), with no A14-only features.
export CROSS_EXTRA_FLAGS="-fptrauth-function-pointer-type-discrimination -mllvm -xnu-arm64e-kernel-abi -mllvm -disable-atexit-based-global-dtor-lowering -D__PTRAUTH_INTRINSICS__=1 -D__ARM_ARCH_8_2__=1 -D__ARM_ARCH_8_3__=1"
export JOBS="${JOBS:-12}"
HOST_ARGS=(TIGHTBEAMC=tightbeamc-not-supported BUILD_DSYM=0 "LD_KERNEL_LIBS=$FAKEROOT/usr/local/lib/kernel/libcc_kext.a")
mkdir -p "$UNIXNU_PLATFORM_PATH" "$FAKEROOT/usr/include"
if ! cmp -s "$TOOLCHAIN/share/TargetConditionals.h" "$FAKEROOT/usr/include/TargetConditionals.h"; then
  cp "$TOOLCHAIN/share/TargetConditionals.h" "$FAKEROOT/usr/include/"
fi
