#!/usr/bin/env python3
"""Boot the Galaxy A8 kernel in QEMU's "jackpotlte" board (~/iOS/qemu-a8/patches/0001-jackpotlte-board.patch).

  qemu-a8.py KERNEL ADT OUTDIR [--cmdline "..."] [--cpus N] [--secs N] [--window] [--hvf] [--ramdisk IMG]
             [--drive IMG [--snapshot]] [--mem GB]

Same kernel and device tree as the phone. Default CPU: an emulated Cortex-A53 (TCG: slow, but ARMv8.0 like the A8).
--hvf runs on the Mac's own CPU instead: fast, but it has newer instructions than the A8, so it hides emulation bugs.
There is no GPU, USB, radio or audio on the board. --drive adds the eMMC (a disk image from mkemmc.py; iOS writes to
it, or with --snapshot the changes are thrown away); then pass --cmdline with rd=ufsroot0 sweetrootraw=1. Into OUTDIR: fb.png (screen), fb.txt (its text), kernel.log, regs.txt,
qemu.log (exceptions and unmodelled registers; only with --trace, it gets large) and result.json.
"""
import argparse, importlib.util, json, os, shutil, socket, struct, subprocess, sys, time
sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('qemu_sweet', f'{HERE}/qemu-sweet.py')
qs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qs)
qs.FB_BASE, qs.FB_W, qs.FB_H, qs.FB_STRIDE = 0xEC000000, 1080, 2220, 1080 * 4
STUB_PA = 0x80100000            # low DRAM: below the 0x80080000 page's trampoline use, far from the framebuffer
QEMU = os.environ.get('QEMU_A8', os.path.expanduser('~/iOS/qemu-a8/build/qemu-system-aarch64'))


