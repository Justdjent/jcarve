#!/usr/bin/env python3
"""
jcarve-redate — stamp recovered JPEGs with the date they were taken.

Carving writes files whenever the carver happened to finish, so every recovered
photo carries a modification time from the recovery run rather than from the
shutter.  That makes the output useless to sort by date, which is usually the
first thing you want to do with a few thousand recovered pictures.

This reads each file's own EXIF and rewrites the filesystem timestamps to match.
The pixels are never touched -- given a DST folder the bytes are copied
verbatim and only the timestamps differ; with --in-place nothing but the
timestamps changes.

    jcarve-redate SRC DST                  # copy, then stamp the copies
    jcarve-redate SRC --in-place           # stamp where they already are
    jcarve-redate SRC DST --dry-run        # report, change nothing

Which timestamp, and why local time
-----------------------------------
EXIF DateTimeOriginal is the shutter time as the camera's own clock read it:
'2026:08:06 20:18:01', with no timezone attached.  These files also carry
OffsetTime (+01:00 on every one of the 2,624 recovered here), but a camera's
offset field is set once by hand and then goes stale -- it does not follow DST,
and these photos span February 2025 to September 2026, so honouring it would
shift roughly half of them by an hour.

So by default the EXIF string is read as *local wall-clock time*, which makes
Finder display exactly the time written in the file.  That is what every photo
tool does, and it is the only reading that survives a stale offset field.  Pass
--use-exif-offset to trust the offset instead.
"""
import argparse, ctypes, ctypes.util, os, re, shutil, sys, time
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True      # recovered files are often partial

EXIF_DT   = 36867          # DateTimeOriginal  -- when the shutter fired
EXIF_DTD  = 36868          # DateTimeDigitized -- fallback
EXIF_IFD  = 0x8769         # the Exif sub-IFD holding both of the above
TIFF_DT   = 306            # DateTime, in IFD0 -- last fallback inside the file
EXIF_OFF  = 36880          # OffsetTimeOriginal
EXIF_OFFD = 36881          # OffsetTime

# carve.py names its output img<id>_YYYYMMDD_HHMMSS.jpg, which is a usable
# last resort for a file whose EXIF block did not survive.
NAME_RE = re.compile(r'(\d{8})_(\d{6})')


def parse_exif_dt(s):
    """EXIF 'YYYY:MM:DD hh:mm:ss' -> naive datetime, or None."""
    try:
        return datetime.strptime(str(s).strip()[:19], '%Y:%m:%d %H:%M:%S')
    except (ValueError, TypeError):
        return None


def parse_offset(s):
    """EXIF '+01:00' -> timedelta, or None."""
    m = re.fullmatch(r'([+-])(\d{2}):(\d{2})', str(s).strip()) if s else None
    if not m:
        return None
    d = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
    return -d if m.group(1) == '-' else d


def shot_time(path):
    """(naive datetime, utc offset or None, where it came from).

    Tries the three EXIF dates in order of authority, then the filename.
    """
    try:
        ex = Image.open(path).getexif()
        ifd = ex.get_ifd(EXIF_IFD)
    except Exception:
        ex, ifd = {}, {}
    for tag, src, table in ((EXIF_DT, 'DateTimeOriginal', ifd),
                            (EXIF_DTD, 'DateTimeDigitized', ifd),
                            (TIFF_DT, 'DateTime', ex)):
        dt = parse_exif_dt(table.get(tag))
        if dt:
            off = parse_offset(ifd.get(EXIF_OFF) or ifd.get(EXIF_OFFD))
            return dt, off, src
    m = NAME_RE.search(os.path.basename(path))
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S'), None, 'filename'
        except ValueError:
            pass
    return None, None, None


def epoch(dt, off, use_offset):
    """Seconds since the epoch for a shutter time.

    Naive-local by default: .timestamp() on a naive datetime applies the host's
    full timezone history, DST included, so the file reads back in Finder as the
    exact string in the EXIF.
    """
    if use_offset and off is not None:
        return dt.replace(tzinfo=timezone(off)).timestamp()
    return dt.timestamp()


# ---- Finder's "Date Created" (birth time) -------------------------------
#
# os.utime only reaches mtime and atime.  On APFS the kernel *also* drops
# birthtime to match when the new mtime is older, which makes it look as though
# utime handles creation dates -- but on exFAT, which is what this card and the
# external drive are formatted as, it does not: measured, mtime moved to the
# shutter time while created stayed on the copy time.
#
# SetFile is the usual answer and is the wrong one here: it ships with Xcode and
# refuses to run until someone accepts the licence (exit 69), silently leaving
# every creation date wrong.  setattrlist(2) is what SetFile calls anyway, so
# call it directly and depend on nothing.

