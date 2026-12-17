#!/usr/bin/env python3
"""Touch the screen or press a button of a running emulator (through QEMU's own input system, like the mouse).

  qemu-a8-input.py OUTDIR tap X Y | swipe X1 Y1 X2 Y2 [MS] | key power|volup|voldown|home [MS] | rightclick x [MS]

OUTDIR is the one given to qemu-a8.py. X and Y are panel pixels: 0-1079, 0-2219, from the top left.
rightclick is the power button too (the x is ignored).
"""
import json, socket, sys, time
W, H = 1080, 2220
KEYS = {'power': 'p', 'volup': 'up', 'voldown': 'down', 'home': 'h'}


class Qmp:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX); self.s.settimeout(20); self.s.connect(path)
        self.f = self.s.makefile('rw'); self.f.readline(); self.call('qmp_capabilities')

    def call(self, cmd, **args):
        self.f.write(json.dumps({'execute': cmd, 'arguments': args}) + '\n'); self.f.flush()
        while True:
            r = json.loads(self.f.readline())
            if 'error' in r:
                sys.exit(f'{cmd}: {r["error"]}')
            if 'return' in r:
                return

    def send(self, *events):
        self.call('input-send-event', events=list(events))


def pos(x, y):
    return [{'type': 'abs', 'data': {'axis': a, 'value': min(32767, max(0, round(v * 32767 / (n - 1))))}}
            for a, v, n in (('x', x, W), ('y', y, H))]


def btn(down):
    return {'type': 'btn', 'data': {'button': 'left', 'down': down}}


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    q, what, a = Qmp(open(f'{sys.argv[1]}/qmp.path').read().strip()), sys.argv[2], sys.argv[3:]
    if what == 'tap':
        x, y = map(int, a[:2])
        q.send(*pos(x, y), btn(True)); time.sleep(0.1); q.send(btn(False))
    elif what == 'swipe':
        x1, y1, x2, y2 = map(int, a[:4])
        steps = max(4, (int(a[4]) if len(a) > 4 else 400) // 16)
        q.send(*pos(x1, y1), btn(True))
        for i in range(1, steps + 1):
            time.sleep(0.016)
            q.send(*pos(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps))
        q.send(btn(False))
    elif what == 'rightclick':
        def right(down):
            q.send({'type': 'btn', 'data': {'button': 'right', 'down': down}})
        right(True); time.sleep((int(a[1]) if len(a) > 1 else 150) / 1000); right(False)
    elif what == 'key':
        def key(down):
            q.send({'type': 'key', 'data': {'down': down, 'key': {'type': 'qcode', 'data': KEYS[a[0]]}}})
        key(True); time.sleep((int(a[1]) if len(a) > 1 else 120) / 1000); key(False)
    else:
        sys.exit(__doc__)
    print('sent')


if __name__ == '__main__':
    main()
