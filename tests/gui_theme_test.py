"""Every screen in Tamil and dark mode, live counts, and the health result window, with screenshots."""
import json, os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h

src, dest, shots, lang, theme = sys.argv[1:6]
os.makedirs(shots, exist_ok=True)
os.environ["XDG_CONFIG_HOME"] = os.path.join(shots, "cfg")
os.makedirs(os.path.join(shots, "cfg", "Meetchi"), exist_ok=True)
json.dump({"lang": lang, "theme": theme}, open(os.path.join(shots, "cfg", "Meetchi", "settings.json"), "w"))
messagebox.askyesno = lambda *a, **k: True
messagebox.showinfo = messagebox.showwarning = lambda *a, **k: None
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
S = {"step": 0, "t0": time.time()}


def shot(name):
    root.update()
    subprocess.run(["import", "-window", "root", os.path.join(shots, name)], check=False)


class FakeJob:
    def read_status(self):
        return {"health": {"verdict": "failing", "model": "WDC WD40EFRX-68N32N0", "items": [
            ["failing", "8 areas of the disk can't be read and are waiting to be replaced (pending sectors)."],
            ["warning", "The drive has already replaced 24 damaged areas (reallocated sectors)."],
            ["info", "It has been switched on for 21,000 hours in total (about 2.4 years)."]]}}


LOG = open(os.path.join(shots, "log.txt"), "w", buffering=1)
print = lambda *a: LOG.write(" ".join(str(x) for x in a) + "\n")


def tick():
    try:
        _tick()
    except Exception:
        import traceback
        LOG.write(traceback.format_exc())
        root.destroy()


def _tick():
    s = S["step"]
    if s == 0:
        shot("1_source.png")
        app.health_win = tk.Toplevel(root); app.health_job = FakeJob(); app.health_done(0)
        app.health_win.geometry("+520+260")
        S["step"] = 1
    elif s == 1:
        shot("1b_health.png")
        print("health set behaviour:", app.behaviour.get())
        app.health_win.destroy()
        app.set_source(src, "image", "Disk image %s" % src, os.path.getsize(src))
        app.show("options"); app.dest.set(dest); app.straight.set(False)
        shot("2_options.png")
        app.start(); S["step"] = 2
    elif s == 2 and app.step == "run" and app.found_lbl.winfo_exists() and app.found_lbl.cget("text"):
        shot("3_run.png"); print("found label:", app.found_lbl.cget("text")); S["step"] = 3
    elif s in (2, 3) and app.step == "results":
        if s == 2:
            print("found label: (scan finished before a status update)")
        app.cat.set("photos"); app.fill(); app.check_all()
        shot("4_results.png"); app.recover_checked(); S["step"] = 4
    elif s == 4 and app.step == "finish":
        shot("5_finish.png")
        print("finish:", app.body.winfo_children()[0].cget("text"))
        root.destroy(); return
    LOG.write("step %s app.step %s found=%r\n" % (s, app.step, app.found_lbl.cget("text") if getattr(app, "found_lbl", None) and app.found_lbl.winfo_exists() else None)) if int(time.time() * 2) % 20 == 0 else None
    if time.time() - S["t0"] > 200:
        print("TIMEOUT", s, app.step); shot("timeout.png"); root.destroy(); return
    root.after(150, tick)


root.after(1500, tick)
root.mainloop()
