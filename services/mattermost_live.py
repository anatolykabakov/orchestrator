"""Боевой Mattermost — через atom_services_suite (cookie MMAUTHTOKEN из tokens.json).

Две роли:
  • доставка (post/reply) — дайджест и ответы чата, под acting-гейтом вызывающего;
  • чтение (poll_mentions) — ищем сообщения пользователя с триггером `@qwen` по всем
    каналам команды (server-side search), чтобы чат-агент отвечал «по месту» в треде.

Токен — личный аккаунт пользователя, поэтому ответы идут под его именем (в треде под
его же сообщением). Для отдельного бота — подменить токен на бот-аккаунт.
"""
from __future__ import annotations

import pathlib
import sys


def _suite_on_path():
    src = pathlib.Path.home() / "atom" / "atom_services_suite" / "src"
    if src.is_dir() and str(src) not in sys.path:
        sys.path.insert(0, str(src))


class MattermostLive:
    def __init__(self):
        self._client = None
        self._cfg_cache = None
        self._me = None
        self.posted: list[dict] = []

    def _c(self):
        if self._client is None:
            _suite_on_path()
            from atom_services_suite.clients.factory import build_mattermost
            self._client = build_mattermost(self._cfg())
        return self._client

    def _cfg(self):
        if self._cfg_cache is None:
            _suite_on_path()
            from atom_services_suite.config import ensure_config
            self._cfg_cache = ensure_config()
        return self._cfg_cache

    def me(self):
        if self._me is None:
            self._me = self._c().get_me()
        return self._me

    # --- доставка --------------------------------------------------------
    def post(self, target: str, text: str):
        c = self._c()
        if not target or target == "self":
            me = self.me()
            cid = c.create_direct_channel(me.id, me.id).id
        else:
            cid = target
        c.create_post(cid, text)
        self.posted.append({"channel": cid, "chars": len(text)})

    def reply(self, channel_id: str, text: str, root_id: str | None = None):
        """Ответ в канал, тредом под root_id (если задан)."""
        self._c().create_post(channel_id, text, root_id=root_id or None)
        self.posted.append({"channel": channel_id, "chars": len(text), "root": root_id})

    # --- чтение (чат-триггер) -------------------------------------------
    def poll_mentions(self, trigger: str = "@qwen", limit: int = 20) -> list[dict]:
        """Мои недавние сообщения с триггером — по каналам команды И в ЛС.

        Возвращает [{post_id, channel_id, text, root_id, ts}], новейшие первыми.
        Два источника: team-поиск (каналы) + прямой скан ЛС (DM-каналы вне команды
        в team-поиск НЕ попадают). Фильтр from:me — бот реагирует только на мои
        запросы. root_id = тред (сам пост, если это корень).
        """
        c = self._c()
        me = self.me()
        tl = trigger.lower()
        seen: dict[str, dict] = {}

        def _take(p):
            if p.user_id == me.id and tl in p.message.lower():
                seen[p.id] = {"post_id": p.id, "channel_id": p.channel_id,
                              "text": p.message, "root_id": p.root_id or p.id,
                              "ts": p.create_at}

        team = (self._cfg().get("mattermost") or {}).get("team_id", "")
        if team:                                   # 1) каналы команды — server-side поиск
            try:
                for p in c.search_posts(team, f"from:{me.username} {trigger}", per_page=limit):
                    _take(p)
            except Exception:                      # noqa: BLE001 — поиск best-effort
                pass
        try:                                       # 2) ЛС — прямой скан (поиск их не видит)
            for dm in c.list_dm_channels(me.id, limit=10):
                for p in c.get_channel_posts(dm.id, per_page=20).posts:
                    _take(p)
        except Exception:                          # noqa: BLE001
            pass

        return sorted(seen.values(), key=lambda x: x["ts"], reverse=True)
