#!/usr/bin/env bash
# Установка оркестратора на хосте для одного пользователя. Идемпотентно; контейнер не трогает
# (его не пересоздаём — в нём локальные зависимости; перезапуск — deploy/restart.sh).
#
#   deploy/install.sh                 # агенты opencode, settings.local.yaml, проверка здоровья
#   deploy/install.sh --watchdog      # + сторож (systemd user timer, раз в 10 мин) и заявки NetBird из чата
#   deploy/install.sh --host-clean    # + ~/.config/opencode на хосте — только провайдер и MCP (бэкап рядом)
#
# Конфиг opencode оркестратора — свой каталог ~/.config/orc/opencode (демон ходит с XDG_CONFIG_HOME=~/.config/orc),
# ~/.config/opencode остаётся для ручной работы на хосте. Первый запуск копирует туда текущий ~/.config/opencode.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ORC_XDG="${ORC_OPENCODE_XDG:-$HOME/.config/orc}"
OC="$ORC_XDG/opencode/opencode.json"
HOST_OC="$HOME/.config/opencode/opencode.json"
WATCHDOG=0
HOST_CLEAN=0
for a in "$@"; do
  case "$a" in
    --watchdog) WATCHDOG=1 ;;
    --host-clean) HOST_CLEAN=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "неизвестный аргумент: $a" >&2; exit 2 ;;
  esac
done

say() { printf '[install] %s\n' "$*"; }

# 0. свой каталог конфига оркестратора: нет — с текущего хостового (провайдер, MCP, агенты — как были)
if [ ! -f "$OC" ] && [ -f "$HOST_OC" ]; then
  mkdir -p "$(dirname "$OC")"
  cp "$HOST_OC" "$OC"
  say "конфиг opencode оркестратора: $OC (скопирован из $HOST_OC)"
fi

# 1. агенты opencode (orc-reader / orc-dev / orc-chat) — раздел agent из deploy/opencode-agents.json
if [ -f "$OC" ]; then
  python3 - "$ROOT/deploy/opencode-agents.json" "$OC" <<'PY'
import json, shutil, sys, time
src, dst = sys.argv[1], sys.argv[2]
src_cfg = json.load(open(src))
want = src_cfg["agent"]
instr = src_cfg.get("instructions") or []
plugins = src_cfg.get("plugin") or []
cfg = json.load(open(dst))


def with_variants(cfg):
    """Варианты reasoning_effort (settings opencode.effort → -m model#low) у каждой модели провайдеров: поверх
    chat_template_kwargs модели (preserve_thinking и пр. сохраняются)."""
    out = json.loads(json.dumps(cfg))
    for prov in (out.get("provider") or {}).values():
        for model in (prov.get("models") or {}).values():
            base = ((model.get("options") or {}).get("chat_template_kwargs")) or {}
            model["variants"] = {
                name: {**v, "chat_template_kwargs": {**base, **(v.get("chat_template_kwargs") or {})}}
                for name, v in (src_cfg.get("model_variants") or {}).items()
            }
    return out


if all(cfg.get("agent", {}).get(k) == v for k, v in want.items()) and all(
    i in (cfg.get("instructions") or []) for i in instr
) and (cfg.get("plugin") or []) == plugins and with_variants(cfg) == cfg:
    print("[install] агенты opencode уже актуальны")
else:
    shutil.copy(dst, f"{dst}.bak-{int(time.time())}")
    cfg = with_variants(cfg)
    cfg.setdefault("agent", {}).update(want)
    # общие правила всем агентам (config/opencode/instructions.md)
    cfg["instructions"] = (cfg.get("instructions") or []) + [i for i in instr if i not in (cfg.get("instructions") or [])]
    # плагины (config/opencode/plugin → ~/.config/opencode/plugins): обрезка ответов shell/grep/glob, ожидание MCP перед execute
    # каталог конфига оркестратора — его собственный: список плагинов целиком из opencode-agents.json (старые пути
    # вроде ~/.config/opencode/plugins после переезда 26.11 не тянем)
    cfg["plugin"] = list(plugins)
    with open(dst, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"[install] агенты opencode обновлены в {dst} (бэкап рядом)")
PY
else
  say "нет $OC — сначала настрой opencode (provider с моделью), потом повтори"
fi

# 1б. плагины и скиллы opencode — ссылки на config/opencode/plugin и config/skills (opencode 2.x ищет plugins/skills
# в каталоге конфига). Цель — относительная: home на хосте /home/<user>, в контейнере /workspace (тот же маунт).
if [ -d "$(dirname "$OC")" ]; then
  REL="$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$ROOT/config" "$(dirname "$OC")")"
  ln -sfn "$REL/opencode/plugin" "$(dirname "$OC")/plugins"
  ln -sfn "$REL/skills" "$(dirname "$OC")/skills"
  say "плагины и скиллы opencode: $(dirname "$OC")/{plugins,skills} → config/opencode/plugin, config/skills"