ATTR_BIT_MAP_COUNT = 5
ATTR_CMN_CRTIME    = 0x00000200


class _attrlist(ctypes.Structure):
    _fields_ = [('bitmapcount', ctypes.c_ushort), ('reserved', ctypes.c_ushort),
                ('commonattr', ctypes.c_uint32), ('volattr', ctypes.c_uint32),
                ('dirattr', ctypes.c_uint32), ('fileattr', ctypes.c_uint32),
                ('forkattr', ctypes.c_uint32)]


class _timespec(ctypes.Structure):
    _fields_ = [('tv_sec', ctypes.c_int64), ('tv_nsec', ctypes.c_int64)]


_libc = None
if sys.platform == 'darwin':
    try:
        _libc = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)
        _libc.setattrlist.argtypes = [ctypes.c_char_p, ctypes.c_void_p,
                                      ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.c_uint32]
    except Exception:
        _libc = None


def set_creation(path, ts):
    """Set the file's birth time.  True on success."""
    if _libc is None:
        return False
    al = _attrlist(ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_CRTIME, 0, 0, 0, 0)
    buf = _timespec(int(ts), int(round((ts % 1) * 1e9)))
    return _libc.setattrlist(os.fsencode(path), ctypes.byref(al),
                             ctypes.byref(buf), ctypes.sizeof(buf), 0) == 0


def main():
    ap = argparse.ArgumentParser(
        prog='jcarve-redate',
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src', help='folder of recovered JPEGs')
    ap.add_argument('dst', nargs='?', help='destination folder (omit with --in-place)')
    ap.add_argument('--in-place', action='store_true',
                    help='stamp the originals instead of copying')
    ap.add_argument('--dry-run', action='store_true', help='report only')
    ap.add_argument('--use-exif-offset', action='store_true',
                    help="trust the file's OffsetTime instead of reading the "
                         "EXIF time as local wall clock")
    ap.add_argument('--no-creation', action='store_true',
                    help='set only modified/accessed, not Finder creation date')
    args = ap.parse_args()

    if args.in_place == bool(args.dst):
        sys.exit('give a destination folder, or --in-place, but not both')

    files = sorted(f for f in os.listdir(args.src) if f.lower().endswith('.jpg'))
    if not files:
        sys.exit('no .jpg files in %s' % args.src)

    creation = not args.no_creation and _libc is not None
    if not args.in_place and not args.dry_run:
        os.makedirs(args.dst, exist_ok=True)

    print('%d file(s) from %s' % (len(files), args.src))
    print('mode        : %s' % ('in place' if args.in_place
                                else 'copy -> %s' % args.dst))
    print('time basis  : %s' % ('EXIF UTC offset' if args.use_exif_offset
                                else 'EXIF read as local wall clock'))
    print('creation date: %s\n' % ('yes (setattrlist)' if creation else 'no'))

    ok = skipped = failed = nocrt = 0
    sources = {}
    t0 = time.time()
    for n, name in enumerate(files, 1):
        sp = os.path.join(args.src, name)
        dt, off, src = shot_time(sp)
        if dt is None:
            print('  no date, left alone: %s' % name)
            skipped += 1
            continue
        sources[src] = sources.get(src, 0) + 1
        ts = epoch(dt, off, args.use_exif_offset)
        tp = sp if args.in_place else os.path.join(args.dst, name)
        if args.dry_run:
            ok += 1
        else:
            try:
                if not args.in_place:
                    shutil.copy2(sp, tp)
                os.utime(tp, (ts, ts))
                if creation and not set_creation(tp, ts):
                    nocrt += 1
                ok += 1
            except Exception as e:
                print('  FAILED %s: %s' % (name, e))
                failed += 1
        if n % 100 == 0 or n == len(files):
            el = time.time() - t0
            print('  %d/%d  %.0f%%  %.0f s elapsed, ~%.0f s left'
                  % (n, len(files), 100 * n / len(files), el,
                     el / n * (len(files) - n)), flush=True)

    print('\nstamped %d · skipped %d · failed %d · %.1f min'
          % (ok, skipped, failed, (time.time() - t0) / 60))
    print('date came from: %s' % ', '.join('%s %d' % (k, v) for k, v in sources.items()))
    if nocrt:
        print('creation date could not be set on %d file(s)' % nocrt)
    if args.dry_run:
        print('(dry run — nothing was written)')


if __name__ == '__main__':
    main()
