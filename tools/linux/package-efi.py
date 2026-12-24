#!/usr/bin/env python3
"""Compare kernel ABI and device tree with an existing EFI bundle, then repack."""
import argparse
import hashlib
from pathlib import Path
import struct
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "refs/XnuPrelink"))
from kc_image import Image, LC_DYLD_CHAINED_FIXUPS


def check_image(data, kind, expected_format):
    image = Image(data)
    subtype, = struct.unpack_from("<I", data, 8)
    if image.kind != kind or subtype != 0xC0000002:
        raise ValueError("Unexpected arm64e image header")
    if kind == 12:
        offset = image.entries["com.apple.kernel"][1]
        if struct.unpack_from("<II", data, offset + 8) != (subtype, 2):
            raise ValueError("Embedded kernel ABI does not match the fileset")
    if b"ArmCpu: SMP bring-up complete (%u/%u CPUs running)" not in data:
        raise ValueError("Missing SMP status message")
    command = image.command(LC_DYLD_CHAINED_FIXUPS)
    if command is None:
        raise ValueError("Missing chained fixups")
    header, = struct.unpack_from("<I", data, command[0] + 8)
    table = header + struct.unpack_from("<I", data, header + 4)[0]
    count, = struct.unpack_from("<I", data, table)
    offsets = struct.unpack_from(f"<{count}I", data, table + 4)
    formats = {struct.unpack_from("<HH", data, table + off + 4) for off in offsets if off}
    fixups = image.fixups()
    auth = sum(entry[1] for entry in fixups.values())
    # ld64 indexes kernel fixups in 4 KiB chunks even for 16 KiB VM pages.
    # XnuPrelink rebuilds the collection's chains using the native page size.
    chain_size = 4096 if kind == 2 else 16384
    if kind == 2 and any((s["va"] | s["fileoff"]) % 16384 for s in image.segments):
        raise ValueError("Kernel segment alignment is not 16 KiB")
    if formats != {(chain_size, expected_format)} or not auth:
        raise ValueError(f"Unexpected fixups: {formats}, {auth} authenticated")
    print(f"kind={kind} subtype={subtype:#x} base={image.base:#x} formats={formats} "
          f"fixups={len(fixups)} authenticated={auth} entries={len(image.entries)}")
    return image.base, subtype, set(image.entries)


def device_tree(data):
    pos = 0

    def node():
        nonlocal pos
        props, children = struct.unpack_from("<II", data, pos)
        pos += 8
        values = {}
        for _ in range(props):
            name, size = struct.unpack_from("<32sI", data, pos)
            pos += 36
            values[name.rstrip(b"\0").decode()] = data[pos:pos + size]
            pos += (size + 3) & ~3
        return values, [node() for _ in range(children)]

    root = node()
    chosen = next(v for v, _ in root[1] if v["name"] == b"chosen\0")
    cpus = next(c for v, c in root[1] if v["name"] == b"cpus\0")
    if pos != len(data) or len(chosen.pop("random-seed")) != 256 or len(cpus) != 8:
        raise ValueError("Unexpected ADT layout")
    print("CPU nodes:", [v["name"].rstrip(b"\0").decode() for v, _ in cpus])
    return root


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--trustcache", required=True, type=Path)
    args = parser.parse_args()
    payload = "EFI/UniXNU/Payloads/kernel.macho"
    config = "EFI/UniXNU/unixnu.toml"
    fixed = {config, "EFI/BOOT/BOOTAA64.EFI", "EFI/UniXNU/Drivers/DarwinBoot.efi",
             "EFI/UniXNU/Drivers/slbounce.efi"}
    with zipfile.ZipFile(args.reference) as z:
        paths = {p.replace("\\", "/"): p for p in z.namelist() if not p.endswith("/")}
        files = {p: z.read(paths[p]) for p in fixed}
        reference = check_image(z.read(paths[payload]), 12, 8)
        tree = device_tree(z.read(paths[payload + ".adt"]))
        trust = z.read(paths[payload + ".trustcache"])
    if files[config] != (ROOT / "config/unixnu.toml.example").read_bytes():
        raise ValueError("Reference boot settings do not match the repository")
    entry = next(e for e in tomllib.loads(files[config].decode())["entry"] if e["type"] == "xnu")
    if not {"smp=1", "armcpu-self-ipi=1"} <= set(entry["args"].split()):
        raise ValueError("Missing SMP boot arguments")
    base, _, _ = check_image(args.kernel.read_bytes(), 2, 7)
    files[payload] = (ROOT / "out/payload" / payload).read_bytes()
    files[payload + ".adt"] = (ROOT / "out/payload" / (payload + ".adt")).read_bytes()
    files[payload + ".trustcache"] = args.trustcache.read_bytes()
    if base != reference[0] or check_image(files[payload], 12, 8) != reference:
        raise ValueError("Kernel base, CPU subtype or fileset members differ")
    if tree != device_tree(files[payload + ".adt"]) or trust != files[payload + ".trustcache"]:
        raise ValueError("Device tree or trust cache differs")
    with zipfile.ZipFile(args.output, "x", zipfile.ZIP_DEFLATED, compresslevel=4) as z:
        for path, data in sorted(files.items()):
            z.writestr(path, data)
    with zipfile.ZipFile(args.output) as z:
        if set(z.namelist()) != files.keys() or any(z.read(p) != data for p, data in files.items()):
            raise ValueError("Output verification failed")
    for path in (args.kernel, ROOT / "out/payload" / payload, args.output):
        print(hashlib.sha256(path.read_bytes()).hexdigest(), path)


if __name__ == "__main__":
    main()
