"""Writes test files to a drive and a manifest of their hashes. usage: bitlocker_files.py ROOT MANIFEST"""
import hashlib, json, os, random, sys
root, man = sys.argv[1], sys.argv[2]
rnd = random.Random(21)
m = {}
for i in range(60):
    rel = "Photos/%02d/IMG_%04d.jpg" % (i % 6, i)
    n = rnd.randint(0, 120000)
    base = bytes(rnd.getrandbits(8) for _ in range(4096))
    data = (base * (n // 4096 + 1))[:n]
    data = (rel.encode() + data)[:n]
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(data)
    m[rel] = hashlib.sha256(data).hexdigest()
data = os.urandom(1500000)
open(os.path.join(root, "big.bin"), "wb").write(data)
m["big.bin"] = hashlib.sha256(data).hexdigest()
json.dump(m, open(man, "w"), indent=1)
print("wrote", len(m), "files")
