#!/usr/bin/env python3
"""Make an eMMC disk image for qemu-a8.py --drive.

  mkemmc.py ROOT.img OUT.img [BYTES]

ROOT.img (an HFS+ volume) is only read. OUT.img gets a GPT with SYSTEM (64 MiB, empty: sweetlog=2 writes there) and
USERDATA holding a copy of the root. Empty parts of the root take no space. OUT.img must not exist yet.
BYTES: use only the first BYTES of ROOT.img (a whole A8 USERDATA dump is a little longer than its HFS+ volume).
"""
import os, struct, sys, uuid, zlib

SEC, CHUNK = 512, 4 << 20
SYSTEM_FIRST, SYSTEM_N = 2048, (64 << 20) // SEC
LINUX = uuid.UUID('0FC63DAF-8483-4772-8E79-3D69D8477DE4')


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    src, out = sys.argv[1:3]
    with open(src, 'rb') as f:
        have = f.seek(0, 2)
        size = int(sys.argv[3]) if len(sys.argv) == 4 else have
        if size > have:
            sys.exit(f'{src} is only {have} bytes')
        f.seek(1024)
        if f.read(2) not in (b'H+', b'HX') or not size or size % 4096:
            sys.exit(f'{src}: not a plain HFS+ image (or its size is not a multiple of 4096)')
    first = SYSTEM_FIRST + SYSTEM_N
    parts = [('SYSTEM', SYSTEM_FIRST, SYSTEM_N), ('USERDATA', first, size // SEC)]
    total = first + size // SEC + 2048
    entries = b''
    for i, (name, lba, n) in enumerate(parts):
        entries += LINUX.bytes_le + uuid.uuid5(uuid.NAMESPACE_OID, f'qemu-a8-{i}').bytes_le + \
            struct.pack('<QQQ', lba, lba + n - 1, 0) + name.encode('utf-16le').ljust(72, b'\0')
    entries = entries.ljust(128 * 128, b'\0')

    def header(me, other, table):
        h = struct.pack('<8sIIIIQQQQ16sQIII', b'EFI PART', 0x10000, 92, 0, 0, me, other, 34, total - 34,
                        uuid.uuid5(uuid.NAMESPACE_OID, 'qemu-a8').bytes_le, table, 128, 128, zlib.crc32(entries))
        return (h[:16] + struct.pack('<I', zlib.crc32(h)) + h[20:]).ljust(SEC, b'\0')

    mbr = bytearray(SEC)
    mbr[446:462] = struct.pack('<8BII', 0, 0, 2, 0, 0xEE, 0xFF, 0xFF, 0xFF, 1, min(total - 1, 0xFFFFFFFF))
    mbr[510:] = b'\x55\xaa'
    tmp, copied = out + '.part', 0
    if os.path.exists(out):
        sys.exit(f'{out} already exists')
    with open(src, 'rb') as f, open(tmp, 'wb') as o:
        o.truncate(total * SEC)
        o.write(bytes(mbr) + header(1, total - 1, 2) + entries)
        pos = first * SEC
        left = size
        while b := f.read(min(CHUNK, left)):
            left -= len(b)
            if b.count(0) != len(b):
                o.seek(pos); o.write(b); copied += len(b)
            pos += len(b)
        if pos != (first * SEC + size):
            sys.exit(f'{src} changed size while it was copied')
        o.seek((total - 33) * SEC)
        o.write(entries + header(total - 1, 1, total - 33))
    os.rename(tmp, out)
    print(f'{out}: USERDATA at sector {first}, {size >> 20} MiB ({copied >> 20} MiB of it stored)')


if __name__ == '__main__':
    main()
