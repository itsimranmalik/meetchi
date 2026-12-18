"""Recover directly from a 'drive' that throws read errors inside one photo, then resume."""
import sys, argparse, os, shutil
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); import meetchi as h
img = "/tmp/mch/mch_disk.img"
s = h.Source(img); fs = h.Ext4(s, 26214400)
db, files = h.mch_layout(fs)
target = None
for comps, no in fs.walk(files):
    ino = fs.inode(no)
    if ino.size > 200000:
        target = (comps[-1], ino); break
lb, pb, n, un = fs.extents(target[1])[0]
bad_off = 26214400 + pb * fs.bs + 4096
orig = h.Source.raw_read
def faulty(self, off, nbytes):
    if off < bad_off + 1024 and bad_off < off + nbytes:
        raise OSError(5, "I/O error")
    return orig(self, off, nbytes)
h.Source.raw_read = faulty
out = "/tmp/mch/direct"; shutil.rmtree(out, ignore_errors=True)
ns = lambda **k: argparse.Namespace(image=img, outdir=out, map=None, offset=None, boot_at=None, deleted_only=False,
    existing_only=False, ext=None, contains=None, min_size=0, include_system=False, list_only=False, resume=False, **{} ) if not k else None
a = ns(); h.cmd_recover(a)
print("content id with injected errors:", target[0])
rows = [l for l in open(out + "/MyCloudHome_report.csv", encoding="utf-8-sig") if "unreadable sectors while copying" in l]
print("flagged rows:", len(rows), rows[0][:160] if rows else "")
a.resume = True; h.cmd_recover(a)
