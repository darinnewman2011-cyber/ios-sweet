#!/usr/bin/env python3
"""a8xlate stage 2b: compare-and-swap retry loops (ARMv8.1 CAS) -> ARMv8.0 LL/SC loops, IN PLACE.

Clang compiles an atomic read-modify-write that has no single LSE instruction (set some bits, clear others, ...) as

    mov   Xs, Xo                    ; (before the loop)
 L: <body: register-only ALU ops computing Xt from Xo>
    cas[a][l] Xs, Xt, [Xn]          ; S
    cmp   Xs, Xo                    ; S+4
    mov   Xo, Xs                    ; S+8
    b.ne  L                         ; S+12

The same B+4 slots are rewritten as what clang emits without LSE:

 L: ld[a]xr Xo, [Xn]
    <body, unchanged, one slot later>
    st[l]xr Ws, Xt, [Xn]            ; Xs is free here: it is rewritten below
    cbnz  Ws, L
    mov   Xs, Xo                    ; the old value in Xs and Xo, exactly as after the CAS loop

so every register leaves the loop with the same value, no extra space is needed, and there is no trap. Taken only
when it is provably the same: the body is ALU-only (no memory access between the exclusives), writes none of
Xo/Xn/Xs, reads neither Xs nor flags it did not set itself; no direct branch in the function lands inside the
rewritten slots (the loop head L stays the loop head); and the flags the CMP left behind are dead (a flag-setting
instruction or a call comes before any reader on the fall-through path).

    a8cas.py plan  DSC_MAIN OUT.json [--hot HOT.txt]   (HOT.txt: "count addr" lines, to report coverage)
    a8cas.py apply DSC_MAIN OUT.json                   (writes the cache files in place)
    a8cas.py test                                      (rewrites against the originals, in Unicorn)
Written for Project Beryllium; contains no Apple code.
"""
import sys, os, struct, json, bisect

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a8lse as L  # noqa: E402


def cas_fields(w):
    d = L.decode(w)
    return d if d and d["kind"] == "cas" and d["size"] >= 2 else None   # W and X forms (cmp/mov match those)


def is_cmp(w, sf, n, m):            # SUBS XZR, Xn, Xm (shifted register, LSL #0)
    return w == ((sf << 31) | 0x6B00001F | (m << 16) | (n << 5))


def is_mov(w, sf, d, m):            # ORR Xd, XZR, Xm
    return w == ((sf << 31) | 0x2A0003E0 | (m << 16) | d)


def bne_target(w, at):
    if (w & 0xFF00001F) != 0x54000001:
        return None
    return at + (L.X.sext((w >> 5) & 0x7FFFF, 19) << 2)


def alu(w):
    """-> (writes, reads, sets_flags, reads_flags) for the register-only ALU ops a body may hold, else None."""
    rd, rn, rm = w & 31, (w >> 5) & 31, (w >> 16) & 31
    if (w & 0x1F800000) == 0x12000000:                      # logical immediate
        s = ((w >> 29) & 3) == 3
        if rd == 31 and not s:
            return None                                     # writes SP
        return ({rd} - {31}, {rn} - {31}, s, False)
    if (w & 0x1F000000) == 0x0A000000:                      # logical shifted register
        return ({rd} - {31}, {rn, rm} - {31}, ((w >> 29) & 3) == 3, False)
    if (w & 0x1F000000) == 0x11000000:                      # add/sub immediate
        s = (w >> 29) & 1
        if (rd == 31 and not s) or rn == 31:
            return None                                     # SP
        return ({rd} - {31}, {rn}, bool(s), False)
    if (w & 0x1F200000) == 0x0B000000:                      # add/sub shifted register
        return ({rd} - {31}, {rn, rm} - {31}, bool((w >> 29) & 1), False)
    if (w & 0x1F800000) == 0x12800000:                      # movn/movz/movk
        k = ((w >> 29) & 3) == 3
        return ({rd} - {31}, ({rd} - {31}) if k else set(), False, False)
    if (w & 0x1F800000) == 0x13000000:                      # sbfm/bfm/ubfm
        b = ((w >> 29) & 3) == 1
        return ({rd} - {31}, ({rn} | ({rd} if b else set())) - {31}, False, False)
    if (w & 0x1FE00000) == 0x1A800000:                      # csel/csinc/csinv/csneg
        return ({rd} - {31}, {rn, rm} - {31}, False, True)
    return None


