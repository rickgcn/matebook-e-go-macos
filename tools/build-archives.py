#!/usr/bin/env python3
"""Build static kernel component archives against the compiled XNU ABI.

Produces under build/archives/:
  - corecrypto-2023/libcorecrypto_kernel_noasm-namespaced.a
  - libpthread/libpthread_kernel.a
  - armdt-platform/libArmDTPlatform.a
  - armcpu/libArmCpu.a
"""

import concurrent.futures
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFS = ROOT / 'refs'
BUILD = ROOT / 'build'
OBJ_DIR = BUILD / 'xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837'
FAKEROOT = BUILD / 'fakeroot'
ARCHIVES = BUILD / 'archives'


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, _, v = line.partition('=')
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        values[k.strip()] = v
    return values


ENV = load_env(ROOT / 'config/profile-26c91.env')
ARCH = ENV['XNU_ARCH']
IOS_VERSION = ENV['XNU_IOS_VERSION']
TRIPLE = f'{ARCH}-apple-ios{IOS_VERSION}'
_major, _minor = (IOS_VERSION.split('.') + ['0'])[:2]
DEPLOYMENT = (2, (int(_major) << 16) | (int(_minor) << 8))
SUBTYPE = {'arm64': 0, 'arm64e': 2}[ARCH]


def check_object(path: Path, label: str) -> None:
    data = path.read_bytes()
    magic, cpu, subtype, kind, count = struct.unpack_from('<5I', data)
    if (magic, cpu, subtype & 0xFF, kind) != (0xFEEDFACF, 0x0100000C, SUBTYPE, 1):
        raise SystemExit(f'{label}: not an {ARCH} Mach-O object')
    offset = 32
    deployment = None
    for _ in range(count):
        cmd, length = struct.unpack_from('<II', data, offset)
        if cmd == 0x32:
            deployment = struct.unpack_from('<II', data, offset + 8)
        offset += length
    if deployment != DEPLOYMENT:
        raise SystemExit(f'{label}: deployment {deployment}, expected {DEPLOYMENT}')


def nm_symbols(paths: list[Path], mode: str, global_only: bool = True) -> set[str]:
    found: set[str] = set()
    str_paths = [str(p) for p in paths]
    for i in range(0, len(str_paths), 200):
        cmd = ['xcrun', 'nm', *(['-g'] if global_only else []), mode, '-j', *str_paths[i:i + 200]]
        out = subprocess.check_output(cmd, text=True)
        found |= {line.strip() for line in out.splitlines() if line.startswith('_')}
    return found


def kernel_symbols(global_only: bool = True) -> set[str]:
    filelist = OBJ_DIR / 'link.filelist'
    if not filelist.is_file():
        raise SystemExit(f'Missing {filelist}; run XNU pass 1 first')
    objects = [Path(line.strip()) for line in filelist.read_text().splitlines() if line.strip()]
    existing = [p for p in objects if p.is_file()]
    names = nm_symbols(existing, '-U', global_only=global_only)
    aliases = OBJ_DIR / 'all-alias.exp'
    if aliases.is_file():
        names |= {w for line in aliases.read_text().splitlines() for w in line.split() if w.startswith('_')}
    return names


