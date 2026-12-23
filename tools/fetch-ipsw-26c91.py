#!/usr/bin/env python3
"""Fetch only required macOS 27.3.1 (26C91) boot inputs from an IPSW URL or local file.

Reads ZIP members via HTTP Range requests so the 25.7 GB IPSW is never downloaded in full.
Outputs:
  - kernelcache.decompressed  (unwrapped IM4P, LZFSE-decoded arm64 MH_FILESET, SHA-256 verified)
  - kernel.macho.trustcache   (DarwinBoot version-2 trust cache bundle)
  - manifest.json             (recorded member paths and digests)
"""

import argparse
import hashlib
import http.client
import io
import json
import os
import platform
import plistlib
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

CHUNK = 4 << 20


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, val = line.partition('=')
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        values[key.strip()] = val
    return values


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


class RangeFile(io.RawIOBase):
    """Read-only seekable file backed by HTTP Range requests."""

    def __init__(self, url: str, block: int = CHUNK, retries: int = 4):
        self.url = url
        self.block = block
        self.retries = retries
        self.position = 0
        self.cache: dict[int, bytes] = {}
        self.size = self._request()
        self._request(0, 0)

    def _request(self, start: int | None = None, end: int | None = None):
        headers = {'Accept-Encoding': 'identity', 'User-Agent': 'gaokun3-ipsw-fetch'}
        if start is not None:
            headers['Range'] = f'bytes={start}-{end}'
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(
                    self.url, headers=headers, method='HEAD' if start is None else 'GET'
                )
                with urllib.request.urlopen(req, timeout=120) as resp:
                    if start is None:
                        size = int(resp.headers['Content-Length'])
                        if resp.status != 200 or size <= 0:
                            raise OSError(f'Unexpected HEAD response: {resp.status}')
                        return size
                    expected = end - start + 1
                    if resp.status != 206:
                        raise OSError(f'Expected HTTP 206, got {resp.status}')
                    data = resp.read(expected + 1)
                    if len(data) != expected:
                        raise OSError(f'Short range read: got {len(data)}, expected {expected}')
                    return data
            except (OSError, http.client.HTTPException) as err:
                if isinstance(err, urllib.error.HTTPError) and err.code not in (408, 425, 429, 500, 502, 503, 504):
                    raise
                if attempt + 1 == self.retries:
                    raise
                time.sleep(2 ** attempt)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.position = offset
        elif whence == 1:
            self.position += offset
        elif whence == 2:
            self.position = self.size + offset
        else:
            raise ValueError(f'Invalid whence: {whence}')
        return self.position

    def _get_block(self, index: int) -> bytes:
        if index not in self.cache:
            start = index * self.block
            end = min(start + self.block, self.size) - 1
            if len(self.cache) >= 8:
                self.cache.pop(next(iter(self.cache)))
            self.cache[index] = self._request(start, end)
        return self.cache[index]

    def readinto(self, buf) -> int:
        want = min(len(buf), self.size - self.position)
        done = 0
        while done < want:
            index, inside = divmod(self.position, self.block)
            chunk = self._get_block(index)[inside:inside + want - done]
            buf[done:done + len(chunk)] = chunk
            done += len(chunk)
            self.position += len(chunk)
        return done


def parse_der(data: bytes, offset: int) -> tuple[int, bytes, int]:
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(data[offset:offset + n], 'big')
        offset += n
    end = offset + length
    if end > len(data):
        raise ValueError('DER length exceeds input bounds')
    return tag, data[offset:end], end


def unwrap_im4p(data: bytes) -> bytes:
    if not data or data[0] != 0x30:
        return data
    _, seq, _ = parse_der(data, 0)
    items = []
    pos = 0
    while pos < len(seq):
        tag, body, pos = parse_der(seq, pos)
        items.append((tag, body))
    if len(items) < 4 or items[0][1] != b'IM4P' or items[3][0] != 0x04:
        raise ValueError('Input is not a valid IM4P container')
    return items[3][1]


def decode_lzfse(compressed: bytes, work_dir: Path) -> bytes:
    packed = work_dir / '.kc.lzfse.tmp'
    raw = work_dir / '.kc.raw.tmp'
    packed.write_bytes(compressed)
    try:
        if platform.system() == 'Darwin':
            cmd = ['/usr/bin/compression_tool', '-decode', '-a', 'lzfse', '-i', str(packed), '-o', str(raw)]
        else:
            tool = shutil.which('lzfse')
            if not tool:
                raise SystemExit('lzfse decoder not found in PATH')
            cmd = [tool, '-decode', '-i', str(packed), '-o', str(raw)]
        subprocess.run(cmd, check=True)
        return raw.read_bytes()
    finally:
        packed.unlink(missing_ok=True)
        raw.unlink(missing_ok=True)


def extract_arm64_macho(blob: bytes) -> bytes:
    if blob[:4] == b'\xca\xfe\xba\xbe':
        count = struct.unpack('>I', blob[4:8])[0]
        slices = [struct.unpack('>5I', blob[8 + 20 * i:28 + 20 * i]) for i in range(count)]
        arm64 = [s for s in slices if s[0] == 0x0100000C]
        if len(arm64) != 1:
            raise ValueError(f'Expected 1 arm64 slice in FAT kernelcache, found {len(arm64)}')
        _, _, offset, size, _ = arm64[0]
        blob = blob[offset:offset + size]
    if blob[:4] != b'\xcf\xfa\xed\xfe':
        raise ValueError('Decompressed kernelcache is not a 64-bit little-endian Mach-O')
    return blob


