#!/usr/bin/env python3
"""
jcarve -- reassemble fragmented JPEGs from a raw disk image.

Two passes:
  index   one sequential read of the image, cataloguing JPEG headers (with
          EXIF date/model/size) and marking clusters that plausibly hold
          entropy-coded data.  Results go to a sidecar .idx.json.
  recover for each target photo, extend its known-good first fragment cluster
          by cluster, using a seam-continuity test to pick the true
          continuation out of the candidate pool.

The seam test: decode each candidate's MCUs and correlate their DC values
against the MCUs vertically above them, which came from known-good data.
Only the genuine continuation lines up (measured: true >=0.96, wrong <=0.73).

Usage:
    python3 carve.py index   IMAGE [--from YYYY-MM-DD] [--to YYYY-MM-DD]
    python3 carve.py list    IMAGE
    python3 carve.py recover IMAGE OUTDIR [--id N] [--limit N] [--jobs N]

Recovery of each photo is independent, so `recover` fans out across CPUs by
default; --jobs 1 forces the serial path.
"""
import argparse, json, multiprocessing as mp, os, re, signal, struct, subprocess, sys, statistics, time
import jhuff
import geom

SECTOR_GUESS = 512
DEFAULT_CLUSTER = 131072
CHUNK = 1 << 24                       # 16 MiB read granularity
SEAM_THRESHOLD = 0.85
PROBE_ROWS = 3                        # MCU rows decoded per candidate test
MAX_FRAGS = 64                        # a file cannot have more fragments than
                                      # clusters; 22 seen on real media
MAX_CANDS = 5000                      # candidates tested per fragment before
                                      # giving up.  Measured over 45 real
                                      # continuations the gap to the next
                                      # fragment was median 2 clusters, max
                                      # 576 (~166 clean candidates), so this is
                                      # ~30x the worst case -- while cutting a
                                      # doomed exhaustive scan from ~89 min to
                                      # ~9 min.
TIME_BUDGET = 3600                    # seconds per photo, 0 = unlimited.  Only
                                      # a backstop: MAX_CANDS already bounds a
                                      # doomed search to ~9 min, so whatever
                                      # runs long here is usually legitimate
                                      # heavy fragmentation that we want to
                                      # finish.  The slowest real recovery
                                      # measured was 1266 s (22 fragments,
                                      # 17 MB) -- 1800 left only 30% headroom,
                                      # so this gives ~2.8x.


# ---------------------------------------------------------------- exFAT

def exfat_geometry(path):
    """Read cluster size and data-region offset from an exFAT boot sector."""
    with open(path, 'rb') as fh:
        bs = fh.read(512)
    if bs[3:11] != b'EXFAT   ':
        return None
    part_off, vol_len = struct.unpack('<QQ', bs[64:80])
    fat_off, fat_len, clu_off, clu_cnt = struct.unpack('<IIII', bs[80:96])
    bps = 1 << bs[108]
    spc = 1 << bs[109]
    return {'bytes_per_sector': bps,
            'sectors_per_cluster': spc,
            'cluster_size': bps * spc,
            'data_offset': clu_off * bps,
            'cluster_count': clu_cnt}


# ---------------------------------------------------------------- EXIF

DATE_RE = re.compile(rb'(19|20)\d{2}:[01]\d:[0-3]\d [0-2]\d:[0-5]\d:[0-5]\d')


def parse_header(buf, base=0):
    """Pull what we need out of a JPEG header sitting at buf[0:].

    Returns dict with dimensions, the offset where entropy data starts,
    the capture date, and the MPF-declared total file size when present.
    """
    info = {'offset': base}
    try:
        f = jhuff.Frame(buf)
    except Exception as e:
        return None
    info['width'], info['height'] = f.width, f.height
    info['scan_start'] = f.scan_start
    m = DATE_RE.search(buf[:info['scan_start']])
    if m:
        info['date'] = m.group(0).decode('ascii', 'replace')
    # camera model, from the Exif ASCII blob
    mk = re.search(rb'(ILCE|DSC|NIKON|Canon|EOS|X-T|DMC)[-A-Za-z0-9 ]{0,16}', buf[:8192])
    if mk:
        info['model'] = mk.group(0).decode('ascii', 'replace').strip()
    info['total_size'] = mpf_total_size(buf)
    return info


