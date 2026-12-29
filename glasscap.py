#!/usr/bin/env python3
"""Glass Capture — records Google Glass screen, camera and mic at the same time into
three separate files on this laptop:  screen.mp4, camera.mp4, mic.m4a

- Screen: `adb shell screenrecord`, chained in 3-minute segments (Android's limit), joined with ffmpeg.
- Camera + mic: the headless com.glasscap helper service on the Glass (see android/).
Everything records on background threads; the window can be minimized or closed to the
background while recording continues.
"""
import datetime
import fcntl
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
APK = os.path.join(HERE, "glasscap.apk")
PKG = "com.glasscap"
SVC = PKG + "/.CapService"
REMOTE_ROOT = "/sdcard/GlassCap"
CONFIG = os.path.expanduser("~/.config/glasscap.json")
DEFAULT_OUT = os.path.expanduser("~/Videos/GlassCaptures")
SEG_LIMIT = 180  # screenrecord hard limit on Android 4.4


# ---------------------------------------------------------------- adb helpers
def adb(*args, timeout=30):
    try:
        r = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).replace("\r", "")
    except subprocess.TimeoutExpired:
        return -1, "timeout"


def shell(cmd, timeout=30):
    return adb("shell", cmd, timeout=timeout)[1]


def device_info():
    rc, out = adb("get-state", timeout=5)
    state = out.strip()
    if rc != 0:
        if "unauthorized" in out:
            return "unauthorized", "Glass connected but not authorized — accept the prompt on the Glass"
        return "none", "Glass not connected"
    batt = ""
    for line in shell("dumpsys battery", timeout=5).splitlines():
        if line.strip().startswith("level:"):
            batt = f", battery {line.split(':')[1].strip()}%"
    return state, f"Glass connected{batt}"


def remote_sizes(rdir):
    sizes = {}
    for line in shell(f"ls -l {rdir}").splitlines():
        parts = line.split()
        # toolbox: -rw-rw-r-- root sdcard_rw 375772918 2026-12-27 00:52 camera.mp4
        if len(parts) >= 7 and parts[0].startswith("-"):
            try:
                sizes[parts[-1]] = int(parts[3])
            except ValueError:
                pass
    return sizes


def laptop_mic_input():
    """ffmpeg input args for the laptop's built-in mic, or None.
    On the Pixelbook Go PipeWire doesn't expose the digital mic, so prefer the raw ALSA dmic."""
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        out = ""
    for line in out.splitlines():
        m = re.match(r"card (\d+): (\S+) .*device (\d+):", line)
        if m and "dmic" in m.group(2).lower():
            return ["-f", "alsa", "-channels", "2", "-sample_rate", "48000", "-i", f"hw:{m.group(1)},{m.group(3)}"]
    try:
        src = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        src = ""
    if src and not src.endswith(".monitor"):
        return ["-f", "pulse", "-i", src]
    return None


