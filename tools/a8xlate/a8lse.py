#!/usr/bin/env python3
"""a8xlate stage 2: LSE atomics (ARMv8.1) -> ARMv8.0 LL/SC loops, out of line.

The A8 (Cortex-A53/A73) has no LSE; every CAS/LDADD/SWP/... in iOS 26 traps and is emulated by the kernel
(sleh.c sweet_emulate), ~200M traps in a 12-minute boot. Each selected site is replaced 1:1 with `B stub`; the stub
sits in zero padding between functions (inside the same __text sections, within +-128 MB) and does what clang emits
for these atomics without LSE, the way the ARMv8.0 tvOS 26 cache does it:

    sub  sp, sp, #160            ; past Darwin's 128-byte red zone
    stp  xA, xB, [sp] ; str xC, [sp, #16]
 1: ld[a]xr  A, [Xn]
    <op> B, A, Rs                ; CAS: eor + (and) + cbnz -> fail
    st[l]xr  wC, B|Rt, [Xn]
    cbnz wC, 1b
    mov  Rt|Rs, A
    ldr xC.. ; ldp ; add sp, sp, #160 ; b site+4

No flags are touched (CAS compares with EOR/CBNZ). Scratch registers avoid the operands, x18 (platform), x29/x30.
Handled: CAS{,A,L,AL}{B,H,W,X}; LD{ADD,CLR,EOR,SET}{,A,L,AL}{B,H,W,X} and SWP* (and the ST* aliases); CASP{,A,L,AL} (W and X pairs).
Left to the kernel: LD{S,U}{MAX,MIN}, any form with Rn == sp.

    a8lse.py plan  DSC_MAIN SITES.txt [--lib NAME ...] [--near HOT.txt SLIDE] [--json OUT.json]
    a8lse.py apply DSC_MAIN OUT.json         (writes the cache files in place)
    a8lse.py test                             (each stub against the real instruction, in Unicorn)
"""
import sys, os, struct, json, re, bisect

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a8xlate as X  # noqa: E402

FRAME = 160
POOL = [16, 17, 15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3]


# ---------------------------------------------------------------------------------------------------- decode
def decode(w):
    """-> dict(kind, size, acq, rel, s, t, n, op) or None when not handled here."""
    if (w & 0xBFA07C00) == 0x08207C00:                      # CASP (32/64-bit pairs)
        d = dict(kind="casp", size=2 + ((w >> 30) & 1), acq=(w >> 22) & 1, rel=(w >> 15) & 1,
                 s=(w >> 16) & 31, t=w & 31, n=(w >> 5) & 31, op=None)
        if d["s"] & 1 or d["t"] & 1 or d["s"] == 30 or d["t"] == 30:
            return None                                     # odd pair (unallocated) / pair into xzr
    elif (w & 0x3FA07C00) == 0x08A07C00:                    # CAS
        d = dict(kind="cas", size=w >> 30, acq=(w >> 22) & 1, rel=(w >> 15) & 1,
                 s=(w >> 16) & 31, t=w & 31, n=(w >> 5) & 31, op=None)
    elif (w & 0x3F200C00) == 0x38200000:                    # LD<op> / SWP
        o3, opc = (w >> 15) & 1, (w >> 12) & 7
        if o3 == 1 and opc != 0:
            return None                                     # LDAPR & co (rcpc) / unallocated
        op = "swp" if o3 else ("add", "clr", "eor", "set", None, None, None, None)[opc]
        if op is None:
            return None                                     # signed/unsigned max/min
        d = dict(kind="amo", size=w >> 30, acq=(w >> 23) & 1, rel=(w >> 22) & 1,
                 s=(w >> 16) & 31, t=w & 31, n=(w >> 5) & 31, op=op)
    elif (w & 0xFFE01FE0) == 0x1EE01000:                    # FMOV Hd, #imm8 (FP16)
        return dict(kind="hmov", size=0, acq=0, rel=0, s=0, t=w & 31, n=0, op=(w >> 13) & 0xFF)
    elif (w & 0xFFE0FC07) == 0x1EE02000 and not ((w >> 3) & 1 and (w >> 16) & 31):      # FCMP{E} Hn, Hm | #0.0 (FP16)
        return dict(kind="hcmp", size=0, acq=0, rel=0, s=(w >> 16) & 31, t=0, n=(w >> 5) & 31, op=(w >> 3) & 3)
    else:
        return None
    if d["n"] == 31:
        return None
    return d


