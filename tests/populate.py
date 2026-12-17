"""Fill a mounted NTFS test volume with realistic files, record hashes, then delete some."""
import hashlib, json, os, random, subprocess, sys
from PIL import Image

M = sys.argv[1]
OUT = sys.argv[2]
rnd = random.Random(42)
manifest = {}


def rec(path, deleted=False):
    with open(path, "rb") as f:
        manifest[os.path.relpath(path, M)] = {"sha": hashlib.sha256(f.read()).hexdigest(),
                                              "size": os.path.getsize(path), "deleted": deleted}


def photo(path, w, h, fmt, **kw):
    img = Image.effect_noise((w, h), 60).convert("RGB")
    px = img.load()
    for y in range(0, h, 7):
        for x in range(0, w, 5):
            px[x, y] = (x % 256, y % 256, (x * y) % 256)
    img.save(path, fmt, **kw)


base = os.path.join(M, "Users", "Imran")
pics = os.path.join(base, "Pictures", "Holiday 2025 – Chennai")
docs = os.path.join(base, "Documents", "Work", "Lakehouse")
music = os.path.join(base, "Music")
for d in (pics, docs, music, os.path.join(base, "Videos")):
    os.makedirs(d, exist_ok=True)

for i in range(12):
    photo(os.path.join(pics, "IMG_%04d.jpg" % i), rnd.randint(800, 2000), rnd.randint(600, 1500), "JPEG",
          quality=90, progressive=(i % 3 == 0))
photo(os.path.join(pics, "screenshot.png"), 900, 700, "PNG")
photo(os.path.join(pics, "anim.gif"), 300, 200, "GIF")
photo(os.path.join(pics, "scan.bmp"), 400, 300, "BMP")
photo(os.path.join(base, "Pictures", "فوٹو 写真.jpg"), 640, 480, "JPEG")

import docx, openpyxl
from reportlab.pdfgen import canvas
d = docx.Document(); [d.add_paragraph("Runbook line %d " % i * 20) for i in range(200)]; d.save(os.path.join(docs, "Runbook.docx"))
wb = openpyxl.Workbook(); ws = wb.active
for r in range(1, 2000): ws.append([r, r * 2.5, "job_%d" % r])
wb.save(os.path.join(docs, "Incidents.xlsx"))
c = canvas.Canvas(os.path.join(docs, "Report.pdf"))
for p in range(30):
    c.drawString(72, 720, "Page %d" % p); c.showPage()
c.save()
for i in range(40):
    with open(os.path.join(docs, "note_%02d.txt" % i), "w") as f:
        f.write("small resident file %d\n" % i * (i + 1))

subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-t", "8",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", os.path.join(base, "Videos", "clip.mp4")], check=True)
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                "-c:a", "libmp3lame", "-b:a", "128k", "-id3v2_version", "3", "-metadata", "title=Test",
                os.path.join(music, "tone.mp3")], check=True)

# long deep path
deep = os.path.join(base, *["a very long folder name number %d" % i for i in range(8)])
os.makedirs(deep, exist_ok=True)
with open(os.path.join(deep, "deep file.txt"), "w") as f:
    f.write("deep" * 5000)

# heavily fragmented file: interleave writes of filler files, delete fillers, write big file into holes
frag = os.path.join(M, "frag"); os.makedirs(frag)
fill = []
for i in range(600):
    p = os.path.join(frag, "f%03d.bin" % i)
    with open(p, "wb") as f:
        f.write(os.urandom(rnd.choice([4096, 8192, 12288])))
    fill.append(p)
for p in fill[::2]:
    os.remove(p)
for p in fill[1::2]:
    with open(p, "rb") as f: data = f.read()
    manifest[os.path.relpath(p, M)] = {"sha": hashlib.sha256(data).hexdigest(), "size": len(data), "deleted": False}
with open(os.path.join(base, "Videos", "fragmented_big.bin"), "wb") as f:
    f.write(os.urandom(int(sys.argv[3]) if len(sys.argv) > 3 else 3 * 1024 * 1024))

# compressed folder
comp = os.path.join(base, "Compressed")
os.makedirs(comp)
subprocess.run(["setfattr", "-n", "system.ntfs_attrib_be", "-v", "0x00000800", comp], check=True)
with open(os.path.join(comp, "log.txt"), "w") as f:
    for i in range(30000):
        f.write("2026-12-17 INFO job %d finished ok rows=%d\n" % (i, i * 7))
with open(os.path.join(comp, "mixed.bin"), "wb") as f:
    f.write(os.urandom(70000) + b"A" * 200000 + os.urandom(5000))

# sparse
with open(os.path.join(base, "sparse.dat"), "wb") as f:
    f.seek(50 * 1024 * 1024); f.write(b"END OF SPARSE")

for root, dirs, files in os.walk(M):
    for n in files:
        p = os.path.join(root, n)
        if os.path.relpath(p, M) not in manifest:
            rec(p)

# deletions
to_delete = [os.path.join(pics, "IMG_%04d.jpg" % i) for i in (1, 4, 7)] + [os.path.join(docs, "Runbook.docx"),
             os.path.join(docs, "note_05.txt")]
for p in to_delete:
    manifest[os.path.relpath(p, M)]["deleted"] = True
    os.remove(p)
# delete a whole folder tree
gone = os.path.join(base, "Music")
for root, dirs, files in os.walk(gone):
    for n in files:
        manifest[os.path.relpath(os.path.join(root, n), M)]["deleted"] = True
subprocess.run(["rm", "-rf", gone], check=True)

json.dump(manifest, open(OUT, "w"), indent=1, ensure_ascii=False)
print(len(manifest), "files,", sum(v["deleted"] for v in manifest.values()), "deleted")