class LocalRec:
    """A recorder process running on this laptop (laptop camera or laptop mic)."""

    def __init__(self, name, cmd, path):
        self.name, self.path = name, path
        self.msg = "starting"
        self.t0 = time.time()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if "error" in line.lower():
                self.msg = "error: " + line.replace("laptopcam_error", "").strip()[:60]
            elif line == "laptopcam_started":
                self.msg = "recording"

    def state(self):
        size = os.path.getsize(self.path) if os.path.exists(self.path) else 0
        if self.proc.poll() is not None:
            return (self.msg if self.msg.startswith("error") else "error: stopped unexpectedly"), size
        if self.msg == "starting" and (size > 0 or time.time() - self.t0 > 3):
            self.msg = "recording"
        return self.msg, size

    def stop(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # both ffmpeg and laptopcam finalize on SIGINT
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


# ---------------------------------------------------------------- session
class Session:
    def __init__(self, out_root, log, laptop_cam=False, laptop_mic=False):
        self.laptop_cam, self.laptop_mic = laptop_cam, laptop_mic
        self.local = {}
        self.name = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.rdir = f"{REMOTE_ROOT}/{self.name}"
        self.ldir = os.path.join(out_root, self.name)
        self.log = log
        self.stop_evt = threading.Event()
        self.segments = []
        self.t0 = None
        self.screen_state = "starting"
        self.screen_thread = None

    def start(self):
        state, msg = device_info()
        if state != "device":
            raise RuntimeError(msg)
        if PKG not in shell(f"pm path {PKG}"):
            self.log("Installing Glass helper…")
            _, out = adb("install", "-r", APK, timeout=120)
            if "Success" not in out:
                raise RuntimeError("Could not install Glass helper: " + out.strip())
        shell(f"mkdir -p {self.rdir}")
        out = shell(f"am startservice -n {SVC} --es cmd start --es dir {self.rdir}")
        if "Error" in out or "Exception" in out:
            raise RuntimeError("Glass helper failed to start: " + out.strip())
        self.t0 = time.time()
        self.screen_thread = threading.Thread(target=self._screen_loop, daemon=True)
        self.screen_thread.start()
        self._start_local()

    def _start_local(self):
        os.makedirs(self.ldir, exist_ok=True)
        if self.laptop_cam:
            path = os.path.join(self.ldir, "camera2.mp4")
            self.local["camera2"] = LocalRec("camera2", [sys.executable, os.path.join(HERE, "laptopcam.py"), path], path)
        if self.laptop_mic:
            inp = laptop_mic_input()
            if inp is None:
                self.log("No laptop microphone found — skipping mic2.")
            else:
                path = os.path.join(self.ldir, "mic2.m4a")
                self.local["mic2"] = LocalRec("mic2", ["ffmpeg", "-y", "-loglevel", "error", *inp,
                                                       "-c:a", "aac", "-b:a", "128k", path], path)

    def _screen_loop(self):
        idx, fails = 0, 0
        while not self.stop_evt.is_set():
            name = f"screen_{idx:03d}.mp4"
            start = time.time()
            self.screen_state = "recording"
            try:
                subprocess.run(
                    ["adb", "shell", f"screenrecord --bit-rate 4000000 --time-limit {SEG_LIMIT} {self.rdir}/{name}"],
                    capture_output=True, timeout=SEG_LIMIT + 30)
            except subprocess.TimeoutExpired:
                pass
            end = time.time()
            if end - start > 2 or self.stop_evt.is_set():
                self.segments.append({"file": name, "start": start, "end": end})
                idx += 1
                fails = 0
            else:
                fails += 1
                self.screen_state = "error — retrying"
                if fails == 1:
                    self.log("Screen recording dropped (Glass disconnected?) — retrying…")
                self.stop_evt.wait(2)
        self.screen_state = "stopped"

    def _kill_screenrecord(self):
        for line in shell("ps").splitlines():
            if line.rstrip().endswith("screenrecord"):
                shell(f"kill -2 {line.split()[1]}")  # SIGINT lets it finalize the mp4

    def poll(self):
        status = shell(f"cat {self.rdir}/status")
        sizes = remote_sizes(self.rdir)

        def stream_state(prefix):
            st = "starting"
            for line in status.splitlines():
                ev = line.split(" ", 1)[1] if " " in line else ""
                if ev.startswith(prefix + "_started"):
                    st = "recording"
                elif ev.startswith(prefix + "_error"):
                    st = "error: " + ev[len(prefix) + 7:][:60]
            return st

        screen_bytes = sum(v for k, v in sizes.items() if k.startswith("screen_"))
        res = {
            "screen": (self.screen_state, screen_bytes),
            "camera": (stream_state("camera"), sizes.get("camera.mp4", 0)),
            "mic": (stream_state("mic"), sizes.get("mic.m4a", 0)),
        }
        for k, rec in self.local.items():
            res[k] = rec.state()
        return res

    def stop_and_save(self):
        self.stop_evt.set()
        for k, rec in self.local.items():
            self.log(f"Stopping {k}…")
            rec.stop()
        shell(f"am startservice -n {SVC} --es cmd stop")
        for _ in range(4):
            self._kill_screenrecord()
            self.screen_thread.join(timeout=5)
            if not self.screen_thread.is_alive():
                break
        deadline = time.time() + 20
        status = ""
        while time.time() < deadline:
            status = shell(f"cat {self.rdir}/status")
            if " stopped" in status:
                break
            time.sleep(0.5)
        else:
            self.log("Glass helper did not confirm stop; saving what exists.")

        os.makedirs(self.ldir, exist_ok=True)
        sizes = remote_sizes(self.rdir)
        all_ok = True
        for fname, size in sorted(sizes.items()):
            if fname == "status":
                continue
            self.log(f"Copying {fname} ({human(size)})…")
            local = os.path.join(self.ldir, fname)
            adb("pull", f"{self.rdir}/{fname}", local, timeout=3600)
            if not os.path.exists(local) or os.path.getsize(local) != size:
                all_ok = False
                self.log(f"  ! {fname} did not copy completely")

        screen_ok = self._join_screen()
        with open(os.path.join(self.ldir, ".session.json"), "w") as f:
            json.dump({"session": self.name, "laptop_start": self.t0,
                       "laptop_streams_start": {k: r.t0 for k, r in self.local.items()},
                       "screen_segments": self.segments,
                       "glass_status_log": status.splitlines()}, f, indent=1)

        if all_ok and screen_ok:
            shell(f"rm -r {self.rdir}")
        else:
            self.log(f"Kept the originals on the Glass in {self.rdir}")
        return self.ldir

    def _join_screen(self):
        segs = [s for s in self.segments if os.path.exists(os.path.join(self.ldir, s["file"]))
                and os.path.getsize(os.path.join(self.ldir, s["file"])) > 0]
        out = os.path.join(self.ldir, "screen.mp4")
        if not segs:
            self.log("No screen recording was captured.")
            return True
        if len(segs) == 1:
            os.replace(os.path.join(self.ldir, segs[0]["file"]), out)
            return True
        self.log(f"Joining {len(segs)} screen segments…")
        lst = os.path.join(self.ldir, ".segments.txt")
        with open(lst, "w") as f:
            for s in segs:
                p = os.path.join(self.ldir, s["file"]).replace("'", "'\\''")
                # duration = wall-clock length, keeps the screen timeline in sync even if the
                # Glass display was static (screenrecord writes no frames for a still screen)
                f.write(f"file '{p}'\nduration {s['end'] - s['start']:.3f}\n")
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                            "-i", lst, "-c", "copy", out], capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(out):
            os.remove(lst)
            for s in segs:
                os.remove(os.path.join(self.ldir, s["file"]))
            return True
        self.log("Could not join screen segments; kept them as screen_000.mp4, screen_001.mp4, …")
        self.log(r.stderr.strip()[:300])
        return False