# ---------------------------------------------------------------------------------------------------- encode
def e_ldxr(size, acq, t, n):
    return (size << 30) | 0x085F7C00 | (acq << 15) | (n << 5) | t


def e_stxr(size, rel, s, t, n):
    return (size << 30) | 0x08007C00 | (s << 16) | (rel << 15) | (n << 5) | t


def e_ldxp(sf, acq, t, t2, n):
    return (0xC87F0000 if sf else 0x887F0000) | (acq << 15) | (t2 << 10) | (n << 5) | t


def e_stxp(sf, rel, s, t, t2, n):
    return (0xC8200000 if sf else 0x88200000) | (s << 16) | (rel << 15) | (t2 << 10) | (n << 5) | t


def e_reg(base64, sf, d, n, m):                             # shifted-register logical/arith, LSL #0
    return (base64 if sf else base64 & 0x7FFFFFFF) | (m << 16) | (n << 5) | d


ORR, EOR, ADD, BIC = 0xAA000000, 0xCA000000, 0x8B000000, 0x8A200000


def e_b(frm, to):
    off = (to - frm) >> 2
    assert -(1 << 25) <= off < (1 << 25), "branch out of range"
    return 0x14000000 | (off & 0x3FFFFFF)


def e_cbnz(sf, t, frm, to):
    off = (to - frm) >> 2
    return (0xB5000000 if sf else 0x35000000) | ((off & 0x7FFFF) << 5) | t


SUB_SP = 0xD10283FF                                         # sub sp, sp, #160
ADD_SP = 0x910283FF                                         # add sp, sp, #160
CLREX = 0xD5033F5F


def stp(a, b):
    return 0xA9000000 | (b << 10) | (31 << 5) | a


def ldp(a, b):
    return 0xA9400000 | (b << 10) | (31 << 5) | a


def str16(c):
    return 0xF9000000 | (2 << 10) | (31 << 5) | c


def ldr16(c):
    return 0xF9400000 | (2 << 10) | (31 << 5) | c