def flag_reader(w):
    return ((w & 0xFF000010) == 0x54000000 or             # b.cond
            (w & 0x1FE00000) == 0x1A800000 or             # csel family
            (w & 0x1FE00000) == 0x1A400000 or             # ccmp/ccmn
            (w & 0x1FE00000) == 0x1A000000 or             # adc/sbc
            (w & 0x5F200C00) == 0x1E200C00 or             # fcsel
            (w & 0x5F200C00) == 0x1E200400)               # fccmp


def flag_setter(w):
    a = alu(w)
    if a and a[2] and not a[3]:
        return True
    return ((w & 0x1F200000) == 0x0B200000 and (w >> 29) & 1) or \
           ((w & 0x5F203C00) == 0x1E202000)                # add/sub extended (S) / fcmp


def is_call(w):
    return (w & 0xFC000000) == 0x94000000 or (w & 0xFFFFFC1F) == 0xD63F0000   # bl / blr


def is_ctl(w):
    return ((w & 0x7C000000) == 0x14000000 or (w & 0xFF000010) == 0x54000000 or
            (w & 0x7E000000) == 0x34000000 or (w & 0x7E000000) == 0x36000000 or
            (w & 0xFE000000) == 0xD6000000)


def direct_target(w, at):
    if (w & 0x7C000000) == 0x14000000:
        return at + (L.X.sext(w & 0x3FFFFFF, 26) << 2)
    if (w & 0xFF000010) == 0x54000000 or (w & 0x7E000000) == 0x34000000:
        return at + (L.X.sext((w >> 5) & 0x7FFFF, 19) << 2)
    if (w & 0x7E000000) == 0x36000000:
        return at + (L.X.sext((w >> 5) & 0x3FFF, 14) << 2)
    return None


def flags_dead_after(word, at, limit=48):
    for k in range(limit):
        w = word(at + 4 * k)
        if w is None:
            return False
        if flag_reader(w):
            return False
        if flag_setter(w) or is_call(w):
            return True
        if is_ctl(w):
            return False                                    # a branch first: not followed, so not proven
    return False


def e_ldxr(sf, acq, t, n):
    return ((2 | sf) << 30) | 0x085F7C00 | (acq << 15) | (n << 5) | t


def e_stxr(sf, rel, s, t, n):
    return ((2 | sf) << 30) | 0x08007C00 | (rel << 15) | (s << 16) | (n << 5) | t


def e_cbnz_w(t, frm, to):
    return 0x35000000 | ((((to - frm) >> 2) & 0x7FFFF) << 5) | t


def rewrite(words, base, S, fn_lo, fn_hi, targets):
    """words(addr) -> word. Returns (L, [new words]) for the CAS loop at S, or (None, reason)."""
    d = cas_fields(words(S))
    if d is None:
        return None, "not a W/X CAS"
    sf = 1 if d["size"] == 3 else 0
    s, t, n, acq, rel = d["s"], d["t"], d["n"], d["acq"], d["rel"]
    w1, w2, w3 = words(S + 4), words(S + 8), words(S + 12)
    if w1 is None or w2 is None or w3 is None:
        return None, "end of section"
    # cmp Xs, Xo / mov Xo, Xs / b.ne L
    o = (w1 >> 16) & 31
    if not is_cmp(w1, sf, s, o) or not is_mov(w2, sf, o, s):
        return None, "no cmp/mov after the CAS"
    Lh = bne_target(w3, S + 12)
    if Lh is None or Lh > S or S - Lh > 4 * 24 or Lh < fn_lo:
        return None, "no b.ne back to a loop head"
    regs = {s, t, n, o}
    if len(regs) != 4 or 31 in regs or 18 in regs:
        return None, "register overlap"
    # body
    body = [words(a) for a in range(Lh, S, 4)]
    set_flags = False
    for w in body:
        a = alu(w)
        if a is None:
            return None, "body has a non-ALU instruction"
        wr, rd, sets, reads = a
        if wr & {o, n, s} or s in rd or (reads and not set_flags):
            return None, "body touches the loop registers or reads outer flags"
        set_flags |= sets
    # nothing else may branch into L+4 .. S+12
    for x in targets:
        if Lh < x <= S + 12:
            return None, "a branch lands inside the loop"
    if not flags_dead_after(words, S + 16):
        return None, "flags may be read after the loop"
    new = [e_ldxr(sf, acq, o, n)] + body + [e_stxr(sf, rel, s, t, n), e_cbnz_w(s, S + 8, Lh), (w2 & ~0x1F001F) | o << 16 | s]
    # (the last is MOV Xs, Xo: ORR Xs, XZR, Xo)
    new[-1] = (sf << 31) | 0x2A0003E0 | (o << 16) | s
    assert len(new) == (S + 16 - Lh) // 4
    cb_at = Lh + 4 * (len(new) - 2)                         # the CBNZ must go back to the LDXR
    assert direct_target(new[-2], cb_at) == Lh and new[0] == e_ldxr(sf, acq, o, n)
    return Lh, new


