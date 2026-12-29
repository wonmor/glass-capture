#!/bin/bash
# Installs dependencies and adds Glass Capture to the app menu and desktop.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
sudo apt-get install -y adb ffmpeg python3-tk python3-numpy v4l-utils alsa-utils
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/glass-capture.desktop <<DESK
[Desktop Entry]
Type=Application
Name=Glass Capture
Comment=Record Google Glass screen, camera and mic
Exec=python3 $DIR/glasscap.py
Icon=camera-video
Terminal=false
Categories=AudioVideo;Recorder;
DESK
DESKTOP="$(xdg-user-dir DESKTOP 2>/dev/null || echo ~/Desktop)"
if [ -d "$DESKTOP" ]; then
  cp ~/.local/share/applications/glass-capture.desktop "$DESKTOP/"
  chmod +x "$DESKTOP/glass-capture.desktop"
  gio set "$DESKTOP/glass-capture.desktop" metadata::trusted true 2>/dev/null || true
fi
echo "Installed. Launch 'Glass Capture' from the app menu or desktop."
