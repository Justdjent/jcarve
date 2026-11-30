"""
Disk geometry detection: cluster size and data-region offset.

Three strategies, best first:

1. BPB  -- read the filesystem's own parameters from the volume boot record
          (exFAT, FAT16/32, NTFS). Exact, and survives a quick format.
2. MBR/GPT -- a whole-drive image has a partition table at sector 0 and the
          boot record further in, so find the partitions first, then do (1).
3. Alignment -- if no boot record survives, infer it statistically: files
          start at cluster boundaries, so sample the image for JPEG headers
          and find the largest cluster size for which a single residue
          accounts for nearly all of them.

Strategy 3 recovers `data_offset mod cluster`, which is all the carver needs:
the cluster grid depends only on that residue, not on the absolute address of
the data region.
"""
import os, struct
from collections import Counter

SECTOR = 512
SOI_APPS = (0xE0, 0xE1, 0xE2, 0xDB, 0xEE, 0xFE)


# ------------------------------------------------------------------ boot records

def _vbr(buf, part_lba=0):
    """Interpret a volume boot record. Returns a dict or None."""
    if len(buf) < 512:
        return None

    if buf[3:11] == b'EXFAT   ':
        bps = 1 << buf[108]
        spc = 1 << buf[109]
        heap = struct.unpack('<I', buf[88:92])[0]          # sectors, from VBR
        return {'fs': 'exFAT', 'cluster_size': bps * spc,
                'data_offset': (part_lba + heap) * bps,
                'sector_size': bps, 'confidence': 'boot sector (BPB)'}

    if buf[3:7] in (b'MSDO', b'MSWI', b'FRDO', b'mkfs') or buf[54:59] == b'FAT16' \
       or buf[82:87] == b'FAT32' or buf[54:57] == b'FAT':
        try:
            bps = struct.unpack('<H', buf[11:13])[0]
            spc = buf[13]
            resv = struct.unpack('<H', buf[14:16])[0]
            nfat = buf[16]
            rootent = struct.unpack('<H', buf[17:19])[0]
            fsz16 = struct.unpack('<H', buf[22:24])[0]
            fsz32 = struct.unpack('<I', buf[36:40])[0]
            fsz = fsz16 or fsz32
            if not (bps in (512, 1024, 2048, 4096) and spc and fsz):
                return None
            rootsec = (rootent * 32 + bps - 1) // bps
            first_data = resv + nfat * fsz + rootsec
            return {'fs': 'FAT32' if fsz32 else 'FAT16',
                    'cluster_size': bps * spc,
                    'data_offset': (part_lba + first_data) * bps,
                    'sector_size': bps, 'confidence': 'boot sector (BPB)'}
        except Exception:
            return None

    if buf[3:11] == b'NTFS    ':
        bps = struct.unpack('<H', buf[11:13])[0]
        raw = buf[13]
        spc = raw if raw < 0x80 else 1 << (256 - raw)
        if bps not in (512, 1024, 2048, 4096):
            return None
        # NTFS cluster 0 is the first sector of the volume
        return {'fs': 'NTFS', 'cluster_size': bps * spc,
                'data_offset': part_lba * bps,
                'sector_size': bps, 'confidence': 'boot sector (BPB)'}
    return None


def _partitions(fh):
    """Yield partition start LBAs from an MBR or GPT."""
    fh.seek(0)
    mbr = fh.read(SECTOR)
    out = []
    if len(mbr) >= 512 and mbr[510:512] == b'\x55\xaa':
        gpt = False
        for i in range(4):
            e = mbr[446 + i * 16: 462 + i * 16]
            ptype = e[4]
            lba = struct.unpack('<I', e[8:12])[0]
            if ptype == 0xEE:
                gpt = True
            elif ptype and lba:
                out.append(lba)
        if gpt:
            fh.seek(SECTOR)
            hdr = fh.read(SECTOR)
            if hdr[:8] == b'EFI PART':
                ent_lba = struct.unpack('<Q', hdr[72:80])[0]
                n = struct.unpack('<I', hdr[80:84])[0]
                sz = struct.unpack('<I', hdr[84:88])[0]
                fh.seek(ent_lba * SECTOR)
                blob = fh.read(min(n, 128) * sz)
                for i in range(min(n, 128)):
                    e = blob[i * sz:(i + 1) * sz]
                    if len(e) < 56 or e[:16] == b'\x00' * 16:
                        continue
                    out.append(struct.unpack('<Q', e[32:40])[0])
    return out