def kernel_log(sock_path, kernel, nm, tmp):
    """The kernel's whole message buffer, read from the stopped machine's memory (b'' if it cannot be found)."""
    syms = subprocess.run([nm, '--defined-only', kernel], capture_output=True, text=True).stdout.splitlines()
    at = [int(l.split()[0], 16) for l in syms if l.split()[-1:] == ['_msgbufp']]
    if len(at) != 1:
        return b''
    s = socket.socket(socket.AF_UNIX)
    s.connect(sock_path)
    f = s.makefile('rw')
    f.readline()

    def call(execute, **args):
        f.write(json.dumps({'execute': execute, 'arguments': args}) + '\n')
        f.flush()
        while True:
            r = json.loads(f.readline())
            if 'return' in r or 'error' in r:
                return r

    def read(va, n):        # kernel virtual memory, through CPU 0's page tables
        r = call('memsave', **{'val': va, 'size': n, 'filename': tmp, 'cpu-index': 0})
        if 'error' in r:
            raise OSError(r['error'])
        return open(tmp, 'rb').read()

    call('qmp_capabilities')
    try:
        buf, = struct.unpack('<Q', read(at[0], 8))
        magic, size, bufx, _, data = struct.unpack('<iiiiQ', read(buf, 24))
        if magic != 0x063061 or not 0 < size <= 16 << 20 or not 0 <= bufx <= size:
            return b''
        ring = read(data, size)
        # also the port's own log ring (what the A8 saves to SYSTEM, ramoops and the USB log): it can miss text msgbuf has
        one = lambda name: [int(l.split()[0], 16) for l in syms if l.split()[-1:] == [name]]
        tot, sweet = one('_sweet_log_total'), one('_sweet_log_ring')
        if len(tot) == 1 and len(sweet) == 1:
            n, = struct.unpack('<Q', read(tot[0], 8))
            saved = read(sweet[0], 4 << 20)
            saved = saved[:n] if n <= len(saved) else saved[n % len(saved):] + saved[:n % len(saved)]
            open(os.path.join(os.path.dirname(tmp), 'sweetlog.txt'), 'wb').write(saved)
            print(f'sweetlog.txt: {n} bytes logged in all')
        else:
            print('sweetlog.txt: ring symbols not found', len(tot), len(sweet))
        return (ring[bufx:] + ring[:bufx]).replace(b'\0', b'')
    except OSError as e:
        print('kernel log:', e)
        return b''
    finally:
        s.close()
        if os.path.exists(tmp):
            os.unlink(tmp)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('kernel'); ap.add_argument('adt'); ap.add_argument('outdir')
    ap.add_argument('--cmdline', default='debug=0xc serial=3 keepsyms=1 -noprogress rd=md0 sweetlog=0')
    ap.add_argument('--cpus', type=int, default=1)
    ap.add_argument('--mem', type=int, help='GB of RAM for iOS (2-16). Default: like the phone')
    ap.add_argument('--secs', type=float, default=30)
    ap.add_argument('--window', action='store_true', help='show the screen in a window; runs until it is closed')
    ap.add_argument('--hvf', action='store_true')
    ap.add_argument('--cpu', default=None)
    ap.add_argument('--ramdisk')
    ap.add_argument('--drive', help='eMMC disk image made by mkemmc.py')
    ap.add_argument('--snapshot', action='store_true', help='do not keep changes to --drive')
    ap.add_argument('--trace', action='store_true', help='log exceptions and unmodelled registers to qemu.log')
    ap.add_argument('--count-mmio', action='store_true', help='HVF: log every device access to mmio.log (gets large; keep --secs short)')
    ap.add_argument('--gdb', action='store_true', help='start halted with a gdb stub on :1234')
    ap.add_argument('--hmp', action='append', default=[])
    a = ap.parse_args()
    if not os.path.exists(QEMU):
        sys.exit(f'{QEMU} not found: build ~/iOS/qemu-a8 first')
    out = os.path.abspath(a.outdir); os.makedirs(out, exist_ok=True)

    cmdline = f'cpus={a.cpus} {a.cmdline}'
    if len(cmdline) > 607:
        sys.exit(f'command line is {len(cmdline)} characters (max 607)')
    if a.mem:
        # iOS gets the upper bank only: make that one GB big, in the device tree and in QEMU (plus the 2 GB lower bank)
        if not 2 <= a.mem <= 16:
            sys.exit('--mem must be 2 to 16')
        sys.path.insert(0, HERE)
        import mkpayload
        root, _ = mkpayload.adt.parse(open(a.adt, 'rb').read())
        chosen = next(c for c in root.children if c.name == 'chosen')
        for i, (k, fl, v) in enumerate(chosen.props):
            if k == 'dram-size':
                chosen.props[i] = (k, fl, struct.pack('<Q', (a.mem << 30) - (1 << 20)))
        a.adt = f'{out}/mem.adt'
        open(a.adt, 'wb').write(mkpayload.adt.serialize(root))
    mk = [sys.executable, f'{HERE}/mkpayload.py', a.kernel, a.adt, f'{out}/payload.bin', '--cmdline', cmdline]
    subprocess.run(mk + (['--ramdisk', a.ramdisk] if a.ramdisk else []), check=True, stdout=subprocess.DEVNULL)
    payload = open(f'{out}/payload.bin', 'rb').read()
    phys, img, ba_pa, entry = qs.build_image(payload)
    open(f'{out}/ram.bin', 'wb').write(img)
    open(f'{out}/stub.bin', 'wb').write(qs.stub(ba_pa, entry))
    print(f'phys_base={phys:#x} boot_args={ba_pa:#x} entry={entry:#x}')

    # unix socket paths are limited to about 100 characters: keep it out of OUTDIR
    mon = f'/tmp/qemu-a8-{os.getpid()}.sock'
    open(f'{out}/qmp.path', 'w').write(mon)         # for qemu-a8-peek.py
    cmd = [QEMU, '-M', 'jackpotlte', '-m', f'{a.mem + 2 if a.mem else 4}G', '-smp', str(a.cpus), '-no-reboot', '-serial', 'none', '-monitor', 'none',
           '-accel', 'hvf' if a.hvf else 'tcg,thread=multi', '-cpu', a.cpu or ('host' if a.hvf else 'cortex-a53'),
           '-display', 'cocoa,zoom-to-fit=on' if a.window else 'none', '-qmp', f'unix:{mon},server,nowait',
           '-device', f'loader,file={out}/ram.bin,addr={phys:#x},force-raw=on',
           '-device', f'loader,file={out}/stub.bin,addr={STUB_PA:#x},force-raw=on',
           '-device', f'loader,addr={STUB_PA:#x},cpu-num=0']
    if a.drive:
        if not os.path.isfile(a.drive) or ',' in a.drive:
            sys.exit(f'--drive {a.drive}: not a file (or a comma in its path)')
        cmd += ['-drive', f'if=sd,format=raw,file={os.path.abspath(a.drive)},snapshot={"on" if a.snapshot else "off"}']
    if a.trace:
        cmd += ['-d', 'int,guest_errors,unimp', '-D', f'{out}/qemu.log']
    if a.count_mmio:
        cmd += ['-trace', 'enable=hvf_data_abort', '-D', f'{out}/mmio.log']
    if a.gdb:
        cmd += ['-S', '-gdb', 'tcp::1234']
    err = open(f'{out}/qemu.err', 'wb')
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=err)
    try:
        if a.window or a.gdb:
            return p.wait()
        t0 = time.time()
        while p.poll() is None and time.time() - t0 < a.secs:
            time.sleep(0.2)
        if p.poll() is not None:
            print(f'QEMU exited early ({p.returncode}):', open(f'{out}/qemu.err').read()[-600:])
            return 1
        _, regs, *extra = qs.qmp(mon, 'stop', 'info registers -a', *a.hmp,
                                 pmemsave=(qs.FB_BASE, qs.FB_STRIDE * qs.FB_H, f'{out}/fb.raw'))
        open(f'{out}/regs.txt', 'w').write(regs + ''.join(f'\n(qemu) {c}\n{r}' for c, r in zip(a.hmp, extra)))
        raw = open(f'{out}/fb.raw', 'rb').read()
        qs.write_png(f'{out}/fb.png', raw)
        result = {'status': 'not_decoded'}
        nm = shutil.which('llvm-nm') or os.path.expanduser('~/llvm/bin/llvm-nm')
        log = kernel_log(mon, a.kernel, nm, f'{out}/mem.tmp')
        open(f'{out}/kernel.log', 'wb').write(log)
        print(f'kernel.log: {len(log)} bytes')
        syms = subprocess.run([nm, '--defined-only', a.kernel], capture_output=True, text=True).stdout
        fonts = [int(l.split()[0], 16) for l in syms.splitlines() if l.split()[-1:] == ['_iso_font']]
        if len(fonts) == 1:
            screen, unknown = qs.decode_screen(raw, qs.payload_data(payload, fonts[0], 256 * 16))
            open(f'{out}/fb.txt', 'w').write(screen)
            result = qs.screen_result(screen, unknown)
        open(f'{out}/result.json', 'w').write(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result)[:300])
        return 0
    finally:
        if p.poll() is None:
            p.kill(); p.wait()
        for f in (f'{out}/ram.bin', f'{out}/fb.raw', mon):
            if os.path.exists(f):
                os.unlink(f)


if __name__ == '__main__':
    sys.exit(main())
