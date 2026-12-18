"""iPhone backup rebuild and SanDisk ibi userStorage matching."""
import datetime, hashlib, os, plistlib, shutil, sqlite3, subprocess, sys, uuid

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(HERE, "meetchi.py")
W = "/tmp/iosibi"
shutil.rmtree(W, ignore_errors=True); os.makedirs(W)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


# ---------------- iPhone backup
B = os.path.join(W, "Backup", "00008110-001A2B3C4D5E6F70")
os.makedirs(B)
plistlib.dump({"Device Name": "Imran's iPhone", "Product Type": "iPhone14,5", "Product Version": "18.2",
               "Last Backup Date": datetime.datetime(2026, 12, 1, 20, 0)}, open(os.path.join(B, "Info.plist"), "wb"))
plistlib.dump({"IsEncrypted": False, "Version": "10.0"}, open(os.path.join(B, "Manifest.plist"), "wb"))
con = sqlite3.connect(os.path.join(B, "Manifest.db"))
con.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
entries = [
    ("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.HEIC", os.urandom(300000), "Photos and videos/100APPLE/IMG_0001.HEIC"),
    ("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0002.MOV", os.urandom(900000), "Photos and videos/100APPLE/IMG_0002.MOV"),
    ("CameraRollDomain", "Media/PhotoData/Thumbnails/V2/abc.ithmb", os.urandom(5000), None),
    ("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "Message/Media/447700900123@s.whatsapp.net/a/b/photo.jpg",
     os.urandom(80000), "WhatsApp/Message/Media/447700900123@s.whatsapp.net/a/b/photo.jpg"),
    ("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "ChatStorage.sqlite", os.urandom(50000), "WhatsApp/ChatStorage.sqlite"),
    ("MediaDomain", "Library/SMS/Attachments/ab/12/IMG_1234.jpg", os.urandom(60000), "Messages attachments/ab/12/IMG_1234.jpg"),
    ("MediaDomain", "Media/Recordings/20240101 101010.m4a", os.urandom(40000), "Voice memos/20240101 101010.m4a"),
    ("HomeDomain", "Library/Notes/notes.sqlite", os.urandom(20000), "iPhone data/Notes/notes.sqlite"),
    ("KeychainDomain", "keychain-backup.plist", os.urandom(3000), None),
    ("AppDomain-com.spotify.client", "Documents/settings.json", b'{"a":1}', "Apps/com.spotify.client/Documents/settings.json"),
]
expect = {}
mtime = 1717000000
for i, (domain, rel, data, out) in enumerate(entries):
    fid = hashlib.sha1(("%s-%s" % (domain, rel)).encode()).hexdigest()
    os.makedirs(os.path.join(B, fid[:2]), exist_ok=True)
    open(os.path.join(B, fid[:2], fid), "wb").write(data)
    blob = plistlib.dumps({"$archiver": "NSKeyedArchiver", "$version": 100000, "$top": {"root": plistlib.UID(1)},
                           "$objects": ["$null", {"Size": len(data), "LastModified": mtime + i * 3600,
                                                  "$class": plistlib.UID(2)}, {"$classname": "MBFile"}]},
                          fmt=plistlib.FMT_BINARY)
    con.execute("INSERT INTO Files VALUES (?,?,?,?,?)", (fid, domain, rel, 1, blob))
    if out:
        expect[out] = (hashlib.sha256(data).hexdigest(), mtime + i * 3600)
con.execute("INSERT INTO Files VALUES (?,?,?,?,?)", ("ff" * 20, "CameraRollDomain", "Media/DCIM/100APPLE/IMG_0099.JPG", 1, b""))
con.execute("INSERT INTO Files VALUES (?,?,?,?,?)", ("ee" * 20, "CameraRollDomain", "Media/DCIM/100APPLE", 2, b""))
con.commit(); con.close()
# encrypted backup next to it
E = os.path.join(W, "Backup", "00008030-ENCRYPTED")
os.makedirs(E)
plistlib.dump({"Device Name": "Old iPad"}, open(os.path.join(E, "Info.plist"), "wb"))
plistlib.dump({"IsEncrypted": True}, open(os.path.join(E, "Manifest.plist"), "wb"))
open(os.path.join(E, "Manifest.db"), "wb").write(os.urandom(4096))

r = sh(sys.executable, TOOL, "ios-backup", os.path.join(W, "Backup"), os.path.join(W, "ios_out"))
print("\n".join(l for l in r.stdout.replace("\r", "\n").splitlines() if l.strip() and not l.startswith("Copying")))
root = os.path.join(W, "ios_out", "Imran's iPhone 2026-12-01")
ok = bad = 0
for rel, (h, mt) in expect.items():
    p = os.path.join(root, rel)
    if os.path.exists(p) and hashlib.sha256(open(p, "rb").read()).hexdigest() == h and abs(os.path.getmtime(p) - mt) < 2:
        ok += 1
    else:
        bad += 1; print("  PROBLEM", rel, os.path.exists(p))
skipped = not os.path.exists(os.path.join(root, "Photos and videos", "Other")) and \
    not any("keychain" in f for _, _, fs in os.walk(root) for f in fs)
print("iPhone: exact with dates %d/%d, system/cache files skipped: %s, missing entry reported: %s" % (
    ok, ok + bad, skipped, "missing from the backup folder" in "".join(open(os.path.join(W, "ios_out", n), encoding="utf-8-sig").read() for n in os.listdir(os.path.join(W, "ios_out")) if n.endswith("_report.csv"))))
r = sh(sys.executable, TOOL, "ios-backup", os.path.join(W, "Backup"), os.path.join(W, "ios_photos"), "--ext", "photos")
n = sum(len(fs) for _, _, fs in os.walk(os.path.join(W, "ios_photos", "Imran's iPhone 2026-12-01")))
print("iPhone --ext photos copied %d files (expect 3: HEIC, WhatsApp jpg, Messages jpg)" % n)

# ---------------- SanDisk ibi with userStorage (no restsdk/data/files)
S = os.path.join(W, "ibi_stage")
db_dir = os.path.join(S, "restsdk", "data", "db"); os.makedirs(db_dir)
us = os.path.join(S, "userStorage", "auth0|5f00aa", "Camera Backup", "2024"); os.makedirs(us)
con = sqlite3.connect(os.path.join(db_dir, "index.db"))
con.execute("CREATE TABLE Files(id TEXT PRIMARY KEY, parentID TEXT, contentID TEXT, name TEXT, mimeType TEXT, mTime INTEGER, size INTEGER, storageID TEXT)")
con.execute("INSERT INTO Files VALUES ('root', NULL, NULL, 'auth0|5f00aa', 'application/x.wd.dir', 0, 0, NULL)")
con.execute("INSERT INTO Files VALUES ('al', 'root', NULL, 'Family Album', 'application/x.wd.dir', 0, 0, NULL)")
ibi_expect = {}
for i in range(3):
    data = os.urandom(20000 + i)
    name = "IMG_%04d.JPG" % (500 + i)
    open(os.path.join(us, name), "wb").write(data)
    con.execute("INSERT INTO Files VALUES (?,?,?,?,?,?,?,?)", ("f%d" % i, "al", uuid.uuid4().hex, name, "image/jpeg",
                                                              1700000000000, len(data), "fs1"))
    ibi_expect["MyCloudHome/auth0_5f00aa/Family Album/" + name] = hashlib.sha256(data).hexdigest()
extra = os.urandom(5000); open(os.path.join(us, "not_in_db.jpg"), "wb").write(extra)
ibi_expect["MyCloudHome/_userStorage/auth0_5f00aa/Camera Backup/2024/not_in_db.jpg"] = hashlib.sha256(extra).hexdigest()
con.commit(); con.close()
img = os.path.join(W, "ibi.img")
sh("truncate", "-s", "64M", img); r0 = sh("mkfs.ext4", "-q", "-F", "-d", S, img)
r = sh(sys.executable, TOOL, "recover", img, os.path.join(W, "ibi_out"))
print("\n".join(l for l in r.stdout.replace("\r", "\n").splitlines() if "ibi" in l or "userStorage" in l or "Recovered" in l))
ok = sum(1 for rel, h in ibi_expect.items() if os.path.exists(os.path.join(W, "ibi_out", rel)) and
         hashlib.sha256(open(os.path.join(W, "ibi_out", rel), "rb").read()).hexdigest() == h)
print("ibi: exact %d/%d" % (ok, len(ibi_expect)))