def stub_words(w, at, site):
    """Stub for instruction w at address `site`, placed at address `at`. Returns list of words or None."""
    d = decode(w)
    if d is None:
        return None
    size, s, t, n = d["size"], d["s"], d["t"], d["n"]
    if d["kind"] == "hmov":                                 # every 8-bit constant is exact in both sizes; the rest of Vd: 0
        return [0x1E201000 | (d["op"] << 13) | t, 0x1E23C000 | (t << 5) | t, e_b(at + 8, site + 4)]
    if d["kind"] == "hcmp":                                 # half -> single is exact, so the flags are the same
        A, B = [r for r in (31, 30, 29, 28) if r not in (s, n)][:2]
        return [SUB_SP, 0xAD000000 | (B << 10) | (31 << 5) | A,         # stp qA, qB, [sp]
                0x1EE24000 | (n << 5) | A, 0x1EE24000 | (s << 5) | B,   # fcvt sA, hN ; fcvt sB, hM
                0x1E202000 | ((0 if d["op"] & 1 else B) << 16) | (A << 5) | (d["op"] << 3),
                0xAD400000 | (B << 10) | (31 << 5) | A, ADD_SP, e_b(at + 28, site + 4)]
    sf = 1 if size == 3 else 0
    avoid = {s, t, n}
    if d["kind"] == "casp":
        avoid |= {s + 1, t + 1}
    scr = [r for r in POOL if r not in avoid]
    A, B, C = scr[0], scr[1], scr[2]
    out = [SUB_SP]
    if d["kind"] == "casp":
        # clang's 128-bit cmpxchg without LSE: the failed compare stores the loaded pair back, so the read is atomic
        out += [stp(A, B), str16(C)]
        loop = at + 4 * len(out)
        out.append(e_ldxp(sf, d["acq"], A, B, n))
        out.append(e_reg(EOR, sf, C, A, s))
        f1 = len(out); out.append(None)
        out.append(e_reg(EOR, sf, C, B, s + 1))
        f2 = len(out); out.append(None)
        out.append(e_stxp(sf, d["rel"], C, t, t + 1, n))
        out.append(e_cbnz(0, C, at + 4 * len(out), loop))
        db = len(out); out.append(None)
        fail = at + 4 * len(out)
        out.append(e_stxp(sf, d["rel"], C, A, B, n))
        out.append(e_cbnz(0, C, at + 4 * len(out), loop))
        done = at + 4 * len(out)
        out[f1] = e_cbnz(sf, C, at + 4 * f1, fail)
        out[f2] = e_cbnz(sf, C, at + 4 * f2, fail)
        out[db] = e_b(at + 4 * db, done)
        out.append(e_reg(ORR, sf, s, 31, A))
        out.append(e_reg(ORR, sf, s + 1, 31, B))
        out += [ldr16(C), ldp(A, B)]
    elif d["kind"] == "amo":
        out += [stp(A, B), str16(C)]
        loop = at + 4 * len(out)
        out.append(e_ldxr(size, d["acq"], A, n))
        op = d["op"]
        if op == "swp":
            out.append(e_reg(ORR, sf, B, 31, s))
        else:
            out.append(e_reg({"add": ADD, "clr": BIC, "eor": EOR, "set": ORR}[op], sf, B, A, s))
        out.append(e_stxr(size, d["rel"], C, B, n))
        out.append(e_cbnz(0, C, at + 4 * len(out), loop))
        if t != 31:
            out.append(e_reg(ORR, sf, t, 31, A))
        out += [ldr16(C), ldp(A, B)]
    else:
        out += [stp(A, B)]
        loop = at + 4 * len(out)
        out.append(e_ldxr(size, d["acq"], A, n))
        out.append(e_reg(EOR, sf, B, A, s))
        if size < 2:
            out.append(0x12000000 | ((7 if size == 0 else 15) << 10) | (B << 5) | B)   # and wB, wB, #0xff/0xffff
        fail_cbnz = len(out)
        out.append(None)
        out.append(e_stxr(size, d["rel"], B, t, n))
        out.append(e_cbnz(0, B, at + 4 * len(out), loop))
        done_b = len(out)
        out.append(None)
        fail = at + 4 * len(out)
        out.append(CLREX)
        done = at + 4 * len(out)
        out[fail_cbnz] = e_cbnz(sf, B, at + 4 * fail_cbnz, fail)
        out[done_b] = e_b(at + 4 * done_b, done)
        if s != 31:
            out.append(e_reg(ORR, sf, s, 31, A))
        out.append(ldp(A, B))
    out.append(ADD_SP)
    out.append(e_b(at + 4 * len(out), site + 4))
    return out


STUB_MAX = 24 * 4                                           # CASP stubs are 20 words


