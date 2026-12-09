"""Транспорт GitLab (PAT, PRIVATE-TOKEN) и общие помощники адаптера: ссылки MR, таймстемпы,
пагинация дискуссий, TTL-кэш чтений пайплайна."""

from __future__ import annotations

import datetime
import json
import time
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from orchestrator.core.services import identity

GITLAB = identity.gitlab_url()  # gitlab.host в settings


def iso_ts(iso: str) -> float:
    """ISO-таймстемп (GitLab/Jira: ...Z, +03:00, +0300) → unix-время; 0 если не разобрать."""
    if not iso:
        return 0.0
    s = iso.replace("Z", "+00:00")
    s = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s)  # +0300 → +03:00 (Jira)
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def _days_since(iso: str) -> int:
    """Дней с момента ISO-таймстемпа GitLab (updated_at)."""
    if not iso:
        return 0
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        return max(0, (now - dt).days)
    except ValueError:
        return 0


def _pat() -> str | None:
    p = os.environ.get("ATOM_GITLAB_PAT")
    if p:
        return p
    tp = pathlib.Path.home() / ".services_data_cache" / "tokens.json"
    if tp.exists():
        return json.loads(tp.read_text()).get("gitlab_pat")
    return None


_RETRY_429 = (2.0, 5.0, 15.0)  # с: паузы перед повторами на 429


class _Pat:
    def __init__(self, base: str, pat: str):
        self.base, self.pat = base.rstrip("/"), pat

    def _open(self, method, path, body):
        h = {"PRIVATE-TOKEN": self.pat}
        data = None
        if body is not None:
            h["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        for attempt in range(len(_RETRY_429) + 1):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                # 429 — лимит запросов GitLab (поиск MR по ключу у jira-close/task-review): запрос не выполнен,
                # повтор безопасен для любого метода; ждём Retry-After или по нарастающей
                if e.code != 429 or attempt == len(_RETRY_429):
                    raise
                try:
                    wait = float(e.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                time.sleep(min(max(wait, _RETRY_429[attempt]), 60.0))

    def json(self, method, path, body=None):
        raw = self._open(method, path, body)
        return json.loads(raw) if raw else None

    def raw(self, method, path):  # трейсы джоб — текст, не JSON
        return self._open(method, path, None).decode("utf-8", "replace")


def parse_ref(ref: str) -> tuple[str, int]:
    """URL MR или 'proj!iid' → (project_path, iid)."""
    m = re.search(r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    m = re.match(r"(.+)!(\d+)$", ref)
    if m:
        return m.group(1), int(m.group(2))
    raise ValueError(f"не распознал ссылку MR: {ref!r}")


class GitlabBase:
    """Общая основа GitlabLive: клиент self.cli, кто я, кодирование проекта, дискуссии, кэш."""

    live = True  # есть сырой API (self.cli); у FakeGitlab — False

    # --- helpers ---------------------------------------------------------
    def me(self) -> str:
        if self._me is None:
            self._me = self.cli.json("GET", "/api/v4/user")["username"]
        return self._me

    def my_id(self) -> int | None:
        """id моего пользователя GitLab (assignee создаваемых MR); None — не узнали."""
        if getattr(self, "_my_id", None) is None:
            try:
                self._my_id = int(self.cli.json("GET", "/api/v4/user")["id"])
            except Exception:  # noqa: BLE001 — MR создадим и без назначения
                return None
        return self._my_id

    @staticmethod
    def _enc(proj: str) -> str:
        return urllib.parse.quote(proj, safe="")

    def _discussions(self, proj: str, iid: int) -> list[dict]:
        out, page = [], 1
        while True:
            chunk = self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/discussions" f"?per_page=100&page={page}",
            )
            if not chunk:
                break
            out += chunk
            if len(chunk) < 100:
                break
            page += 1
        return out

    def _parts(self, mr_id: str) -> tuple[str, int]:
        proj, _, iid = mr_id.rpartition("!")
        return proj, int(iid)

    def host(self) -> str:
        """Хост GitLab (для clone-URL/insteadOf) — gitlab.int.e-kama.com."""
        return self.cli.base.split("://", 1)[-1].strip("/")

    def token(self) -> str:
        return self.cli.pat

    # --- кэш чтений пайплайна ---------------------------------------------
    CACHE_TTL = 60  # с: один цикл джобы читает пайплайн MR несколько раз (отбор, ci, ручные джобы, пакеты)

    def _cached(self, key, fn):
        cache = self.__dict__.setdefault("_cache", {})
        hit = cache.get(key)
        if hit and time.time() - hit[0] < self.CACHE_TTL:
            return hit[1]
        val = fn()
        cache[key] = (time.time(), val)
        return val

    def _invalidate(self):
        """После действия, меняющего пайплайн (нажать джобу, retry, ребейз), — читать заново."""
        self.__dict__.get("_cache", {}).clear()
