"""Builds a drive with no partition table from other test images, for 'scan --deep' and 'recover --search-lost'.
usage: lost_build.py OUT.img IMAGE[:OFFSET[:SIZE]] ...   (gaps between them are deliberately not 1 MiB aligned)"""
import sys
out = open(sys.argv[1], "wb")
pos = 1 << 20
for spec in sys.argv[2:]:
    path, *rest = spec.split(":")
    off = int(rest[0]) if rest else 0
    size = int(rest[1]) if len(rest) > 1 else None
    with open(path, "rb") as f:
        f.seek(off)
        data = f.read(size) if size else f.read()
    out.seek(pos)
    out.write(data)
    print("%s at %d (%d bytes)" % (path, pos, len(data)))
    pos += (len(data) + (1 << 20)) // (1 << 20) * (1 << 20) + (3 << 20) + 512 * 7
    pos -= pos % 4096
out.truncate(pos + (1 << 20))