# ---------------------------------------------------------------------------------------------------- cache map
class Cache:
    def __init__(self, main):
        self.main = main
        self.amap = []
        for f in X.dsc_files(main):
            h = open(f, "rb").read(0x200)
            if not h.startswith(b"dyld_v1"):
                continue
            moff, mcnt = struct.unpack_from("<II", h, 0x10)
            with open(f, "rb") as fh:
                fh.seek(moff)
                m = fh.read(32 * mcnt)
            for k in range(mcnt):
                addr, size, foff, maxp, initp = struct.unpack_from("<QQQII", m, 32 * k)
                self.amap.append((addr, size, f, foff))
        secs = []
        for f, o, size, lab in X.dsc_code_ranges(main):
            secs.append((self.f2a(f, o), size, f, o, lab))
        secs.sort()
        self.secs = secs
        self.starts = [x[0] for x in secs]
        self.files = {}

    def f2a(self, f, o):
        for addr, size, ff, foff in self.amap:
            if ff == f and foff <= o < foff + size:
                return addr + o - foff
        return None

    def a2f(self, a):
        for addr, size, f, foff in self.amap:
            if addr <= a < addr + size:
                return f, foff + (a - addr)
        return None, None

    def data(self, f):
        if f not in self.files:
            self.files[f] = open(f, "rb").read()
        return self.files[f]

    def sec_of(self, a):
        i = bisect.bisect_right(self.starts, a) - 1
        if i >= 0 and a < self.secs[i][0] + self.secs[i][1]:
            return self.secs[i]
        return None


TERM = lambda w: (w == 0xD65F03C0 or (w & 0xFC000000) == 0x14000000 or (w & 0xFFFFFC1F) == 0xD61F0000
                  or (w & 0xFFE0001F) == 0xD4200000 or w == 0)  # ret, b, br, brk, udf


