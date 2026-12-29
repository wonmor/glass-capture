# Glass Capture

A small Linux desktop app that records **Google Glass (Explorer Edition)** while you use it, and optionally the laptop's own camera and mic at the same time, saving each source as a separate file.

Used internally by **Orchestr Aerospace**.


| File | Source |
|---|---|
| `screen.mp4` | The Glass display (640×360) — what you see in the prism |
| `camera.mp4` | The Glass camera (1280×720, 30 fps, no audio) — what you're looking at |
| `mic.m4a` | The Glass microphone (AAC) |
| `camera2.mp4` | *Optional:* the laptop's front camera (960×540, 30 fps) |
| `mic2.m4a` | *Optional:* the laptop's built-in microphone (AAC) |

Recording runs in the background; the window minimizes when recording starts, and closing it mid-recording offers to keep going in the background.

```
~/Videos/GlassCaptures/2026-12-27_13-20-05/
    screen.mp4  camera.mp4  mic.m4a  camera2.mp4  mic2.m4a
```

## How it works

- **Laptop (`glasscap.py`, Python/Tkinter):** controls everything over `adb`. Records the Glass display with `adb shell screenrecord`, chained in 3-minute segments (Android 4.4's limit) and joined losslessly with ffmpeg. On stop, copies the files to the laptop, verifies sizes, and removes them from the Glass.
- **Glass (`android/`, `com.glasscap`):** a headless service — no UI, no launcher icon — that records the camera and mic when the laptop tells it to. It uses an invisible 1×1 overlay for the camera preview so whatever app is on the Glass display stays there. The service is only startable from `adb shell` (it requires the `DUMP` permission). The prebuilt `glasscap.apk` is installed onto the Glass automatically on first recording.

- **Laptop camera (`laptopcam.py`):** written for the **Pixelbook Go** (Intel IPU3 + imx208 sensor), which stock libcamera can't drive (see [pixelbook-go-camera](https://github.com/wonmor/pixelbook-go-camera) for a fix). It reads raw bayer frames with `v4l2-ctl`, converts to colour with its own auto-exposure and white balance, and encodes with ffmpeg. Other laptops' cameras won't work with it as-is.
- **Laptop mic:** recorded with ffmpeg straight from the ALSA digital-mic device (PipeWire doesn't expose it on the Pixelbook Go), falling back to the default PulseAudio/PipeWire input elsewhere.

## Requirements

- Google Glass Explorer Edition (XE, Android 4.4.2) with **Debug mode** on, connected by USB and authorized for USB debugging.
- Ubuntu / Debian-based Linux with Python 3.

## Install

```bash
git clone https://github.com/wonmor/glass-capture.git
cd glass-capture
./install.sh        # installs dependencies and adds a launcher to the app menu + desktop
```

Then open **Glass Capture**, check it says *Glass connected*, and press **● Start**.

## Tips

- The Glass display turns off when you're not wearing it; the screen recording will be black during that time.
- Pressing the Glass camera button while recording takes over the camera and interrupts `camera.mp4`.
- While the laptop camera is recording, nothing else (e.g. Howdy face unlock) can use it.
- If the USB cable is unplugged mid-recording, camera and mic keep recording on the Glass; the screen recording resumes when it's plugged back in.
- Long sessions make Glass hot; the OS may stop the camera if it overheats. Errors are shown in the window.
- A hidden `.session.json` in each folder records start times of each stream for syncing.

## Rebuilding the Glass helper

No Gradle or Android Studio needed:

```bash
sudo apt-get install -y openjdk-17-jdk-headless aapt dalvik-exchange zipalign apksigner android-sdk-platform-23
android/build.sh    # writes glasscap.apk
```

Note: a freshly built APK is signed with a new local key, so uninstall the old one first (`adb uninstall com.glasscap`).

## Trademarks

Google Glass is a trademark of Google LLC. This project is not affiliated with or endorsed by Google.

## License

MIT — see [LICENSE](LICENSE).