def replay_compile(recipe_path: Path, source: Path, dest: Path, extra_flags: list[str]) -> None:
    record = json.loads(recipe_path.read_text().strip().rstrip(','))
    args = record['arguments']
    cmd: list[str] = []
    i = 0
    while i < len(args):
        val = args[i]
        if val == record['file']:
            cmd.append(str(source))
        elif val == '-o':
            cmd.extend(['-o', str(dest)])
            i += 1
        elif val in ('-MF', '-MT'):
            i += 1
        elif val in ('-MMD', '-MD'):
            pass
        elif val == '-Xclang' and i + 1 < len(args) and args[i + 1].startswith('-W'):
            i += 1
        elif not val.startswith('-W'):
            cmd.append(val)
        i += 1
    cmd.extend(extra_flags)
    res = subprocess.run(cmd, cwd=record['directory'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if res.returncode:
        raise SystemExit(f'Compile failed for {source.name}:\n{res.stdout[-4000:]}')
    check_object(dest, source.name)


def build_corecrypto(sdk: str) -> None:
    print('== [archive 1/4] corecrypto-2023 (namespaced)')
    src = REFS / 'corecrypto-2023'
    out = ARCHIVES / 'corecrypto-2023'
    out.mkdir(parents=True, exist_ok=True)

    proj_json = out / 'project.json'
    project = src / 'corecrypto.xcodeproj/project.pbxproj'
    if sys.platform == 'linux':
        from openstep_parser import OpenStepDecoder
        with project.open(encoding='utf-8') as stream:
            objects = OpenStepDecoder.ParseFromFile(stream)['objects']
    else:
        subprocess.run(['plutil', '-convert', 'json', '-o', str(proj_json), str(project)], check=True)
        objects = json.loads(proj_json.read_text())['objects']
    parents = {child: key for key, val in objects.items() for child in val.get('children', [])}

    def resolve(key: str) -> Path:
        entry = objects[key]
        path = entry.get('path', '')
        if entry.get('sourceTree') == 'SOURCE_ROOT' or key not in parents:
            return src / path
        return resolve(parents[key]) / path

    target = next(v for v in objects.values() if v.get('isa') == 'PBXNativeTarget' and v.get('name') == 'corecrypto_kext')
    phase = next(objects[k] for k in target['buildPhases'] if objects[k]['isa'] == 'PBXSourcesBuildPhase')
    sources = [resolve(objects[k]['fileRef']) for k in phase['files']
               if objects[objects[k]['fileRef']].get('path', '').endswith('.c')]

    inc_dir = out / 'include/corecrypto'
    inc_dir.mkdir(parents=True, exist_ok=True)
    for hdr in src.glob('*/corecrypto/*.h'):
        link = inc_dir / hdr.name
        if not link.exists():
            link.symlink_to(hdr)

    framework = FAKEROOT / 'System/Library/Frameworks/Kernel.framework/Versions/A'
    base_cmd = [
        'xcrun', '--sdk', 'iphoneos', 'clang', '-target', TRIPLE, '-isysroot', sdk,
        '-mkernel', '-ffreestanding', '-fno-builtin', '-fno-stack-check', '-std=gnu99', '-fblocks', '-O2',
        '-fno-vectorize', '-fno-slp-vectorize', '-mno-implicit-float',
        '-DKERNEL=1', '-DKERNEL_PRIVATE=1', '-DBUILDKERNEL=1', '-DCC_USE_ASM=0', '-DNDEBUG=1',
        '-DCC_DISABLE_RSAKEYGEN=1', '-Wno-deprecated-declarations', '-Wno-incompatible-library-redeclaration',
        '-I' + str(inc_dir.parent), '-I' + str(framework / 'PrivateHeaders'), '-I' + str(framework / 'Headers'),
    ]
    for folder in sorted({h.parent for h in src.rglob('*.h') if 'test' not in str(h.relative_to(src)).lower()}):
        base_cmd.extend(['-I', str(folder)])

    def compile_batch(obj_dir: Path, extra: list[str]) -> list[Path]:
        obj_dir.mkdir(parents=True, exist_ok=True)
        cmd = [*base_cmd, *extra]

        def one(c_file: Path) -> Path:
            rel = str(c_file.relative_to(src))
            name = hashlib.sha256(rel.encode()).hexdigest()[:12] + '-' + c_file.stem
            dst = obj_dir / f'{name}.o'
            res = subprocess.run([*cmd, '-c', str(c_file), '-o', str(dst)],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if res.returncode:
                raise SystemExit(f'corecrypto compile failed ({rel}):\n{res.stdout[-3000:]}')
            check_object(dst, dst.name)
            return dst

        with concurrent.futures.ThreadPoolExecutor(max_workers=int(os.environ.get('JOBS', os.cpu_count() or 4))) as pool:
            return list(pool.map(one, sources))

    plain_objs = compile_batch(out / 'objects', [])
    plain_a = out / 'libcorecrypto_kernel_noasm.a'
    plain_a.unlink(missing_ok=True)
    subprocess.run(['xcrun', 'ar', 'rcs', str(plain_a), *[str(o) for o in plain_objs]], check=True)

    collisions = sorted(nm_symbols([plain_a], '-U') & kernel_symbols(global_only=True))
    ns_hdr = out / 'namespace.h'
    ns_hdr.write_text(''.join(f'#define {sym[1:]} cc14_{sym[1:]}\n' for sym in collisions))

    ns_objs = compile_batch(out / 'objects-namespaced', ['-include', str(ns_hdr)])
    ns_a = out / 'libcorecrypto_kernel_noasm-namespaced.a'
    ns_a.unlink(missing_ok=True)
    subprocess.run(['xcrun', 'ar', 'rcs', str(ns_a), *[str(o) for o in ns_objs]], check=True)
    print(f'   built {ns_a.name} ({len(ns_objs)} objects, {len(collisions)} collisions namespaced)')


def build_libpthread(sdk: str) -> None:
    print('== [archive 2/4] libpthread-kernel')
    work = BUILD / 'libpthread-src'
    rm_work = work.exists()
    if rm_work:
        shutil.rmtree(work)
    subprocess.run(['git', 'clone', '--quiet', '--shared', str(REFS / 'libpthread'), str(work)], check=True)
    for patch in sorted((ROOT / 'patches/libpthread').glob('*.patch')):
        subprocess.run(['git', '-C', str(work), 'apply', str(patch)], check=True)

    out = ARCHIVES / 'libpthread'
    out.mkdir(parents=True, exist_ok=True)
    framework = FAKEROOT / 'System/Library/Frameworks/Kernel.framework/Versions/A'

    def compile_c(src: Path, dst: Path, ns: Path | None = None) -> None:
        cmd = [
            'xcrun', '--sdk', 'iphoneos', 'clang', '-target', TRIPLE, '-isysroot', sdk,
            '-mkernel', '-ffreestanding', '-fno-builtin', '-fno-stack-check',
            '-std=gnu11', '-fblocks', '-O2', '-mno-implicit-float',
            '-DKERNEL=1', '-DKERNEL_PRIVATE=1', '-DXNU_KERNEL_PRIVATE=1',
            '-DMACH_KERNEL_PRIVATE=1', '-DMACH_ASSERT=1', '-DDEBUG=1', '-DARM_LARGE_MEMORY=1',
            '-D__PTHREAD_EXPOSE_INTERNALS__=1', '-DABSOLUTETIME_SCALAR_TYPE=1', '-DNEEDS_SCHED_CALL_T=1',
            '-I', str(work / 'private'), '-I', str(work / 'include'), '-I', str(work),
            '-I', str(framework / 'PrivateHeaders'), '-I', str(framework / 'Headers'),
            '-Wno-deprecated-declarations', '-c', str(src), '-o', str(dst),
        ]
        if ns:
            cmd.extend(['-include', str(ns)])
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if res.returncode:
            raise SystemExit(f'libpthread compile failed ({src.name}):\n{res.stdout[-3500:]}')
        check_object(dst, dst.name)

    sources = [work / 'kern' / name for name in ('kern_init.c', 'kern_support.c', 'kern_synch.c')]
    objs = [out / f'{s.stem}.o' for s in sources]
    for s, o in zip(sources, objs):
        compile_c(s, o)

    kern_all = kernel_symbols(global_only=False)
    collisions = sorted(nm_symbols(objs, '-U') & kern_all)
    if collisions:
        ns_hdr = out / 'namespace.h'
        ns_hdr.write_text(''.join(f'#define {sym[1:]} pthread539_{sym[1:]}\n' for sym in collisions))
        for s, o in zip(sources, objs):
            compile_c(s, o, ns_hdr)

    boot_o = out / 'source_pthread_bootstrap.o'
    replay_compile(
        OBJ_DIR / 'osfmk/DEVELOPMENT/prng_random.o.json',
        BUILD / 'xnu-src/bsd/kern/source_pthread_bootstrap.c',
        boot_o,
        [],
    )

    archive = out / 'libpthread_kernel.a'
    archive.unlink(missing_ok=True)
    subprocess.run(['xcrun', 'ar', 'rcs', str(archive), *[str(o) for o in objs], str(boot_o)], check=True)
    print(f'   built {archive.name} ({len(collisions)} collisions namespaced)')


def build_cpp_driver(name: str, src_dir: Path, cpp_name: str, out_dir: Path, patch_dir: Path | None = None) -> None:
    print(f'== [archive] {name}')
    work = BUILD / f'{name.lower()}-src'
    if work.exists():
        shutil.rmtree(work)
    subprocess.run(['git', 'clone', '--quiet', '--shared', str(src_dir), str(work)], check=True)
    if patch_dir and patch_dir.is_dir():
        for patch in sorted(patch_dir.glob('*.patch')):
            subprocess.run(['git', '-C', str(work), 'apply', str(patch)], check=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    obj = out_dir / f'{name}.o'
    replay_compile(
        OBJ_DIR / 'iokit/DEVELOPMENT/IOPlatformExpert.cpo.json',
        work / cpp_name,
        obj,
        [
            '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
            '-Wno-c99-designator', '-Wno-reorder-init-list',
            *(['-Wno-missing-designated-field-initializers', '-Wno-error=unused-but-set-global'] if sys.platform == 'linux' else []),
            '-Wno-deprecated-enum-enum-conversion', '-Wno-unnecessary-virtual-specifier',
            '-I', str(BUILD / 'xnu-src/osfmk'),
        ],
    )
    archive = out_dir / f'lib{name}.a'
    archive.unlink(missing_ok=True)
    subprocess.run(['xcrun', 'ar', 'rcs', str(archive), str(obj)], check=True)
    print(f'   built {archive.name} ({TRIPLE})')


def main() -> int:
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    build_corecrypto(sdk)
    build_libpthread(sdk)
    build_cpp_driver('ArmDTPlatform', REFS / 'ArmDTPlatform', 'ArmDTPlatform.cpp', ARCHIVES / 'armdt-platform')
    build_cpp_driver('ArmCpu', REFS / 'ArmCpu', 'ArmCpu.cpp', ARCHIVES / 'armcpu', ROOT / 'patches/armcpu')
    return 0


if __name__ == '__main__':
    sys.exit(main())
