"""Turn a good MP4 into a cut-off recording: ftyp + the first part of mdat, no moov."""
import sys
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__file__), ".."))
import meetchi as m
src, dst, frac = sys.argv[1], sys.argv[2], float(sys.argv[3])
with open(src, "rb") as f:
    import os
    boxes = m._top_boxes(f, os.path.getsize(src))
    out = b""
    for typ, off, size, hl in boxes:
        f.seek(off)
        b = f.read(size)
        if typ == b"ftyp":
            out += b
        elif typ == b"mdat":
            keep = int((size - hl) * frac)
            out += b[:4] + b"mdat" + b[8:hl] if hl == 16 else b[:8]
            out += b[hl:hl + keep]
open(dst, "wb").write(out)
