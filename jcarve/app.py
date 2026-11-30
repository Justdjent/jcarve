"""
jcarve — Streamlit front end for fragmented-JPEG recovery.

Run with:  jcarve-ui            (installed)
           streamlit run jcarve/app.py   (source checkout)

Long jobs run as `python -m jcarve` subprocesses and report progress through a JSON
file, so the scan survives UI reruns and you can close and reopen the browser.
"""
import datetime, io, json, os, re, signal, subprocess, sys, time
from pathlib import Path

import numpy as np
import streamlit as st

# Streamlit runs this file as a script, not as part of the package, so relative
# imports are unavailable.  An installed jcarve imports directly; a source
# checkout needs the repo root -- the package's parent -- on the path.
PKG_PARENT = str(Path(__file__).resolve().parent.parent)
try:
    from jcarve import carve, geom   # carve: default_jobs() only; jobs stay subprocesses
except ImportError:
    sys.path.insert(0, PKG_PARENT)
    from jcarve import carve, geom
from PIL import Image, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True
JOB_LOG = '/tmp/jcarve_%s.log'

st.set_page_config(page_title='jcarve — fragmented JPEG recovery',
                   page_icon='🧩', layout='wide')

# ---------------------------------------------------------------- helpers

def sh(*args):
    return [sys.executable, '-m', 'jcarve', *[str(a) for a in args]]


def job_env():
    """Environment for a job subprocess: lets `-m jcarve` resolve from a
    source checkout as well as from an install."""
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(
        p for p in (PKG_PARENT, env.get('PYTHONPATH')) if p)
    return env


def launch(cmd, key):
    """Start a long job as a subprocess.

    Never give it a PIPE: nothing here drains one, so the child blocks forever
    as soon as the 64 KiB pipe buffer fills.  `index` emits a 61-byte progress
    line per 16 MiB chunk, which fills it after ~1073 lines -- about 17 GiB
    into the image, so this only ever bit on real-sized media.  `recover` would
    hit the same wall after ~700 photos.  Progress comes from the JSON file;
    this log exists only for a post-mortem if a job dies.
    """
    log = open(JOB_LOG % key, 'wb')
    try:
        st.session_state[key] = subprocess.Popen(
            cmd, stdout=log, stderr=subprocess.STDOUT, env=job_env())
    finally:
        log.close()          # the child holds its own dup of the descriptor


def exif_day(s):
    """Calendar date out of an EXIF timestamp, or None if there wasn't one.

    EXIF writes 'YYYY:MM:DD hh:mm:ss' -- colons, not dashes -- which is why the
    substring box needs `2026:05:26` and silently matches nothing for
    `2026-05-26`.  The pickers exist so that trap never comes up.
    """
    try:
        return datetime.date(int(s[:4]), int(s[5:7]), int(s[8:10]))
    except (ValueError, TypeError, IndexError):
        return None


def running(key):
    p = st.session_state.get(key)
    return p is not None and p.poll() is None


def read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return None


