"""Fill a mounted Mac test volume. Writes manifest.json: path -> sha256, and which files were deleted.
usage: mac_populate.py MOUNTPOINT MANIFEST [seed]"""
import hashlib, json, os, random, subprocess, sys, time

root, manifest = sys.argv[1], sys.argv[2]
rnd = random.Random(int(sys.argv[3]) if len(sys.argv) > 3 else 7)


def blob(n):
    return bytes(rnd.getrandbits(8) for _ in range(min(n, 4096))) * (n // 4096 + 1)


def make(rel, n):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = blob(n)[:n]
    data = (rel.encode() + b"|")[:n] + data[len(rel.encode()) + 1:] if n > 64 else data
    with open(p, "wb") as f:
        f.write(data)
    return hashlib.sha256(data).hexdigest()


m = {"keep": {}, "deleted": {}, "notes": []}
names = ["Photos/2023/IMG_%04d.jpg" % i for i in range(1, 25)] + \
        ["Documents/Report %d.docx" % i for i in range(1, 9)] + \
        ["Documents/Deep/Nested/Folder/notes %d.txt" % i for i in range(1, 6)] + \
        ["Music/பாடல் %d.mp3" % i for i in range(1, 4)] + \
        ["Café/résumé.pdf", "Empty.txt", "Videos/holiday.mov"]
sizes = {"Empty.txt": 0, "Videos/holiday.mov": 2_500_000}
for n in names:
    m["keep"][n] = make(n, sizes.get(n, rnd.randint(1, 180_000)))

# a fragmented pair: written alternately in 64 KiB pieces
a_p, b_p = os.path.join(root, "Frag/a.bin"), os.path.join(root, "Frag/b.bin")
os.makedirs(os.path.dirname(a_p), exist_ok=True)
ha, hb = hashlib.sha256(), hashlib.sha256()
with open(a_p, "wb") as fa, open(b_p, "wb") as fb:
    for i in range(24):
        x, y = blob(65536), blob(65536)
        fa.write(x); fa.flush(); os.fsync(fa.fileno())
        fb.write(y); fb.flush(); os.fsync(fb.fileno())
        ha.update(x); hb.update(y)
m["keep"]["Frag/a.bin"] = ha.hexdigest()
m["keep"]["Frag/b.bin"] = hb.hexdigest()

# hard link
os.link(os.path.join(root, "Documents/Report 1.docx"), os.path.join(root, "Documents/Report 1 link.docx"))
m["keep"]["Documents/Report 1 link.docx"] = m["keep"]["Documents/Report 1.docx"]

# Apple-compressed copy (ditto picks the compression)
try:
    src = os.path.join(root, "Documents/Report 2.docx")
    subprocess.run(["ditto", "--hfsCompression", src, os.path.join(root, "Compressed/Report 2.docx")], check=True)
    m["keep"]["Compressed/Report 2.docx"] = m["keep"]["Documents/Report 2.docx"]
    m["notes"].append("compressed")
except Exception as e:
    m["notes"].append("no compression: %s" % e)

big = len(sys.argv) > 4 and sys.argv[4] == "big"
if big:
    for i in range(3000):
        rel = "Many/folder %03d/a fairly long file name for testing %04d.txt" % (i % 150, i)
        m["keep"][rel] = make(rel, rnd.randint(0, 9000))
    # one file in many pieces: 40 files grown together in 4 KiB steps
    hs = [hashlib.sha256() for _ in range(6)]
    ps = [os.path.join(root, "Pieces/piece %d.bin" % k) for k in range(6)]
    os.makedirs(os.path.dirname(ps[0]), exist_ok=True)
    fs = [open(p_, "wb") for p_ in ps]
    for i in range(60):
        for k, f in enumerate(fs):
            x = blob(4096 * (1 + (i + k) % 3))
            f.write(x); f.flush(); os.fsync(f.fileno())
            hs[k].update(x)
    for k, f in enumerate(fs):
        f.close()
        m["keep"]["Pieces/piece %d.bin" % k] = hs[k].hexdigest()

# LZFSE and zlib compressed copies (afsctool, if installed): a small one stored inline, a big one in the resource fork
import shutil as _sh
if _sh.which("afsctool"):
    for typ in ("LZFSE", "ZLIB"):
        for label, n in (("small", 3000), ("big", 900_000)):
            rel = "AppleCompressed/%s %s.txt" % (typ, label)
            data = (("%s %s line of text that compresses well\n" % (typ, label)).encode() * (n // 30 + 1))[:n]
            p_ = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p_), exist_ok=True)
            open(p_, "wb").write(data)
            r = subprocess.run(["afsctool", "-c", "-T", typ, p_], capture_output=True, text=True)
            m["notes"].append("afsctool %s %s: %s %s" % (typ, label, r.returncode, r.stderr.strip()[:80]))
            m["keep"][rel] = hashlib.sha256(data).hexdigest()

# files to delete
for i in range(1, 9):
    rel = "ToDelete/old photo %d.jpg" % i
    m["deleted"][rel] = make(rel, rnd.randint(20_000, 300_000))
subprocess.run(["sync"])
time.sleep(6)
if os.environ.get("MEETCHI_SNAPSHOT"):
    r = subprocess.run(["sudo", "tmutil", "localsnapshot", root], capture_output=True, text=True)
    m["notes"].append("snapshot: %s %s" % (r.stdout.strip(), r.stderr.strip()))
    r = subprocess.run(["tmutil", "listlocalsnapshots", root], capture_output=True, text=True)
    m["notes"].append("list: %s %s" % (r.stdout.strip(), r.stderr.strip()))
for rel in m["deleted"]:
    os.remove(os.path.join(root, rel))
subprocess.run(["sync"])
time.sleep(3)
if big:                       # more activity afterwards, so older checkpoints get reused
    for i in range(30):
        t = os.path.join(root, "tmp%d.dat" % i)
        with open(t, "wb") as f:
            f.write(blob(8192))
        subprocess.run(["sync"])
        os.remove(t)
        subprocess.run(["sync"])
        time.sleep(0.4)
with open(manifest, "w", encoding="utf-8") as f:
    json.dump(m, f, ensure_ascii=False, indent=1)
print("files kept %d, deleted %d, notes %s" % (len(m["keep"]), len(m["deleted"]), m["notes"]))
