#!/usr/bin/env bash
# Доставить в контейнер то, что Dockerfile ставит после сборки текущего образа (идемпотентно).
set -u
pkgs=""
for p in time libgles-dev libva2 libva-drm2 libva-x11-2 libvdpau1; do
  dpkg -s "$p" >/dev/null 2>&1 || pkgs="$pkgs $p"
done
if [ -n "$pkgs" ]; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $pkgs >/dev/null 2>&1 \
    || { sudo apt-get update -q >/dev/null 2>&1; sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $pkgs >/dev/null 2>&1; }
  echo "доставлено apt:$pkgs"
fi
if ! python3 -c 'import sys,subprocess;v=subprocess.run(["cmake","--version"],capture_output=True,text=True).stdout.split()[2];sys.exit(0 if tuple(map(int,v.split(".")[:2]))>=(3,25) else 1)' 2>/dev/null; then
  sudo pip3 install -q "cmake>=3.25,<4" >/dev/null 2>&1 && echo "доставлено pip: cmake>=3.25"
fi
ls /usr/bin/time >/dev/null && echo "time ок"
hash -r; echo "cmake $(cmake --version | head -1 | awk '{print $3}') ($(command -v cmake))"
