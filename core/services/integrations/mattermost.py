"""Боевой Mattermost — через atom_services_suite (cookie MMAUTHTOKEN из tokens.json).

Две роли:
  • доставка (post/reply) — дайджест и ответы чата, под acting-гейтом вызывающего;
  • чтение (poll_mentions) — ищем сообщения пользователя с триггером `@qwen` по всем
    каналам команды (server-side search), чтобы чат-агент отвечал «по месту» в треде.

Токен — личный аккаунт пользователя, поэтому ответы идут под его именем (в треде под
его же сообщением). Для отдельного бота — подменить токен на бот-аккаунт.
"""

from __future__ import annotations

import os
import re
import time


def _suite_on_path():
    from orchestrator.core.services.integrations.suite import ensure_on_path

    ensure_on_path()


_REL_LINK = re.compile(r"\[([^\]\n]+)\]\((?!https?://|mailto:|#)([^)\s]+)\)")


def mm_links(text: str) -> str:
    """Относительная ссылка модели «[base_types.h](src/…/base_types.h)» → `base_types.h`: Mattermost достраивает её
    своим хостом в битую (27.11, тред ADAS-55590). Абсолютные (http/https, mailto, #якорь) — как есть."""
    # код не трогаем: `handlers_[id](msg)` в ``` или `inline` — не ссылка (27.11, ревью); ссылка начинается вне кода
    text = text or ""
    code = [m.span() for m in _CODE.finditer(text)]

    def one(m):
        if any(a <= m.start() < b for a, b in code):
            return m.group(0)
        return m.group(1) if m.group(1).startswith("`") else f"`{m.group(1)}`"

    return _REL_LINK.sub(one, text)


_CODE = re.compile(r"(```.*?```|`[^`\n]*`)", re.S)

DOWNLOAD_MAX = 500 << 20  # вложение Mattermost (перф-трейсы — десятки МБ)


def _files(p) -> list[dict]:
    """Вложения поста из ответа API (metadata.files — без лишних запросов): [{id, name, size, mime}]."""
    raw = getattr(p, "raw", None) or {}
    return [
        {
            "id": f.get("id", ""),
            "name": f.get("name", ""),
            "size": int(f.get("size") or 0),
            "mime": f.get("mime_type", ""),
        }
        for f in ((raw.get("metadata") or {}).get("files") or [])
        if f.get("id")
    ]


# Транспортный ретрай MM-вызовов: edge time.e-kama.com периодически таймаутит TLS-хендшейк
# (_ssl.c:990, бурстами ~5/час), а suite-клиент ходит через urllib без ретрая — единичный блип
# роняет весь вызов (потерянный пост/патч/обзор каналов до следующего тика). Повторяем ТОЛЬКО
# ошибки установки соединения (хендшейк/отказ коннекта): они происходят ДО отправки запроса,
# поэтому безопасны даже для POST/PUT (сервер ничего не получил); таймаут чтения не повторяем.
_RETRY_TRIES = 3  # всего попыток: 1 + 2 ретрая
_RETRY_BACKOFF_S = 0.5  # пауза перед ретраем: 0.5с, затем 1.0с
_RETRY_TIMEOUT_S = 8  # короткий timeout на ретраях — не жечь полные 30с на зависшем хендшейке


def _retryable_conn_error(err) -> bool:
    """Ошибка УСТАНОВКИ соединения (TLS-хендшейк / отказ коннекта) — повтор безопасен для записи."""
    import ssl
    import urllib.error

    if "handshake" in str(err).lower():
        return True
    cause = getattr(err, "__cause__", None)
    if isinstance(cause, urllib.error.URLError):
        cause = getattr(cause, "reason", cause)
    if isinstance(cause, ssl.SSLError) and "handshake" in str(cause).lower():
        return True
    return isinstance(cause, (ConnectionRefusedError, ConnectionResetError))


