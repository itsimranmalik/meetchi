import csv, glob, hashlib, json, os, sys
m = json.load(open(sys.argv[1])); out = sys.argv[2]
got = {}
for rep in glob.glob(os.path.join(out, "Volume*_report.csv")):
    vol = os.path.basename(rep).split("_")[0]
    for r in csv.DictReader(open(rep, encoding="utf-8-sig")):
        if r.get("State") != "Existing" or not r["Saved as"] or r["Saved as"].startswith("FAILED"):
            continue
        got[r["Path"]] = hashlib.sha256(open(os.path.join(out, r["Saved as"]), "rb").read()).hexdigest()
ok = sum(1 for k, h in m.items() if got.get(k) == h)
print("exact %d of %d" % (ok, len(m)))
