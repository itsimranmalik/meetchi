"""Run on GitHub's Windows and macOS machines: open each screen in a language/theme and save screenshots,
so the real rendering on those systems (Tamil text in particular) can be checked."""
import os, sys, tempfile, time
tmp = tempfile.mkdtemp()
os.environ["APPDATA"] = tmp
os.environ["XDG_CONFIG_HOME"] = tmp
if sys.platform == "darwin":
    os.environ["HOME"] = tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if sys.platform == "win32":
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)     # so the capture covers the whole window
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h
from PIL import ImageGrab

lang, theme, out = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(out, exist_ok=True)
h.save_settings({"lang": lang, "theme": theme})
messagebox.askyesno = lambda *a, **k: False
messagebox.showinfo = messagebox.showwarning = lambda *a, **k: None
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
root.geometry("1150x760+20+20")
root.lift()
root.attributes("-topmost", True)


def grab(name):
    for _ in range(5):
        root.update()
        time.sleep(0.2)
    x, y, w, hh = root.winfo_rootx(), root.winfo_rooty(), root.winfo_width(), root.winfo_height()
    ImageGrab.grab(bbox=(x, y, x + w, y + hh), all_screens=True).save(os.path.join(out, "%s_%s_%s.png" % (lang, theme, name)))


def run():
    grab("1_drives")
    app.set_source("drive.img", "image", "Disk image %s" % "drive.img", 0)
    app.show("options")
    grab("2_options")
    rows = []
    for i in range(30):
        rows.append(("Existing/Photos/IMG_%04d.jpg" % i, "Existing/Photos/IMG_%04d.jpg" % i, 1000000 + i * 1000,
                     "2026-12-17 20:21", "good" if i % 7 else "possibly overwritten 40%", True))
    app.rows = rows
    app.show("results")
    grab("3_results")
    app.show("run")
    app.set_phase(h.tr("Looking for files") + "\u2026")
    app.found_lbl.configure(text=h.tr("Found so far:") + "  1,204 " + h.tr("Photos").lower())
    grab("4_scan")
    root.destroy()


root.after(1500, run)
root.mainloop()
print("saved", sorted(os.listdir(out)))
