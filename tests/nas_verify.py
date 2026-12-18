"""usage: nas_verify.py MANIFEST OUTDIR [--no-deleted]"""
import csv, glob, hashlib, json, os, sys, unicodedata
m = json.load(open(sys.argv[1], encoding="utf-8"))
out = sys.argv[2]
nf = lambda s: unicodedata.normalize("NFC", s)
got = {}
for rep in glob.glob(os.path.join(out, "Volume*_report.csv")):
    vol = os.path.basename(rep).split("_")[0]
    for r in csv.DictReader(open(rep, encoding="utf-8-sig")):
        if not r["Saved as"] or r["Saved as"].startswith("FAILED"):
            continue
        parts = nf(r["Path"]).split("/")
        if parts[0] not in ("Existing", "Deleted", "Snapshots", "Found"):
            parts = ["Existing"] + parts          # ext4 reports have no Existing/ prefix
        h = hashlib.sha256(open(os.path.join(out, vol, r["Saved as"]), "rb").read()).hexdigest()
        got[(parts[0], "/".join(parts[1:]))] = h
res = []
for kind, top in (("keep", "Existing"), ("deleted", "Deleted"), ("snapshot", "Snapshots")):
    want = m.get(kind, {})
    if not want:
        continue
    ok = sum(1 for rel, h in want.items() if got.get((top, nf(rel))) == h)
    bad = [rel for rel, h in want.items() if (top, nf(rel)) in got and got[(top, nf(rel))] != h]
    res.append("%s %d/%d exact%s" % (kind, ok, len(want), (" (%d differ: %s)" % (len(bad), bad[:2])) if bad else ""))
    for rel in list(want)[:200]:
        if (top, nf(rel)) not in got and kind == "keep":
            print("  missing:", rel)
            break
print(" | ".join(res))
