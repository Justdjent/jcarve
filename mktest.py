"""Build a synthetic fragmented-disk test with known ground truth."""
import os, random, struct, io
from PIL import Image
import numpy as np

random.seed(42); np.random.seed(42)
CLUSTER = 131072
W, H = 3200, 2400

def photo(seed):
    """Photo-like content: smooth gradients + structure + grain."""
    rs = np.random.RandomState(seed)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    img = np.zeros((H, W, 3), np.float32)
    for c in range(3):
        img[..., c] = (120 + 60*np.sin(x/(180+40*c) + seed) + 50*np.cos(y/(140+30*c))
                       + 30*np.sin((x+y)/300.0))
    for _ in range(12):
        cx, cy, r = rs.randint(0,W), rs.randint(0,H), rs.randint(80,400)
        m = ((x-cx)**2 + (y-cy)**2) < r*r
        img[m] += rs.randint(-45, 45)
    img += rs.normal(0, 4, img.shape)
    return Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))

os.makedirs('test', exist_ok=True)
jpgs = []
for i in range(3):
    b = io.BytesIO(); photo(i).save(b, 'JPEG', quality=94, subsampling=0)
    jpgs.append(b.getvalue())
    print('photo %d: %d bytes' % (i, len(jpgs[i])))

TARGET = jpgs[0]
open('test/ground_truth.jpg','wb').write(TARGET)

def pad(n):  return bytes(random.getrandbits(8) for _ in range(n))
def zeros(n): return b'\x00'*n
def clus(n): return CLUSTER*n

# Layout: target photo is split into THREE fragments, with other photos and
# junk in the gaps -- deliberately harder than the real case.
cut1 = clus(6)
cut2 = clus(6) + clus(9)
parts = []
def add(b, label):
    pad_len = (-len(b)) % CLUSTER
    parts.append((label, b + zeros(pad_len)))

add(zeros(clus(2)), 'lead-in')
add(TARGET[:cut1],            'TARGET frag1')
add(jpgs[1],                  'other photo')
add(TARGET[cut1:cut2],        'TARGET frag2')
add(pad(clus(3)),             'random junk')
add(jpgs[2],                  'other photo')
add(TARGET[cut2:],            'TARGET frag3')
add(zeros(clus(4)),           'tail')

img = b''.join(p[1] for p in parts)
off = 0
print('\ndisk layout (%d MiB):' % (len(img)//2**20))
for label, b in parts:
    print('  @%9d  %8d B  %s' % (off, len(b), label))
    off += len(b)
open('test/disk.img','wb').write(img)
print('\nwrote test/disk.img  ground truth = %d bytes, split into 3 fragments' % len(TARGET))
