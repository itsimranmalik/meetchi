"""Compare a recovery folder with mac_populate's manifest.
usage: mac_verify.py MANIFEST OUTDIR"""
import csv, glob, hashlib, json, os, sys, unicodedata

m = json.load(open(sys.argv[1], encoding="utf-8"))
out = sys.argv[2]
nf = lambda s: unicodedata.normalize("NFC", s)
got = {}            # (state, rel path) -> sha
for rep in glob.glob(os.path.join(out, "Volume*_report.csv")):
    vol = os.path.basename(rep).split("_")[0]
    for r in csv.DictReader(open(rep, encoding="utf-8-sig")):
        saved = r["Saved as"]
        if not saved or saved.startswith("FAILED"):
            got.setdefault(("failed", nf(r["Path"])), r["Saved as"] + " " + r["Condition"])
            continue
        parts = nf(r["Path"]).split("/")
        h = hashlib.sha256(open(os.path.join(out, vol, saved), "rb").read()).hexdigest()
        got[(parts[0], "/".join(parts[1:]))] = (h, r["Condition"])
ok = bad = miss = 0
for rel, h in m["keep"].items():
    g = got.get(("Existing", nf(rel)))
    if g and g[0] == h:
        ok += 1
    else:
        print("  existing problem:", rel, g or got.get(("failed", "Existing/" + nf(rel))))
        bad += g is not None
        miss += g is None
d_ok = d_bad = d_miss = 0
for rel, h in m["deleted"].items():
    g = got.get(("Deleted", nf(rel)))
    if g and g[0] == h:
        d_ok += 1
    elif g:
        d_bad += 1
        print("  deleted differs:", rel, g[1])
    else:
        d_miss += 1
print("existing exact %d/%d mismatch %d missing %d | deleted exact %d/%d differ %d not found %d"
      % (ok, len(m["keep"]), bad, miss, d_ok, len(m["deleted"]), d_bad, d_miss))
