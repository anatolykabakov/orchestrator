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
# adas-spec — последний с Nexus: в бэгах новые поля (04.12: mono_ts_us с 1.28.0), образ держит версию своей сборки
# (1.27.0); читатель бэгов берёт установленную схему, если она шире схемы бэга. Нет сети — как есть.
# --no-deps: 1.28+ требует protobuf==6.30.1, в образе 7.x (на нём работают 1.27–1.29 — проверено 04.12)
old=$(python3 -c 'import importlib.metadata as m;print(m.version("adas_spec"))' 2>/dev/null || echo "-")
timeout 90 sudo pip3 install -q -U --no-deps --extra-index-url https://nexus.adas.e-kama.com/repository/adas-pypi/simple/ \
  adas-spec >/dev/null 2>&1 || true
new=$(python3 -c 'import importlib.metadata as m;print(m.version("adas_spec"))' 2>/dev/null || echo "-")
[ "$old" = "$new" ] && echo "adas-spec $new" || echo "adas-spec $old → $new"
# графики и выгрузки по бэгам (orcbags bag_plot/bag_export): apt-matplotlib собран под numpy 1.x, а в ~/.local
# numpy 2.x — не импортируется. 04.12: `pip install --user matplotlib` apt-версию счёл установленной и ничего не
# поставил — поэтому -I --no-deps: matplotlib + то, что из apt не годится (contourpy под numpy 2 нет, pyparsing 2.4
# без one_of); остальные зависимости (pillow, kiwisolver, cycler, fonttools, dateutil) — apt. «Доставлено» — по импорту.
mpl_ok() { python3 -W ignore -c 'import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot' >/dev/null 2>&1; }
if ! mpl_ok; then
  timeout 300 pip3 install -q --user -I --no-deps "matplotlib>=3.8,<3.11" "contourpy>=1.2,<1.4" "pyparsing>=3.1,<4" \
    >/dev/null 2>&1
  mpl_ok && echo "доставлено pip: matplotlib" || echo "matplotlib НЕ импортируется — bag_plot не работает"
fi
# rerun-sdk — версия вьюера replay (rerun_sdk/0.35.0)
if ! python3 -c 'import rerun' >/dev/null 2>&1; then
  timeout 300 pip3 install -q --user "rerun-sdk==0.35.0" >/dev/null 2>&1
  python3 -c 'import rerun' >/dev/null 2>&1 && echo "доставлено pip: rerun-sdk 0.35.0" || echo "rerun НЕ импортируется — rrd нет"
fi
ls /usr/bin/time >/dev/null && echo "time ок"
hash -r; echo "cmake $(cmake --version | head -1 | awk '{print $3}') ($(command -v cmake))"
