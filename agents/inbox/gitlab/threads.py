"""Адресация треда (ключи дедупа, ссылки, кто автор) и мелкие общие помощники: ответ в тред, ход модели."""

from __future__ import annotations

import re

from orchestrator.agents import work
from orchestrator.agents.inbox import core


def _origin(mr, tid):
    return f"{mr['id']}#{tid}"


def _seen_key(mr, t):
    return f"{mr['id']}#{t['id']}#{t.get('last_note_id', '')}"


def _handed_key(mr, t) -> str:
    return f"fc.human.{_origin(mr, t['id'])}"


def _head_key(mr, t) -> str:
    return f"fc.human_head.{_origin(mr, t['id'])}"


def _reply(gl, mr, tid, text):
    return gl.reply_thread(mr["id"], tid, text, role="fix_comments")  # подпись и тег роли — mark()


def _mark(ctx, mr, t):
    core.mark(ctx, "fc_seen", _seen_key(mr, t))  # dry не мутирует дедуп (иначе засорит actionable)
    if t.get("command_id"):
        core.mark(ctx, "fc_seen", f"{_origin(mr, t['id'])}#{t['command_id']}")
    core.mark(ctx, "fc_handled", _origin(mr, t["id"]))


def _clean(text: str) -> str:
    return re.sub(r"\s*<!--.*?-->", "", text or "", flags=re.S).strip()  # служебные маркеры ботов


def _turn(ctx, prompt, *, sid, agent, tag, eng):
    data, sid = work.turn(ctx, eng, prompt, sid, agent, tag, finish_now=True)
    return (data if data is not None else {}), sid


def _who(t, mr=None, note_id="") -> str:
    """«автор (path:line)»; с MR и id ноты — ссылкой на ноту (Mattermost: [текст](url#note_id))."""
    where = f" ({t['path']}:{t.get('line') or 0})" if t.get("path") else ""
    text = f"{t.get('last_author') or t.get('author') or '?'}{where}"
    nid = note_id or t.get("last_note_id", "")
    url = (mr or {}).get("web_url", "")
    return f"[{text}]({url}#note_{nid})" if url and nid else text


def _thread_link(mr, t) -> str:
    """«[тред](url#note_…)» — ссылка на последнюю реплику треда; без web_url — «тред»."""
    nid, url = t.get("last_note_id", ""), (mr or {}).get("web_url", "")
    return f"[тред]({url}#note_{nid})" if url and nid else "тред"


def _short(text: str, n: int = 160) -> str:
    one = " ".join((text or "").split())
    return one[:n] + ("…" if len(one) > n else "")


def _pending_key(mr) -> str:
    return f"fc.pending.{mr['id']}"
