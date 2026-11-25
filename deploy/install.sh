#!/usr/bin/env bash
# Установка оркестратора на хосте для одного пользователя. Идемпотентно; контейнер не трогает
# (его не пересоздаём — в нём локальные зависимости; перезапуск — deploy/restart.sh).
#
#   deploy/install.sh                 # агенты opencode, settings.local.yaml, проверка здоровья
#   deploy/install.sh --watchdog      # + сторож (systemd user timer, раз в 10 мин)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OC="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}"
WATCHDOG=0
for a in "$@"; do
  case "$a" in
    --watchdog) WATCHDOG=1 ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "неизвестный аргумент: $a" >&2; exit 2 ;;
  esac
done

say() { printf '[install] %s\n' "$*"; }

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
) and all(p in (cfg.get("plugin") or []) for p in plugins) and with_variants(cfg) == cfg:
    print("[install] агенты opencode уже актуальны")
else:
    shutil.copy(dst, f"{dst}.bak-{int(time.time())}")
    cfg = with_variants(cfg)
    cfg.setdefault("agent", {}).update(want)
    # общие правила всем агентам (config/opencode/instructions.md)
    cfg["instructions"] = (cfg.get("instructions") or []) + [i for i in instr if i not in (cfg.get("instructions") or [])]
    # плагины (config/opencode/plugin → ~/.config/opencode/plugins): обрезка ответов shell/grep/glob, ожидание MCP перед execute
    cfg["plugin"] = (cfg.get("plugin") or []) + [p for p in plugins if p not in (cfg.get("plugin") or [])]
    with open(dst, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"[install] агенты opencode обновлены в {dst} (бэкап рядом)")
PY
else
  say "нет $OC — сначала настрой opencode (provider с моделью), потом повтори"
fi

# 1б. плагины opencode — ссылка на config/opencode/plugin (opencode 2.x ищет каталог plugins)
if [ -d "$(dirname "$OC")" ]; then
  ln -sfn ../../atom/orchestrator/config/opencode/plugin "$(dirname "$OC")/plugins"
  say "плагины opencode: $(dirname "$OC")/plugins → config/opencode/plugin"
fi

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
  systemctl --user daemon-reload
  systemctl --user enable --now orc-watchdog.timer
  say "сторож включён: systemctl --user list-timers orc-watchdog.timer"
fi

# 4. проверка
cd "$(dirname "$ROOT")"
python3 -m orchestrator.cli health || say "есть красные проверки — см. выше"