def cluster_map(clean, headers, cluster, base_off, cols=900, rows=40):
    """A strip like JpegDigger's entropy map: which clusters hold entropy data.

    Always rendered at a fixed width so the strip stays thin regardless of how
    many clusters the image actually has.
    """
    n = len(clean)
    if n == 0:
        return None
    arr = (np.frombuffer(clean.encode(), dtype=np.uint8) - ord('0')).astype(np.float32)
    if n >= cols:                                   # downsample: local density
        edges = np.linspace(0, n, cols + 1).astype(int)
        dens = np.array([arr[a:b].mean() if b > a else 0.0
                         for a, b in zip(edges[:-1], edges[1:])], np.float32)
    else:                                           # upsample: nearest cluster
        dens = arr[np.minimum((np.arange(cols) * n // cols), n - 1)]
    img = np.zeros((rows, cols, 3), np.uint8)
    img[..., 1] = (dens * 205).astype(np.uint8)[None, :]      # green = entropy data
    img[..., 2] = (dens * 85).astype(np.uint8)[None, :]
    img[:5] = 22                                              # header gutter
    for h in headers:
        c = (h['offset'] - base_off) // cluster
        if 0 <= c < n:
            x = int(c / n * cols)
            img[:5, max(0, x - 1):min(cols, x + 2)] = np.array([255, 170, 40], np.uint8)
    return img


def human(n):
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1024:
            return '%.1f %s' % (n, u)
        n /= 1024
    return '%.1f PB' % n


# ---------------------------------------------------------------- sidebar

st.sidebar.title('🧩 jcarve')
st.sidebar.caption('Reassembles JPEGs that ordinary carvers leave broken.')

image = st.sidebar.text_input('Disk image', value=st.session_state.get('image', ''),
                              placeholder='/Volumes/Backup/disk.img')
st.session_state['image'] = image

for k, v in (('cluster', 131072), ('data_off', 0)):
    st.session_state.setdefault(k, v)

if image and os.path.exists(image):
    st.sidebar.success(human(os.path.getsize(image)))
elif image:
    st.sidebar.error('Not found')

with st.sidebar.expander('Geometry', expanded=True):
    st.caption('Cluster size and where the data region begins. Everything the '
               'carver does is aligned to this grid, so it has to be right.')

    det = st.session_state.get('detect_result')
    ok = bool(image and os.path.exists(image))

    if st.button('Detect', disabled=not ok, use_container_width=True,
                 help='Read the filesystem\'s own parameters from the boot sector'):
        with st.spinner('Reading boot records...'):
            st.session_state['detect_result'] = {'boot': geom.from_boot_records(image)}
        st.rerun()

    det = st.session_state.get('detect_result')
    if det is not None and det.get('boot'):
        st.success('Found %d boot record(s)' % len(det['boot']))
        for i, bt in enumerate(det['boot']):
            st.caption('**%s** · %s clusters · data @ %d  \n_%s_'
                       % (bt['fs'], human(bt['cluster_size']), bt['data_offset'], bt['where']))
            if st.button('Use this', key='usebt%d' % i, use_container_width=True):
                st.session_state['cluster'] = int(bt['cluster_size'])
                st.session_state['data_off'] = int(bt['data_offset'])
                st.rerun()
    elif det is not None:
        st.warning('No readable boot record.')

    if det is not None and not det.get('boot'):
        st.caption('Infer it instead: files start on cluster boundaries, so all '
                   'JPEG headers share one residue modulo the cluster size.')
        gib = st.slider('Sample size (GiB)', 0.5, 32.0, 4.0, 0.5,
                        help='Bigger sample = more headers = more certainty. '
                             'Reads scattered windows, not the whole image.')
        if st.button('Scan for alignment', use_container_width=True):
            bar = st.progress(0.0, text='sampling...')

            def prog(i, n, found):
                bar.progress(i / n, text='window %d/%d · %d headers' % (i, n, found))

            res = geom.from_alignment(image, gib, progress=prog)
            bar.empty()
            st.session_state['align_result'] = res
            if 'cluster_size' in res:
                st.session_state['cluster'] = int(res['cluster_size'])
                st.session_state['data_off'] = int(res['data_offset'])
            st.rerun()

    ar = st.session_state.get('align_result')
    if ar:
        if 'error' in ar:
            st.error(ar['error'])
        else:
            st.success(ar['confidence'])
            with st.expander('Evidence'):
                st.caption('Share of sampled headers agreeing on one residue. '
                           'Divisors of the true cluster size also score 1.00, '
                           'so the answer is the largest size that still does.')
                st.dataframe(
                    [{'cluster': human(r['cluster']), 'residue': r['residue'],
                      'share': r['fraction']} for r in ar['ladder']],
                    hide_index=True, use_container_width=True, height=300)

    st.divider()
    cluster = st.number_input('Cluster size (bytes)', min_value=512, step=512, key='cluster')
    data_off = st.number_input('Data region offset (bytes)', min_value=0, step=512, key='data_off')
    st.caption('JpegDigger shows these as *blocksize* %d and *start* %d, in 512-byte sectors.'
               % (cluster // 512, data_off // 512))

with st.sidebar.expander('Date filter'):
    d_from = st.text_input('From (YYYY-MM-DD)', '')
    d_to = st.text_input('To (YYYY-MM-DD)', '')

idx_path = (image + '.idx.json') if image else ''
idx = read_json(idx_path) if idx_path and os.path.exists(idx_path) else None

tab_scan, tab_photos, tab_recover, tab_method = st.tabs(
    ['① Scan', '② Photos', '③ Recover', 'Method'])

# ---------------------------------------------------------------- scan tab

with tab_scan:
    st.subheader('Index the image')
    st.caption('One sequential pass: catalogues JPEG headers and marks clusters '
               'that plausibly hold compressed image data. Results are cached, so '
               'this runs once.')

    c1, c2 = st.columns([1, 3])
    with c1:
        disabled = not (image and os.path.exists(image)) or running('scan')
        if st.button('Start scan', type='primary', disabled=disabled):
            cmd = sh('index', image, '--cluster', cluster, '--data-offset', data_off,
                     '--progress-file', '/tmp/jcarve_index.json')
            if d_from:
                cmd += ['--from', d_from]
            if d_to:
                cmd += ['--to', d_to]
            try:
                os.remove('/tmp/jcarve_index.json')
            except OSError:
                pass
            launch(cmd, 'scan')
            st.rerun()
        if running('scan') and st.button('Cancel'):
            st.session_state['scan'].terminate()
            st.rerun()

    prog = read_json('/tmp/jcarve_index.json')
    if prog:
        pct = prog.get('pct', 0)
        st.progress(min(pct / 100, 1.0),
                    text='%.1f%% · %.1f of %.1f GiB' % (pct, prog.get('gib', 0), prog.get('total_gib', 0)))
        m = st.columns(4)
        m[0].metric('Read rate', '%.0f MiB/s' % prog.get('rate', 0))
        m[1].metric('ETA', '%.0f min' % prog.get('eta_min', 0))
        m[2].metric('Elapsed', '%.0f min' % (prog.get('elapsed', 0) / 60))
        m[3].metric('JPEG headers', '%d' % prog.get('headers', 0))

    if idx:
        st.divider()
        st.markdown('**Cluster map** — green is data that could be part of a JPEG; '
                    'amber ticks along the top are file headers.')
        img = cluster_map(idx['clean'], idx['headers'], idx['cluster'],
                          idx.get('data_offset', 0))
        if img is not None:
            st.image(img, use_container_width=True)
        st.caption('%d headers indexed · %s clusters · data region @ %d'
                   % (len(idx['headers']), human(idx['cluster']), idx.get('data_offset', 0)))

    if running('scan'):
        time.sleep(1.5)
        st.rerun()

# ---------------------------------------------------------------- photos tab

with tab_photos:
    if not idx:
        st.info('Run a scan first.')
    else:
        rows = []
        for i, h in enumerate(idx['headers']):
            rows.append({
                'id': i,
                'date': h.get('date', ''),
                'model': h.get('model', ''),
                'pixels': '%d×%d' % (h.get('width', 0), h.get('height', 0)),
                'megapixels': round(h.get('width', 0) * h.get('height', 0) / 1e6, 1),
                'declared size': h.get('total_size') or 0,
                'offset': h['offset'],
            })
        st.subheader('%d JPEG headers found' % len(rows))
        span = sorted(d for d in (exif_day(r['date']) for r in rows) if d)

        c1, c2, c3, c4 = st.columns([2, 1.5, 1.5, 2])
        min_mp = c1.slider('Minimum megapixels', 0.0, 60.0, 0.0, 0.5,
                           help='Filters out thumbnails and video-derived previews.')
        # Both bounds are inclusive and either may be left empty, so From alone
        # means "this day onwards".  Unlike the sidebar's scan-time filter these
        # only narrow the view -- the index keeps every header.
        lo = c2.date_input('From', value=None, format='YYYY-MM-DD',
                           min_value=span[0], max_value=span[-1],
                           help='Inclusive. Leave empty for no lower bound.') if span else None
        hi = c3.date_input('To', value=None, format='YYYY-MM-DD',
                           min_value=span[0], max_value=span[-1],
                           help='Inclusive. Leave empty for no upper bound.') if span else None
        q = c4.text_input('Filter by date or model contains', '',
                          help="Substring match. Dates are EXIF-formatted, so "
                               "`2026:05:26` -- use the pickers for ranges.")

        view, undated = [], 0
        for r in rows:
            if r['megapixels'] < min_mp:
                continue
            if q and q.lower() not in (r['date'] + r['model']).lower():
                continue
            if lo or hi:
                d = exif_day(r['date'])
                if d is None:          # can't be placed in time; don't guess
                    undated += 1
                    continue
                if (lo and d < lo) or (hi and d > hi):
                    continue
            view.append(r)

        if lo and hi and lo > hi:
            st.warning('From is after To — nothing can match.')

        note = '%d shown' % len(view)
        if undated:
            note += ' · %d hidden for carrying no EXIF date' % undated
        if span:
            note += ' · index spans %s to %s' % (span[0], span[-1])
        st.caption(note)
        st.dataframe(view, use_container_width=True, hide_index=True,
                     height=min(460, 45 + 35 * max(len(view), 1)))
        st.session_state['visible_ids'] = [r['id'] for r in view]

# ---------------------------------------------------------------- recover tab

with tab_recover:
    if not idx:
        st.info('Run a scan first.')
    else:
        st.subheader('Reassemble')
        outdir = st.text_input('Output folder', value=os.path.join(
            os.path.dirname(image) or '.', 'recovered'))
        ids = st.session_state.get('visible_ids', list(range(len(idx['headers']))))
        c1, c2, c3, c4 = st.columns([1, 1, 1, 2])
        limit = c1.number_input('Max photos', 1, 100000, min(len(ids), 25))
        window = c2.number_input('Search window (clusters)', 1000, 4000000, 200000,
                                 help='How far past a fragment to look for its continuation.')
        jobs = c3.number_input('Parallel jobs', 1, 64, carve.default_jobs(),
                               help='Photos are independent, so each runs in its own '
                                    'process. Defaults to one per performance core.')
        with c4:
            st.write('')
            st.write('')
            if st.button('Recover %d photo(s)' % min(limit, len(ids)),
                         type='primary', disabled=running('rec')):
                try:
                    os.remove('/tmp/jcarve_rec.json')
                except OSError:
                    pass
                launch(sh('recover', image, outdir,
                          '--ids', ','.join(str(i) for i in ids[:int(limit)]),
                          '--window', window, '--jobs', jobs,
                          '--progress-file', '/tmp/jcarve_rec.json'), 'rec')
                st.rerun()

        rp = read_json('/tmp/jcarve_rec.json')
        if rp:
            done, total = rp.get('done', 0), rp.get('total', 1)
            nj = rp.get('jobs')
            st.progress(done / max(total, 1),
                        text='%d of %d%s' % (done, total,
                                             ' · %d processes' % nj if nj and nj > 1 else ''))
            res = rp.get('results', [])
            if res:
                full = [r for r in res if r['percent'] >= 99.5]
                frag = [r for r in res if len(r['fragments']) > 1]
                m = st.columns(3)
                m[0].metric('Complete', '%d / %d' % (len(full), len(res)))
                m[1].metric('Needed reassembly', '%d' % len(frag))
                m[2].metric('Mean completeness', '%.1f%%' % (sum(r['percent'] for r in res) / len(res)))

                st.divider()
                cols = st.columns(4)
                for n, r in enumerate(reversed(res[-24:])):
                    with cols[n % 4]:
                        try:
                            im = Image.open(r['file'])
                            im.thumbnail((400, 400))
                            st.image(im, use_container_width=True)
                        except Exception as e:
                            st.warning('no preview')
                        badge = '✅' if r['percent'] >= 99.5 else '⚠️'
                        st.caption('%s **%.1f%%** · %d fragment(s)  \n`%s`'
                                   % (badge, r['percent'], len(r['fragments']),
                                      os.path.basename(r['file'])))
                        if r['steps']:
                            with st.expander('detail'):
                                for s in r['steps']:
                                    st.code(s, language=None)
                mpath = os.path.join(outdir, 'manifest.json')
                if os.path.exists(mpath):
                    st.download_button('Download manifest.json', open(mpath, 'rb').read(),
                                       file_name='manifest.json', mime='application/json')
        if running('rec'):
            time.sleep(1.5)
            st.rerun()

# ---------------------------------------------------------------- method tab

with tab_method:
    st.subheader('How it decides')
    st.markdown("""
A carver finds `FFD8FF` and reads forward, assuming the file occupies one
unbroken run of clusters. When the filesystem scattered it, everything after
the first fragment belongs to other files — you get a correct top slice and
grey below.

The compressed part of a JPEG is one continuous bitstream, so candidate
clusters can be tested. Two filters, cheap first:

**1 · Bitstream validation** — walk the Huffman codes with no IDCT or colour
conversion. Reject on an invalid code, or on *quantisation-array overflow*
(a block holds exactly 64 coefficients; a symbol implying more is proof of
corruption). This is the DFRWS 2024 method.

**2 · Seam continuity** — the decisive test. Decode the candidate's MCUs and
correlate their DC coefficients against the MCUs *vertically above* them,
which came from known-good data. Only the genuine continuation lines up.

Why the second test is load-bearing: of 300 random wrong continuations on a
real Sony carve, **72% passed bitstream validation**, because the other photos
on the card were written by the same encoder with byte-identical Huffman
tables. Their data is genuinely legal under our decoder. Content is the only
thing that separates them.
""")
    st.code("""true continuations : min 0.964   mean 0.983
wrong candidates   : max 0.725   mean 0.148   ->  threshold 0.85""", language=None)
    st.caption('Verified end-to-end on a synthetic disk with a JPEG split into '
               'three fragments: recovered byte-identical, SHA-256 matching.')
