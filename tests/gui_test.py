"""Drive the graphical interface under a virtual display: preview scan, pick files, recover them.
Run: xvfb-run -s "-screen 0 1280x900x24" python3 gui_test.py SOURCE_IMAGE DEST SHOTDIR"""
import os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import hdd_recover as h

src, dest, shots = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(shots, exist_ok=True)
answers = {"askyesno": True}
messagebox.askyesno = lambda *a, **k: answers["askyesno"]
messagebox.showwarning = messagebox.showinfo = lambda *a, **k: print("DIALOG", a)
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
state = {"step": 0, "t0": time.time(), "results": None}
orig_results = h.Results


class SpyResults(orig_results):
    def __init__(self, app_, rows):
        super().__init__(app_, rows)
        state["results"] = self


h.Results = SpyResults


def shot(name):
    root.update()
    subprocess.run(["import", "-window", "root", os.path.join(shots, name)], check=False)


def tick():
    s = state["step"]
    if s == 0:
        app.source, app.source_size = src, os.path.getsize(src)
        app.source_label.configure(text="Image: %s" % src)
        app.dest.set(dest)
        app.mode.set("preview")
        app.on_mode()
        shot("1_main.png")
        app.start()
        state["step"] = 1
    elif s == 1 and state["results"] is not None:
        root.after(500)
        r = state["results"]
        shot("2_results.png")
        r.show.set("deleted"); r.fill()
        print("deleted rows shown:", len(r.tree.get_children()))
        r.show.set("good"); r.fill()
        r.q.set("DCIM")
        r.select_all()
        print("selected:", r.sel_label.cget("text"))
        shot("3_selected.png")
        r.recover()
        state["step"] = 2
    elif s == 2 and app.job is None and "Finished" in app.phase.cget("text"):
        shot("4_done.png")
        print("PHASE:", app.phase.cget("text"))
        root.destroy()
        return
    if time.time() - state["t0"] > 120:
        print("TIMEOUT at step", s, app.phase.cget("text"))
        shot("timeout.png")
        root.destroy()
        return
    root.after(300, tick)


root.after(800, tick)
root.mainloop()
for dp, dn, fn in os.walk(dest):
    for n in fn:
        if not n.endswith(".csv") and not n.startswith("."):
            print("FILE", os.path.relpath(os.path.join(dp, n), dest))