def bundle_trust_caches(raw_modules: list[bytes]) -> tuple[bytes, list[int]]:
    verified = []
    counts = []
    for mod in raw_modules:
        payload = unwrap_im4p(mod)
        version, = struct.unpack_from('<I', payload, 0)
        count, = struct.unpack_from('<I', payload, 20)
        if version != 2 or len(payload) != 24 + count * 24:
            raise ValueError(f'Invalid trust cache module (version={version}, size={len(payload)})')
        verified.append(payload)
        counts.append(count)
    header_size = 4 + 4 * len(verified)
    offsets = []
    cursor = header_size
    for mod in verified:
        offsets.append(cursor)
        cursor += len(mod)
    bundle = struct.pack(f'<{1 + len(verified)}I', len(verified), *offsets) + b''.join(verified)
    return bundle, counts


def select_identity(manifest: dict, env: dict[str, str]) -> dict:
    version = env['IPSW_VERSION']
    build = env['IPSW_BUILD']
    product = env['IPSW_PRODUCT']
    device_class = env['IPSW_DEVICE_CLASS']
    chip_id = int(env['IPSW_CHIP_ID'], 0)
    board_id = int(env['IPSW_BOARD_ID'], 0)

    if (manifest['ProductVersion'], manifest['ProductBuildVersion']) != (version, build):
        raise SystemExit(
            f"IPSW version mismatch: got {manifest['ProductVersion']} ({manifest['ProductBuildVersion']}), "
            f"expected {version} ({build})"
        )
    if product not in manifest.get('SupportedProductTypes', []):
        raise SystemExit(f'IPSW does not support {product}')

    for identity in manifest['BuildIdentities']:
        info = identity.get('Info', {})
        if (
            info.get('DeviceClass') == device_class
            and info.get('RestoreBehavior') == 'Erase'
            and int(identity['ApChipID'], 16) == chip_id
            and int(identity['ApBoardID'], 16) == board_id
        ):
            return identity
    raise SystemExit(f'No matching Erase BuildIdentity for {device_class} in BuildManifest.plist')


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    env = load_env(root / 'config' / 'profile-26c91.env')

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ipsw', default=os.environ.get('IPSW_SOURCE') or env['IPSW_URL'],
                        help='HTTP(S) URL or local path to the 26C91 IPSW')
    parser.add_argument('--out', type=Path, default=root / 'build' / 'ipsw' / env['IPSW_BUILD'],
                        help='Output directory for extracted boot inputs')
    args = parser.parse_args()

    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    kc_out = out_dir / 'kernelcache.decompressed'
    tc_out = out_dir / 'kernel.macho.trustcache'
    expected_sha = env['KERNELCACHE_SHA256']

    if kc_out.is_file() and tc_out.is_file() and sha256_file(kc_out) == expected_sha:
        print(f'== [cached] 26C91 kernelcache and trust cache verified in {out_dir}')
        return 0

    source = args.ipsw
    if source.startswith(('http://', 'https://')):
        print(f'== [ipsw] Opening remote IPSW via HTTP Range: {source}')
        stream = RangeFile(source)
    else:
        local = Path(source)
        if not local.is_file():
            raise SystemExit(f'Local IPSW not found: {local}')
        print(f'== [ipsw] Opening local IPSW: {local}')
        stream = local.open('rb')

    try:
        with zipfile.ZipFile(stream) as archive:
            manifest = plistlib.loads(archive.read('BuildManifest.plist'))
            identity = select_identity(manifest, env)
            components = identity['Manifest']

            kc_path = components['KernelCache']['Info']['Path']
            print(f'== [ipsw] Fetching KernelCache ({kc_path})')
            kc_im4p = archive.read(kc_path)
            kc_lzfse = unwrap_im4p(kc_im4p)
            kc_macho = extract_arm64_macho(decode_lzfse(kc_lzfse, out_dir))
            actual_sha = hashlib.sha256(kc_macho).hexdigest()
            if actual_sha != expected_sha:
                raise SystemExit(
                    f'Decompressed kernelcache SHA-256 mismatch:\n'
                    f'  got:      {actual_sha}\n'
                    f'  expected: {expected_sha}'
                )
            kc_out.write_bytes(kc_macho)
            print(f'   verified kernelcache.decompressed ({len(kc_macho)} bytes, sha256 {actual_sha[:16]}...)')

            tc_names = ['StaticTrustCache', 'Cryptex1,SystemTrustCache', 'Cryptex1,AppTrustCache']
            tc_paths = []
            tc_blobs = []
            for name in tc_names:
                if name in components:
                    member = components[name]['Info']['Path']
                    print(f'== [ipsw] Fetching {name} ({member})')
                    tc_blobs.append(archive.read(member))
                    tc_paths.append(member)
            if not tc_blobs:
                raise SystemExit('No trust caches found in BuildManifest.plist')
            bundle, counts = bundle_trust_caches(tc_blobs)
            tc_out.write_bytes(bundle)
            print(f'   wrote kernel.macho.trustcache ({len(bundle)} bytes, module entries={counts})')

            record = {
                'version': env['IPSW_VERSION'],
                'build': env['IPSW_BUILD'],
                'device_class': env['IPSW_DEVICE_CLASS'],
                'kernelcache_member': kc_path,
                'kernelcache_sha256': actual_sha,
                'kernelcache_bytes': len(kc_macho),
                'trustcache_members': tc_paths,
                'trustcache_entries': counts,
                'trustcache_sha256': hashlib.sha256(bundle).hexdigest(),
            }
            (out_dir / 'manifest.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    finally:
        stream.close()

    return 0


if __name__ == '__main__':
    sys.exit(main())
