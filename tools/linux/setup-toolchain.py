#!/usr/bin/env python3
"""Build a Linux-hosted Mach-O toolchain in a private prefix."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from types import SimpleNamespace
import zipfile

ROOT = Path(__file__).resolve().parents[2]
LOCK = json.loads((ROOT / "config/toolchain.lock.json").read_text())
PREFIX = Path(os.environ.get("XNU_TOOLCHAIN", "~/toolchains/xnu")).expanduser().resolve()
CACHE = Path(os.environ.get("XNU_DOWNLOADS", "~/build/xnu/downloads")).expanduser().resolve()
HOST = PREFIX / "host"
BIN = PREFIX / "bin"
WORK = PREFIX / "sources"
JOBS = os.environ.get("JOBS", "12")
PATCHES = ROOT / "patches/toolchain"


def run(*args, cwd=None, **kw):
    subprocess.run([str(s) for s in args], cwd=cwd, check=True, **kw)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(name, url, expected):
    archive = CACHE / name
    if not archive.exists():
        temp = archive.with_suffix(".partial")
        run("curl", "-fsSL", "--retry", "4", "--connect-timeout", "20", url, "-o", temp)
        if digest(temp) != expected:
            raise SystemExit(f"Unexpected digest for {name}")
        temp.replace(archive)
    elif digest(archive) != expected:
        raise SystemExit(f"Invalid cached file: {archive}")
    return archive


def source(name, patches=()):
    repo, rev, checksum = LOCK[name]
    dest = WORK / name
    key = checksum + "".join(digest(p) for p in patches)
    stamp = dest / ".source-id"
    if stamp.is_file() and stamp.read_text() == key:
        return dest
    archive = fetch(name + ".tar.gz", f"https://codeload.github.com/{repo}/tar.gz/{rev}", checksum)
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise SystemExit(f"Use a clean source directory for {name}: {dest}")
    paths = []
    if name == "llvm":
        paths = ["--wildcards", *[f"*/{p}/*" for p in
                 ("llvm", "clang", "cmake", "third-party", "libc", "compiler-rt", "runtimes")]]
    run("tar", "-xzf", archive, "-C", dest, "--strip-components=1", *paths)
    for patch in patches:
        run("patch", "--batch", "-p1", "-i", patch, cwd=dest)
    stamp.write_text(key)
    return dest


def compiler(linux):
    tree = source("llvm", [linux / "llvm-xnu-builtin-type.patch",
                           PATCHES / "0001-authenticated-null-qualifier.patch",
                           PATCHES / "0003-arm64e-kernel-abi.patch"])
    build = WORK / "llvm-build"
    run("cmake", "-G", "Ninja", "-S", tree / "llvm", "-B", build,
        "-DCMAKE_C_COMPILER=clang-23", "-DCMAKE_CXX_COMPILER=clang++-23",
        "-DLLVM_USE_LINKER=lld", "-DLLVM_ENABLE_PROJECTS=clang",
        "-DLLVM_TARGETS_TO_BUILD=AArch64", "-DCMAKE_BUILD_TYPE=Release",
        "-DCMAKE_C_FLAGS_RELEASE=-O1 -DNDEBUG", "-DCMAKE_CXX_FLAGS_RELEASE=-O1 -DNDEBUG",
        "-DLLVM_INCLUDE_TESTS=OFF", "-DLLVM_INCLUDE_EXAMPLES=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF",
        "-DCLANG_ENABLE_STATIC_ANALYZER=OFF", "-DCLANG_ENABLE_ARCMT=OFF",
        "-DLLVM_PARALLEL_LINK_JOBS=1", f"-DCMAKE_INSTALL_PREFIX={PREFIX}/llvm")
    run("ninja", "-C", build, "-j", JOBS, "install-clang", "install-clang-resource-headers")
    for folder in ("include/profile", "lib/profile"):
        shutil.copytree(tree / "compiler-rt" / folder, PREFIX / "resources/compiler-rt" / folder,
                        dirs_exist_ok=True)
    shutil.copytree(source("libc") / "include", PREFIX / "resources/libc", dirs_exist_ok=True)


def host_tools(linux):
    env = dict(os.environ, CC="/usr/bin/clang-18", CXX="/usr/bin/clang++-18")
    dispatch = source("swift-corelibs-libdispatch")
    prefix = HOST / "libdispatch"
    run("cmake", "-G", "Ninja", "-S", dispatch, "-B", dispatch / "build",
        "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_INSTALL_PREFIX={prefix}",
        "-DCMAKE_INSTALL_LIBDIR=lib", env=env)
    run("ninja", "-C", dispatch / "build", "-j", JOBS, "install", env=env)
    tools = source("cctools-port") / "cctools"
    run("./configure", f"--prefix={HOST}", "--target=arm64-apple-darwin", "--program-prefix=",
        "--disable-lto-support", f"--with-libdispatch={prefix}", f"--with-libblocksruntime={prefix}",
        cwd=tools, env=env)
    run("make", "-j", JOBS, "PROGRAM_PREFIX=", cwd=tools)
    run("make", "install", "PROGRAM_PREFIX=", cwd=tools)
    run("cp", "-a", str(tools / "include") + "/.", HOST / "include")
    (HOST / "lib").mkdir(exist_ok=True)
    for name in ("libmacho", "libstuff"):
        shutil.copy2(tools / name / ".libs" / (name + ".a"), HOST / "lib")
    # Use only the pinned host compiler support headers and wrapper.
    helper = runpy.run_path(str(linux / "setup-toolchain.py"))
    helper["host_cc"](HOST, HOST / "include", SimpleNamespace(cc=env["CC"]))
    for name in ("xcrun", "plutil", "install", "gm4", "clang", "clang++", "cc"):
        run("install", "-m755", linux / name, BIN)
    shutil.copy2(linux / "TargetConditionals.h", PREFIX / "share")
    mig = source("bootstrap_cmds") / "migcom.tproj"
    run("bison", "-y", "-d", "parser.y", cwd=mig)
    run("flex", "-o", "lexxer.c", "lexxer.l", cwd=mig)
    (HOST / "libexec").mkdir(exist_ok=True)
    run(env["CC"], "-Ulinux", '-DMIG_VERSION="bootstrap_cmds-138"', "-idirafter",
        HOST / "include/foreign", "-o", HOST / "libexec/migcom",
        "error.c", "global.c", "header.c", "lexxer.c", "y.tab.c", "routine.c", "server.c",
        "statement.c", "string.c", "type.c", "user.c", "utils.c", "mig.c", cwd=mig)
    run("install", "-m755", mig / "mig.sh", HOST / "bin/mig")
    iig = source("iig-port", [linux / "iig-port-darwin-target.patch",
                              PATCHES / "0002-iig-member-cast.patch"])
    run(env["CXX"], "-std=c++17", "-I/usr/lib/llvm-18/include", "-L/usr/lib/llvm-18/lib",
        '-DUNIXNU_CLANG_RESOURCE_DIR="/usr/lib/llvm-18/lib/clang/18"', iig / "iig.cpp",
        "-Wl,-rpath,/usr/lib/llvm-18/lib", "-lclang", "-ldl", "-o", BIN / "iig")
    run("make", "-C", source("lzfse"), "install", f"INSTALL_PREFIX={PREFIX}", "CC=cc")
    with zipfile.ZipFile(fetch("openstep.whl", *LOCK["openstep"])) as wheel:
        wheel.extractall(PREFIX / "python")


if __name__ == "__main__":
    if os.getuid() == 0:
        raise SystemExit("Run under the build user's account.")
    for path in (BIN, WORK, CACHE, PREFIX / "share", PREFIX / "resources"):
        path.mkdir(parents=True, exist_ok=True)
    support = source("unixnu") / "scripts/linux"
    host_tools(support)
    compiler(support)
    run(PREFIX / "llvm/bin/clang", "--version")
    run(HOST / "bin/ld", "-v")
