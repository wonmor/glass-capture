#!/usr/bin/env python3
"""Records the Pixelbook Go (IPU3 + imx208) front camera to an H.264 mp4.

libcamera can't drive the imx208, so this reads raw IPU3-packed 10-bit bayer frames
from ipu3-cio2 with v4l2-ctl, bins 2x2 to RGB (968x548 -> 960x540), runs simple
auto-exposure (sensor exposure/gain) + gray-world white balance + gamma, and pipes
the frames to ffmpeg with wall-clock timestamps (constant 30 fps output).

Usage: laptopcam.py OUTPUT.mp4      (stop with SIGINT/SIGTERM; the file is finalized)
       laptopcam.py --probe         (exit 0 if the camera delivers a frame)
"""
import os
import select
import signal
import subprocess
import sys
import time

import numpy as np

MEDIA = "/dev/media0"
VIDEO = "/dev/video0"
SENSOR = "/dev/v4l-subdev6"
W, H, BPL = 1936, 1096, 2496
FRAME = BPL * H
OUT_W, OUT_H = 960, 540
BLACK = 64
EXP_MIN, EXP_MAX, GAIN_MAX = 4, 1130, 224

# IPU3 packing: 25 ten-bit pixels in every 32 bytes
_off = np.arange(25) * 10
_BYTE, _SHIFT = (_off // 8), (_off % 8).astype(np.uint16)


def _run(*cmd):
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def bayer(buf):
    a = np.frombuffer(buf, np.uint8, FRAME).reshape(H, BPL // 32, 32).astype(np.uint16)
    px = ((a[:, :, _BYTE] >> _SHIFT) | (a[:, :, _BYTE + 1] << (8 - _SHIFT))) & 0x3FF
    return px.reshape(H, -1)[:, :W]


class Cam:
    def __init__(self):
        self.exposure, self.gain = 800, 120
        self.wb = np.array([1.0, 1.0, 1.0], np.float32)  # B, G, R gains
        self.lut = (255 * (np.arange(1024) / 1023.0) ** (1 / 2.2)).astype(np.uint8)
        _run("media-ctl", "-d", MEDIA, "-l", '"imx208 2-0010":0->"ipu3-csi2 0":0[1]')
        _run("media-ctl", "-d", MEDIA, "-V", f'"ipu3-csi2 0":0 [fmt:SRGGB10_1X10/{W}x{H}]')
        _run("v4l2-ctl", "-d", VIDEO, f"--set-fmt-video=width={W},height={H},pixelformat=ip3r")
        self._sensor()
        self.proc = subprocess.Popen(
            ["v4l2-ctl", "-d", VIDEO, "--stream-mmap", "--stream-count=0", "--stream-to=-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)

    def _sensor(self):
        _run("v4l2-ctl", "-d", SENSOR, "-c",
             f"exposure={self.exposure},analogue_gain={self.gain},digital_gain=0")

    def raw(self, timeout=3.0):
        fd = self.proc.stdout.fileno()
        chunks, got = [], 0
        deadline = time.monotonic() + timeout
        while got < FRAME:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                return None
            b = os.read(fd, FRAME - got)
            if not b:
                return None
            chunks.append(b)
            got += len(b)
        return b"".join(chunks)

    def frame(self, buf, n):
        b = bayer(buf).astype(np.float32) - BLACK
        r = b[0::2, 0::2]
        g = (b[0::2, 1::2] + b[1::2, 0::2]) * 0.5
        bl = b[1::2, 1::2]
        y0, x0 = (r.shape[0] - OUT_H) // 2, (r.shape[1] - OUT_W) // 2  # centre-crop 968x548 -> 960x540
        img = np.stack([bl, g, r], axis=-1)[y0:y0 + OUT_H, x0:x0 + OUT_W]  # BGR

        if n % 5 == 0:  # update AE / WB a few times a second
            sample = img[::8, ::8]
            means = sample.reshape(-1, 3).mean(axis=0)
            target_wb = means[1] / np.maximum(means, 1.0)
            self.wb = 0.8 * self.wb + 0.2 * np.clip(target_wb, 0.5, 3.0).astype(np.float32)
            self._ae(float(means[1]))

        img = np.clip(img * self.wb, 0, 1023).astype(np.uint16)
        return np.ascontiguousarray(self.lut[img])

    def _ae(self, mean):
        ratio = 180.0 / max(mean, 1.0)  # target mid-grey in 10-bit linear
        if 0.8 < ratio < 1.25:
            return
        ratio = min(max(ratio, 0.5), 2.0)
        total = self.exposure * (1 + self.gain / 32) * ratio
        exp = min(max(int(total), EXP_MIN), EXP_MAX)
        gain = int(min(max((total / exp - 1) * 32, 0), GAIN_MAX))
        if (exp, gain) != (self.exposure, self.gain):
            self.exposure, self.gain = exp, gain
            self._sensor()

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(2)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cam = Cam()
    if sys.argv[1] == "--probe":
        ok = cam.raw() is not None
        cam.close()
        sys.exit(0 if ok else 1)

    out = sys.argv[1]
    stop = {"v": False}
    signal.signal(signal.SIGINT, lambda *a: stop.update(v=True))
    signal.signal(signal.SIGTERM, lambda *a: stop.update(v=True))

    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{OUT_W}x{OUT_H}",
         "-use_wallclock_as_timestamps", "1", "-i", "-",
         "-fps_mode", "cfr", "-r", "30",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", out],
        stdin=subprocess.PIPE)
    n, fails = 0, 0
    print("laptopcam_started", flush=True)
    try:
        while not stop["v"]:
            buf = cam.raw()
            if buf is None:
                fails += 1
                if fails >= 3:
                    print("laptopcam_error no frames from camera", flush=True)
                    break
                cam.close()
                time.sleep(0.3)
                cam = Cam()
                continue
            fails = 0
            ff.stdin.write(cam.frame(buf, n).tobytes())
            n += 1
    except BrokenPipeError:
        print("laptopcam_error encoder stopped", flush=True)
    finally:
        cam.close()
        try:
            ff.stdin.close()
        except Exception:
            pass
        ff.wait()
        print(f"laptopcam_stopped frames={n}", flush=True)


if __name__ == "__main__":
    main()
