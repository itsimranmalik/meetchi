"""Window: iPhone backup -> scan -> tick the WhatsApp files -> recover only those."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h

backup, dest = sys.argv[1], sys.argv[2]
os.environ["XDG_CONFIG_HOME"] = dest + "_cfg"
messagebox.showinfo = messagebox.showwarning = lambda *a, **k: None
messagebox.askyesno = lambda *a, **k: False
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
S = {"step": 0, "t0": time.time()}


def tick():
    s = S["step"]
    if s == 0:
        app.set_source(backup, "ios", "iPhone/iPad backup in " + backup)
        app.show("options"); app.dest.set(dest); app.start(); S["step"] = 1
    elif s == 1 and app.step == "results":
        print("rows:", len(app.items), "| deleted filter shown:", any(i["deleted"] for i in app.items))
        app.q.set("WhatsApp"); app.check_all(); print(app.sel_label.cget("text"))
        app.recover_checked(); S["step"] = 2
    elif s == 2 and app.step == "finish":
        print("finish:", app.body.winfo_children()[0].cget("text"))
        root.destroy(); return
    if time.time() - S["t0"] > 90:
        print("TIMEOUT", app.step); root.destroy(); return
    root.after(300, tick)


root.after(500, tick)
root.mainloop()
for dp, _, fs in os.walk(dest):
    for n in fs:
        if not n.endswith(".csv") and not n.startswith("."):
            print("FILE", os.path.relpath(os.path.join(dp, n), dest))
