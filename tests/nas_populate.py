"""Fill a mounted NAS test volume and write a manifest.
usage: nas_populate.py MOUNT MANIFEST MODE      MODE: plain | many | shr | btrfs | zfs"""
import hashlib, json, os, random, shutil, subprocess, sys, time

root, manifest, mode = sys.argv[1], sys.argv[2], sys.argv[3]
rnd = random.Random(11)
m = {"keep": {}, "deleted": {}, "snapshot": {}}


def content(rel, n, compressible=False):
    if compressible:
        return (("%s line of text that compresses well\n" % rel).encode() * (n // 40 + 2))[:n]
    base = bytes(rnd.getrandbits(8) for _ in range(4096))
    out = bytearray()
    i = 0
    while len(out) < n:
        hdr = ("%s#%d|" % (rel, i)).encode()
        out += hdr + base[len(hdr):]
        i += 1
    return bytes(out[:n])


def make(rel, n, where="keep", compressible=False):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = content(rel, n, compressible)
    with open(p, "wb") as f:
        f.write(data)
    if where:
        m[where][rel] = hashlib.sha256(data).hexdigest()
    return rel


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def sync():
    sh("sync")
    if shutil.which("zpool"):                # ZFS: finish the transaction now, not up to 5 seconds later
        sh("zpool", "sync")


pre = "photo/" if mode == "shr" else ""
for i in range(120):
    make(pre + "Pictures/%02d/IMG_%04d.jpg" % (i % 12, i), rnd.randint(0, 90000))
make(pre + "Videos/clip.mp4", 3_000_000)
make(pre + "பாடல்கள்/song one.mp3", 50000)
make(pre + "tiny.txt", 5)
make(pre + "empty.txt", 0)
if mode == "many":
    for i in range(2500):
        make("One big folder/file number %05d with a long name.txt" % i, rnd.randint(0, 3000))
    # files that end up in many pieces
    hs = [hashlib.sha256() for _ in range(4)]
    fs = [open(os.path.join(root, "piece%d.bin" % k), "wb") for k in range(4)]
    for i in range(80):
        for k, f in enumerate(fs):
            x = content("piece%d" % k, 4096 * (1 + (i + k) % 3))
            f.write(x); f.flush(); os.fsync(f.fileno())
            hs[k].update(x)
    for k, f in enumerate(fs):
        f.close()
        m["keep"]["piece%d.bin" % k] = hs[k].hexdigest()
if mode in ("shr", "btrfs"):
    for alg in ("zlib", "lzo", "zstd"):
        d = os.path.join(root, pre + "compressed-" + alg)
        os.makedirs(d, exist_ok=True)
        sh("btrfs", "property", "set", d, "compression", alg)
        for i in range(3):
            make(pre + "compressed-%s/doc%d.txt" % (alg, i), 200_000 + i * 7, compressible=True)
        make(pre + "compressed-%s/small.txt" % alg, 1500, compressible=True)   # stored inline
if mode == "zfs":
    for alg in ("lz4", "zstd", "gzip", "lzjb", "zle"):      # each folder is a dataset with that compression
        for i in range(3):
            make("compressed-%s/doc%d.txt" % (alg, i), 200_000 + i * 7, compressible=True)
        make("compressed-%s/small.txt" % alg, 1500, compressible=True)   # kept inside the block pointer
    for i in range(4):
        make("Old/holiday %d.jpg" % i, 60000 + i, where=None)
    sync()
    pool = os.path.basename(root.rstrip("/"))
    r = sh("zfs", "snapshot", pool + "@auto-2026-12-18")
    print("snapshot:", r.returncode, r.stderr)
    for i in range(4):
        rel = "Old/holiday %d.jpg" % i
        m["snapshot"]["auto-2026-12-18/" + rel] = hashlib.sha256(open(os.path.join(root, rel), "rb").read()).hexdigest()
        os.remove(os.path.join(root, rel))
if mode == "shr":
    make("homes/imran/Documents/report.docx", 70000)
    # files that will exist only in a snapshot
    for i in range(4):
        make("photo/Old/holiday %d.jpg" % i, 60000 + i, where=None)
    sh("sync")
    r = sh("btrfs", "subvolume", "snapshot", "-r", os.path.join(root, "photo"),
           os.path.join(root, "@sharesnap", "photo", "GMT+00-2026.12.18-03.00.00"))
    if r.returncode:
        os.makedirs(os.path.join(root, "@sharesnap", "photo"), exist_ok=True)
        r = sh("btrfs", "subvolume", "snapshot", "-r", os.path.join(root, "photo"),
               os.path.join(root, "@sharesnap", "photo", "GMT+00-2026.12.18-03.00.00"))
    print("snapshot:", r.returncode, r.stderr)
    for i in range(4):
        rel = "photo/Old/holiday %d.jpg" % i
        m["snapshot"]["@sharesnap/photo/GMT+00-2026.12.18-03.00.00/Old/holiday %d.jpg" % i] = \
            hashlib.sha256(open(os.path.join(root, rel), "rb").read()).hexdigest()
        os.remove(os.path.join(root, rel))
# deleted files
for i in range(6):
    make(pre + "ToDelete/old file %d.jpg" % i, rnd.randint(20000, 200000), where="deleted")
sync()
time.sleep(2)
for rel in list(m["deleted"]):
    os.remove(os.path.join(root, rel))
sync()
time.sleep(1)
json.dump(m, open(manifest, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("kept %d deleted %d snapshot-only %d" % (len(m["keep"]), len(m["deleted"]), len(m["snapshot"])))