fi

# 1в. хостовый ~/.config/opencode — для ручной работы: провайдер, модель и MCP; агенты, плагин, инструкции и права
# демона — только в $OC (иначе ручной opencode на хосте ходит с урезанными агентами и плагином оркестратора)
if [ "$HOST_CLEAN" = 1 ] && [ -f "$HOST_OC" ] && [ -f "$OC" ]; then
  python3 - "$HOST_OC" <<'PY'
import json, shutil, sys, time
p = sys.argv[1]
cfg = json.load(open(p))
keep = {k: cfg[k] for k in ("$schema", "provider", "model", "autoupdate", "share", "mcp") if k in cfg}
for prov in (keep.get("provider") or {}).values():
    for model in (prov.get("models") or {}).values():
        model.pop("variants", None)  # варианты effort — для демона
if keep != cfg:
    shutil.copy(p, f"{p}.bak-{int(time.time())}")
    with open(p, "w") as f:
        json.dump(keep, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"[install] хостовый {p}: оставлены {', '.join(keep)} (бэкап рядом)")
else:
    print(f"[install] хостовый {p} уже чистый")
PY
  for l in plugins skills; do
    t="$(dirname "$HOST_OC")/$l"
    if [ -L "$t" ] && readlink "$t" | grep -q "orchestrator/config"; then
      rm "$t"
      say "хостовый $t (ссылка на оркестратор) убран"
    fi
  done
fi

# 1г. MCP-серверы — по путям services/mcp/*.py (заглушки services/mcp_*.py удалены 26.11): старые пути в конфигах
for cfgp in "$OC" "$HOST_OC"; do
  [ -f "$cfgp" ] || continue
  python3 - "$cfgp" <<'PY'
import json, shutil, sys, time
p = sys.argv[1]
s = open(p).read()
n = s.replace("services/mcp_gitlab.py", "services/mcp/gitlab.py").replace("services/mcp_bags.py", "services/mcp/bags.py")
if n != s:
    json.loads(n)  # не портим конфиг
    shutil.copy(p, f"{p}.bak-{int(time.time())}")
    open(p, "w").write(n)
    print(f"[install] MCP в {p}: пути services/mcp/*.py")
PY
done

# 2. личные значения поверх settings.yaml (git-ignored)
LOCAL="$ROOT/config/settings.local.yaml"
if [ -f "$LOCAL" ]; then
  say "settings.local.yaml есть — не трогаю"
elif grep -qE '^\s+login:\s*[^C ]' "$ROOT/config/settings.yaml"; then
  # личное уже в settings.yaml: шаблон с CHANGE_ME перекрыл бы его и сломал демон при перезапуске (15.11)
  say "user.login задан в settings.yaml — settings.local.yaml не создаю"
else
  cat > "$LOCAL" <<'YAML'
# Личное поверх config/settings.yaml (git-ignored). Справка по ключам — docs/settings.md.
user:
  login: CHANGE_ME            # логин в GitLab/Jira/Mattermost
git:
  author_name: CHANGE_ME
  author_email: CHANGE_ME
notify:
  channel: CHANGE_ME          # канал Mattermost для уведомлений оркестратора
YAML
  say "создан $LOCAL — заполни CHANGE_ME"
fi

# 3. сторож демона на хосте
if [ "$WATCHDOG" = 1 ]; then
  mkdir -p "$HOME/.config/systemd/user"
  ln -sf "$ROOT/deploy/orc-watchdog.service" "$HOME/.config/systemd/user/"
  ln -sf "$ROOT/deploy/orc-watchdog.timer" "$HOME/.config/systemd/user/"
  # заявки на вход в NetBird из контейнера (MCP orcgitlab.netbird) — хост их исполняет (services/integrations/netbird)
  ln -sf "$ROOT/deploy/orc-netbird.path" "$HOME/.config/systemd/user/"
  ln -sf "$ROOT/deploy/orc-netbird.service" "$HOME/.config/systemd/user/"
  systemctl --user daemon-reload
  systemctl --user enable --now orc-watchdog.timer orc-netbird.path
  say "сторож включён: systemctl --user list-timers orc-watchdog.timer; заявки NetBird: orc-netbird.path"
fi

# 4. проверка
cd "$(dirname "$ROOT")"
python3 -m orchestrator.cli health || say "есть красные проверки — см. выше"
