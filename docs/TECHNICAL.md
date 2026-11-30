# jcarve — technical details

The [README](../README.md) covers installing and running jcarve. This page is the
reference: every command and option, and how the reassembly works and performs.

**Using it**
- [Commands](#commands)
- [Browser interface](#browser-interface)
- [Restoring dates](#restoring-dates)
- [Search limits](#search-limits)

**How it works**
- [Why ordinary carving fails](#why-ordinary-carving-fails)
- [The reassembly test](#the-reassembly-test)
- [Geometry detection](#geometry-detection)
- [Performance](#performance)
- [Comparison with published methods](#comparison-with-published-methods)
- [Development](#development)

## Commands

    jcarve detect  disk.img
    jcarve index   disk.img [--from 2026-05-20] [--to 2026-05-28]
    jcarve list    disk.img
    jcarve recover disk.img outdir [--id N | --ids A,B,C] [--limit N] [--jobs N]

`python -m jcarve` is the same command, for a source checkout.

`index` makes one sequential pass, cataloguing JPEG headers (EXIF date, camera
model, dimensions, and the MPF-declared original file size where present) and
marking clusters that plausibly hold entropy data. Results cache to
`disk.img.idx.json`, so `recover` never re-reads the whole image.

`recover` grows each photo fragment by fragment until every MCU decodes,
writing a `manifest.json` recording which offsets were used and each seam score.
Photos are independent, so it runs one worker process per photo, defaulting to
one per performance core; `--jobs 1` forces the serial path.

## Browser interface

    pip install "jcarve[ui]"
    jcarve-ui

Four tabs: **Scan** (index the image, with a live cluster map), **Photos**
(browse what was found, filter by megapixels or date — useful for separating
full-size frames from thumbnails and video previews), **Recover** (reassemble,
with thumbnails and per-photo seam scores), **Method**.

The Photos filters narrow the table and, through it, decide what Recover runs —
there is no row-level selection. Three controls, all applied to the loaded
index:

| control | use |
|---|---|
| Minimum megapixels | The first cut. A card's headers are strongly bimodal — on the reference media 5,114 at 32.7 MP against 9,273 thumbnails and video previews at 1.7 and 0.9 MP — so a threshold of 20 discards two thirds of the list without touching a real frame. |
| From / To | Inclusive date range, either bound optional. Headers whose EXIF carried no timestamp cannot be placed in time, so a bound hides them; the caption says how many. |
| date-or-model substring | Case-insensitive match against date and model joined. Dates are **EXIF-formatted** — `2026:05:26`, colons — so `2026-05-26` matches nothing. Use it for the camera model, or for prefix cuts finer than a day (`2026:05:26 13`); the pickers are the right tool for ranges. |

The sidebar's **Date filter** is a different thing, and applies only when you
press *Start scan*: it bakes the range into the index and drops every dateless
header permanently. Prefer the Photos pickers unless you actually want a
smaller index.

Long jobs run as subprocesses reporting through a progress file, so the scan
survives browser reloads and you can close the tab and come back.

## Restoring dates

Carved files carry the time the carver finished, not the time the photo was
taken, so the output will not sort by date. `jcarve-redate` rewrites the filesystem
timestamps from each file's own EXIF:

    jcarve-redate recovered/ dated/        # copy, then stamp the copies
    jcarve-redate recovered/ --in-place    # stamp them where they are
    jcarve-redate recovered/ dated/ --dry-run

Pixels are never touched — copies are byte-identical, only the timestamps
differ.

Two things that were measured rather than assumed:

- **EXIF times are read as local wall clock, not with the file's own offset.**
  These files all declare `OffsetTime +01:00`, but a camera's offset is set once
  by hand and does not track DST; the recovered set spans Feb 2025 to Sep 2026,
  so honouring it would shift roughly half of them by an hour. Reading the
  string as local time makes Finder show exactly what the EXIF says.
  `--use-exif-offset` opts into the other behaviour.
- **`os.utime` does not set the creation date on exFAT.** On APFS the kernel
  lowers birthtime to match an older mtime, which makes utime look sufficient.
  On exFAT it does not — measured: mtime moved, created did not. `SetFile` is
  the usual workaround and fails closed here (exit 69, unaccepted Xcode
  licence), so creation time is set through `setattrlist(2)` via ctypes, which
  is what SetFile calls anyway.

## Search limits

Three guards bound a photo that cannot be finished, each reporting which one
fired so a truncated result says how to fix it. Figures below are from one full
run on real media: 2,624 full-size photos, 1,437 fragment continuations found.

| flag | default | measured |
|---|---|---|
| `--max-cands` | 5000 | Candidates tested per fragment. The gap to the next fragment was median 2 clusters, p99 15,496, max 41,210. Only ~29% of clusters are candidates, so 5000 reaches ~17,400 clusters (2.3 GB at 128 KiB) — about **p99**: 11 of the 1,437 real continuations lay beyond it. Of the 122 photos left incomplete, 100 stopped here. Covering the worst case seen needs ~12,000, at roughly 2.4x the time spent on each photo that cannot be finished. **This is the load-bearing one.** |
| `--max-frags` | 64 | A 17 MB photo spans ~130 clusters. The most fragments seen was 41, and 31 in a photo that completed; the cap never fired. |
| `--budget` | 3600 s | Per photo. p99 of completed photos was 2,146 s, but heavily fragmented ones run longer: 22 incomplete photos stopped here, at a median of 9 fragments. It is checked between fragments, not mid-search, so a photo can overrun it — the slowest *completed* photo took 4,565 s. |

Partial work is always kept and written out; the budget never discards what it
has already reassembled.

## Why ordinary carving fails

A carver finds `FFD8FF`, then reads forward until it guesses the file ended.
If the filesystem scattered the file, everything after the first fragment is
some other file's data. You get a valid JPEG header, a correct top slice of
the image, and grey below.

## The reassembly test

The compressed part of a JPEG is one continuous bitstream: every block depends
on the bits before it. That gives a lock-and-key test for candidate clusters.

Two filters, cheap first:

1. **Huffman validity** — walk the bitstream, no IDCT or colour conversion,
   and check every code is legal. Rejects most garbage in milliseconds.
   Necessary but *not* sufficient: dense code tables mean unrelated data
   often decodes legally for hundreds of MCUs (all-zero clusters decode
   forever).

2. **Seam continuity** — the real test. Decode the candidate's MCUs and
   correlate their DC coefficients against the MCUs *vertically above* them,
   which came from known-good data. Only the genuine continuation lines up,
   because only it continues the actual picture.

Measured separation over nine cut points on a real Sony ILCE-7CM2 file:

    true continuations : min 0.964   mean 0.983
    wrong candidates   : max 0.725   mean 0.148   -> threshold 0.85

Fragment boundaries are always cluster-aligned, so candidates are only tested
at cluster offsets. The last cluster of a file is partial, so an unaligned
remainder is kept when it completes the image.

## Geometry detection

Everything the carver does is aligned to the cluster grid, so cluster size and
the data-region offset have to be right. You do not need to know them.

**Detect** reads the filesystem's own parameters. A whole-drive image has a
partition table at sector 0 and the boot record further in, so it parses
MBR/GPT first, then the volume boot record of each partition (exFAT, FAT16/32,
NTFS). This is exact and survives a quick format — the same source JpegDigger
uses ("JpegDigger can read these values from the drive itself, the boot
sector's BPB section").

**Scan for alignment** is the fallback when no boot record survives, equivalent
to JpegDigger's "Help me determine values". Files begin on cluster boundaries,
so every JPEG header shares one residue modulo the cluster size. It samples
scattered windows of the image, collects header offsets, and reports the
*largest* cluster size for which one residue accounts for nearly all of them —
largest, because every divisor of the true size scores equally well:

    cluster    residue   share
      32768       5120    1.00
      65536      37888    1.00   <-- picked
     131072      37888    0.50
     262144      37888    0.25

Only `data_offset mod cluster` affects the grid, so this recovers everything
the carver needs even though it never sees the real data region address.

    jcarve detect disk.img [--sample-gib 8]

Geometry maps directly onto JpegDigger's fields: its *blocksize* and *start*
are in 512-byte sectors, so multiply by 512. For a drive reporting
`blocksize: 256, start: 176640`, enter 131072 and 90439680.

## Performance

Measured on an Apple M1 Max (Python 3.10) against a synthetic disk built at the
real camera's geometry — 7008×4672, 4:2:2, 255,792 MCUs, 18.3 MB, split into
three fragments. The recovered file was byte-identical, so these are end-to-end
timings of a correct run, not of a truncated one.

### index

One sequential pass: 1.16 GB in 2.84 s, a **408 MiB/s** CPU ceiling, identical
on cold and page-cached runs. Any drive slower than that is the bottleneck:

| media | sequential read | 495 GB pass |
|---|---|---|
| USB 2.0 HDD | ~40 MB/s | ~206 min |
| USB 3 2.5" HDD | ~100 MB/s | ~82 min |
| USB 3 3.5" HDD | ~160 MB/s | ~52 min |
| SATA SSD | ~500 MB/s | ~19 min (CPU-limited) |

### recover

**230 s per full-size photo** at three fragments, 99% CPU. Attributed by
`validate` call site:

| call site | calls | secs | share |
|---|---|---|---|
| `decoded_mcus` | 4 | 81.6 | 36.3% |
| `seam_state` | 4 | 57.3 | 25.5% |
| `append_run` | 2 | 46.7 | 20.8% |
| `score` — candidate testing | 280 | 30.0 | 13.3% |

1,971,358 MCUs were decoded to build a 255,792-MCU image: **7.7× redundancy**.
`complete()` re-decodes the body from MCU 0 on every iteration of the fragment
loop, so a photo's cost grows quadratically in its fragment count:

| fragments | recover time |
|---|---|
| 1 | ~98 s |
| 3 | 230 s (measured) |
| 10 | ~9 min |
| 24 | ~20 min |

Underlying rates, on the real Sony carve: `validate` 0.6 MB/s (10.4 kMCU/s) —
the bottleneck; `destuff` 378 MB/s; `scan_end` 13.8 MB/s of bytes examined.

One candidate costs **107 ms** at this geometry, dominated by the fixed
`mcux × PROBE_ROWS` probe (1,314 MCUs here) rather than by re-`destuff`ing the
body — `score()` stays essentially flat, 152 → 167 ms, as the body grows from
0.8 to 6.0 MB. All the growth with body size sits in the three full-decode
sites, at roughly 3.2 s per MB.

Per-candidate cost tracks the MCU row width and the bits per MCU, so it is
geometry-specific: the 3200×2400 4:4:4 test image decodes at 25 kMCU/s and
costs 35 ms per candidate, while 4:2:2 Sony frames decode at 10.4 kMCU/s and
cost 107 ms. Benchmark against the real geometry, not against `mktest.py`.

These ran from local SSD and page cache, where `read_at` was free: 0.03 s for
202 MB. Each candidate reads 640 KiB (`PROBE_ROWS + 2` clusters), so on a USB
HDD every candidate additionally costs a seek, plausibly the same order as the
107 ms of CPU. Not yet measured against the real drive.

### Parallelism

Photos are independent, so `recover` fans out one process per photo. Measured
over 12 identical photos on an M1 Max (8 performance + 2 efficiency cores):

| `--jobs` | wall | speedup |
|---|---|---|
| 1 | 165.8 s | 1.00× |
| 2 | 84.2 s | 1.97× |
| 4 | 42.4 s | 3.91× |
| 8 | 29.8 s | **5.56×** |
| 10 | 32.6 s | 5.09× |

Near-linear to four workers, then it flattens. Note that 10 is *slower* than 8:
a photo scheduled onto an efficiency core becomes the straggler that sets total
wall time. That holds at larger batches too — at 24 photos, 8 workers beat 10
(43.7 s vs 45.2 s) — so the default is the performance-core count rather than
`os.cpu_count()`.

At 230 s per full-size photo, 1,000 photos is ~64 h serially and ~11.5 h at the
measured 5.56× — the parallel speedup applies to the whole job, since the work
is embarrassingly parallel.

### What is still on the table

- **The redundant re-decoding is the remaining target, not the candidate
  search.** 83% of single-process runtime re-decodes data already decoded;
  candidate testing is 13%. Parallelism divides that cost across cores but does
  not remove it. The resumable snapshot that `score()` already relies on is the
  mechanism for fixing it, and it would compound with the speedup above.

## Comparison with published methods

| | Published work | jcarve |
|---|---|---|
| Fragmentation-point detection | Huffman lookup error + **quantisation-array overflow** (DFRWS 2024, "Problem solved") — 99.997% within 4 kB | Both implemented. Overflow accounts for 100% of bitstream rejections here, consistent with that paper's finding that overflow fires first in ~73% of cases |
| Baseline range limits | DC category ≤ 11, AC size ≤ 10 (T.81 F.1/F.2) | Implemented, though unreachable in practice — camera Huffman tables define no out-of-range symbols |
| Choosing among survivors | "abrupt pixel intensity change in the most recently merged regions" (Sencar & Memon, DFRWS 2009) — an *anomaly* test | **Seam correlation**: DC of candidate MCUs vs the MCUs vertically above them, which came from known-good data. A *positive match* test rather than anomaly detection |
| Candidate prioritisation | Huffman bit-pattern frequency bias (DFRWS 2009) ranks clusters before expensive decoding | Only a cheap illegal-marker prefilter, then sequential order. Still the clearest gap against published work, but candidate testing measures at **13% of runtime** (see Performance), so ranking it buys less than removing the redundant re-decodes |
| Search strategy | Sequential hypothesis testing (Pal, Sencar & Memon, DFRWS 2008); exhaustive combination search (Klennet Carver) | Greedy forward search with an early accept at seam > 0.97 |
| Block size | Cluster-aligned scanning | Cluster-aligned, **relative to the data region**, not to byte 0 |

### Why bitstream validation alone is not enough

The DFRWS 2024 method detects where a file's data *stops being valid*. That is a
different problem from deciding *which* candidate continues the file, and in
camera-card recovery the distinction matters enormously.

Measured on the real Sony carve: of 300 random wrong continuations, only 28%
were rejected by bitstream validation. The other 72% decoded happily for 1500+
MCUs. The reason is verifiable — the foreign JPEG spliced into the carve has
**byte-identical DHT segments** to the target file. Same camera, same encoder,
same Huffman tables, so its entropy data is genuinely legal under our decoder.

Bitstream validation is structurally blind to same-encoder data. That is the
common case when recovering photos from one camera's card, and it is why the
content-based seam test is load-bearing rather than a refinement.

### Limits

- Baseline JPEG only. Progressive (SOF2) is rejected loudly rather than
  silently mis-parsed.
- exFAT cluster geometry is read from the boot sector; use `--cluster`
  otherwise.
- `index` is I/O-bound — one pass at your drive's sequential read speed; the
  CPU ceiling is 408 MiB/s. `recover` works from the cached index.

## Development

    git clone https://github.com/Justdjent/jcarve && cd jcarve
    pip install -e ".[ui]"

`mktest.py` builds a synthetic disk with a JPEG deliberately split into three
fragments, separated by other photos and random junk:

    python mktest.py
    jcarve index   test/disk.img --cluster 131072 --data-offset 0
    jcarve recover test/disk.img test/out --id 0

Result: all three fragments located (seam 0.999, 0.998) and the recovered file
is **byte-identical** to the original, 100% of pixels matching. Re-run it after
any change to the decoder: "it decodes without error" is not the same as "it is
correct".
