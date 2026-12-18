"""An unfinished job is offered again when the window reopens, and carries on."""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h

src, dest, cfg = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["XDG_CONFIG_HOME"] = cfg
os.makedirs(os.path.join(cfg, "Meetchi"), exist_ok=True)
json.dump({"source": src, "kind": "image", "desc": "Disk image " + src, "size": 1, "dest": dest, "work": src,
           "queue": [["Recovering files", ["recover", src, dest, "--ext", "photos"], False]],
           "stage": "run", "time": "18 Dec 2026 01:10"}, open(os.path.join(cfg, "Meetchi", "session.json"), "w"))
asked = []
messagebox.askyesno = lambda *a, **k: asked.append(a[1]) or True
messagebox.showinfo = messagebox.showwarning = lambda *a, **k: None
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
t0 = time.time()


def tick():
    if app.step == "finish":
        print("offered:", asked[0].splitlines()[0] if asked else None)
        print("resumed with:", app.current[1][-1], "| finish:", app.body.winfo_children()[0].cget("text"))
        print("session cleared:", not os.path.exists(app.session_file()))
        root.destroy(); return
    if time.time() - t0 > 90:
        print("TIMEOUT", app.step); root.destroy(); return
    root.after(300, tick)


root.after(500, tick)
root.mainloop()
