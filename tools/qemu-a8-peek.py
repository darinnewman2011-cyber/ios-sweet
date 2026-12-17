#!/usr/bin/env python3
"""Look at an emulator that is running (for example with --window) without slowing it down.

  qemu-a8-peek.py OUTDIR [DISK.img]      OUTDIR is the one given to qemu-a8.py; DISK defaults to OUTDIR/emmc.img

OUTDIR/live.log: the kernel's log, read from the disk image (boot with sweetlog=2 ufslogsecs=2; not with --snapshot).
OUTDIR/live.png: the screen, one read of physical memory. Nothing here reads kernel virtual memory: with HVF that
stops the CPUs again and again (it froze iOS 26 for up to 110 s on 11-29). qemu-a8.py does that only at the end.
"""
import importlib.util, os, struct, sys
sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
SYSTEM_END = 2048 + (64 << 20) // 512               # mkemmc.py's SYSTEM partition
RING = 4 << 20                                      # SWEET_LOG_SIZE
FIRST = SYSTEM_END - (1 + RING // 512)              # header sector, then the ring


def disk_log(disk):
    with open(disk, 'rb') as f:
        f.seek(FIRST * 512)
        h = f.read(512)
        if h[:8] != b'SWEETLOG':
            return None
        _, size, total = struct.unpack_from('<IIQ', h, 8)
        if not 0 < size <= RING:
            return None
        ring = f.read(size)
    if total <= size:
        return ring[:total]
    at = total % size
    return ring[at:] + ring[:at]


def main():
    out = os.path.abspath(sys.argv[1])
    log = disk_log(sys.argv[2] if len(sys.argv) > 2 else f'{out}/emmc.img')
    if log is None:
        print('no kernel log on the disk yet')
    else:
        open(f'{out}/live.log', 'wb').write(log.replace(b'\0', b''))
        print(f'live.log: {len(log)} bytes')
    mon = open(f'{out}/qmp.path').read().strip() if os.path.exists(f'{out}/qmp.path') else ''
    if not os.path.exists(mon):
        print('that emulator is not running')
        return
    spec = importlib.util.spec_from_file_location('a8', f'{HERE}/qemu-a8.py')
    a8 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a8)
    raw = f'{out}/live.raw'
    a8.qs.qmp(mon, pmemsave=(a8.qs.FB_BASE, a8.qs.FB_STRIDE * a8.qs.FB_H, raw))
    a8.qs.write_png(f'{out}/live.png', open(raw, 'rb').read())
    os.unlink(raw)
    print('live.png written')


if __name__ == '__main__':
    main()
