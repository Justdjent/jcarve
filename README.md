# jcarve

**Recovered your photos, but they're grey from partway down?** jcarve finds the
missing pieces on the card and puts them back.

![A recovered photo: grey below the first third as PhotoRec leaves it, complete after jcarve](https://raw.githubusercontent.com/Justdjent/jcarve/main/docs/example-mountains.jpg)

Recovery tools such as PhotoRec read each photo as one unbroken run of data.
On a well-used card the camera often stored a photo in several pieces scattered
across the card, so the tool recovers the first piece and fills the rest with
whatever came next: you get the top of the picture, and grey or garbage below.
jcarve searches the card image for the missing pieces, checks each candidate
against the picture it would continue, and reassembles the file.

On one real card (Sony A7C II, exFAT, 2,624 full-size photos) it recovered
**2,502 photos completely (95.4%)**, including 350 that had to be rebuilt from 2
to 31 scattered pieces.

| | |
|---|---|
| ![Town photo, before and after](https://raw.githubusercontent.com/Justdjent/jcarve/main/docs/example-town.jpg) | ![Cat photo, before and after](https://raw.githubusercontent.com/Justdjent/jcarve/main/docs/example-cat.jpg) |

*Left of each pair: the file a contiguous carver writes, rebuilt from the same
card image. Right: jcarve's output.*

## Quick start

**1. Install** (Python 3.9+):

    pip install jcarve            # command line
    pip install "jcarve[ui]"      # plus the browser interface

**2. Image the card.** Never work on the card itself — make a copy and leave the
card alone. [GNU ddrescue](https://www.gnu.org/software/ddrescue/) copes with
bad sectors and can resume. You need free space equal to the card's size.

    # macOS -- find the card (e.g. disk4), then copy the raw device
    diskutil list
    diskutil unmountDisk /dev/disk4
    brew install ddrescue
    sudo ddrescue /dev/rdisk4 card.img card.map

    # Linux -- find the card (e.g. sdb)
    lsblk
    sudo ddrescue -d /dev/sdb card.img card.map

Double-check the device name, and keep the order: **the card first, the image
file second.** ddrescue writes to its second argument.

**3. Recover:**

    jcarve index   card.img                           # one pass; reads the geometry itself
    jcarve list    card.img                           # what was found: ids, dates, sizes
    jcarve recover card.img recovered/ --ids 12,40,41 # omit --ids to recover everything

A card holds far more JPEG headers than photos: cameras embed thumbnails and
previews in every file, and on the card above they outnumbered full-size frames
almost two to one. `list` shows all of them. The browser interface filters by
size and date before recovering, which is the easier way to choose.

**4. Optionally restore the dates**, so the output sorts by when each photo was
taken rather than when it was recovered:

    jcarve-redate recovered/ --in-place

Or do all of it from the browser: `jcarve-ui`.

## What to expect

- **It is slow.** Every photo is decoded end to end: about 2 minutes of CPU for
  one stored in a single piece, typically 10–15 for one that needs reassembly,
  and occasionally over an hour. Photos run in parallel across your cores; the
  card above took 27 hours on an 8-core laptop. `index` is limited by your drive's
  read speed — about 80 minutes for 500 GB over USB 3.
- **Baseline JPEG only**, which is what cameras write. Progressive JPEGs are
  rejected rather than mis-parsed. RAW files are not handled.
- **exFAT, FAT and NTFS** geometry is read automatically; anything else can be
  inferred (`jcarve detect`) or given with `--cluster` / `--data-offset`.
- **Tested on macOS.** Linux should work but has not been verified;
  `jcarve-redate`'s creation-date step is macOS-only.
- A photo can stay partial if its missing pieces were overwritten, or lie
  beyond the search limits (see [Search limits](https://github.com/Justdjent/jcarve/blob/main/docs/TECHNICAL.md#search-limits)). Partial
  results are always written out.

## Learn more

[Technical details](https://github.com/Justdjent/jcarve/blob/main/docs/TECHNICAL.md) — every command and option, the browser interface,
restoring dates, how the reassembly works, performance, and how it compares with
published recovery methods.

## License

MIT — see [LICENSE](https://github.com/Justdjent/jcarve/blob/main/LICENSE).
