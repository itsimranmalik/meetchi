"""Build FAT12/16/32 and exFAT test images with deleted files, run the tool, compare hashes."""
import hashlib, os, random, shutil, subprocess, sys, json, time

W = "/tmp/fat"
shutil.rmtree(W, ignore_errors=True); os.makedirs(W)
rnd = random.Random(5)
TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "meetchi.py")


def sh(*a, **k):
    return subprocess.run(a, check=True, capture_output=True, text=True, **k)


def mbr_wrap(part, out, ptype):
    size = os.path.getsize(part)
    mbr = bytearray(512)
    e = bytearray(16); e[4] = ptype; e[8:12] = (2048).to_bytes(4, "little"); e[12:16] = (size // 512).to_bytes(4, "little")
    mbr[446:462] = e; mbr[510:512] = b"\x55\xaa"
    with open(out, "wb") as f:
        f.write(mbr); f.write(bytes(2048 * 512 - 512))
        with open(part, "rb") as p: shutil.copyfileobj(p, f)
        f.write(bytes(1 << 20))


def files_for(prefix, n_small):
    out = {}
    out["DCIM/100CANON/IMG_%04d.JPG" % 1] = os.urandom(300000)
    out["DCIM/100CANON/IMG_%04d.JPG" % 2] = os.urandom(150000)
    out["Documents/Quarterly report – final version.docx"] = os.urandom(70000)
    out["Documents/notes.txt"] = b"hello\n" * 50
    out["Documents/Sub folder/deep/Ünïcödé 名前.pdf"] = os.urandom(90000)
    out["empty.txt"] = b""
    for i in range(n_small):
        out["small/file_with_a_long_name_%03d.bin" % i] = os.urandom(rnd.randint(100, 9000))
    return out


def find(root, path):
    """Locate path under root, ignoring case and a lost first letter of deleted 8.3 names."""
    cur = root
    for part in path.split("/"):
        if not os.path.isdir(cur):
            return os.path.join(root, path)
        names = os.listdir(cur)
        hit = [n for n in names if n == part] or [n for n in names if n.lower() == part.lower()] or \
              [n for n in names if n.startswith("_") and n[1:].lower() == part[1:].lower()]
        if not hit:
            return os.path.join(root, path)
        cur = os.path.join(cur, hit[0])
    return cur


def run_case(name, kind):
    d = os.path.join(W, name); os.makedirs(d)
    img = os.path.join(d, "part.img")
    man = {}
    if kind in ("fat12", "fat16", "fat32"):
        size = {"fat12": 4, "fat16": 64, "fat32": 300}[kind]
        sh("truncate", "-s", "%dM" % size, img)
        sh("mkfs.vfat", "-F", kind[3:], "-s", "2" if kind == "fat12" else "8" if kind == "fat32" else "4", img)
        env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
        files = files_for(name, 5 if kind == "fat12" else 60)
        if kind == "fat12":
            files = {k: v[:20000] for k, v in files.items()}
        made = set()
        for path, data in files.items():
            parts = path.split("/")
            for i in range(1, len(parts)):
                sub = "/".join(parts[:i])
                if sub not in made:
                    subprocess.run(["mmd", "-i", img, "::/" + sub], env=env, capture_output=True); made.add(sub)
            tmp = os.path.join(d, "tmp.bin"); open(tmp, "wb").write(data)
            subprocess.run(["mcopy", "-i", img, tmp, "::/" + path], env=env, check=True)
            man[path] = {"sha": hashlib.sha256(data).hexdigest(), "deleted": False}
        # fragmented big file: delete every other small file, then write a big file into the holes
        if kind != "fat12":
            smalls = sorted(k for k in files if k.startswith("small/"))
            for k in smalls[::2]:
                subprocess.run(["mdel", "-i", img, "::/" + k], env=env, check=True)
                man[k]["deleted"] = True; man[k]["fragile"] = True   # holes get reused below
            big = os.urandom(200000); open(tmp, "wb").write(big)
            subprocess.run(["mcopy", "-i", img, tmp, "::/fragmented.bin"], env=env, check=True)
            man["fragmented.bin"] = {"sha": hashlib.sha256(big).hexdigest(), "deleted": False}
        # deletions after that, so their clusters stay intact
        for k in ("DCIM/100CANON/IMG_0002.JPG", "Documents/notes.txt"):
            subprocess.run(["mdel", "-i", img, "::/" + k], env=env, check=True); man[k]["deleted"] = True
        subprocess.run(["mdeltree", "-i", img, "::/Documents/Sub folder"], env=env, check=True)
        man["Documents/Sub folder/deep/Ünïcödé 名前.pdf"]["deleted"] = True
    else:
        sh("truncate", "-s", "300M", img)
        sh("mkfs.exfat", img)
        mnt = os.path.join(d, "m"); os.makedirs(mnt)
        loop = sh("losetup", "-f", "--show", img).stdout.strip()
        sh("mount.exfat-fuse", loop, mnt)
        files = files_for(name, 60)
        for path, data in files.items():
            p = os.path.join(mnt, path); os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(data)
            man[path] = {"sha": hashlib.sha256(data).hexdigest(), "deleted": False}
        smalls = sorted(k for k in files if k.startswith("small/"))
        for k in smalls[::2]:
            os.remove(os.path.join(mnt, k)); man[k]["deleted"] = True; man[k]["fragile"] = True
        big = os.urandom(2000000); open(os.path.join(mnt, "fragmented.bin"), "wb").write(big)
        man["fragmented.bin"] = {"sha": hashlib.sha256(big).hexdigest(), "deleted": False}
        for k in ("DCIM/100CANON/IMG_0002.JPG", "Documents/notes.txt"):
            os.remove(os.path.join(mnt, k)); man[k]["deleted"] = True
        shutil.rmtree(os.path.join(mnt, "Documents", "Sub folder"))
        man["Documents/Sub folder/deep/Ünïcödé 名前.pdf"]["deleted"] = True
        sh("umount", mnt); sh("losetup", "-d", loop)
    disk = img
    if kind in ("fat32", "exfat"):
        disk = os.path.join(d, "disk.img"); mbr_wrap(img, disk, 0x0C if kind == "fat32" else 0x07)
    out = os.path.join(d, "out")
    r = subprocess.run([sys.executable, TOOL, "recover", disk, out], capture_output=True, text=True)
    lines = [l for l in r.stdout.replace("\r", "\n").splitlines() if "files found" in l or "Recovered" in l or "FAT" in l]
    ok = bad = miss = frag_ok = frag_total = 0
    problems = []
    for path, info in man.items():
        p = find(os.path.join(out, "Volume1", "Deleted" if info["deleted"] else "Existing"), path)
        if info.get("fragile"):
            frag_total += 1
            if os.path.exists(p) and hashlib.sha256(open(p, "rb").read()).hexdigest() == info["sha"]:
                frag_ok += 1
            continue
        if not os.path.exists(p):
            miss += 1; problems.append("MISSING " + path); continue
        if hashlib.sha256(open(p, "rb").read()).hexdigest() == info["sha"]:
            ok += 1
        else:
            bad += 1; problems.append("MISMATCH " + path)
    print("%-6s %s | exact %d/%d  mismatch %d  missing %d | deleted-then-overwritten %d/%d intact" % (
        name, " ".join(l.strip() for l in lines[:2]), ok, ok + bad + miss, bad, miss, frag_ok, frag_total))
    for p in problems[:8]:
        print("   ", p)
    if r.returncode:
        print(r.stderr[-2000:])
    return out


for n, k in (("fat12", "fat12"), ("fat16", "fat16"), ("fat32", "fat32"), ("exfat", "exfat")):
    run_case(n, k)
