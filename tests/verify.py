import hashlib, json, os, sys
man = json.load(open(sys.argv[1])); root = sys.argv[2]
ok = bad = missing = 0
for rel, info in man.items():
    p = os.path.join(root, "Deleted" if info["deleted"] else "Existing", rel)
    if not os.path.exists(p):
        missing += 1; print("MISSING", rel, info["deleted"]); continue
    h = hashlib.sha256(open(p, "rb").read()).hexdigest()
    if h == info["sha"]:
        ok += 1
    else:
        bad += 1; print("MISMATCH", rel, os.path.getsize(p), info["size"])
print("ok %d  mismatch %d  missing %d  of %d" % (ok, bad, missing, len(man)))
