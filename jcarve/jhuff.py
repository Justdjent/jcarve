"""Baseline-JPEG Huffman validator.

Walks the entropy-coded stream symbol by symbol, checking every Huffman code
is valid.  No IDCT, no colour conversion -- just "does this bitstream decode".
That is the lock-and-key test used to decide whether a candidate disk cluster
is a genuine continuation of a fragmented JPEG.

Supports: baseline sequential (SOF0/SOF1), any sampling factors, restart
markers.  Progressive (SOF2) is rejected loudly rather than silently mis-parsed.
"""
import struct

class JpegError(Exception):
    pass


# why the last validate() call rejected: 'huffman' | 'overflow' | None
LAST_REJECT = None


class Huff:
    """Canonical Huffman table with a 16-bit lookup table."""
    __slots__ = ('lut',)

    def __init__(self, counts, symbols):
        self.lut = [None] * 65536
        code = 0
        k = 0
        for length in range(1, 17):
            for _ in range(counts[length - 1]):
                sym = symbols[k]; k += 1
                base = code << (16 - length)
                for i in range(base, base + (1 << (16 - length))):
                    self.lut[i] = (sym, length)
                code += 1
            code <<= 1


class Frame:
    """Parsed SOF/DHT/SOS header state for one baseline image."""

    def __init__(self, data):
        self.dc = {}
        self.ac = {}
        self.comps = []          # (id, h, v, tq)
        self.width = self.height = 0
        self.restart = 0
        self.scan_start = None
        self.scan_comps = []     # (comp_index, dc_tbl, ac_tbl)
        self._parse(data)

    def _parse(self, d):
        i = 2
        n = len(d)
        while i < n - 1:
            if d[i] != 0xFF:
                raise JpegError("marker desync at %d" % i)
            m = d[i + 1]
            if m == 0xD8 or m == 0x01 or 0xD0 <= m <= 0xD7:
                i += 2
                continue
            if i + 4 > n:
                raise JpegError("truncated header")
            L = struct.unpack('>H', d[i + 2:i + 4])[0]
            seg = d[i + 4:i + 2 + L]
            if m == 0xC2:
                raise JpegError("progressive JPEG not supported")
            if m in (0xC0, 0xC1):
                self.height, self.width = struct.unpack('>HH', seg[1:5])
                nc = seg[5]
                for c in range(nc):
                    cid, hv, tq = seg[6 + c * 3:9 + c * 3]
                    self.comps.append((cid, hv >> 4, hv & 15, tq))
            elif m == 0xC4:
                p = 0
                while p < len(seg):
                    tc_th = seg[p]
                    counts = seg[p + 1:p + 17]
                    total = sum(counts)
                    syms = seg[p + 17:p + 17 + total]
                    tbl = Huff(counts, syms)
                    (self.ac if (tc_th >> 4) else self.dc)[tc_th & 15] = tbl
                    p += 17 + total
            elif m == 0xDD:
                self.restart = struct.unpack('>H', seg[:2])[0]
            elif m == 0xDA:
                ns = seg[0]
                for s in range(ns):
                    cs, td_ta = seg[1 + s * 2:3 + s * 2]
                    idx = next(k for k, c in enumerate(self.comps) if c[0] == cs)
                    self.scan_comps.append((idx, td_ta >> 4, td_ta & 15))
                self.scan_start = i + 2 + L
                return
            i += 2 + L
        raise JpegError("no SOS found")

    @property
    def mcu_geometry(self):
        hmax = max(c[1] for c in self.comps)
        vmax = max(c[2] for c in self.comps)
        mcux = (self.width + 8 * hmax - 1) // (8 * hmax)
        mcuy = (self.height + 8 * vmax - 1) // (8 * vmax)
        return mcux, mcuy, hmax, vmax


