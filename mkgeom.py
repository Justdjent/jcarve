"""Synthetic disks with known geometry, for testing detection."""
import os, struct, random, io
import numpy as np
from PIL import Image

SECTOR = 512
os.makedirs('test', exist_ok=True)
random.seed(1); np.random.seed(1)

def small_jpeg(seed, w=640, h=480):
    rs = np.random.RandomState(seed)
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    a = 120 + 60*np.sin(x/40+seed) + 50*np.cos(y/30) + rs.normal(0, 6, (h, w))
    b = io.BytesIO()
    Image.fromarray(np.clip(a,0,255).astype(np.uint8)).convert('RGB').save(b,'JPEG',quality=88)
    return b.getvalue()

def exfat_vbr(part_lba, cluster_size, heap_sectors, bps=512):
    bs = bytearray(512)
    bs[0:3] = b'\xeb\x76\x90'
    bs[3:11] = b'EXFAT   '
    struct.pack_into('<Q', bs, 64, part_lba)          # PartitionOffset
    struct.pack_into('<Q', bs, 72, 1 << 20)           # VolumeLength
    struct.pack_into('<I', bs, 80, 2048)              # FatOffset
    struct.pack_into('<I', bs, 84, 4096)              # FatLength
    struct.pack_into('<I', bs, 88, heap_sectors)      # ClusterHeapOffset
    struct.pack_into('<I', bs, 92, 100000)            # ClusterCount
    bs[108] = bps.bit_length() - 1                    # BytesPerSectorShift
    bs[109] = (cluster_size // bps).bit_length() - 1  # SectorsPerClusterShift
    bs[510:512] = b'\x55\xaa'
    return bytes(bs)

def mbr(part_lba, sectors):
    m = bytearray(512)
    e = 446
    m[e+4] = 0x07                                     # exFAT/NTFS type
    struct.pack_into('<I', m, e+8, part_lba)
    struct.pack_into('<I', m, e+12, sectors)
    m[510:512] = b'\x55\xaa'
    return bytes(m)

# ---- A: whole-drive image, MBR + exFAT partition, 128 KiB clusters ----------
PART_LBA   = 2048
HEAP       = 174592            # -> data region at (2048+174592)*512 = 90,439,680
CLUSTER    = 131072
data_off   = (PART_LBA + HEAP) * SECTOR
total      = data_off + 40 * CLUSTER
img = bytearray(total)
img[0:512] = mbr(PART_LBA, total // SECTOR - PART_LBA)
img[PART_LBA*SECTOR:PART_LBA*SECTOR+512] = exfat_vbr(PART_LBA, CLUSTER, HEAP)
for k in range(0, 40, 2):                             # photos on cluster boundaries
    j = small_jpeg(k)
    o = data_off + k * CLUSTER
    img[o:o+len(j)] = j
open('test/geom_mbr.img','wb').write(bytes(img))
print('A: test/geom_mbr.img   truth: cluster=%d data_offset=%d (%.1f MB)'
      % (CLUSTER, data_off, total/1e6))

# ---- B: no boot record at all; headers aligned to 64 KiB with an odd residue -
CLUSTER_B = 65536
RESIDUE   = 37888                     # data region not aligned to the cluster
total_b   = RESIDUE + 300 * CLUSTER_B
img = bytearray(os.urandom(4096) * (total_b // 4096 + 1))[:total_b]
for k in range(0, 300, 3):
    j = small_jpeg(1000 + k)
    o = RESIDUE + k * CLUSTER_B
    img[o:o+len(j)] = j
open('test/geom_raw.img','wb').write(bytes(img))
print('B: test/geom_raw.img   truth: cluster=%d residue=%d (%.1f MB)'
      % (CLUSTER_B, RESIDUE, total_b/1e6))