def _with_retry(fn):
    """Обёртка _http.request_json/request_bytes: ретрай транспортных коннект-ошибок с backoff."""
    import functools

    @functools.wraps(fn)
    def wrap(*args, **kwargs):
        from atom_services_suite.clients.errors import TransportError

        for i in range(_RETRY_TRIES):
            try:
                if i > 0:  # на ретраях — короткий timeout, чтобы зависший хендшейк не стоил 30с
                    kwargs = {**kwargs, "timeout": min(int(kwargs.get("timeout", 30) or 30), _RETRY_TIMEOUT_S)}
                return fn(*args, **kwargs)
            except TransportError as e:
                if i == _RETRY_TRIES - 1 or not _retryable_conn_error(e):
                    raise
                time.sleep(_RETRY_BACKOFF_S * (2 ** i))

    return wrap


class MattermostLive:
    def __init__(self):
        self._client = None
        self._cfg_cache = None
        self._me = None
        self.posted: list[dict] = []
        self.search_error = ""  # последняя ошибка поиска @qwen по каналам (poll_mentions); пусто — ок

    def _c(self):
        if self._client is None:
            _suite_on_path()
            from atom_services_suite.clients.factory import build_mattermost

            self._client = build_mattermost(self._cfg())
            self._install_retry(self._client)
        return self._client

    @staticmethod
    def _install_retry(client):
        """Обернуть транспорт клиента ретраем коннект-ошибок (идемпотентно, один раз на клиент)."""
        http = getattr(client, "_http", None)
        if http is None or getattr(http, "_orc_retry_wrapped", False):
            return
        for name in ("request_json", "request_bytes"):
            orig = getattr(http, name, None)
            if callable(orig):
                setattr(http, name, _with_retry(orig))
        http._orc_retry_wrapped = True

    def _cfg(self):
        if self._cfg_cache is None:
            _suite_on_path()
            from atom_services_suite.config import ensure_config

            self._cfg_cache = ensure_config()
        return self._cfg_cache

    def team_id(self) -> str:
        """team_id из конфига, иначе — команда пользователя (предпочтительно 'atom', как в
        permalink'ах time.e-kama.com/atom/pl/…). Без команды поиск по каналам невозможен."""
        if getattr(self, "_team", None) is None:
            tid = (self._cfg().get("mattermost") or {}).get("team_id", "")
            if not tid:
                try:
                    teams = self._c().list_teams(self.me().id)
                    pick = next((t for t in teams if getattr(t, "name", "") == "atom"), None)
                    tid = (pick or (teams[0] if teams else None)).id if teams else ""
                except Exception:  # noqa: BLE001
                    tid = ""
            # 25.11: пустой team_id кешировался навсегда (первый запрос — в сбой сети/сессии), и поиск по каналам
            # больше не шёл: «@qwen … реши задачу» в канале оркестратора не видели часами (ЛС — видели)
            if not tid:
                return ""
            self._team = tid
        return self._team

    def me(self):
        if self._me is None:
            self._me = self._c().get_me()
        return self._me

    # --- чтение (события дайджеста) ----------------------------------------
    def _post_dict(self, p) -> dict:
        c = self._c()
        try:
            author = c.resolve_username(p.user_id)
        except Exception:  # noqa: BLE001
            author = p.user_id
        return {
            "post_id": p.id,
            "root_id": p.root_id or p.id,
            "channel_id": p.channel_id,
            "author": author,
            "at": (p.create_at or 0) / 1000.0,
            "text": p.message or "",
            "files": _files(p),
        }

    def search(self, terms: str, limit: int = 30) -> list[dict]:
        """Поиск постов по каналам команды (напр. '"ADAS-52774"'), хронологически."""
        team = self.team_id()
        if not team:
            return []
        posts = self._c().search_posts(team, terms, per_page=limit)
        return sorted((self._post_dict(p) for p in posts), key=lambda x: x["at"])

    def channel_posts(self, channel_id: str, since_s: float, pages: int = 5) -> list[dict]:
        """Посты канала с момента since_s (корни и ответы), хронологически."""
        # страницы от новых к старым (since_ms клиента отдаёт не то — 17.11 без свежих постов); стоп на since_s
        c, out, seen = self._c(), [], set()
        for page in range(pages):
            r = c.get_channel_posts(channel_id, per_page=100, page=page)
            posts = getattr(r, "posts", r)
            items = list(posts.values()) if isinstance(posts, dict) else list(posts or [])
            fresh = [p for p in items if p.id not in seen]
            if not fresh:
                break
            seen.update(p.id for p in fresh)
            out += [self._post_dict(p) for p in fresh if (p.create_at or 0) / 1000.0 >= since_s]
            if min((p.create_at or 0) for p in fresh) / 1000.0 < since_s:
                break
        return sorted(out, key=lambda x: x["at"])

    def permalink(self, post_id: str) -> str:
        """Ссылка на пост (как permalink в MM: <url>/<команда>/pl/<id>)."""
        base = str((self._cfg().get("mattermost") or {}).get("url") or "https://time.e-kama.com").rstrip("/")
        team = str((self._cfg().get("mattermost") or {}).get("team_name") or "atom")
        return f"{base}/{team}/pl/{post_id}"

    def thread(self, post_id: str) -> list[dict]:
        """Весь тред по любому его посту (permalink /pl/<id>), хронологически."""
        c = self._c()
        root = c.get_post(post_id).root_id or post_id
        return sorted((self._post_dict(p) for p in c.get_thread(root).posts), key=lambda x: x["at"])

    def files(self, post_id: str, thread: bool = True) -> list[dict]:
        """Вложения поста (thread — всего его треда), хронологически: [{id, name, size, mime, post_id, author, at}]."""
        posts = self.thread(post_id) if thread else [self._post_dict(self._c().get_post(post_id))]
        return [{**f, "post_id": p["post_id"], "author": p["author"], "at": p["at"]} for p in posts for f in p["files"]]

    def download(self, file_id: str) -> str:
        """Вложение в var/mm_files/<file_id>/<имя> (до DOWNLOAD_MAX; уже скачанное не качается) → путь."""
        from orchestrator import paths

        info = self._c().get_file_info(file_id)
        name = os.path.basename(getattr(info, "name", "") or file_id)
        size = int(getattr(info, "size", 0) or 0)
        if size > DOWNLOAD_MAX:
            raise ValueError(f"{name}: {size >> 20} МБ — больше {DOWNLOAD_MAX >> 20} МБ, не качаю")
        dest_dir = os.path.join(paths.ROOT, "var", "mm_files", file_id)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, name)
        if os.path.exists(dest) and os.path.getsize(dest) == size:
            return dest
        self._c().download_file(file_id, dest + ".part")
        os.replace(dest + ".part", dest)
        return dest

    # --- доставка --------------------------------------------------------
    def post(self, target: str, text: str):
        c = self._c()
        if not target or target == "self":
            me = self.me()
            cid = c.create_direct_channel(me.id, me.id).id
        else:
            cid = target
        text = mm_links(text)
        p = c.create_post(cid, text)
        self.posted.append({"channel": cid, "chars": len(text)})
        return getattr(p, "id", "") or (p.get("id", "") if isinstance(p, dict) else "")

    def delete(self, post_id: str) -> None:
        """Удалить свой пост (28.11: устаревшие ссылки входа NetBird от сторожа — 57 штук за полдня в канале)."""
        self._c().delete_post(post_id)

    def post_thread(self, target: str, text: str, root_id: str | None = None) -> str:
        """Пост в канал (root_id — ответом в тред) → id поста: отчёты по единицам работы (core/runtime/notify)."""
        c = self._c()
        cid = c.create_direct_channel(self.me().id, self.me().id).id if not target or target == "self" else target
        p = c.create_post(cid, mm_links(text), root_id=root_id or None)
        self.posted.append({"channel": cid, "chars": len(text), "root": root_id})
        return getattr(p, "id", "") or (p.get("id", "") if isinstance(p, dict) else "")

    def update_post(self, post_id: str, text: str) -> None:
        """Правка своего поста (корень треда единицы работы: пометка «❗ ждёт тебя»)."""
        self._c().update_post(post_id, mm_links(text))

    def upload(self, channel_id: str, path: str) -> str:
        """Файл в канал (multipart POST /api/v4/files) → file_id для поста; клиент suite файлы не грузит."""
        import mimetypes
        import uuid

        b, name = uuid.uuid4().hex, os.path.basename(path).replace('"', "_")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            data = f.read()
        head = (
            f'--{b}\r\nContent-Disposition: form-data; name="channel_id"\r\n\r\n{channel_id}\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'
        )
        r = self._c()._http.request_json(
            "POST",
            "/api/v4/files",
            body=head.encode() + data + f"\r\n--{b}--\r\n".encode(),
            headers={"Content-Type": f"multipart/form-data; boundary={b}"},
        )
        infos = (r or {}).get("file_infos") or []
        if not infos:
            raise RuntimeError(f"{name}: Mattermost не вернул file_infos")
        return infos[0]["id"]

    def reply(
        self, channel_id: str, text: str, root_id: str | None = None, role: str = "chat", files: list | None = None
    ):
        """Ответ в канал, тредом под root_id (если задан); с пометкой ИИ-ассистента; files — пути вложений."""
        from orchestrator.core.services.disclosure import mark

        text = mm_links(mark(text, role, where="mm"))
        if files:  # create_post клиента без file_ids — пост тем же REST напрямую
            body = {"channel_id": channel_id, "message": text, "file_ids": [self.upload(channel_id, f) for f in files]}
            if root_id:
                body["root_id"] = root_id
            p = self._c()._http.request_json("POST", "/api/v4/posts", body=body) or {}
            self.posted.append({"channel": channel_id, "chars": len(text), "root": root_id, "files": len(files)})
            return p.get("id", "")
        p = self._c().create_post(channel_id, text, root_id=root_id or None)
        self.posted.append({"channel": channel_id, "chars": len(text), "root": root_id})
        return getattr(p, "id", "") or (p.get("id", "") if isinstance(p, dict) else "")

    def edit(self, post_id: str, text: str, role: str = "chat") -> None:
        """Правка своего ответа (заглушка «Смотрю…» → «Взял в работу: …») — с той же пометкой ИИ, что у reply."""
        from orchestrator.core.services.disclosure import mark

        self._c().update_post(post_id, mm_links(mark(text, role, where="mm")))

    def react(self, post_id: str, emoji: str) -> None:
        self._c().add_reaction(self.me().id, post_id, emoji)

    def unreact(self, post_id: str, emoji: str) -> None:
        self._c().remove_reaction(self.me().id, post_id, emoji)

    # --- чтение (упоминания меня другими) -------------------------------
    def poll_mentions_of_me(self, limit: int = 20, max_age_s: int = 6 * 3600) -> list[dict]:
        """Свежие посты ДРУГИХ людей с @<мой логин> по каналам команды: [{post_id, channel_id, root_id, text,
        ts, author}], новейшие первыми. Мои посты, боты (…bot…) и ответы ассистента (🤖:) — мимо."""
        from orchestrator.core.services.disclosure import is_ai

        c = self._c()
        me = self.me()
        team = self.team_id()
        if not team:
            return []
        tag, since_ms, out = f"@{me.username}".lower(), (time.time() - max_age_s) * 1000, []
        try:
            posts = c.search_posts(team, f"@{me.username}", per_page=limit)
        except Exception:  # noqa: BLE001 — поиск best-effort
            return []
        for p in posts:
            text = p.message or ""
            if p.user_id == me.id or p.create_at < since_ms or tag not in text.lower() or is_ai(text):
                continue
            try:
                author = c.resolve_username(p.user_id)
            except Exception:  # noqa: BLE001
                author = p.user_id
            if re.search(r"bot", str(author), re.I):
                continue
            out.append(
                {
                    "post_id": p.id,
                    "channel_id": p.channel_id,
                    "root_id": p.root_id or p.id,
                    "text": text,
                    "ts": p.create_at,
                    "author": author,
                    "files": _files(p),
                }
            )
        return sorted(out, key=lambda x: x["ts"], reverse=True)

    def poll_dms_to_me(self, max_age_s: int = 6 * 3600, channels: int = 20, context: int = 12) -> list[dict]:
        """Личные сообщения 1:1 от людей, на которые я ещё не ответил: серия сообщений собеседника после моего
        последнего поста в канале — один запрос. → [{post_id (последнее), ids, channel_id, root_id '' (ответ —
        обычным сообщением), thread 'dm-<канал>', text, ts, author, context, dm}]. Боты и ответы ассистента — мимо."""
        from orchestrator.core.services.disclosure import is_ai

        c = self._c()
        me = self.me()
        since_ms = int((time.time() - max_age_s) * 1000)
        out = []
        try:
            dms = c.list_dm_channels(me.id, limit=channels)
        except Exception:  # noqa: BLE001
            return []
        for dm in dms:
            if (getattr(dm, "last_post_at", 0) or 0) < since_ms:
                continue
            try:
                posts = sorted(c.get_channel_posts(dm.id, per_page=40).posts, key=lambda p: p.create_at)
            except Exception:  # noqa: BLE001
                continue
            mine_at = max((p.create_at for p in posts if p.user_id == me.id), default=0)
            burst = [
                p
                for p in posts
                if p.user_id != me.id
                and p.create_at > mine_at
                and p.create_at >= since_ms
                and not is_ai(p.message or "")
            ]
            if not burst:
                continue
            try:
                author = c.resolve_username(burst[-1].user_id)
            except Exception:  # noqa: BLE001
                author = burst[-1].user_id
            if re.search(r"bot", str(author), re.I):
                continue
            prev = [p for p in posts if p.create_at < burst[0].create_at][-context:]
            names = {me.id: me.username, burst[-1].user_id: author}
            out.append(
                {
                    "post_id": burst[-1].id,
                    "ids": [p.id for p in burst],
                    "channel_id": dm.id,
                    "root_id": "",
                    "thread": f"dm-{dm.id}",
                    "text": "\n".join(p.message or "" for p in burst),
                    "ts": burst[-1].create_at,
                    "author": author,
                    "dm": True,
                    "context": [
                        f"{names.get(p.user_id, '?')}: {' '.join((p.message or '').split())[:600]}" for p in prev
                    ],
                }
            )
        return sorted(out, key=lambda x: x["ts"], reverse=True)

    # --- чтение (чат-триггер) -------------------------------------------
    def poll_mentions(self, trigger: str = "@qwen", limit: int = 20, channel_max_age_s: int = 24 * 3600) -> list[dict]:
        """Мои недавние сообщения с триггером — по каналам команды И в ЛС.

        Возвращает [{post_id, channel_id, text, root_id, ts}], новейшие первыми.
        Два источника: team-поиск (каналы) + прямой скан ЛС (DM-каналы вне команды
        в team-поиск НЕ попадают). Фильтр from:me — бот реагирует только на мои
        запросы. root_id = тред (сам пост, если это корень).
        """
        self.search_error = ""  # причина, если team-поиск этого опроса не прошёл (видны только ЛС)
        c = self._c()
        me = self.me()
        tl = trigger.lower()
        seen: dict[str, dict] = {}

        def _take(p):
            if p.user_id == me.id and tl in p.message.lower():
                seen[p.id] = {
                    "post_id": p.id,
                    "channel_id": p.channel_id,
                    "text": p.message,
                    "root_id": p.root_id or p.id,
                    "ts": p.create_at,
                    "files": _files(p),
                }

        # каналы команды (team_id из конфига или автоопределение): только свежие посты — иначе
        # всплыли бы старые @qwen из каналов, которых чат раньше не видел (дедуп их не знает)
        team = self.team_id()
        if team:  # 1) каналы команды — server-side поиск
            since_ms = (time.time() - channel_max_age_s) * 1000
            try:
                for p in c.search_posts(team, f"from:{me.username} {trigger}", per_page=limit):
                    if p.create_at >= since_ms:
                        _take(p)
            except Exception as e:  # noqa: BLE001 — поиск best-effort, но не молча: команды в каналах терялись
                self.search_error = f"{type(e).__name__}: {str(e)[:120]}"
                self._client = None  # протухшая сессия — следующий опрос соберёт клиента заново (куки с диска)
        else:
            self.search_error = "нет team_id — поиск по каналам не идёт"
        try:  # 2) ЛС — прямой скан (поиск их не видит)
            for dm in c.list_dm_channels(me.id, limit=10):
                for p in c.get_channel_posts(dm.id, per_page=20).posts:
                    _take(p)
        except Exception:  # noqa: BLE001
            pass

        return sorted(seen.values(), key=lambda x: x["ts"], reverse=True)