# ---------------------------------------------------------------- GUI
COLORS = {"idle": "#9a9a9a", "recording": "#d93025", "starting": "#f2a600",
          "error": "#b00020", "stopped": "#9a9a9a", "ok": "#188038"}


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = self._load_cfg()
        self.state = "idle"
        self.session = None
        self.streams = {}
        self.dev_msg = "Checking for Glass…"
        self.dev_ok = False
        self.logq = queue.Queue()

        root.title("Glass Capture")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        pad = dict(padx=12, pady=4)

        self.dev_lbl = ttk.Label(root, text=self.dev_msg)
        self.dev_lbl.grid(row=0, column=0, columnspan=4, sticky="w", **pad)

        ttk.Label(root, text="Save to:").grid(row=1, column=0, sticky="w", **pad)
        self.out_var = tk.StringVar(value=self.cfg.get("out", DEFAULT_OUT))
        ttk.Entry(root, textvariable=self.out_var, width=38, state="readonly").grid(row=1, column=1, sticky="we")
        self.change_btn = ttk.Button(root, text="Change…", command=self.pick_dir)
        self.change_btn.grid(row=1, column=2, padx=4)
        ttk.Button(root, text="Open", command=self.open_dir).grid(row=1, column=3, padx=(0, 12))

        box = ttk.Frame(root)
        box.grid(row=2, column=0, columnspan=4, sticky="we", padx=12, pady=8)
        self.rows = {}
        streams = [("screen", "Screen"), ("camera", "Camera"), ("mic", "Mic"),
                   ("camera2", "Camera 2"), ("mic2", "Mic 2")]
        for i, (key, label) in enumerate(streams):
            dot = tk.Canvas(box, width=14, height=14, highlightthickness=0)
            dot.create_oval(2, 2, 12, 12, fill=COLORS["idle"], outline="", tags="d")
            dot.grid(row=i, column=0, padx=(0, 6), pady=2)
            src = "laptop" if key.endswith("2") else "Glass"
            ttk.Label(box, text=label, width=9).grid(row=i, column=1, sticky="w")
            ttk.Label(box, text=src, width=7, foreground="#777").grid(row=i, column=4, sticky="w", padx=(8, 0))
            st = ttk.Label(box, text="idle", width=30)
            st.grid(row=i, column=2, sticky="w")
            sz = ttk.Label(box, text="", width=10, anchor="e")
            sz.grid(row=i, column=3, sticky="e")
            self.rows[key] = (dot, st, sz)

        self.clock = ttk.Label(root, text="00:00:00", font=("TkFixedFont", 22))
        self.clock.grid(row=3, column=0, columnspan=2, sticky="w", padx=12)
        btns = ttk.Frame(root)
        btns.grid(row=3, column=2, columnspan=2, sticky="e", padx=12)
        self.start_btn = ttk.Button(btns, text="● Start", command=self.start)
        self.start_btn.pack(side="left", padx=4)
        self.stop_btn = ttk.Button(btns, text="■ Stop & Save", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left")

        opts = ttk.Frame(root)
        opts.grid(row=4, column=0, columnspan=4, sticky="w", **pad)
        self.cam2_var = tk.BooleanVar(value=self.cfg.get("laptop_cam", True))
        self.mic2_var = tk.BooleanVar(value=self.cfg.get("laptop_mic", True))
        self.min_var = tk.BooleanVar(value=self.cfg.get("minimize", True))
        self.opt_checks = [
            ttk.Checkbutton(opts, text="Also record laptop camera (camera2.mp4)",
                            variable=self.cam2_var, command=self._save_cfg),
            ttk.Checkbutton(opts, text="Also record laptop mic (mic2.m4a)",
                            variable=self.mic2_var, command=self._save_cfg),
            ttk.Checkbutton(opts, text="Minimize to background when recording starts",
                            variable=self.min_var, command=self._save_cfg),
        ]
        for c in self.opt_checks:
            c.pack(anchor="w")

        self.logbox = tk.Text(root, height=6, width=62, state="disabled", relief="flat",
                              font=("TkFixedFont", 9))
        self.logbox.grid(row=5, column=0, columnspan=4, padx=12, pady=(0, 12))

        threading.Thread(target=self._device_loop, daemon=True).start()
        self._tick()

    # -- config
    def _load_cfg(self):
        try:
            with open(CONFIG) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cfg(self):
        try:
            os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
            with open(CONFIG, "w") as f:
                json.dump({"out": self.out_var.get(), "minimize": self.min_var.get(),
                           "laptop_cam": self.cam2_var.get(), "laptop_mic": self.mic2_var.get()}, f)
        except Exception:
            pass

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.out_var.get())
        if d:
            self.out_var.set(d)
            self._save_cfg()

    def open_dir(self):
        d = self.session.ldir if (self.session and os.path.isdir(self.session.ldir)) else self.out_var.get()
        os.makedirs(d, exist_ok=True)
        subprocess.Popen(["xdg-open", d])

    def log(self, msg):
        self.logq.put(time.strftime("%H:%M:%S ") + msg)

    # -- background loops
    def _device_loop(self):
        while True:
            if self.state == "idle":
                state, self.dev_msg = device_info()
                self.dev_ok = state == "device"
            elif self.state == "recording" and self.session:
                try:
                    self.streams = self.session.poll()
                    state, msg = device_info()
                    self.dev_msg = msg if state == "device" else msg + " — camera/mic keep recording on the Glass"
                except Exception as e:
                    self.dev_msg = f"Status check failed: {e}"
            time.sleep(2)

    def _tick(self):
        while not self.logq.empty():
            self.logbox.configure(state="normal")
            self.logbox.insert("end", self.logq.get() + "\n")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
        self.dev_lbl.configure(text=self.dev_msg)

        if self.state == "recording" and self.session and self.session.t0:
            e = int(time.time() - self.session.t0)
            self.clock.configure(text=f"{e // 3600:02d}:{e % 3600 // 60:02d}:{e % 60:02d}")
        for key, (dot, st, sz) in self.rows.items():
            if self.state in ("recording", "saving") and key in self.streams:
                s, b = self.streams[key]
                color = COLORS["recording"] if s == "recording" else (
                    COLORS["error"] if s.startswith("error") else COLORS["starting"])
                st.configure(text=s)
                sz.configure(text=human(b) if b else "")
            elif self.state == "starting":
                color = COLORS["starting"]
                st.configure(text="starting…")
            else:
                color = COLORS["idle"]
                st.configure(text="idle" if self.state == "idle" else st.cget("text"))
            dot.itemconfigure("d", fill=color)

        self.start_btn.configure(state="normal" if self.state == "idle" and self.dev_ok else "disabled")
        self.stop_btn.configure(state="normal" if self.state == "recording" else "disabled")
        self.change_btn.configure(state="normal" if self.state == "idle" else "disabled")
        for c in self.opt_checks[:2]:
            c.configure(state="normal" if self.state == "idle" else "disabled")
        title = {"recording": "● REC — Glass Capture", "saving": "Saving… — Glass Capture"}
        self.root.title(title.get(self.state, "Glass Capture"))
        self.root.after(500, self._tick)

    # -- actions
    def start(self):
        if self.state != "idle":
            return
        self.state = "starting"
        self.streams = {}
        self.session = Session(self.out_var.get(), self.log,
                               laptop_cam=self.cam2_var.get(), laptop_mic=self.mic2_var.get())
        self.log(f"Starting session {self.session.name}")

        def run():
            try:
                self.session.start()
                self.state = "recording"
                self.log("Recording screen, camera and mic.")
                if self.min_var.get():
                    self.root.after(800, self.root.iconify)
            except Exception as e:
                self.log(f"Start failed: {e}")
                self.state = "idle"
        threading.Thread(target=run, daemon=True).start()

    def stop(self, then_quit=False):
        if self.state != "recording":
            return
        self.state = "saving"
        self.log("Stopping and copying files from the Glass…")

        def run():
            try:
                d = self.session.stop_and_save()
                self.log(f"Saved to {d}")
                notify("Glass Capture saved", d)
            except Exception as e:
                self.log(f"Save failed: {e}")
                notify("Glass Capture: save failed", str(e))
            self.state = "idle"
            self.root.after(0, self.root.deiconify)
            if then_quit:
                self.root.after(500, self.root.destroy)
        threading.Thread(target=run, daemon=True).start()

    def on_close(self):
        if self.state == "recording":
            ans = messagebox.askyesnocancel(
                "Glass Capture",
                "Recording is in progress.\n\nYes — stop, save and quit\n"
                "No — keep recording in the background (minimize)\nCancel — go back")
            if ans is True:
                self.stop(then_quit=True)
            elif ans is False:
                self.root.iconify()
        elif self.state in ("saving", "starting"):
            messagebox.showinfo("Glass Capture", "Please wait — still working with the Glass.")
        else:
            self.root.destroy()


def notify(title, body):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-i", "camera-video", title, body])


def main():
    if not shutil.which("adb"):
        print("adb is not installed (sudo apt install adb)", file=sys.stderr)
        sys.exit(1)
    lockdir = os.path.expanduser("~/.cache")
    os.makedirs(lockdir, exist_ok=True)
    lock = open(os.path.join(lockdir, "glasscap.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        notify("Glass Capture", "Already running — check your taskbar.")
        sys.exit(0)
    root = tk.Tk()
    try:
        root.iconphoto(True, tk.PhotoImage(file=os.path.join(HERE, "icon.png")))
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
