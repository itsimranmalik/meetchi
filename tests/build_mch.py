"""Build a fake WD My Cloud Home disk image: GPT, several small system ext4 partitions,
one ext4 data partition with restsdk/data/{db,files} like the real device."""
import hashlib, json, os, random, shutil, sqlite3, string, subprocess, time, zlib, uuid
from PIL import Image

W = "/tmp/mch"
shutil.rmtree(W, ignore_errors=True)
os.makedirs(W)
stage = os.path.join(W, "stage")
files_dir = os.path.join(stage, "restsdk", "data", "files")
db_dir = os.path.join(stage, "restsdk", "data", "db")
os.makedirs(files_dir); os.makedirs(db_dir)
rnd = random.Random(7)
manifest = {}


def cid():
    return "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(30))


con = sqlite3.connect(os.path.join(W, "index.db"))
con.execute("PRAGMA journal_mode=WAL"); con.execute("PRAGMA wal_autocheckpoint=0")
con.execute("""CREATE TABLE Files(id TEXT NOT NULL PRIMARY KEY, parentID TEXT, contentID TEXT UNIQUE,
  version INTEGER, name TEXT NOT NULL, birthTime INTEGER, cTime INTEGER, uTime INTEGER, mTime INTEGER,
  size INTEGER, mimeType TEXT, storageID TEXT, hidden INTEGER)""")


def add_dir(name, parent):
    i = uuid.uuid4().hex[:22]
    con.execute("INSERT INTO Files(id,parentID,name,mimeType,mTime) VALUES(?,?,?,?,?)",
                (i, parent, name, "application/x.wd.dir", 1700000000000))
    return i


