"""Window: preview an iPhone backup, pick the WhatsApp files, copy only those."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h

backup, dest = sys.argv[1], sys.argv[2]
messagebox.showinfo = messagebox.showwarning = lambda *a, **k: None
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
st = {"step": 0, "t0": time.time(), "res": None}
orig = h.Results


class Spy(orig):
    def __init__(self, a, rows):
        super().__init__(a, rows); st["res"] = self


h.Results = Spy


def tick():
    if st["step"] == 0:
        app.source, app.source_kind = backup, "ios"
        app.dest.set(dest); app.mode.set("preview"); app.start(); st["step"] = 1
    elif st["step"] == 1 and st["res"]:
        r = st["res"]; print("rows found:", len(r.rows))
        r.q.set("WhatsApp"); r.select_all(); print("selected:", r.sel_label.cget("text")); r.recover(); st["step"] = 2
    elif st["step"] == 2 and app.job is None and "Finished" in app.phase.cget("text"):
        root.destroy(); return
    if time.time() - st["t0"] > 90:
        print("TIMEOUT", app.phase.cget("text")); root.destroy(); return
    root.after(300, tick)


root.after(500, tick)
root.mainloop()
for dp, _, fs in os.walk(dest):
    for n in fs:
        if not n.endswith(".csv") and not n.startswith("."):
            print("FILE", os.path.relpath(os.path.join(dp, n), dest))
