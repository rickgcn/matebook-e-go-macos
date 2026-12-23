#!/usr/bin/env python3
"""Standalone compiler from dts/gaokun3.dts to Apple Device Tree (kernel.macho.adt).

Self-contained FDT v17 reader and ADT binary encoder with zero external script dependencies.
"""

import argparse
from dataclasses import dataclass, field
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ARM_IO_ALIGN = 1 << 24
STRINGS = {'compatible', 'device_type', 'reg-names', 'interrupt-names', 'clock-names', 'method'}
U32_PROPS = {'#interrupt-cells', '#iommu-cells', '#clock-cells',
             'clock-frequency', 'timebase-frequency'}
U64_PROPS = {'redistributor-stride'}
FLAG_PROPS = {'interrupt-controller', 'dma-coherent'}


@dataclass
class FdtNode:
    name: str
    parent: object = None
    properties: dict[str, bytes] = field(default_factory=dict)
    children: list['FdtNode'] = field(default_factory=list)

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def strings(self, key: str) -> list[str]:
        raw = self.properties.get(key, b'')
        return [v.decode() for v in raw.rstrip(b'\0').split(b'\0')] if raw else []

    def cells(self, key: str) -> list[int]:
        raw = self.properties.get(key, b'')
        if len(raw) % 4:
            raise ValueError(f'{self.name}: {key} length not a multiple of 4')
        return list(struct.unpack(f'>{len(raw) // 4}I', raw))

    def scalar(self, key: str, default: int | None = None) -> int:
        vals = self.cells(key)
        if not vals and default is not None:
            return default
        if len(vals) != 1:
            raise ValueError(f'{self.name}: {key} requires one cell')
        return vals[0]

    def enabled(self) -> bool:
        return self.strings('status') in ([], ['okay'], ['ok']) and (self.parent is None or self.parent.enabled())


def read_fdt(blob: bytes) -> FdtNode:
    magic, total, struct_off, str_off, _, version, _, _, str_len, struct_len = struct.unpack_from('>10I', blob)
    if magic != 0xD00DFEED or version != 17 or total > len(blob):
        raise ValueError('Invalid FDT v17 header')
    stack: list[FdtNode] = []
    root: FdtNode | None = None
    pos, limit = struct_off, struct_off + struct_len
    while pos + 4 <= limit:
        tag = struct.unpack_from('>I', blob, pos)[0]
        pos += 4
        if tag == 1:
            end = blob.index(b'\0', pos, limit)
            entry = FdtNode(blob[pos:end].decode(), stack[-1] if stack else None)
            if stack:
                stack[-1].children.append(entry)
            else:
                root = entry
            stack.append(entry)
            pos = (end + 4) & ~3
        elif tag == 2:
            stack.pop()
        elif tag == 3:
            plen, name_off = struct.unpack_from('>II', blob, pos)
            pos += 8
            end = blob.index(b'\0', str_off + name_off, str_off + str_len)
            name = blob[str_off + name_off:end].decode()
            stack[-1].properties[name] = blob[pos:pos + plen]
            pos = (pos + plen + 3) & ~3
        elif tag == 9:
            if root is None or stack:
                raise ValueError('Incomplete FDT')
            return root
        elif tag != 4:
            raise ValueError(f'Unknown FDT token: {tag}')
    raise ValueError('Missing FDT_END token')


def u_from_cells(cells: list[int]) -> int:
    val = 0
    for c in cells:
        val = (val << 32) | c
    return val


def reg_pairs(entry: FdtNode) -> list[tuple[int, int]]:
    bus = entry.parent
    ac = bus.scalar('#address-cells', 2)
    sc = bus.scalar('#size-cells', 1)
    stride = ac + sc
    cells = entry.cells('reg')
    if not stride or len(cells) % stride:
        raise ValueError(f'{entry.name}: invalid reg property')
    return [(u_from_cells(cells[i:i + ac]), u_from_cells(cells[i + ac:i + stride]))
            for i in range(0, len(cells), stride)]


def to_phys(bus: FdtNode, addr: int, size: int) -> int:
    while bus.parent is not None:
        if 'ranges' not in bus.properties:
            raise ValueError(f'{bus.name}: missing ranges')
        cells = bus.cells('ranges')
        if cells:
            cn = bus.scalar('#address-cells', 2)
            pn = bus.parent.scalar('#address-cells', 2)
            sn = bus.scalar('#size-cells', 1)
            w = cn + pn + sn
            matched = []
            for i in range(0, len(cells), w):
                child = u_from_cells(cells[i:i + cn])
                parent = u_from_cells(cells[i + cn:i + cn + pn])
                length = u_from_cells(cells[i + cn + pn:i + w])
                if child <= addr and addr + size <= child + length:
                    matched.append(parent + addr - child)
            if len(matched) != 1:
                raise ValueError(f'{bus.name}: ambiguous ranges translation')
            addr = matched[0]
        bus = bus.parent
    return addr