def add_file(path_comps, parent, data, mtime_ms, in_db=True, store=True):
    c = cid()
    if store:
        d = os.path.join(files_dir, c[0]); os.makedirs(d, exist_ok=True)
        open(os.path.join(d, c), "wb").write(data)
    if in_db:
        con.execute("INSERT INTO Files(id,parentID,contentID,name,mimeType,mTime,size,storageID) VALUES(?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex[:22], parent, c, path_comps[-1], "application/octet-stream", mtime_ms, len(data), "local"))
        manifest["/".join(path_comps)] = {"sha": hashlib.sha256(data).hexdigest(), "store": store, "mtime": mtime_ms / 1000}
    else:
        manifest["_files_not_in_database/" + c] = {"sha": hashlib.sha256(data).hexdigest(), "store": True}
    return c


def jpg(w, h):
    import io
    b = io.BytesIO(); Image.effect_noise((w, h), 50).convert("RGB").save(b, "JPEG", quality=88); return b.getvalue()


user = add_dir("auth0|5f2a9c0e1b7d3a0068d4e123", None)
photos = add_dir("Photos", user)
trip = add_dir("Chennai Trip 2024", photos)
docs = add_dir("Documents", user)
work = add_dir("Work", docs)
trash = add_dir("Trash", user)
U = ["auth0|5f2a9c0e1b7d3a0068d4e123"]
for i in range(25):
    add_file(U + ["Photos", "Chennai Trip 2024", "IMG_%04d.JPG" % i], trip, jpg(rnd.randint(400, 1200), 600), 1720000000000 + i * 60000)
add_file(U + ["Photos", "Inayah first steps.jpg"], photos, jpg(800, 600), 1690000000000)
add_file(U + ["Documents", "Work", "Lakehouse runbook.txt"], work, b"runbook\n" * 20000, 1730000000000)
add_file(U + ["Documents", "tiny.txt"], docs, b"hi", 1730000000000)        # tiny -> may be inline
add_file(U + ["Documents", "empty.txt"], docs, b"", 1730000000000)
add_file(U + ["Trash", "old.pdf"], trash, b"%PDF-1.4\n" + os.urandom(30000) + b"%%EOF\n", 1710000000000)
# many small files in one content folder -> hashed (htree) directory
bulk = add_dir("Backup", user)
for i in range(1500):
    add_file(U + ["Backup", "file_%04d.dat" % i], bulk, os.urandom(rnd.randint(10, 3000)), 1700000000000)
# entry whose stored file is gone, and a stored file with no entry
add_file(U + ["Documents", "lost.docx"], docs, b"PK\x03\x04gone", 1700000000000, store=False)
add_file(None, None, jpg(300, 200), 0, in_db=False)
con.commit()
con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
# later changes that only live in the write-ahead log
late = add_dir("Added later", user)
add_file(U + ["Added later", "video.mp4"], late, b"\x00\x00\x00\x18ftypmp42" + os.urandom(400000), 1734000000000)
con.commit()
for n in ("index.db", "index.db-wal", "index.db-shm"):
    shutil.copy(os.path.join(W, n), os.path.join(db_dir, n))
print("wal size", os.path.getsize(os.path.join(db_dir, "index.db-wal")))
con.close()

# build partitions
def mkext(path, size_mb, src_dir=None):
    subprocess.run(["truncate", "-s", "%dM" % size_mb, path], check=True)
    cmd = ["mkfs.ext4", "-q", "-F", "-b", "4096", "-L", "data" if src_dir else "sys"]
    if src_dir:
        cmd += ["-d", src_dir]
    subprocess.run(cmd + [path], check=True)


for i in range(3):
    mkext(os.path.join(W, "sys%d.img" % i), 8)
mkext(os.path.join(W, "data.img"), 300, stage)

# fragment a big file: mount, fill holes
mnt = os.path.join(W, "m"); os.makedirs(mnt)
subprocess.run(["fuse2fs", os.path.join(W, "data.img"), mnt, "-o", "rw,fakeroot"], check=True)
fd = os.path.join(mnt, "restsdk", "data", "files")
small = []
for i in range(4000):
    p = os.path.join(mnt, "filler_%d" % i); open(p, "wb").write(os.urandom(4096)); small.append(p)
try:
    with open(os.path.join(mnt, "bigfill"), "wb") as f:
        while True:
            f.write(os.urandom(1 << 20)); f.flush()
except OSError:
    pass
os.remove(os.path.join(mnt, "bigfill"))
for p in small[::2]:
    os.remove(p)
big = os.urandom(6 * 1024 * 1024)
for p in small[1::2]:
    os.remove(p)
c = cid()
os.makedirs(os.path.join(fd, c[0]), exist_ok=True)
# write the big file before freeing everything so it interleaves? write after partial frees instead
open(os.path.join(fd, c[0], c), "wb").write(big)
subprocess.run(["fusermount", "-u", mnt], check=False) if shutil.which("fusermount") else subprocess.run(["umount", mnt])
con = sqlite3.connect(os.path.join(W, "dummy.db"))  # not used
manifest["_files_not_in_database/" + c] = {"sha": hashlib.sha256(big).hexdigest(), "store": True}

# GPT disk
parts = [os.path.join(W, "sys%d.img" % i) for i in range(3)] + [os.path.join(W, "data.img")]
lba = 2048
entries = b""
layout = []
for p in parts:
    n = os.path.getsize(p) // 512
    e = bytearray(128)
    e[0:16] = uuid.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4").bytes_le
    e[16:32] = uuid.uuid4().bytes_le
    e[32:40] = lba.to_bytes(8, "little"); e[40:48] = (lba + n - 1).to_bytes(8, "little")
    e[56:56 + 8] = "data".encode("utf-16le")
    entries += bytes(e); layout.append((lba, p)); lba += n
entries = entries.ljust(128 * 128, b"\0")
total = lba + 2048
hdr = bytearray(92)
hdr[0:8] = b"EFI PART"; hdr[8:12] = (0x10000).to_bytes(4, "little"); hdr[12:16] = (92).to_bytes(4, "little")
hdr[24:32] = (1).to_bytes(8, "little"); hdr[32:40] = (total - 1).to_bytes(8, "little")
hdr[40:48] = (34).to_bytes(8, "little"); hdr[48:56] = (total - 34).to_bytes(8, "little")
hdr[56:72] = uuid.uuid4().bytes_le; hdr[72:80] = (2).to_bytes(8, "little")
hdr[80:84] = (128).to_bytes(4, "little"); hdr[84:88] = (128).to_bytes(4, "little")
hdr[88:92] = zlib.crc32(entries).to_bytes(4, "little")
hdr[16:20] = zlib.crc32(bytes(hdr)).to_bytes(4, "little")
mbr = bytearray(512); mbr[446 + 4] = 0xEE; mbr[446 + 8:446 + 12] = (1).to_bytes(4, "little")
mbr[446 + 12:446 + 16] = min(total - 1, 0xFFFFFFFF).to_bytes(4, "little"); mbr[510:512] = b"\x55\xaa"
with open(os.path.join(W, "mch_disk.img"), "wb") as f:
    f.write(mbr); f.write(bytes(hdr).ljust(512, b"\0")); f.write(entries)
    for start, p in layout:
        f.seek(start * 512)
        with open(p, "rb") as s:
            shutil.copyfileobj(s, f, 1 << 24)
    f.seek(total * 512 - 1); f.write(b"\0")
json.dump(manifest, open(os.path.join(W, "manifest.json"), "w"), indent=1)
print("files in manifest:", len(manifest), " disk:", os.path.getsize(os.path.join(W, "mch_disk.img")))
