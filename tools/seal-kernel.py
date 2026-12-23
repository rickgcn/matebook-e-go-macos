#!/usr/bin/env python3
"""Pre-patch static_if test sites and populate the source corecrypto POST HMAC-SHA256.

Supports both standalone MH_EXECUTE kernels and MH_FILESET boot kernel collections
(sealing the com.apple.kernel entry).
"""

import argparse
import hashlib
import hmac
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_arch_subtype() -> tuple[str, int]:
    arch = 'arm64e'
    env_file = ROOT / 'config/profile-26c91.env'
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('XNU_ARCH='):
                arch = line.partition('=')[2].strip().strip('"').strip("'")
    return arch, {'arm64': 0, 'arm64e': 2}[arch]


def main() -> int:
    arch, expected_subtype = load_arch_subtype()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kernel', type=Path)
    parser.add_argument('--kernel-args', default='', help='Boot arguments checked for static_if overrides')
    args = parser.parse_args()

    for arg in args.kernel_args.split():
        if arg.lstrip('-').split('=', 1)[0] in ('validation_disables', 'serverperfmode', 'lcks'):
            raise SystemExit(f'Unsupported static_if-mutating boot arg: {arg}')

    data = bytearray(args.kernel.read_bytes())
    magic, cpu, subtype, kind = struct.unpack_from('<4I', data)
    header = 0
    if (magic, cpu, subtype & 0xFF) == (0xFEEDFACF, 0x0100000C, expected_subtype) and kind == 12:
        offset = 32
        for _ in range(struct.unpack_from('<I', data, 16)[0]):
            cmd, length = struct.unpack_from('<II', data, offset)
            if cmd == 0x80000035:
                name_off = struct.unpack_from('<I', data, offset + 24)[0]
                end = data.index(b'\0', offset + name_off)
                if data[offset + name_off:end] == b'com.apple.kernel':
                    header = struct.unpack_from('<Q', data, offset + 16)[0]
                    break
            offset += length
        if not header:
            raise SystemExit('MH_FILESET image has no com.apple.kernel entry')
        magic, cpu, subtype, kind = struct.unpack_from('<4I', data, header)

    if (magic, cpu, subtype & 0xFF, kind) != (0xFEEDFACF, 0x0100000C, expected_subtype, 2):
        raise SystemExit(f'Expected {arch} MH_EXECUTE kernel or MH_FILESET containing one')
    if b'_source_corecrypto14_bootstrap\0' not in data:
        print('== Source corecrypto bootstrap absent; skipping POST HMAC seal')
        return 0

    offset = header + 32
    code = None
    integrity = None
    segments = []
    sections = {}
    symtab = None
    chained = False

    for _ in range(struct.unpack_from('<I', data, header + 16)[0]):
        cmd, length = struct.unpack_from('<II', data, offset)
        if cmd == 0x80000034:
            chained = True
        elif cmd == 0x2:
            symtab = struct.unpack_from('<4I', data, offset + 8)
        elif cmd == 0x19:
            seg_name, va, _, fileoff, _ = struct.unpack_from('<16s4Q', data, offset + 8)
            seg_name = seg_name.rstrip(b'\0')
            segments.append((seg_name, va, fileoff))
            for idx in range(struct.unpack_from('<I', data, offset + 64)[0]):
                sec = offset + 72 + idx * 80
                s_name, s_seg, s_addr, s_size, s_off = struct.unpack_from('<16s16sQQI', data, sec)
                s_name, s_seg = s_name.rstrip(b'\0'), s_seg.rstrip(b'\0')
                sections[(s_seg, s_name)] = (s_addr, s_size, s_off)
                if s_name == b'__text' and s_seg in (b'__TEXT', b'__TEXT_EXEC') and code is None:
                    code = (s_off, s_size, s_addr)
                if s_name == b'__fips_hmacs':
                    if integrity is not None or s_size != 32:
                        raise SystemExit('Expected exactly one 32-byte __fips_hmacs section')
                    integrity = s_off
        offset += length

    if code is None or integrity is None:
        raise SystemExit('Missing __text or __fips_hmacs section')

    base = next(va for name, va, _ in segments if name == b'__TEXT')
    if code[2] - base != code[0] - header:
        raise SystemExit('Header-relative text layout differs from POST file-offset contract')

    def lookup(wanted: set[bytes]) -> dict[bytes, int]:
        out: dict[bytes, int] = {}
        if not symtab:
            return out
        symoff, nsyms, stroff, _ = symtab
        for idx in range(nsyms):
            strx, n_type, _, _, value = struct.unpack_from('<IBBHQ', data, symoff + idx * 16)
            name = bytes(data[stroff + strx:data.index(b'\0', stroff + strx)])
            if name in wanted and (n_type & 0x0E) == 0x0E:
                out[name] = value
        return out

    flips = (b'_static_if_test_key_true_to_false_jump_key', b'_static_if_test_key_false_to_true_jump_key')
    present = lookup({b'_static_if_tests_setup', *flips})
    patched = 0
    if b'_static_if_tests_setup' in present and not header:
        mask = 0x3FFFFFFF if chained else 0x7FFFFFFFFFF
        keys = {(present[n] - (base if chained else 0)) & mask for n in flips if n in present}
        entries = sections.get((b'__DATA_CONST', b'__static_if')) or sections.get((b'__BOOTDATA', b'__static_if'))
        if entries is None:
            raise SystemExit('Missing __static_if section')
        e_addr, e_size, e_off = entries
        for pos in range(0, e_size, 16):
            delta, target, link = struct.unpack_from('<iiQ', data, e_off + pos)
            if (link & mask & ~3) not in keys:
                continue
            point = e_addr + pos + delta
            if not (code[2] <= point < code[2] + code[1]):
                continue
            site = code[0] + point - code[2]
            cur = struct.unpack_from('<I', data, site)[0]
            branch = 0x14000000 | ((target >> 2) & 0x03FFFFFF)
            expected, final = (branch, 0xD503201F) if (link & 1) else (0xD503201F, branch)
            if cur == final:
                patched += 1
                continue
            if cur != expected:
                raise SystemExit(f'Unexpected static_if instruction at {point:#x}: {cur:#010x}')
            struct.pack_into('<I', data, site, final)
            patched += 1

    mac = hmac.digest(b'\0', data[code[0]:code[0] + code[1]], 'sha256')
    data[integrity:integrity + 32] = mac
    args.kernel.write_bytes(data)
    print(f'== Sealed {args.kernel.name}: hmac={mac.hex()[:16]}..., static_if_patched={patched}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