def adt_node(name: str, props: list[tuple[str, bytes]] = (), children: list[bytes] = ()) -> bytes:
    all_props = [('name', name.encode() + b'\0'), *props]
    out = bytearray(struct.pack('<II', len(all_props), len(children)))
    for key, val in all_props:
        key_b = key.encode()
        if len(key_b) > 31:
            raise ValueError(f'ADT property name > 31 bytes: {key}')
        out += struct.pack('<32sI', key_b, len(val))
        out += val + bytes(-len(val) % 4)
    for child in children:
        out += child
    return bytes(out)


def empty_nvram_proxy() -> list[tuple[str, bytes]]:
    def hdr(name: bytes, size: int) -> bytearray:
        raw = bytearray(struct.pack('<BBH12s', 0x70, 0, size // 16, name))
        csum = sum(raw)
        while csum > 255:
            csum = (csum & 255) + (csum >> 8)
        raw[1] = csum
        return raw

    img = bytearray(8192)
    img[:16] = hdr(b'nvram', 32)
    img[32:48] = hdr(b'common', 16 + 2048)
    free_at = 32 + 16 + 2048
    img[free_at:free_at + 16] = hdr(b'free', len(img) - free_at)
    struct.pack_into('<I', img, 16, zlib.adler32(img[20:]))
    return [
        ('nvram-bank-size', struct.pack('<I', len(img))),
        ('nvram-bank-count', struct.pack('<I', 1)),
        ('nvram-current-bank', struct.pack('<I', 0)),
        ('nvram-proxy-data', bytes(img)),
    ]


def hw_props(entry: FdtNode, handles: dict[int, FdtNode], io_base: int = 0) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for key, raw in entry.properties.items():
        if key in STRINGS:
            out.append((key, raw))
        elif key == 'phandle':
            out.append(('AAPL,phandle', struct.pack('<I', entry.scalar(key))))
        elif key in U32_PROPS:
            out.append((key, struct.pack('<I', entry.scalar(key))))
        elif key in U64_PROPS:
            out.append((key, struct.pack('<Q', u_from_cells(entry.cells(key)))))
        elif key in FLAG_PROPS:
            out.append((key, b''))
        elif key == 'interrupt-parent':
            out.append((key, struct.pack('<I', entry.scalar(key))))
        elif key == 'interrupts':
            prov = entry
            while prov and 'interrupt-parent' not in prov.properties:
                prov = prov.parent
            handle = prov.scalar('interrupt-parent')
            cells = entry.cells(key)
            out.append((key, struct.pack(f'<{len(cells)}I', *cells)))
            if 'interrupt-parent' not in entry.properties:
                out.append(('interrupt-parent', struct.pack('<I', handle)))
        elif key == 'reg':
            pairs = [(to_phys(entry.parent, a, s) - io_base, s) for a, s in reg_pairs(entry)]
            out.append((key, b''.join(struct.pack('<QQ', a, s) for a, s in pairs)))
    return out


def simple_framebuffer_prop(root: FdtNode) -> list[tuple[str, bytes]]:
    chosen = next((c for c in root.children if c.name == 'chosen' and c.enabled()), None)
    if chosen is None:
        return []
    fb = next((c for c in chosen.children if 'simple-framebuffer' in c.strings('compatible') and c.enabled()), None)
    if fb is None:
        return []
    pairs = reg_pairs(fb)
    if len(pairs) != 1:
        raise ValueError(f'{fb.name}: simple-framebuffer requires one reg entry')
    base, size = pairs[0]
    base = to_phys(fb.parent, base, size)
    width = fb.scalar('width')
    height = fb.scalar('height')
    stride = fb.scalar('stride')
    fmt = fb.strings('format')
    if fmt not in (['a8r8g8b8'], ['x8r8g8b8'], ['a8b8g8r8'], ['x8b8g8r8']):
        raise ValueError(f'{fb.name}: unsupported simple-framebuffer format {fmt}')
    depth = 32
    if base == 0 or (base & 3) or width == 0 or height == 0 or stride < width * 4 or stride * height > size:
        raise ValueError(f'{fb.name}: invalid simple-framebuffer geometry')
    return [('darwinboot-framebuffer', struct.pack('<6Q', base, 1, stride, width, height, depth))]


def encode_adt(dtb_path: Path, unique_chip_id: int, owned_memory_size: int, with_trust_cache: bool) -> bytes:
    root = read_fdt(dtb_path.read_bytes())
    entries = list(root.walk())
    handles = {e.scalar('phandle'): e for e in entries if 'phandle' in e.properties}

    mem_nodes = [c for c in root.children if c.strings('device_type') == ['memory'] and c.enabled()]
    if len(mem_nodes) != 1 or len(reg_pairs(mem_nodes[0])) != 1:
        raise ValueError('DTS must declare one contiguous memory node')
    dram_base, dram_size = reg_pairs(mem_nodes[0])[0]

    if not (0x10000000 <= owned_memory_size <= 0x400000000) or (owned_memory_size % 0x200000):
        raise ValueError('owned_memory_size must be 256 MiB..16 GiB in 2 MiB steps')

    chosen_props: list[tuple[str, bytes]] = [
        ('random-seed', os.urandom(256)),
        ('dram-base', struct.pack('<Q', dram_base)),
        ('dram-size', struct.pack('<Q', dram_size)),
        *empty_nvram_proxy(),
        ('unique-chip-id', struct.pack('<Q', unique_chip_id)),
        ('chip-id', struct.pack('<I', 0x6050)),
        ('darwinboot-memory-size', struct.pack('<Q', owned_memory_size)),
        ('darwinboot-memory-excluded', bytes(16 * 256)),
        *simple_framebuffer_prop(root),
        ('osenvironment', b'main\0'),
        ('crypto-hash-method', b'sha2-384\0'),
        ('cryptex1-certificate-format', b'x509\0'),
        ('board-id', struct.pack('<I', 4)),
        ('security-domain', struct.pack('<I', 1)),
        ('certificate-production-status', struct.pack('<I', 0)),
        ('effective-production-status-ap', struct.pack('<I', 0)),
        ('certificate-security-mode', struct.pack('<I', 1)),
        ('effective-security-mode-sep', struct.pack('<I', 1)),
        ('amfi-only-platform-code', struct.pack('<I', 1)),
        ('kernel-ctrr-to-be-enabled', struct.pack('<I', 0)),
    ]
    mem_map = [('TrustCache', bytes(16))] if with_trust_cache else []
    asmb = adt_node('asmb', [('lp-sip0', struct.pack('<Q', 0)), ('lp-sip1', struct.pack('<I', 1))])
    chosen = adt_node('chosen', chosen_props, [adt_node('memory-map', mem_map), adt_node('manifest-properties'), asmb])

    cpus_fdt = next(c for c in root.children if c.name == 'cpus')
    tb_freq = cpus_fdt.scalar('timebase-frequency')
    cpu_nodes: list[bytes] = []
    for c in cpus_fdt.children:
        if not c.enabled():
            continue
        reg_val = reg_pairs(c)[0][0]
        cprops = [
            ('reg', struct.pack('<I', reg_val)),
            ('state', b'running\0' if not cpu_nodes else b'waiting\0'),
            ('device_type', b'cpu\0'),
            ('compatible', c.properties['compatible']),
            ('timebase-frequency', struct.pack('<I', tb_freq)),
        ]
        if 'unixnu,cluster-type' in c.properties:
            cprops.append(('cluster-type', struct.pack('<I', ord(c.strings('unixnu,cluster-type')[0]))))
        cpu_nodes.append(adt_node(f'cpu{len(cpu_nodes)}', cprops))

    psci_fdt = next(c for c in root.children if c.name == 'psci')
    psci_node = adt_node('psci', hw_props(psci_fdt, handles))

    hw = [e for e in entries if 'unixnu,adt-name' in e.properties and e.enabled()]
    spans = [(to_phys(e.parent, a, s), s) for e in hw if 'reg' in e.properties for a, s in reg_pairs(e)]
    io_base = min(a for a, _ in spans) & ~(ARM_IO_ALIGN - 1)
    io_top = -(-max(a + s for a, s in spans) // ARM_IO_ALIGN) * ARM_IO_ALIGN
    io_size = io_top - io_base
    arm_io = adt_node(
        'arm-io',
        [
            ('device_type', b'arm-io\0'),
            ('#address-cells', struct.pack('<I', 2)),
            ('#size-cells', struct.pack('<I', 2)),
            ('ranges', struct.pack('<QQQ', 0, io_base, io_size)),
        ],
        [adt_node(e.strings('unixnu,adt-name')[0], hw_props(e, handles, io_base)) for e in hw],
    )

    defaults = adt_node('defaults', [
        ('sleep-disabled', struct.pack('<I', 1)),
        ('vmm-present', struct.pack('<I', 1)),
        ('insecure_hpr', struct.pack('<I', 1)),
        ('fp-identity-scrambler-version', struct.pack('<I', 2)),
    ])
    options = adt_node('options')
    product = adt_node('product', [
        ('product-name', b'MacBook Pro (14-inch PROLED XDR Display)\0'),
        ('product-description', b'MacBook Pro (14-inch PROLED XDR Display)\0'),
        ('fdr-product-type', b'Mac17,11\0'),
        ('sub-product-type', b'Mac17,11\0'),
        ('unique-model', b'K114cAP\0'),
        ('partition-style', b'macOS\0'),
        ('compatible-device-fallback', b'Mac17,7\0'),
        ('compatible-app-variant', b'MacFamily20,1\0'),
        ('app-macho-architecture', b'arm64\0'),
        ('artwork-device-idiom', b'mac\0'),
        ('artwork-display-gamut', b'Rec2020\0'),
        ('ideal-screen-colorspace', b'P3A\0'),
        ('artwork-dynamic-displaymode', b'0\0'),
        ('framebuffer-identifier', b'0\0'),
        ('chrome-identifier', b'0\0'),
        ('graphics-featureset-class', b'APPLE10\0'),
        ('graphics-featureset-fallbacks', b'APPLE9:APPLE8:APPLE7:APPLE6:APPLE5:APPLE4:APPLE3:APPLE3v1:APPLE2:APPLE1:GLES2,0\0'),
        ('mobiledevice-min-ver', b'1857\0'),
        ('udid-version', struct.pack('<I', 2)),
        ('artwork-scale-factor', struct.pack('<I', 2)),
        ('artwork-device-subtype', struct.pack('<I', 1986)),
        ('allow-32bit-apps', struct.pack('<I', 1)),
        ('oled-display', struct.pack('<I', 1)),
        ('has-round-cornered-mac-display', struct.pack('<I', 1)),
        ('partially-occluded-display', struct.pack('<I', 1)),
        ('supports-burnin-mitigation', struct.pack('<I', 1)),
        ('display-mirroring', struct.pack('<I', 1)),
        ('sandman-support', struct.pack('<I', 1)),
        ('lockdown-certtype', struct.pack('<I', 1)),
        ('has-virtualization', struct.pack('<I', 1)),
        ('upgradeable-memory', struct.pack('<I', 0)),
        ('single-stage-boot', struct.pack('<I', 1)),
        ('dual-iboot-support', struct.pack('<I', 1)),
        ('atomic-firmware-update-support', struct.pack('<I', 1)),
        ('ptp-large-files', struct.pack('<I', 1)),
    ])

    root_props = [
        ('compatible', b'K114cAP\0' + root.properties['compatible']),
        ('#address-cells', struct.pack('<I', 2)),
        ('#size-cells', struct.pack('<I', 2)),
        ('model', b'Mac17,11\0'),
        ('target-type', b'K114c\0'),
        ('target-sub-type', b'K114cAP\0'),
        ('manufacturer', b'Apple Inc.\0'),
        ('secure-root-prefix', b'md\0'),
    ]
    return adt_node('device-tree', root_props, [chosen, adt_node('cpus', children=cpu_nodes), psci_node, arm_io, defaults, options, product])


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dts', type=Path, default=root / 'dts/gaokun3.dts')
    parser.add_argument('--dtb-out', type=Path, default=root / 'build/device-tree/gaokun3.dtb')
    parser.add_argument('--output', type=Path, default=root / 'out/payload/EFI/UniXNU/Payloads/kernel.macho.adt')
    parser.add_argument('--unique-chip-id', default='0000000082800001')
    parser.add_argument('--owned-memory-size', type=lambda v: int(v, 0), default=0x100000000)
    parser.add_argument('--no-trust-cache', action='store_true')
    args = parser.parse_args()

    dtc = shutil.which('dtc')
    if not dtc:
        raise SystemExit('dtc not found in PATH')

    args.dtb_out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [dtc, '-I', 'dts', '-O', 'dtb', '-i', str(args.dts.parent), '-o', str(args.dtb_out), str(args.dts)],
        check=True,
    )

    adt = encode_adt(args.dtb_out, int(args.unique_chip_id, 16), args.owned_memory_size, not args.no_trust_cache)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(adt)
    print(f'== ADT ready: {args.output} ({len(adt)} bytes, sha256 {hashlib.sha256(adt).hexdigest()})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
