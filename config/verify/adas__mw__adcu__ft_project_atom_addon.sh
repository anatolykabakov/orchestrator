#!/usr/bin/env bash
# verify ft_project_atom_addon: репа без сборки — конфиги и ассеты, которые adcu разворачивает на целевую
# (script/intermediates.sh). Проверяем то, что ломает старт atom_app/нод, а не стиль:
#  - etc/aw/*.cfg (конфиги appware, синтаксис — configs/README.md; прочие .cfg — свои форматы, не трогаем): логическая строка (с переносами `\`) — `ключ = значение`,
#    скобки/кавычки сбалансированы, ключ не повторяется, нет маркеров конфликта; пулы потоков —
#    `<имя>_thread_parameters` и `<имя>_nodes` парой (иначе appware ругается на Startup() или нода в пуле
#    по умолчанию);
#  - *.json разбирается, *.xml корректен, *.sh — `bash -n`.
set -uo pipefail
python3 - <<'PY'
import glob, json, re, subprocess, sys
import xml.etree.ElementTree as ET

bad = []
roots = [p for p in ("addon", "addon_dev", "addon_prod", "addon_validation", "scripts", "tools") if glob.os.path.isdir(p)]
files = lambda ext: [f for r in roots for f in glob.glob(f"{r}/**/*.{ext}", recursive=True)]
KEY = re.compile(r"^[A-Za-z_][\w.-]*$")
PAIRS = {"[": "]", "{": "}", "(": ")"}

def balanced(v):
    st, q = [], None
    for ch in v:
        if q:
            if ch == q: q = None
            continue
        if ch in "\"'": q = ch
        elif ch in PAIRS: st.append(PAIRS[ch])
        elif ch in PAIRS.values():
            if not st or st.pop() != ch: return False
    return not st and q is None

AW_CFG = [f for f in files("cfg") if "/etc/aw/" in f]
for f in AW_CFG:
    text = open(f, encoding="utf-8", errors="replace").read()
    if re.search(r"^(<<<<<<<|=======|>>>>>>>)( |$)", text, re.M):
        bad.append(f"{f}: маркер конфликта"); continue
    keys, logical, start = {}, "", 0
    for i, line in enumerate(text.splitlines() + [""], 1):
        if not logical:
            start = i
        s = line.strip()
        if not logical and (not s or s.startswith("#")):
            continue
        if s.endswith("\\"):
            logical += s[:-1] + " "; continue
        logical += s
        if not logical.strip():
            logical = ""; continue
        if "=" not in logical:
            bad.append(f"{f}:{start}: не `ключ = значение`: {logical[:60]}")
        else:
            k, v = (x.strip() for x in logical.split("=", 1))
            if not KEY.match(k):
                bad.append(f"{f}:{start}: странный ключ `{k}`")
            if not balanced(v):
                bad.append(f"{f}:{start}: несбалансированные скобки/кавычки в `{k}`")
            if k in keys:
                bad.append(f"{f}:{start}: ключ `{k}` повторяется (уже в строке {keys[k]})")
            keys[k] = start
        logical = ""
    pools_p = {k[: -len("_thread_parameters")] for k in keys if k.endswith("_thread_parameters") and k != "pool_thread_parameters"}
    pools_n = {k[: -len("_nodes")] for k in keys if k.endswith("_nodes")}
    for p in sorted(pools_p ^ pools_n):
        have = "_thread_parameters" if p in pools_p else "_nodes"
        miss = "_nodes" if p in pools_p else "_thread_parameters"
        bad.append(f"{f}: пул `{p}`: есть `{p}{have}`, нет `{p}{miss}`")

for f in files("json"):
    try: json.load(open(f, encoding="utf-8"))
    except Exception as e: bad.append(f"{f}: json: {str(e)[:80]}")
for f in files("xml"):
    try: ET.parse(f)
    except Exception as e: bad.append(f"{f}: xml: {str(e)[:80]}")
for f in files("sh"):
    r = subprocess.run(["bash", "-n", f], capture_output=True, text=True)
    if r.returncode: bad.append(f"{f}: bash -n: {r.stderr.strip()[:80]}")

for b in bad: print(b, file=sys.stderr)
print(f"verify atom_addon: {'FAIL' if bad else 'ok'} ({len(bad)} проблем; aw-cfg {len(AW_CFG)}, json {len(files('json'))}, xml {len(files('xml'))}, sh {len(files('sh'))})")
sys.exit(1 if bad else 0)
PY
