"""Builds an encrypted iPhone backup the way iOS 10.2+ does, using the 'cryptography' package
(independent of Meetchi's own AES), so Meetchi and other tools can be tested against it.
usage: ios_encrypted_build.py OUTDIR PASSWORD [DPIC]  -> writes expect.json next to the backup"""
import datetime, hashlib, json, os, plistlib, sqlite3, struct, sys
from cryptography.hazmat.primitives.keywrap import aes_key_wrap
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding

out, password = sys.argv[1], sys.argv[2]
dpic = int(sys.argv[3]) if len(sys.argv) > 3 else 10000
B = os.path.join(out, "Backup", "00008110-ENCRYPTED000001")
os.makedirs(B, exist_ok=True)


def tlv(tag, val):
    if isinstance(val, int):
        val = struct.pack(">I", val)
    return tag + struct.pack(">I", len(val)) + val


def cbc(key, data):
    p = padding.PKCS7(128).padder()
    data = p.update(data) + p.finalize()
    e = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    return e.update(data) + e.finalize()


salt, dpsl, iters = os.urandom(20), os.urandom(20), 1000
k1 = hashlib.pbkdf2_hmac("sha256", password.encode(), dpsl, dpic, 32)
pkey = hashlib.pbkdf2_hmac("sha1", k1, salt, iters, 32)
class_keys = {c: os.urandom(32) for c in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)}
bag = tlv(b"VERS", 4) + tlv(b"TYPE", 1) + tlv(b"UUID", os.urandom(16)) + tlv(b"HMCK", os.urandom(40)) + \
    tlv(b"WRAP", 0) + tlv(b"SALT", salt) + tlv(b"ITER", iters) + tlv(b"DPWT", 1) + tlv(b"DPIC", dpic) + \
    tlv(b"DPSL", dpsl)
for c, k in class_keys.items():
    bag += tlv(b"UUID", os.urandom(16)) + tlv(b"CLAS", c) + tlv(b"WRAP", 3) + tlv(b"KTYP", 0) + \
        tlv(b"WPKY", aes_key_wrap(pkey, k))
manifest_key = os.urandom(32)
plistlib.dump({"Device Name": "Imran's iPhone", "Product Type": "iPhone15,2", "Product Version": "18.1",
               "Last Backup Date": datetime.datetime(2026, 11, 30, 21, 0)}, open(os.path.join(B, "Info.plist"), "wb"))
plistlib.dump({"IsEncrypted": True, "Version": "10.0", "BackupKeyBag": bag,
               "ManifestKey": struct.pack("<I", 4) + aes_key_wrap(class_keys[4], manifest_key)},
              open(os.path.join(B, "Manifest.plist"), "wb"))
tmpdb = os.path.join(out, "plain_manifest.db")
if os.path.exists(tmpdb):
    os.remove(tmpdb)
con = sqlite3.connect(tmpdb)
con.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
entries = [("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.HEIC", 300001, 3),
           ("CameraRollDomain", "Media/DCIM/100APPLE/IMG_0002.MOV", 2500000, 3),
           ("AppDomainGroup-group.net.whatsapp.WhatsApp.shared", "Message/Media/4477@s.whatsapp.net/a/b/photo.jpg", 80000, 3),
           ("MediaDomain", "Library/SMS/Attachments/ab/12/IMG_1234.jpg", 64000, 2),
           ("MediaDomain", "Media/Recordings/20240101 101010.m4a", 40017, 3),
           ("HomeDomain", "Library/Notes/notes.sqlite", 16, 4)]
expect = {}
for i, (domain, rel, n, pc) in enumerate(entries):
    data = os.urandom(n)
    fid = hashlib.sha1(("%s-%s" % (domain, rel)).encode()).hexdigest()
    fk = os.urandom(32)
    os.makedirs(os.path.join(B, fid[:2]), exist_ok=True)
    open(os.path.join(B, fid[:2], fid), "wb").write(cbc(fk, data))
    ek = struct.pack("<I", pc) + aes_key_wrap(class_keys[pc], fk)
    blob = plistlib.dumps({"$archiver": "NSKeyedArchiver", "$version": 100000, "$top": {"root": plistlib.UID(1)},
                           "$objects": ["$null", {"Size": n, "LastModified": 1717000000 + i, "ProtectionClass": pc,
                                                  "EncryptionKey": plistlib.UID(3), "$class": plistlib.UID(2)},
                                        {"$classname": "MBFile"}, {"NS.data": ek}]}, fmt=plistlib.FMT_BINARY)
    con.execute("INSERT INTO Files VALUES (?,?,?,?,?)", (fid, domain, rel, 1, blob))
    expect[domain + "/" + rel] = hashlib.sha256(data).hexdigest()
con.commit(); con.close()
open(os.path.join(B, "Manifest.db"), "wb").write(cbc(manifest_key, open(tmpdb, "rb").read()))
os.remove(tmpdb)
json.dump(expect, open(os.path.join(out, "expect.json"), "w"), indent=1)
print(B)
