"""Deep scan naming: files with dates, cameras, titles and tags packed into a raw image, then carved."""
import hashlib, io, os, random, shutil, subprocess, sys
from PIL import Image

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
W = "/tmp/naming"
shutil.rmtree(W, ignore_errors=True); os.makedirs(W + "/src")
rnd = random.Random(9)


def jpeg(make=None, model=None, date=None, size=(800, 600)):
    img = Image.effect_noise(size, 40).convert("RGB")
    ex = Image.Exif()
    if make: ex[0x010F] = make
    if model: ex[0x0110] = model
    if date: ex.get_ifd(0x8769)[0x9003] = date
    b = io.BytesIO(); img.save(b, "JPEG", quality=85, exif=ex.tobytes() if (make or date) else b""); return b.getvalue()


files = {
    "canon.jpg": jpeg("Canon", "Canon EOS 80D", "2024:07:03 10:59:12"),
    "canon_same_second.jpg": jpeg("Canon", "Canon EOS 80D", "2024:07:03 10:59:12", (640, 480)),
    "iphone.jpg": jpeg("Apple", "iPhone 13", "2025:01:15 18:04:33"),
    "noexif.jpg": jpeg(),
}
b = io.BytesIO(); ex = Image.Exif(); ex[0x0110] = "Pixel 8"; ex[0x010F] = "Google"; ex.get_ifd(0x8769)[0x9003] = "2023:05:20 07:15:00"
Image.effect_noise((500, 400), 40).convert("RGB").save(b, "PNG", exif=ex.tobytes()); files["pixel.png"] = b.getvalue()

for name, fmt, date in (("clip.mp4", "mp4", "2023-12-25T09:30:00Z"), ("clip.mov", "mov", "2022-08-14T16:45:10Z")):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-metadata", "creation_time=" + date,
                    W + "/src/" + name], check=True)
    files[name] = open(W + "/src/" + name, "rb").read()
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=500:duration=15",
                "-c:a", "libmp3lame", "-b:a", "96k", "-id3v2_version", "3", "-metadata", "title=Raja Raja Chozhan",
                "-metadata", "artist=Ilaiyaraaja", W + "/src/song.mp3"], check=True)
files["song.mp3"] = open(W + "/src/song.mp3", "rb").read()

import docx, openpyxl, datetime
d = docx.Document(); d.add_paragraph("Runbook text " * 200)
d.core_properties.title = "Lakehouse Incident Runbook"; d.core_properties.author = "Mohammed Imran Malik"
d.core_properties.created = datetime.datetime(2026, 3, 1, 9, 0, 0)
bb = io.BytesIO(); d.save(bb); files["runbook.docx"] = bb.getvalue()
wb = openpyxl.Workbook(); wb.active.append(["a", 1]); wb.properties.title = "Household Budget 2027"; wb.properties.creator = ""
bb = io.BytesIO(); wb.save(bb); files["budget.xlsx"] = bb.getvalue()
from reportlab.pdfgen import canvas
for name, title in (("report.pdf", "Quarterly Report"), ("tamil.pdf", "மீட்சி அறிக்கை")):
    bb = io.BytesIO(); c = canvas.Canvas(bb); c.setTitle(title); c.setAuthor("Imran")
    c.drawString(72, 720, "page"); c.showPage(); c.save(); files[name] = bb.getvalue()

with open(W + "/raw.img", "wb") as out:
    for n, data in files.items():
        out.write(os.urandom(512 * rnd.randint(1, 50))); out.write(data); out.write(os.urandom((-len(data)) % 512))
    out.write(os.urandom(1 << 20))

r = subprocess.run([sys.executable, os.path.join(HERE, "meetchi.py"), "carve", W + "/raw.img", W + "/out"],
                   capture_output=True, text=True)
print("\n".join(l for l in r.stdout.replace("\r", "\n").splitlines() if l.startswith(("Carved", "Named"))))
got = {}
for root, _, fs in os.walk(W + "/out"):
    for n in fs:
        if not n.endswith(".csv"):
            p = os.path.join(root, n)
            got[hashlib.sha256(open(p, "rb").read()).hexdigest()] = os.path.relpath(p, W + "/out")
for n, data in files.items():
    print("%-24s -> %s" % (n, got.get(hashlib.sha256(data).hexdigest(), "NOT FOUND")))