def mpf_total_size(buf):
    """Sony/Canon MPF index declares the full original file size. Gold dust."""
    i = 2
    n = len(buf)
    while i < n - 1:
        if buf[i] != 0xFF:
            return None
        m = buf[i + 1]
        if m == 0xD8 or m == 0x01 or 0xD0 <= m <= 0xD7:
            i += 2; continue
        if m == 0xDA:
            return None
        if i + 4 > n:
            return None
        L = struct.unpack('>H', buf[i + 2:i + 4])[0]
        if m == 0xE2 and buf[i + 4:i + 8] == b'MPF\x00':
            t = buf[i + 8:i + 2 + L]
            try:
                e = '<' if t[:2] == b'II' else '>'
                ifd = struct.unpack(e + 'I', t[4:8])[0]
                cnt = struct.unpack(e + 'H', t[ifd:ifd + 2])[0]
                for k in range(cnt):
                    q = ifd + 2 + k * 12
                    tag, typ, num = struct.unpack(e + 'HHI', t[q:q + 8])
                    if tag == 0xB002:
                        o = struct.unpack(e + 'I', t[q + 8:q + 12])[0]
                        tiff_base = i + 8          # MPF offsets are relative to here
                        best = 0
                        for j in range(num // 16):
                            _, sz, doff, _, _ = struct.unpack(
                                e + 'IIIHH', t[o + j * 16:o + j * 16 + 16])
                            best = max(best, tiff_base + doff + sz)
                        return best or None
            except Exception:
                return None
        i += 2 + L
    return None


# ---------------------------------------------------------------- index pass

def has_illegal_marker(block):
    """True if the block cannot be pure entropy-coded data."""
    i = 0
    n = len(block)
    while True:
        i = block.find(b'\xff', i)
        if i < 0 or i + 1 >= n:
            return False
        m = block[i + 1]
        if m == 0x00 or m == 0xFF or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        return True


def cmd_index(args):
    img = args.image
    size = os.path.getsize(img)
    boots = geom.from_boot_records(img)
    geo = boots[0] if boots else None
    cluster = args.cluster if args.cluster else (geo['cluster_size'] if geo else DEFAULT_CLUSTER)
    base_off = args.data_offset if args.data_offset is not None else (geo['data_offset'] if geo else 0)
    print('image     : %s (%.1f GiB)' % (img, size / 2**30))
    print('geometry  : %s, %d B clusters, data @%d%s'
          % (geo['fs'] if geo else 'unrecognised', cluster, base_off,
             ('  [%s]' % geo['where']) if geo else '  [assumed - run "detect"]'))

    def report(**kw):
        if args.progress_file:
            tmp = args.progress_file + '.tmp'
            with open(tmp, 'w') as fh:
                json.dump(kw, fh)
            os.replace(tmp, args.progress_file)

    headers = []
    clean = bytearray(((size - base_off) // cluster) + 1)
    t0 = time.time()
    done = 0
    with open(img, 'rb') as fh:
        carry = b''
        while True:
            buf = fh.read(CHUNK)
            if not buf:
                break
            window = carry + buf
            wbase = done - len(carry)
            # locate JPEG headers
            p = 0
            while True:
                p = window.find(b'\xff\xd8\xff', p)
                if p < 0:
                    break
                # cheap gate: a real SOI is followed by APP0/APP1/APP2/DQT/COM.
                # Without this, random FFD8FF inside entropy data costs a
                # 256 KiB slice + header parse tens of thousands of times.
                if p + 3 >= len(window) or window[p + 3] not in (0xE0, 0xE1, 0xE2, 0xDB, 0xEE, 0xFE):
                    p += 3
                    continue
                hdr = parse_header(window[p:p + 262144], wbase + p)
                if hdr and hdr.get('width', 0) > 512:
                    headers.append(hdr)
                p += 3
            # mark clusters that look like entropy data
            first = max(0, -(-(done - base_off) // cluster))
            last = (done + len(buf) - base_off) // cluster
            for c in range(first, last):
                off = base_off + c * cluster - done
                if 0 <= off and off + 4096 <= len(buf):
                    clean[c] = 0 if has_illegal_marker(buf[off:off + 4096]) else 1
            carry = buf[-262144:]
            done += len(buf)
            el = time.time() - t0
            pct = 100.0 * done / size
            eta = el / max(pct, .01) * (100 - pct)
            report(stage='index', pct=pct, gib=done / 2**30, total_gib=size / 2**30,
                   rate=done / 2**20 / max(el, .01), eta_min=eta / 60,
                   headers=len(headers), elapsed=el)
            if args.progress:
                print('\r  %5.1f%%  %6.1f GiB  %5.0f MiB/s  eta %4.0f min  %d headers'
                      % (pct, done / 2**30, done / 2**20 / max(el, .01), eta / 60, len(headers)),
                      end='', flush=True)
    print()
    if args.date_from or args.date_to:
        lo = (args.date_from or '0000-00-00').replace('-', ':')
        hi = (args.date_to or '9999-99-99').replace('-', ':')
        headers = [h for h in headers if h.get('date') and lo <= h['date'][:10] <= hi]
    out = {'image': img, 'size': size, 'cluster': cluster,
           'data_offset': base_off,
           'headers': headers,
           'clean': ''.join(str(b) for b in clean)}
    idx = img + '.idx.json'
    with open(idx, 'w') as fh:
        json.dump(out, fh)
    report(stage='done', pct=100.0, headers=len(headers), elapsed=time.time() - t0,
           gib=size / 2**30, total_gib=size / 2**30, rate=0, eta_min=0)
    print('indexed %d JPEG headers in %.1f min -> %s'
          % (len(headers), (time.time() - t0) / 60, idx))


def cmd_list(args):
    idx = json.load(open(args.image + '.idx.json'))
    print('%4s %14s %22s %12s %10s' % ('id', 'offset', 'date', 'size', 'model'))
    for i, h in enumerate(idx['headers']):
        print('%4d %14d %22s %12s %10s'
              % (i, h['offset'], h.get('date', '?'),
                 '%dx%d' % (h['width'], h['height']), h.get('model', '?')))


# ---------------------------------------------------------------- recovery

def corr(a, b):
    sa, sb = statistics.pstdev(a), statistics.pstdev(b)
    if sa < 1e-9 or sb < 1e-9:
        return 0.0
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / len(a) / (sa * sb)


class Reassembler:
    """Grows a JPEG one fragment at a time, choosing continuations by seam test."""

    def __init__(self, image, header, cluster, base_off=0):
        self.fh = open(image, 'rb')
        self.cluster = cluster
        self.base_off = base_off
        self.base = header['offset']
        self.fh.seek(self.base)
        self.head = self.fh.read(header['scan_start'])
        self.frame = jhuff.Frame(self.head + b'\x00' * 64)
        self.mcux, self.mcuy, _, _ = self.frame.mcu_geometry
        self.total_mcu = self.mcux * self.mcuy
        self.body = b''
        self.runs = []

    def read_at(self, off, nclusters=1):
        self.fh.seek(off)
        return self.fh.read(self.cluster * nclusters)

    def _trace(self, raw, max_mcu=None, state=None):
        tr = []
        n, ok, snap = jhuff.validate(self.frame, jhuff.destuff(raw),
                                     max_mcu=max_mcu, state=state, dctrace=tr)
        return n, ok, snap, tr

    def decoded_mcus(self):
        n, _, _, _ = self._trace(self.body)
        return n

    def complete(self):
        return self.decoded_mcus() >= self.total_mcu

    def append_run(self, off, expect=None):
        """Append clusters from absolute offset `off` until the entropy stream
        breaks. The appended data always ends on an absolute cluster boundary,
        because that is where the filesystem could have switched fragments."""
        cur = off
        data = b''
        brk = None
        while True:
            blk = self.read_at(cur, 8)
            if not blk:
                break
            end = jhuff.scan_end(blk, 0)
            data += blk[:end]
            if end < len(blk):
                brk = cur + end
                break
            cur += len(blk)
            if expect and len(self.body) + len(data) >= expect:
                break
        if brk is None:
            take = len(data)                       # ran to end of media
        else:
            aligned = self.base_off + ((brk - self.base_off) // self.cluster) * self.cluster
            take = max(0, aligned - off)
        if expect:
            take = min(take, max(0, expect - len(self.body)))
        # The final cluster of a file is partial, and the file's own EOI marker
        # reads as a "break". If keeping the unaligned remainder completes the
        # image, that is the real end of the file -- keep it.
        full = (brk - off) if brk is not None else len(data)
        if full > take:
            n, _, _, _ = self._trace(self.body + data[:full])
            if n >= self.total_mcu:
                take = full
        # scan_end only sees *illegal markers*, and foreign data written by the
        # same camera has none: it decodes legally, so a run can silently
        # swallow a cluster that belongs to another file.  That poisons the
        # seam state -- the decode then rejects inside our own body, every
        # candidate is tested after the garbage, and nothing can continue the
        # file (measured: 0 of 49,939 candidates scored on three real photos,
        # each of which had over-consumed exactly one cluster).  Verify the run
        # actually decodes and drop back to the last cluster boundary that does.
        take = self._trim_to_decodable(off, data, take)
        self.body += data[:take]
        self.runs.append((off, take))
        return take

    def _trim_to_decodable(self, off, data, take):
        """Shrink `take` to the last cluster boundary whose data still decodes."""
        if take <= 0:
            return take
        n, ok, snap, _ = self._trace(self.body + data[:take])
        if ok or n >= self.total_mcu:
            return take                            # clean exit, or image done
        buf = self.body + data[:take]
        dpos = snap[0][0]                          # destuffed index of the failure
        raw = dpos                                 # map it back to a raw index
        for _ in range(8):
            nxt = dpos + buf.count(b'\xff\x00', 0, raw)
            if nxt == raw:
                break
            raw = nxt
        bad = off + max(0, raw - len(self.body))   # absolute offset of the failure
        # Round UP to the cluster boundary, not down.  `bad` is where the last
        # MCU to decode cleanly ended, which lies *before* the boundary the
        # foreign cluster starts on -- rounding down therefore throws away a
        # whole cluster of this file's own data.  (Measured: it cost photo 31
        # its cluster 927, after which the search correctly re-proposed that
        # cluster and got an empty run.)  Verify, and only then step back.
        c = -(-(bad - self.base_off) // self.cluster)
        for _ in range(6):
            t = min(take, self.base_off + c * self.cluster - off)
            if t <= 0:
                break
            n2, ok2, _, _ = self._trace(self.body + data[:t])
            if ok2 or n2 >= self.total_mcu:
                return t
            c -= 1
        return 0

    def seam_state(self):
        n, _, _, P = self._trace(self.body)
        safe = max(self.mcux + 1, n - 64)
        _, _, snap, _ = self._trace(self.body, max_mcu=safe)
        return P, safe, snap

    def score(self, cand, P, safe, snap):
        probe = self.mcux * PROBE_ROWS
        n, _, _, C = self._trace(self.body + cand, max_mcu=probe, state=snap)
        if n < self.mcux + 64:
            return n, None
        comb = P[:safe] + C
        lo = safe - self.mcux
        a, b = comb[lo:safe], comb[lo + self.mcux:safe + self.mcux]
        if len(b) < len(a):
            return n, None
        return n, corr(a, b)

    def find_continuation(self, candidates, max_cands=0):
        P, safe, snap = self.seam_state()
        best_off, best_sc, tested = None, -2.0, 0
        for off in candidates:
            if max_cands and tested >= max_cands:
                break
            cand = self.read_at(off, PROBE_ROWS + 2)
            if not cand:
                continue
            tested += 1
            _, c = self.score(cand, P, safe, snap)
            if c is not None and c > best_sc:
                best_off, best_sc = off, c
            if c is not None and c > 0.97:
                break
        return best_off, best_sc, tested

    def save(self, path):
        with open(path, 'wb') as fh:
            fh.write(self.head + self.body + b'\xff\xd9')


def reassemble(image, header, cluster, clean, window, log=print, max_frags=MAX_FRAGS,
               base_off=0, max_cands=MAX_CANDS, budget=TIME_BUDGET):
    """Grow the image fragment by fragment until every MCU decodes."""
    r = Reassembler(image, header, cluster, base_off)
    total = header.get('total_size')
    expect = (total - len(r.head)) if total else None
    r.append_run(header['offset'] + len(r.head), expect)
    steps = []
    banned = set()
    t0 = time.time()
    while not r.complete() and len(r.runs) < max_frags:
        if budget and time.time() - t0 > budget:
            steps.append('time budget %ds exceeded, keeping %d fragment(s)'
                         % (budget, len(r.runs)))
            break
        last_off, last_len = r.runs[-1]
        end = last_off + last_len                 # absolute end of the LAST run,
        c0 = max(0, -(-(end - base_off) // cluster))   # not of a contiguous file
        cands = [base_off + c * cluster for c in range(c0, min(len(clean), c0 + window))
                 if clean[c] == '1' and base_off + c * cluster not in banned]
        if not cands:
            steps.append('no candidates left')
            break
        off, sc, tested = r.find_continuation(cands, max_cands)
        if off is None or sc < SEAM_THRESHOLD:
            steps.append('stuck best=%.3f after %d cands%s'
                         % (sc, tested,
                            ' (cap -- raise --max-cands)'
                            if max_cands and tested >= max_cands else ''))
            break
        n = r.append_run(off, expect)
        if n == 0:                                 # candidate yielded nothing
            banned.add(off)
            r.runs.pop()
            steps.append('empty run @%d, skipping' % off)
            continue
        steps.append('+%d B @%d seam=%.3f' % (n, off, sc))
    if len(r.runs) >= max_frags and r.decoded_mcus() < r.total_mcu:
        steps.append('hit max_frags=%d -- raise --max-frags' % max_frags)
    pct = 100.0 * r.decoded_mcus() / r.total_mcu
    return r, pct, steps


def photo_name(k, h):
    return 'img%04d_%s' % (k, h.get('date', 'nodate')[:19].replace(':', '').replace(' ', '_'))


# ------------------------------------------------- parallel recover workers
#
# Photos are independent, so recovery fans out one process per photo.  The
# cluster bitmap is megabytes and macOS spawns rather than forks, so it is
# shipped once per worker through the initialiser, not with every task.

_W = {}


def default_jobs():
    """How many workers to run by default.

    Not os.cpu_count().  On a heterogeneous CPU a photo scheduled onto an
    efficiency core becomes the straggler that sets total wall time: measured
    on an M1 Max (8P + 2E), 10 workers were *slower* than 8 at both 12 and 24
    photos.  Use the performance-core count where the OS reports it.
    """
    try:
        if sys.platform == 'darwin':
            n = int(subprocess.check_output(
                ['sysctl', '-n', 'hw.perflevel0.logicalcpu']).strip())
            if n > 0:
                return n
    except Exception:
        pass
    return os.cpu_count() or 1


def _worker_init(image, cluster, clean, window, base_off, max_frags, max_cands, budget):
    _W.update(image=image, cluster=cluster, clean=clean, window=window,
              base_off=base_off, max_frags=max_frags, max_cands=max_cands,
              budget=budget)


def _worker_job(task):
    k, h, outdir = task
    t0 = time.time()
    r, pct, steps = reassemble(_W['image'], h, _W['cluster'], _W['clean'],
                               _W['window'], base_off=_W['base_off'],
                               max_frags=_W['max_frags'], max_cands=_W['max_cands'],
                               budget=_W['budget'])
    path = os.path.join(outdir, photo_name(k, h) + '.jpg')
    r.save(path)
    return {'id': k, 'file': path, 'date': h.get('date'),
            'percent': round(pct, 2), 'fragments': r.runs,
            'steps': steps, 'width': h.get('width'), 'height': h.get('height'),
            'model': h.get('model'), 'seconds': round(time.time() - t0, 1)}


def cmd_recover(args):
    idx = json.load(open(args.image + '.idx.json'))
    cluster, clean = idx['cluster'], idx['clean']
    base_off = idx.get('data_offset', 0)
    targets = list(enumerate(idx['headers']))
    if args.id is not None:
        targets = [(args.id, idx['headers'][args.id])]
    elif args.ids:
        want = {int(x) for x in args.ids.split(',') if x.strip() != ''}
        targets = [(k, h) for k, h in targets if k in want]
    if args.limit:
        targets = targets[:args.limit]
    os.makedirs(args.outdir, exist_ok=True)
    if not targets:
        print('nothing to recover')
        return

    jobs = args.jobs if args.jobs > 0 else default_jobs()
    jobs = max(1, min(jobs, len(targets)))

    manifest = []

    def record(m):
        manifest.append(m)
        print('%-30s %6.1f%%  %d fragment(s)  %.1fs  %s'
              % (os.path.basename(m['file'])[:-4], m['percent'], len(m['fragments']),
                 m['seconds'], '; '.join(m['steps']) or 'contiguous'), flush=True)
        if args.progress_file:
            tmp = args.progress_file + '.tmp'
            with open(tmp, 'w') as fh:
                json.dump({'stage': 'recover', 'done': len(manifest),
                           'total': len(targets), 'jobs': jobs,
                           'results': sorted(manifest, key=lambda x: x['id'])}, fh)
            os.replace(tmp, args.progress_file)

    tasks = [(k, h, args.outdir) for k, h in targets]
    t0 = time.time()
    if jobs == 1:
        _worker_init(args.image, cluster, clean, args.window, base_off,
                     args.max_frags, args.max_cands, args.budget)
        for t in tasks:
            record(_worker_job(t))
    else:
        print('recovering %d photo(s) across %d processes' % (len(tasks), jobs), flush=True)
        pool = mp.Pool(jobs, initializer=_worker_init,
                       initargs=(args.image, cluster, clean, args.window, base_off,
                                 args.max_frags, args.max_cands, args.budget))
        # The UI stops a job by SIGTERMing this process; take the pool down
        # with us rather than orphaning the workers.  terminate() alone is not
        # enough: raising out of the handler can unwind the main thread while
        # terminate() is still mid-flight, which measurably left workers alive
        # and burning CPU.  Wait briefly, then SIGKILL whatever is still up.
        def _bye(signum, frame):
            try:
                pool.terminate()
            except Exception:
                pass
            time.sleep(0.5)
            for c in mp.active_children():
                try:
                    os.kill(c.pid, signal.SIGKILL)
                except OSError:
                    pass
            os._exit(128 + signum)
        signal.signal(signal.SIGTERM, _bye)
        try:
            for m in pool.imap_unordered(_worker_job, tasks):
                record(m)
            pool.close()
        except BaseException:
            pool.terminate()
            raise
        finally:
            pool.join()
    manifest.sort(key=lambda m: m['id'])
    el = time.time() - t0
    print('recovered %d photo(s) in %.1f s (%d process(es), %.1f s/photo)'
          % (len(manifest), el, jobs, el / max(len(manifest), 1)))
    json.dump(manifest, open(os.path.join(args.outdir, 'manifest.json'), 'w'), indent=1)


def cmd_detect(args):
    boots = geom.from_boot_records(args.image)
    if boots:
        print('Found %d boot record(s):\n' % len(boots))
        for b in boots:
            print('  %-7s cluster %8d B   data region @ %-12d  (%s)'
                  % (b['fs'], b['cluster_size'], b['data_offset'], b['where']))
        print('\nUse:  --cluster %d --data-offset %d'
              % (boots[0]['cluster_size'], boots[0]['data_offset']))
        return
    print('No readable boot record. Inferring from header alignment...')

    def prog(i, n, found):
        print('\r  window %d/%d  %d headers' % (i, n, found), end='', flush=True)

    r = geom.from_alignment(args.image, args.sample_gib, progress=prog)
    print()
    if 'error' in r:
        print('  ' + r['error'])
        return
    print('\n%12s %10s %8s' % ('cluster', 'residue', 'share'))
    for row in r['ladder']:
        mark = '  <-- picked' if row['cluster'] == r['cluster_size'] else ''
        print('%12d %10d %7.2f%s' % (row['cluster'], row['residue'], row['fraction'], mark))
    print('\n%s' % r['confidence'])
    print('Use:  --cluster %d --data-offset %d' % (r['cluster_size'], r['data_offset']))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('index'); a.add_argument('image')
    a.add_argument('--cluster', type=int, default=0)
    a.add_argument('--data-offset', dest='data_offset', type=int, default=None,
                   help='byte offset of the data region (JpegDigger "start" x 512)')
    a.add_argument('--from', dest='date_from'); a.add_argument('--to', dest='date_to')
    a.add_argument('--progress', action='store_true', default=True)
    a.add_argument('--progress-file', dest='progress_file')
    a.set_defaults(func=cmd_index)
    b = sub.add_parser('list'); b.add_argument('image'); b.set_defaults(func=cmd_list)
    g = sub.add_parser('detect', help='find cluster size and data-region offset')
    g.add_argument('image')
    g.add_argument('--sample-gib', type=float, default=4.0)
    g.set_defaults(func=cmd_detect)
    c = sub.add_parser('recover'); c.add_argument('image'); c.add_argument('outdir')
    c.add_argument('--id', type=int); c.add_argument('--limit', type=int)
    c.add_argument('--ids', type=str, help='comma-separated header ids')
    c.add_argument('--progress-file', dest='progress_file')
    c.add_argument('--window', type=int, default=200000)
    c.add_argument('--max-frags', dest='max_frags', type=int, default=MAX_FRAGS,
                   help='max fragments per photo (default %d)' % MAX_FRAGS)
    c.add_argument('--max-cands', dest='max_cands', type=int, default=MAX_CANDS,
                   help='candidates tested per fragment, 0 = unlimited (default %d)' % MAX_CANDS)
    c.add_argument('--budget', type=int, default=TIME_BUDGET,
                   help='seconds per photo, 0 = unlimited (default %d)' % TIME_BUDGET)
    c.add_argument('--jobs', type=int, default=0,
                   help='worker processes (default: one per performance core; 1 = serial)')
    c.set_defaults(func=cmd_recover)
    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
