#!/usr/bin/env bash
# Запуск демона с учётом сети хоста.
#
# gmktec (сервер с локальной моделью) стоит в домашней сети: корп GitLab/Jira доступны только
# через reverse-SOCKS на 127.0.0.1:1080 (поднимает dev-хост). proxychains маршрутизирует TCP
# демона через этот SOCKS; модель и LAN (192.168.*) и localhost — НАПРЯМУЮ (localnet), иначе
# обращения к локальной модели 192.168.0.124:8080 бессмысленно ходили бы через корп-прокси.
# Dev-хост с прямым доступом к корпу: SOCKS:1080 не слушает → демон стартует напрямую.
set -e

# claude/opencode приезжают HOME-маунтом (~/.local/bin, ~/.opencode/bin) — линкуем в /usr/local/bin,
# чтобы в контейнере работали голые команды (claude -s …, opencode …) и для демона, и для docker exec.
# ~/.local/bin/claude — абсолютная ссылка на /home/<user>/.local/share/claude/versions/…, а HOME здесь — /workspace:
# в слое образа /home/<user>/.local/share/claude → $HOME/.local/share/claude, иначе claude «не найден» (04.12).
if [ "$HOME" != "/home/$(id -un)" ] && [ -d "$HOME/.local/share/claude" ]; then
    _img="/home/$(id -un)/.local/share"
    sudo mkdir -p "$_img" && sudo ln -sfn "$HOME/.local/share/claude" "$_img/claude" 2>/dev/null || true
fi
for _l in "$HOME/.local/bin/claude:claude" "$HOME/.opencode/bin/opencode:opencode"; do
    src="${_l%%:*}"; name="${_l##*:}"
    [ -x "$src" ] && sudo ln -sf "$src" "/usr/local/bin/$name" 2>/dev/null || true
done

# образ собран до части шагов Dockerfile (time, cmake≥3.25, libgles-dev, libva/vdpau для player_api_py) — после
# пересоздания контейнера их не было (26.11: verify adcu и стенды replay упали бы). Доставить, если нет; не мешает старту
bash "$(dirname "$0")/ensure_deps.sh" 2>&1 | sed 's/^/[entrypoint] /' || true

_socks_up() { (exec 3<>/dev/tcp/127.0.0.1/1080) 2>/dev/null && return 0 || return 1; }

if [ "${ORC_NO_PROXYCHAINS:-0}" != "1" ] && _socks_up; then
    command -v proxychains4 >/dev/null 2>&1 || sudo apt-get install -y -q proxychains4 >/dev/null 2>&1
    sudo tee /etc/proxychains4.conf >/dev/null <<'EOF'
localnet 127.0.0.0/255.0.0.0
localnet 192.168.0.0/255.255.0.0
strict_chain
[ProxyList]
socks5 127.0.0.1 1080
EOF
    echo "[entrypoint] SOCKS:1080 доступен — демон через proxychains (корп по SOCKS, модель/LAN напрямую)"
    exec proxychains4 -q python3 -m orchestrator.cli daemon
fi

echo "[entrypoint] прямой доступ к корпу — демон без proxychains"
# ~/.gitconfig хоста (общий HOME-маунт) шлёт git к GitLab через SOCKS:1080 (http.<gitlab>.proxy) — туннель
# с dev-хоста рвётся, а прямой доступ у демона есть. Свой глобальный конфиг: тот же ~/.gitconfig +
# снятый прокси и без credential-хелпера VS Code (в контейнере его нет). Хостовый файл не трогаем.
ORC_GITCONFIG="$HOME/.orc_gitconfig"
printf '[include]\n\tpath = %s/.gitconfig\n[http "https://gitlab.int.e-kama.com/"]\n\tproxy =\n[http]\n\tproxy =\n[credential]\n\thelper =\n' "$HOME" > "$ORC_GITCONFIG"
export GIT_CONFIG_GLOBAL="$ORC_GITCONFIG"
exec python3 -m orchestrator.cli daemon