def plan(c, fstarts):
    patches, why = [], {}
    sites = []
    for addr, size, f, o, lab in c.secs:
        dd = c.data(f)
        ws = struct.unpack_from("<%dI" % (size // 4), dd, o)
        for k, w in enumerate(ws):
            if cas_fields(w):
                sites.append(addr + 4 * k)
    cur_fn = [None, None, None]

    def words_of(a):
        sec = c.sec_of(a)
        if sec is None:
            return None
        f, o = c.a2f(a)
        return struct.unpack_from("<I", c.data(f), o)[0]

    for S in sites:
        i = bisect.bisect_right(fstarts, S) - 1
        if i < 0 or i + 1 >= len(fstarts):
            why["no function bounds"] = why.get("no function bounds", 0) + 1
            continue
        lo, hi = fstarts[i], fstarts[i + 1]
        if cur_fn[0] != lo:
            f, o = c.a2f(lo)
            n = min(hi - lo, 1 << 20)
            ws = struct.unpack_from("<%dI" % (n // 4), c.data(f), o)
            cur_fn[:] = [lo, hi, sorted(x for x in (direct_target(w, lo + 4 * k) for k, w in enumerate(ws)) if x is not None)]
        Lh, r = rewrite(words_of, 0, S, lo, hi, cur_fn[2])
        if Lh is None:
            why[r] = why.get(r, 0) + 1
            continue
        patches.append(dict(site=S, at=Lh, old=[words_of(a) for a in range(Lh, S + 16, 4)], new=r))
    return sites, patches, why


def apply(c, patches):
    byfile = {}
    for p in patches:
        f, o = c.a2f(p["at"])
        byfile.setdefault(f, []).append((o, p["old"], p["new"]))
    for f, lst in byfile.items():
        with open(f, "r+b") as fh:
            for o, old, new in lst:
                fh.seek(o)
                cur = list(struct.unpack("<%dI" % len(old), fh.read(4 * len(old))))
                if cur == new:
                    continue                                # already applied
                assert cur == old, "%s+%x is not what the plan saw" % (f, o)
                fh.seek(o)
                fh.write(struct.pack("<%dI" % len(new), *new))
    return len(byfile)


# ---------------------------------------------------------------------------------------------------- test
def test(n_rand=200):
    """Run each shape of loop as the original (LSE, Unicorn 'max' CPU) and as the rewrite; compare registers."""
    import random
    from unicorn import Uc, UC_ARCH_ARM64, UC_MODE_ARM
    from unicorn import arm64_const as A
    R = [getattr(A, "UC_ARM64_REG_X%d" % i) for i in range(29)]
    base, mem = 0x10000, 0x200000
    ok = True
    rnd = random.Random(7)
    # body variants: (words builder given o, t) -- and/orr with immediates and a register, like CoreFoundation's
    def bodies(o, t, sf):
        # and Xt, Xo, #~0x60 ; orr Xt, Xt, X10   |  orr Xt, Xo, #4   | (empty: Xt prepared outside)
        andimm = (sf << 31) | 0x12000000 | (1 << 22 if sf else 0) | (0x1F if False else 0)
        return [
            [(sf << 31) | 0x2A000000 | (10 << 16) | (o << 5) | t],                       # orr Xt, Xo, X10
            [(sf << 31) | 0x0A200000 | (10 << 16) | (o << 5) | t,                        # bic Xt, Xo, X10
             (sf << 31) | 0x2A000000 | (11 << 16) | (t << 5) | t],                       # orr Xt, Xt, X11
            [(sf << 31) | 0x0B000000 | (10 << 16) | (o << 5) | t],                       # add Xt, Xo, X10
        ]
    cases = 0
    for sf in (1, 0):
        for (o, s, t, n) in [(9, 11, 12, 8), (10, 9, 11, 8), (1, 17, 2, 0), (3, 4, 5, 6)]:
            for acq, rel in [(1, 1), (0, 1), (1, 0), (0, 0)]:
                for body in bodies(o, t, sf):
                    size = 3 if sf else 2
                    cas = (size << 30) | 0x08A07C00 | (acq << 22) | (rel << 15) | (s << 16) | (n << 5) | t
                    Lh = base
                    S = Lh + 4 * len(body)
                    orig = [((sf << 31) | 0x2A0003E0 | (o << 16) | s)]     # mov Xs, Xo  (before the loop, at base-4)
                    loop = body + [cas, (sf << 31) | 0x6B00001F | (o << 16) | (s << 5),
                                   (sf << 31) | 0x2A0003E0 | (s << 16) | o, 0]
                    loop[-1] = 0x54000001 | ((((Lh - (S + 12)) >> 2) & 0x7FFFF) << 5)
                    getw = {Lh + 4 * k: w for k, w in enumerate(loop)}
                    getw[S + 16] = 0xEB1F001F   # cmp xzr, xzr  (a flag setter after the loop)
                    Lr, new = rewrite(lambda a: getw.get(a), 0, S, Lh, S + 64, [Lh])
                    if Lr is None:
                        continue   # (a body reading Xs is refused, as it must be)
                    for _ in range(n_rand // 24 + 1):
                        init = [rnd.getrandbits(64) for _ in range(29)]
                        memv = rnd.getrandbits(64)
                        memv2 = rnd.getrandbits(64)           # another core's store, just before ours
                        interfere = rnd.random() < 0.5
                        outs = []
                        for code, store_at in ((orig + loop, S), (orig + new, S + 4)):
                            u = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
                            try:
                                u.ctl_set_cpu_model(A.UC_CPU_ARM64_MAX)
                            except Exception:
                                pass
                            u.mem_map(0, mem)
                            blob = struct.pack("<%dI" % len(code), *code)
                            u.mem_write(base - 4, blob)
                            for i in range(29):
                                u.reg_write(R[i], init[i])
                            u.reg_write(R[n], 0x100000)
                            u.mem_write(0x100000, struct.pack("<Q", memv))
                            u.reg_write(R[o], (memv if sf else memv & 0xFFFFFFFF))   # what the ldar before L read
                            from unicorn import UC_HOOK_CODE
                            hit = [0]

                            def hk(uc, addr, size, ud, store_at=store_at, hit=hit):
                                if addr == store_at:
                                    hit[0] += 1
                                    if interfere and hit[0] == 1:
                                        uc.mem_write(0x100000, struct.pack("<Q", memv2))
                            u.hook_add(UC_HOOK_CODE, hk)
                            u.emu_start(base - 4, base - 4 + len(blob), count=400)
                            assert hit[0] == (2 if interfere else 1), (hit[0], interfere)   # a retry did happen
                            outs.append(([u.reg_read(R[i]) for i in range(29)], u.mem_read(0x100000, 8)))
                        cases += 1
                        if outs[0] != outs[1]:
                            ok = False
                            print("MISMATCH sf=%d o%d s%d t%d n%d acq%d rel%d body=%s" % (sf, o, s, t, n, acq, rel,
                                  ["%08x" % w for w in body]))
                            break
    print("a8cas test: %d runs, %s" % (cases, "all equal" if ok else "MISMATCHES"))
    return ok


def main():
    a = sys.argv[1:]
    if not a or a[0] == "test":
        sys.exit(0 if test() else 1)
    sys.path.insert(0, "/tmp")
    if a[0] == "plan":
        import fstarts as FS
        c = L.Cache(a[1])
        fs = FS.function_starts(c, a[1])
        sites, patches, why = plan(c, fs)
        print("CAS sites %d, rewritten in place %d" % (len(sites), len(patches)))
        for k, v in sorted(why.items(), key=lambda x: -x[1]):
            print("  skipped %-50s %d" % (k, v))
        if "--hot" in a:
            hot = {int(l.split()[1], 16): int(l.split()[0]) for l in open(a[a.index("--hot") + 1])}
            got = set(p["site"] for p in patches)
            print("hot traps covered: %.1f%%" % (100.0 * sum(v for k, v in hot.items() if k in got) / sum(hot.values())))
        json.dump(dict(version=1, patches=patches), open(a[2], "w"))
        return
    if a[0] == "apply":
        c = L.Cache(a[1])
        p = json.load(open(a[2]))["patches"]
        print("files written: %d, loops %d" % (apply(c, p), len(p)))
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