def from_boot_records(path):
    """Strategy 1+2. Returns a list of candidate geometries."""
    found = []
    with open(path, 'rb') as fh:
        fh.seek(0)
        g = _vbr(fh.read(SECTOR), 0)
        if g:
            g['where'] = 'image starts at the volume'
            found.append(g)
        for lba in _partitions(fh):
            try:
                fh.seek(lba * SECTOR)
                g = _vbr(fh.read(SECTOR), lba)
            except Exception:
                continue
            if g:
                g['where'] = 'partition at LBA %d' % lba
                found.append(g)
    return found


# ------------------------------------------------------------------ alignment

def from_alignment(path, sample_gib=4.0, windows=64, progress=None,
                   min_headers=8, dominance=0.85):
    """Strategy 3 -- JpegDigger's "help me determine values" equivalent.

    Files begin at cluster boundaries, so every JPEG header shares one residue
    modulo the cluster size. Sample the image, collect header offsets, and pick
    the LARGEST cluster size for which one residue dominates. (Any divisor of
    the true cluster size also shows a dominant residue, hence "largest".)
    """
    size = os.path.getsize(path)
    win = max(1 << 20, int(sample_gib * (1 << 30)) // windows)
    win = min(win, size)
    windows = max(1, min(windows, size // win)) if win else 1
    offs = []
    with open(path, 'rb') as fh:
        for i in range(windows):
            span = max(size - win, 0)
            start = int(i * span / max(windows - 1, 1)) if windows > 1 else 0
            fh.seek(start)
            buf = fh.read(win)
            p = 0
            while True:
                p = buf.find(b'\xff\xd8\xff', p)
                if p < 0:
                    break
                if p + 3 < len(buf) and buf[p + 3] in SOI_APPS:
                    offs.append(start + p)
                p += 3
            if progress:
                progress(i + 1, windows, len(offs))

    result = {'headers_sampled': len(offs), 'sample_bytes': win * windows}
    if len(offs) < min_headers:
        result['error'] = ('only %d JPEG headers in the sample -- raise the '
                           'sample size' % len(offs))
        return result

    best = None
    ladder = []
    for shift in range(9, 25):                       # 512 B .. 16 MiB
        c = 1 << shift
        res = Counter(o % c for o in offs)
        top, cnt = res.most_common(1)[0]
        frac = cnt / len(offs)
        ladder.append({'cluster': c, 'residue': top, 'fraction': round(frac, 3)})
        if frac >= dominance:
            best = {'cluster_size': c, 'data_offset': top, 'fraction': frac}
    result['ladder'] = ladder
    if best:
        result.update(best)
        result['confidence'] = ('header alignment: %.0f%% of %d sampled headers'
                                % (100 * best['fraction'], len(offs)))
    else:
        result['error'] = 'no cluster size explained the header offsets'
    return result


def detect(path, sample_gib=4.0, progress=None):
    """Try everything; return {'boot': [...], 'alignment': {...}}."""
    out = {'boot': from_boot_records(path)}
    if not out['boot']:
        out['alignment'] = from_alignment(path, sample_gib, progress=progress)
    return out


if __name__ == '__main__':
    import sys, json
    print(json.dumps(detect(sys.argv[1],
                            float(sys.argv[2]) if len(sys.argv) > 2 else 4.0),
                     indent=1))
