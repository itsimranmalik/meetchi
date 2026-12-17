"""GUI: destroyed file system -> offered deep scan; and Stop during cloning."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import hdd_recover as h

broken, big, work = sys.argv[1], sys.argv[2], sys.argv[3]
asked = []
messagebox.askyesno = lambda *a, **k: asked.append(a[1][:60]) or True
messagebox.showwarning = messagebox.showinfo = lambda *a, **k: print("DIALOG", a)
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
st = {"step": 0, "t0": time.time()}


def tick():
    s = st["step"]
    if s == 0:
        app.source, app.source_size = broken, os.path.getsize(broken)
        app.dest.set(os.path.join(work, "a")); app.mode.set("recover"); app.start(); st["step"] = 1
    elif s == 1 and app.job is None and "Finished" in app.phase.cget("text"):
        print("A asked:", asked)
        print("A phase:", app.phase.cget("text"))
        print("A carved:", sorted(os.listdir(os.path.join(work, "a", "Carved"))))
        # clone a 400 MB image, slowed down, and press Stop
        app.source, app.source_size = big, os.path.getsize(big)
        app.dest.set(os.path.join(work, "b")); app.mode.set("image")
        app.image_path.set(os.path.join(work, "b", "drive.img")); app.start()
        st["step"] = 2; st["t2"] = time.time()
    elif s == 2 and time.time() - st["t2"] > 1.5:
        app.stop(); st["step"] = 3
    elif s == 3 and app.job is None:
        print("B phase:", app.phase.cget("text"))
        print("B map exists:", os.path.exists(os.path.join(work, "b", "drive.img.map")))
        root.destroy(); return
    if time.time() - st["t0"] > 150:
        print("TIMEOUT", s, app.phase.cget("text")); root.destroy(); return
    root.after(300, tick)


root.after(500, tick)
root.mainloop()
