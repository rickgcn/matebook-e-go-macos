# Compile the kernel-only libraries without an Xcode project.
build_kernel_runtime() {
  local lib="$FAKEROOT/usr/local/lib/kernel" obj="$BUILD/runtime"
  local framework="$FAKEROOT/System/Library/Frameworks/Kernel.framework/Versions/A"
  local rt="$TOOLCHAIN/resources/compiler-rt" dispatch="$REFS/libdispatch"
  local name
  local -a includes=(-I"$framework/PrivateHeaders" -I"$framework/Headers"
    -I"$FAKEROOT/usr/include" -I"$FAKEROOT/usr/local/include" -I"$XNU_SRC/EXTERNAL_HEADERS")
  mkdir -p "$lib" "$obj" "$FAKEROOT/usr/local/include/kernel/os"
  if [[ ! -f $lib/libfirehose_kernel.a ]]; then
    echo "== [3/6] Building libfirehose_kernel"
    xcrun clang -mkernel -nostdinc -Os -std=gnu11 -Wno-packed -fblocks \
      -DKERNEL=1 -DDISPATCH_USE_DTRACE=0 -DOS_ATOMIC_CONFIG_MEMORY_ORDER_DEPENDENCY=1 \
      -DOS_ATOMIC_CONFIG_STARVATION_FREE_ONLY=0 -I"$dispatch" "${includes[@]}" \
      -I"$FAKEROOT/usr/local/include/os" -I"$FAKEROOT/usr/local/include/firehose" \
      -isystem "$(xcrun clang -print-resource-dir)/include" \
      -c "$dispatch/src/firehose/firehose_buffer.c" -o "$obj/firehose_buffer.o"
    cp "$FAKEROOT/usr/local/include/os/firehose_buffer_private.h" "$FAKEROOT/usr/local/include/kernel/os/"
    xcrun ar rcs "$lib/libfirehose_kernel.a" "$obj/firehose_buffer.o"
  fi
  if [[ ! -f $lib/libcc_kext.a ]]; then
    local -a objects=()
    for name in InstrProfiling InstrProfilingBuffer InstrProfilingPlatformDarwin \
                InstrProfilingWriter InstrProfilingInternal InstrProfilingVersionVar; do
      xcrun clang -mkernel -isysroot "$FAKEROOT" -DKERNEL_USE -O2 -fPIC \
        -I"$rt/include" -I"$framework/Headers" -idirafter "$TOOLCHAIN/resources/libc" \
        -idirafter "$XNU_SRC/libsyscall/wrappers" -c "$rt/lib/profile/$name.c" -o "$obj/$name.o"
      objects+=("$obj/$name.o")
    done
    xcrun ar rcs "$lib/libcc_kext.a" "${objects[@]}"
  fi
}
build_kernel_runtime
