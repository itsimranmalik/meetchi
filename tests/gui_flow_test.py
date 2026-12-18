"""Drive the step-by-step window end to end under a virtual display, with screenshots of every step.
xvfb-run -a -s "-screen 0 1366x900x24" python3 gui_flow_test.py SOURCE_IMAGE DEST SHOTDIR [BROKEN_IMAGE]"""
import json, os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import meetchi as h

src, dest, shots = sys.argv[1], sys.argv[2], sys.argv[3]
broken = sys.argv[4] if len(sys.argv) > 4 else None
os.makedirs(shots, exist_ok=True)
os.environ["XDG_CONFIG_HOME"] = os.path.join(shots, "cfg")
asked = []
messagebox.askyesno = lambda *a, **k: asked.append(a[1][:50]) or True
messagebox.showinfo = messagebox.showwarning = messagebox.showerror = lambda *a, **k: asked.append(a[1][:50])
root = tk.Tk()
app = h.App(root, tk, ttk, filedialog, messagebox)
S = {"step": 0, "t0": time.time(), "t": time.time()}


def shot(name):
    root.update()
    subprocess.run(["import", "-window", "root", os.path.join(shots, name)], check=False)


def wait_until(cond, nxt):
    if cond():
        S["step"] = nxt
        S["t"] = time.time()


def tick():
    s = S["step"]
    try:
        if s == 0:
            print("drives listed:", len(app.drives), [d["path"] for d in app.drives][:3])
            print("guard (source /dev/vda, dest /tmp):", h.same_disk("/dev/vda", "/tmp"), "| disk_of_path(/tmp):",
                  h.disk_of_path("/tmp"))
            shot("1_source.png")
            app.set_source(src, "image", "Disk image " + src, os.path.getsize(src))
            app.show("options")
            S["step"] = 1
        elif s == 1:
            app.dest.set(dest)
            shot("2_options.png")
            app.start()
            S["step"] = 2
        elif s == 2:
            if app.step == "run" and time.time() - S["t"] > 0.8 and not S.get("ran"):
                S["ran"] = True
                app.toggle_log()
                shot("3_run.png")
            wait_until(lambda: app.step == "results", 3)
        elif s == 3:
            root.update()
            print("results: %d items; categories:" % len(app.items),
                  {k: sum(1 for i in app.items if i["cat"] == k) for k in ("photos", "documents", "music", "videos", "other")})
            app.cat.set("photos"); app.fill()
            print("photos shown:", len(app.shown))
            app.sort_by("size"); app.sort_by("size")
            print("largest photo first:", app.shown[0]["name"], h.human(app.shown[0]["size"]))
            try:
                import PIL.ImageTk  # noqa: F401
                want = ".jpg"
            except ImportError:
                want = ".png"
            print("previewing a", want, "file")
            png = [iid for iid, i in app.row_item.items() if i["name"].endswith(want)]
            app.flist.selection_set(png[0]); app.on_file(); app.preview()
            S["step"] = 4
        elif s == 4:
            wait_until(lambda: str(app.open_btn.cget("state")) == "normal", 5)
        elif s == 5:
            shot("4_results_preview.png")
            app.check_all()
            app.cat.set("documents"); app.fill()
            first_doc = app.shown[0]
            app.toggle([iid for iid, i in app.row_item.items() if i is first_doc])
            print("ticked:", app.sel_label.cget("text"))
            app.recover_checked()
            S["step"] = 6
        elif s == 6:
            wait_until(lambda: app.step == "finish", 7)
        elif s == 7:
            shot("5_finish.png")
            files = [os.path.join(r, n) for r, _, fs in os.walk(dest) for n in fs
                     if not n.endswith((".csv", ".html")) and not n.startswith(".")]
            print("finish summary:", app.body.winfo_children()[0].cget("text"), "| files on disk:", len(files))
            print("session cleared:", not os.path.exists(app.session_file()))
            if broken:
                app.restart()
                app.set_source(broken, "image", "Disk image " + broken, os.path.getsize(broken))
                app.dest.set(dest + "_broken"); app.straight.set(True)
                app.show("options"); app.start()
                S["step"] = 8
            else:
                S["step"] = 99
        elif s == 8:
            wait_until(lambda: app.step == "finish", 9)
        elif s == 9:
            shot("6_finish_deepscan.png")
            print("broken drive asked:", [a for a in asked if "No readable" in a])
            print("broken drive summary:", app.body.winfo_children()[0].cget("text"))
            S["step"] = 99
        elif s == 99:
            root.destroy(); return
    except Exception as e:
        import traceback; traceback.print_exc(); root.destroy(); return
    if time.time() - S["t0"] > 240:
        print("TIMEOUT step", s, app.step); shot("timeout.png"); root.destroy(); return
    root.after(300, tick)


root.after(1200, tick)
root.mainloop()
