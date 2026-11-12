"""Проверка здоровья (`orc health`): конфиг, GitLab, Jira, Mattermost, модель, свежесть демона.

Только чтение. Каждая проверка → (имя, ok, деталь); падение одной не мешает остальным.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

OPENCODE_CONFIG = os.path.expanduser("~/.config/opencode/opencode.json")


def _model_url(path: str = OPENCODE_CONFIG) -> str:
    """baseURL провайдера модели по умолчанию из конфига opencode."""
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    provider = (cfg.get("model") or "").split("/", 1)[0]
    opts = ((cfg.get("provider") or {}).get(provider) or {}).get("options") or {}
    return (opts.get("baseURL") or "").rstrip("/")


def _check(name, fn):
    t0 = time.time()
    try:
        detail = fn()
        return name, True, f"{detail} ({time.time() - t0:.1f}s)"
    except Exception as e:  # noqa: BLE001 — проверка: любой сбой — красный, с причиной
        return name, False, f"{type(e).__name__}: {str(e)[:200]}"


def run_checks(settings, state_dir: str, stale_after: int = 1800) -> list[tuple[str, bool, str]]:
    from ..core.settings import validate

    def config():
        problems = validate(settings)
        for key in ("user.login", "git.author_name", "git.author_email", "notify.channel"):
            if str(settings.get(key, "") or "").strip() == "CHANGE_ME":
                problems.append(f"{key}: CHANGE_ME — заполни config/settings.local.yaml")
        if problems:
            raise ValueError("; ".join(problems))
        return "ok"

    def gitlab():
        from . import GitlabLive

        return f"я — {GitlabLive().me()}"

    def jira():
        from .jira_live import JiraLive

        n = len(JiraLive().search("assignee = currentUser() ORDER BY updated DESC", limit=1))
        return f"поиск ok ({n})"

    def mattermost():
        from .mattermost_live import MattermostLive

        me = MattermostLive().me()
        return f"я — {getattr(me, 'username', me)}"

    def model():
        url = _model_url()
        with urllib.request.urlopen(f"{url}/models", timeout=5) as r:
            ids = [m.get("id") for m in (json.load(r).get("data") or [])]
        return f"{url}: {', '.join(map(str, ids)) or 'нет моделей'}"

    def daemon():
        from ..core.ledger import Ledger

        db = os.path.join(state_dir, "ledger.sqlite3")
        if not os.path.exists(db):
            raise RuntimeError(f"нет {db} — демон здесь не запускался (--state)")
        runs = Ledger(db).recent_runs(1)
        if not runs:
            raise RuntimeError("прогонов нет")
        age = time.time() - float(runs[0]["started"] or 0)
        if age > stale_after:
            raise RuntimeError(f"последний прогон {int(age // 60)} мин назад ({runs[0]['job']})")
        return f"последний прогон {int(age // 60)} мин назад ({runs[0]['job']} → {runs[0]['status']})"

    checks = [("config", config), ("gitlab", gitlab), ("jira", jira), ("mattermost", mattermost),
              ("model", model), ("daemon", daemon)]
    return [_check(n, f) for n, f in checks]