class BitReader:
    __slots__ = ('d', 'pos', 'acc', 'n')

    def __init__(self, d, pos=0):
        self.d = d; self.pos = pos; self.acc = 0; self.n = 0

    def state(self):
        return (self.pos, self.acc, self.n)

    def restore(self, st):
        self.pos, self.acc, self.n = st

    def _fill(self):
        d = self.d; ln = len(d)
        while self.n <= 24:
            b = d[self.pos] if self.pos < ln else 0
            self.pos += 1
            self.acc = ((self.acc << 8) | b) & 0xFFFFFFFFFF
            self.n += 8

    def peek16(self):
        if self.n < 16:
            self._fill()
        return (self.acc >> (self.n - 16)) & 0xFFFF

    def skip(self, k):
        self.n -= k

    def bits(self, k):
        if k == 0:
            return 0
        if self.n < k:
            self._fill()
        v = (self.acc >> (self.n - k)) & ((1 << k) - 1)
        self.n -= k
        return v

    def exhausted(self):
        return self.pos - (self.n >> 3) >= len(self.d)


def destuff(raw):
    """Remove FF00 byte stuffing. Returns the clean entropy bytes."""
    return raw.replace(b'\xff\x00', b'\xff')


def scan_end(d, start):
    """First offset at or after `start` holding a real (non-stuffed) marker."""
    i = start
    n = len(d)
    while i < n - 1:
        if d[i] == 0xFF:
            m = d[i + 1]
            if m == 0x00 or m == 0xFF or 0xD0 <= m <= 0xD7:
                i += 2 if m != 0xFF else 1
                continue
            return i
        i += 1
    return n


def validate(frame, ebytes, max_mcu=None, state=None, dctrace=None):
    global LAST_REJECT
    LAST_REJECT = None
    """Huffman-walk the entropy stream.

    Returns (mcus_decoded, ok, snapshot) where ok is True if it ran out of
    data cleanly rather than hitting an invalid code, and snapshot is the
    decoder state after the last complete MCU (for resuming).
    """
    mcux, mcuy, _, _ = frame.mcu_geometry
    total = mcux * mcuy
    if max_mcu is None:
        max_mcu = total

    br = BitReader(ebytes)
    preds = [0] * len(frame.comps)
    start_mcu = 0
    if state is not None:
        br.restore(state[0]); preds = list(state[1]); start_mcu = state[2]

    dc_t = frame.dc
    ac_t = frame.ac
    plan = []
    for idx, td, ta in frame.scan_comps:
        _, h, v, _ = frame.comps[idx]
        plan.append((idx, dc_t[td].lut, ac_t[ta].lut, h * v))

    nbytes = len(ebytes)
    mcu = start_mcu
    snapshot = (br.state(), list(preds), mcu)
    limit = min(total, start_mcu + max_mcu)
    try:
        while mcu < limit:
            for idx, dlut, alut, nblk in plan:
                for _ in range(nblk):
                    e = dlut[br.peek16()]
                    if e is None:
                        LAST_REJECT = 'huffman'
                        return mcu - start_mcu, False, snapshot
                    s, ln = e
                    br.skip(ln)
                    if s:
                        if s > 11:           # baseline DC category limit
                            LAST_REJECT = 'range'
                            return mcu - start_mcu, False, snapshot
                        v = br.bits(s)
                        if v < (1 << (s - 1)):
                            v -= (1 << s) - 1
                        preds[idx] += v
                    k = 1
                    while k < 64:
                        e = alut[br.peek16()]
                        if e is None:
                            LAST_REJECT = 'huffman'
                            return mcu - start_mcu, False, snapshot
                        rs, ln = e
                        br.skip(ln)
                        r, sz = rs >> 4, rs & 15
                        if sz > 10:              # baseline AC size limit
                            LAST_REJECT = 'range'
                            return mcu - start_mcu, False, snapshot
                        if sz == 0:
                            if r == 15:          # ZRL: 16 zero coefficients
                                k += 16
                                if k > 64:
                                    LAST_REJECT = 'overflow'
                                    return mcu - start_mcu, False, snapshot
                                continue
                            break                # EOB
                        k += r + 1
                        if k > 64:               # more than 64 coefficients
                            LAST_REJECT = 'overflow'
                            return mcu - start_mcu, False, snapshot
                        br.bits(sz)
                    if br.pos > nbytes + 8:
                        return mcu - start_mcu, True, snapshot
            if dctrace is not None:
                dctrace.append(preds[0])
            mcu += 1
            snapshot = (br.state(), list(preds), mcu)
            if frame.restart and mcu % frame.restart == 0 and mcu < total:
                br.n = 0  # byte-align; caller strips RST markers beforehand
    except IndexError:
        return mcu - start_mcu, True, snapshot
    return mcu - start_mcu, True, snapshot
