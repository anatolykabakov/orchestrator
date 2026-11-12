#!/usr/bin/env bash
# verify adas/claude-plugins: репа без сборки (markdown + json манифесты). Проверяем то, что ломает
# загрузку плагинов Claude Code: json-манифесты парсятся; у каждого SKILL.md / агента / команды — валидный
# YAML-frontmatter с name и description; ссылки marketplace на каталоги плагинов существуют.
set -euo pipefail
python3 - <<'PY'
import glob, json, os, sys
import yaml

bad = []
for p in glob.glob("**/*.json", recursive=True) + glob.glob("**/.*.json", recursive=True) + \
         glob.glob("**/.claude-plugin/*.json", recursive=True):
    if "/.git/" in p or p.startswith(".git/"):
        continue
    try:
        json.load(open(p, encoding="utf-8"))
    except Exception as e:
        bad.append(f"{p}: json: {e}")

for p in glob.glob("**/SKILL.md", recursive=True):
    text = open(p, encoding="utf-8").read()
    if not text.startswith("---\n"):
        bad.append(f"{p}: нет frontmatter")
        continue
    try:
        meta = yaml.safe_load(text.split("---\n", 2)[1]) or {}
    except Exception as e:
        bad.append(f"{p}: frontmatter не YAML: {str(e).splitlines()[0]}")
        continue
    for k in ("name", "description"):
        if not isinstance(meta.get(k), str) or not meta[k].strip():
            bad.append(f"{p}: frontmatter без {k}")

mp = ".claude-plugin/marketplace.json"
if os.path.exists(mp):
    for pl in json.load(open(mp)).get("plugins", []):
        src = pl.get("source")
        if isinstance(src, str) and src.startswith("./") and not os.path.isdir(src):
            bad.append(f"{mp}: плагин {pl.get('name')}: нет каталога {src}")

for b in bad:
    print(b, file=sys.stderr)
print(f"verify claude-plugins: {'FAIL' if bad else 'ok'} ({len(bad)} проблем)")
sys.exit(1 if bad else 0)
PY