def free_runs(c, min_bytes=128):
    """Zero runs inside instruction sections that follow an unconditional terminator: [(addr, size)]."""
    runs = []
    for addr, size, f, o, lab in c.secs:
        d = c.data(f)[o:o + size]
        for m in re.finditer(rb"(?:\0\0\0\0){%d,}" % (min_bytes // 4), d):
            st, en = m.start(), m.end()
            if st % 4 or st < 4:
                continue
            if not TERM(struct.unpack_from("<I", d, st - 4)[0]):
                continue
            # keep 16 bytes clear at the end (the next function's alignment slack) and start 16-aligned
            a0 = (addr + st + 15) & ~15
            a1 = addr + en - 16
            if a1 - a0 >= STUB_MAX:
                runs.append([a0, a1 - a0])
    # zero tails of the executable (r-x) mappings: mapped, after the last section, referenced by nothing
    for f in X.dsc_files(c.main):
        if f.endswith((".dylddata", ".dyldreadonly", ".dyldlinkedit")):
            continue
        h = open(f, "rb").read(0x200)
        if not h.startswith(b"dyld_v1"):
            continue
        moff, mcnt = struct.unpack_from("<II", h, 0x10)
        d = c.data(f)
        for k in range(mcnt):
            addr, size, foff, maxp, initp = struct.unpack_from("<QQQII", d, moff + 32 * k)
            if initp != 5:
                continue
            seg = d[foff:foff + size]
            t = len(seg) - len(seg.rstrip(b"\0"))
            a0 = (addr + size - t + 64) & ~15
            if addr + size - a0 >= STUB_MAX:
                runs.append([a0, addr + size - a0])
    # merge: a mapping tail can also be a zero run of a section that spans the whole mapping (TEXT_STUBS)
    runs.sort()
    out = []
    for r in runs:
        if out and r[0] < out[-1][0] + out[-1][1]:
            end = max(out[-1][0] + out[-1][1], r[0] + r[1])
            out[-1][1] = end - out[-1][0]
        else:
            out.append(r)
    return out


def lse_sites(c, libs=None, near=None, window=4096):
    """[(addr, word)] of handled LSE sites, in the given libraries and/or within `window` of `near` addresses."""
    near = sorted(near or [])
    out = []
    for addr, size, f, o, lab in c.secs:
        name = lab.split(" ")[0]
        in_lib = libs is not None and name in libs
        if not in_lib and not near:
            continue
        if not in_lib:
            i = bisect.bisect_left(near, addr - window)
            if i >= len(near) or near[i] > addr + size + window:
                continue
        d = c.data(f)[o:o + size]
        words = struct.unpack_from("<%dI" % (len(d) // 4), d)
        for k, w in enumerate(words):
            if decode(w) is None:
                continue
            a = addr + 4 * k
            if not in_lib:
                j = bisect.bisect_left(near, a - window)
                if j >= len(near) or near[j] > a + window:
                    continue
            out.append((a, w))
    return out


def plan(c, sites):
    runs = free_runs(c)
    rstarts = [r[0] for r in runs]
    patches, skipped = [], 0
    seen = set()
    for a, w in sites:                                      # in priority order (hottest first)
        if a in seen:
            continue
        seen.add(a)
        # nearest run with room, searching outward from the site (both directions, up to 120 MB)
        i = bisect.bisect_left(rstarts, a)
        lo, hi, best = i - 1, i, None
        while best is None and (lo >= 0 or hi < len(runs)):
            dl = a - runs[lo][0] if lo >= 0 else 1 << 62
            dh = runs[hi][0] - a if hi < len(runs) else 1 << 62
            if min(dl, dh) >= (120 << 20):
                break
            if dl <= dh:
                if runs[lo][1] >= STUB_MAX:
                    best = runs[lo]
                lo -= 1
            else:
                if runs[hi][1] >= STUB_MAX:
                    best = runs[hi]
                hi += 1
        if best is None:
            skipped += 1
            continue
        at = best[0]
        sw = stub_words(w, at, a)
        best[0] += 4 * len(sw)
        best[0] = (best[0] + 15) & ~15
        best[1] -= best[0] - at
        patches.append(dict(site=a, word=w, at=at, stub=sw, b=e_b(a, at)))
    iv = sorted((p["at"], p["at"] + 4 * len(p["stub"])) for p in patches)
    for (a0, a1), (b0, b1) in zip(iv, iv[1:]):
        assert a1 <= b0, "stubs overlap at %x" % b0
    return patches, skipped


def apply(c, patches):
    byfile = {}
    for p in patches:
        f, o = c.a2f(p["site"])
        byfile.setdefault(f, []).append((o, [p["b"]], [p["word"]]))
        f2, o2 = c.a2f(p["at"])
        byfile.setdefault(f2, []).append((o2, p["stub"], [0] * len(p["stub"])))
    for f, items in byfile.items():
        with open(f, "r+b") as fh:
            for o, new, old in items:
                fh.seek(o)
                cur = struct.unpack("<%dI" % len(old), fh.read(4 * len(old)))
                if list(cur) == list(new):
                    continue
                assert list(cur) == list(old), "%s+%x: expected %s, found %s" % (f, o, old[:2], list(cur[:2]))
                fh.seek(o)
                fh.write(struct.pack("<%dI" % len(new), *new))
    return len(byfile)


# ---------------------------------------------------------------------------------------------------- test
def test(n_rand=40):
    import random
    from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
    from unicorn import arm64_const as R
    regs = [getattr(R, "UC_ARM64_REG_X%d" % i) for i in range(29)] + [R.UC_ARM64_REG_X29, R.UC_ARM64_REG_X30]
    CODE, STUB, DATA, STK = 0x100000, 0x200000, 0x300000, 0x400000
    rnd = random.Random(1)
    words = []
    for size in range(4):
        for acq in (0, 1):
            for rel in (0, 1):
                words.append((size << 30) | 0x08A07C00 | (acq << 22) | (rel << 15))        # cas, regs filled below
                if size >= 2:
                    words.append(((size & 1) << 30) | 0x08207C00 | (acq << 22) | (rel << 15))   # casp
                for o3, opc in ((0, 0), (0, 1), (0, 2), (0, 3), (1, 0)):
                    words.append((size << 30) | 0x38200000 | (acq << 23) | (rel << 22) | (o3 << 15) | (opc << 12))
    bad = 0
    total = 0
    for base in words:
        for _ in range(n_rand):
            s, t, n = rnd.choice([0, 1, 2, 8, 16, 17, 31, 3]), rnd.choice([0, 1, 2, 9, 16, 31, 5]), rnd.choice([0, 1, 2, 16, 20])
            if (base & 0xBFA07C00) == 0x08207C00:
                s, t = rnd.choice([0, 2, 4, 8, 16, 28]), rnd.choice([0, 2, 6, 16, 28])
                if rnd.random() < 0.3:
                    t = s                                   # the 128-bit atomic-load idiom
                n = rnd.choice([1, 3, 9, 20])
            w = base | (s << 16) | (n << 5) | t
            if decode(w) is None:
                continue
            init = [rnd.getrandbits(64) for _ in range(31)]
            mem = rnd.getrandbits(64)
            same = rnd.random() < 0.5
            init[n] = DATA + 8 * rnd.randrange(4)
            if same and decode(w)["kind"] == "cas" and s != 31:     # make the compare succeed half the time
                init[s] = (mem if s != n else init[n])
            if decode(w)["kind"] == "casp":
                init[n] = DATA + 16 * rnd.randrange(2)
                if n in (s, s + 1, t, t + 1):
                    continue
                if same:
                    k0 = (init[n] - DATA) // 8
                    mk = lambda k: mem if k == k0 else k * 0x1111
                    lo, hi = mk(k0), mk(k0 + 1)
                    if decode(w)["size"] == 2:
                        init[s], init[s + 1] = (lo & 0xFFFFFFFF) | (rnd.getrandbits(32) << 32), lo >> 32
                    else:
                        init[s], init[s + 1] = lo, hi
            results = []
            for mode in ("lse", "stub"):
                u = Uc(UC_ARCH_ARM64, UC_MODE_ARM, cpu=R.UC_CPU_ARM64_MAX)   # 'max' has LSE
                for b in (CODE, STUB, DATA, STK):
                    u.mem_map(b, 0x10000)
                for i, r in enumerate(regs):
                    u.reg_write(r, init[i])
                u.reg_write(R.UC_ARM64_REG_SP, STK + 0x8000)
                u.reg_write(R.UC_ARM64_REG_NZCV, 0x60000000)
                for k in range(4):
                    u.mem_write(DATA + 8 * k, struct.pack("<Q", mem if k == (init[n] - DATA) // 8 else k * 0x1111))
                u.mem_write(STK + 0x8000 - 128, b"\xa5" * 128)                  # red zone contents must survive
                if mode == "lse":
                    u.mem_write(CODE, struct.pack("<2I", w, 0xD503201F))
                else:
                    sw = stub_words(w, STUB, CODE)
                    u.mem_write(CODE, struct.pack("<2I", e_b(CODE, STUB), 0xD503201F))
                    u.mem_write(STUB, struct.pack("<%dI" % len(sw), *sw))
                try:
                    u.emu_start(CODE, CODE + 8, count=200)
                except Exception as e:
                    print("EXC", mode, hex(w), decode(w), hex(init[n])); raise
                st = [u.reg_read(r) for r in regs] + [u.reg_read(R.UC_ARM64_REG_SP), u.reg_read(R.UC_ARM64_REG_NZCV)]
                st.append(bytes(u.mem_read(DATA, 32)))
                st.append(bytes(u.mem_read(STK + 0x8000 - 128, 128)))
                results.append(st)
            total += 1
            if results[0] != results[1]:
                bad += 1
                if bad < 8:
                    diff = [i for i in range(len(results[0])) if results[0][i] != results[1][i]]
                    print("MISMATCH %08x %s diff at %s" % (w, decode(w), diff))
    print("a8lse test: %d cases, %d mismatches" % (total, bad))
    return bad == 0


def test16(n=3000):
    import random
    from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
    from unicorn import arm64_const as R
    q = [getattr(R, "UC_ARM64_REG_Q%d" % i) for i in range(32)]
    rnd, bad = random.Random(2), 0
    special = [0, 0x8000, 0x3C00, 0xBC00, 0x7C00, 0xFC00, 0x7E00, 0x7D01, 1, 0x3FF, 0x400, 0x7BFF]
    for k in range(n):
        if k < 512:
            w = 0x1EE01000 | ((k & 255) << 13) | rnd.randrange(32)
        else:
            op = rnd.randrange(4)
            w = 0x1EE02000 | ((0 if op & 1 else rnd.randrange(32)) << 16) | (rnd.randrange(32) << 5) | (op << 3)
        assert decode(w), hex(w)
        init = [(rnd.getrandbits(112) << 16) | (rnd.choice(special) if rnd.random() < .6 else rnd.getrandbits(16)) for _ in range(32)]
        if rnd.random() < .2:
            init = [init[0]] * 32
        res = []
        for mode in (0, 1):
            u = Uc(UC_ARCH_ARM64, UC_MODE_ARM, cpu=R.UC_CPU_ARM64_MAX)
            for b in (0x100000, 0x200000, 0x400000):
                u.mem_map(b, 0x10000)
            u.reg_write(R.UC_ARM64_REG_CPACR_EL1, 3 << 20)
            for i, r in enumerate(q):
                u.reg_write(r, init[i])
            u.reg_write(R.UC_ARM64_REG_SP, 0x408000)
            u.reg_write(R.UC_ARM64_REG_NZCV, rnd.choice([0, 0xF0000000]) if not mode else 0)
            u.mem_write(0x408000 - 128, b"\xa5" * 128)
            sw = stub_words(w, 0x200000, 0x100000)
            u.mem_write(0x100000, struct.pack("<2I", w if not mode else e_b(0x100000, 0x200000), 0xD503201F))
            u.mem_write(0x200000, struct.pack("<%dI" % len(sw), *sw))
            u.emu_start(0x100000, 0x100004, count=50)
            fl = u.reg_read(R.UC_ARM64_REG_NZCV) if decode(w)["kind"] == "hcmp" else None
            res.append(([u.reg_read(r) for r in q], fl, u.reg_read(R.UC_ARM64_REG_SP), bytes(u.mem_read(0x408000 - 128, 128))))
        if res[0] != res[1]:
            bad += 1
            if bad < 6:
                print("MISMATCH %08x" % w, decode(w), [i for i in range(32) if res[0][0][i] != res[1][0][i]], res[0][1], res[1][1])
    print("a8lse FP16 test: %d cases, %d mismatches" % (n, bad))
    return bad == 0


def main():
    a = sys.argv[1:]
    if not a or a[0] == "test":
        sys.exit(0 if test() and test16() else 1)
    if a[0] == "plan":
        main_dsc, out = a[1], None
        libs, near = None, None
        i = 2
        while i < len(a):
            if a[i] == "--lib":
                libs = (libs or set()) | {a[i + 1]}
                i += 2
            elif a[i] == "--near":
                slide = int(a[i + 2], 16)
                near = [int(l.split()[1], 16) - slide for l in open(a[i + 1]) if l.strip()]
                i += 3
            elif a[i] == "--json":
                out = a[i + 1]
                i += 2
            else:
                sys.exit("unknown " + a[i])
        c = Cache(main_dsc)
        sites = lse_sites(c, libs, near)
        hot = set(near or [])
        nearset = set(a for a, w in lse_sites(c, None, near)) if near else set()
        sites.sort(key=lambda x: (0 if x[0] in hot else 1 if x[0] in nearset else 2, x[0]))
        patches, skipped = plan(c, sites)
        print("sites %d  stubs %d  skipped (no room) %d  stub bytes %d" % (
            len(sites), len(patches), skipped, sum(4 * len(p["stub"]) for p in patches)))
        if out:
            json.dump(dict(version=1, patches=patches), open(out, "w"))
        return
    if a[0] == "apply":
        c = Cache(a[1])
        patches = json.load(open(a[2]))["patches"]
        print("files written: %d, sites %d" % (apply(c, patches), len(patches)))
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
