"""Simulate a failing drive by injecting read errors, image it, check the result."""
import argparse, hashlib, os, sys, random
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import meetchi as h

SRC, DST = "/tmp/t/disk.img", "/tmp/t/rescued.img"
for p in (DST, DST + ".map"):
    if os.path.exists(p):
        os.remove(p)

# pick a JPEG on the volume to damage
s = h.Source(SRC); fs = h.NTFS(s, 1048576); fs.scan(show=False)
target = next(r for r in fs.recs.values() if r.names and r.best_name()[2] == "IMG_0002.jpg")
lcn = fs.runs_of(target.pieces)[0][1]
jpg_off = 1048576 + lcn * fs.cs + 8192
rnd = random.Random(1)
BAD = [(jpg_off, jpg_off + 1024),                 # 2 dead sectors inside a photo
       (200 * h.MiB, 203 * h.MiB)]                 # a 3 MB dead zone
BAD += [(x, x + 512) for x in (rnd.randrange(0, s.size // 512) * 512 for _ in range(20))]
WEAK = {150 * h.MiB + 4096: 2}                    # sector that reads on the 3rd try
calls = {"n": 0, "stop_at": int(sys.argv[1]) if len(sys.argv) > 1 else 0}

orig = h.Source.raw_read


def faulty(self, off, n):
    calls["n"] += 1
    if calls["stop_at"] and calls["n"] == calls["stop_at"]:
        raise KeyboardInterrupt
    for a, b in BAD:
        if off < b and a < off + n:
            raise OSError(5, "Input/output error")
    for w in list(WEAK):
        if off <= w < off + n and WEAK[w] > 0:
            WEAK[w] -= 1
            raise OSError(5, "Input/output error")
    return orig(self, off, n)


h.Source.raw_read = faulty
args = argparse.Namespace(source=SRC, dest=DST, map=None, retries=2, sector=512, block_kib=1024)
h.cmd_image(args)
if calls["stop_at"]:
    print("---- resuming ----")
    calls["stop_at"] = 0
    h.cmd_image(args)

a, b = open(SRC, "rb").read(), open(DST, "rb").read()
print("sizes equal:", len(a) == len(b))
diff = [i for i in range(0, len(a), 512) if a[i:i + 512] != b[i:i + 512]]
expected = sorted({i for x, y in BAD for i in range(x - x % 512, y, 512)})
print("differing sectors:", len(diff), " injected bad sectors:", len(expected))
print("only bad sectors differ:", set(diff) <= set(expected))
m = h.RescueMap.load(DST + ".map", len(a))
print("map bad bytes:", m.total("-"), " expected:", len(expected) * 512, " untried:", m.total("?") + m.total("*"))
print("weak sector rescued:", b[150 * h.MiB + 4096:150 * h.MiB + 4608] == a[150 * h.MiB + 4096:150 * h.MiB + 4608])
