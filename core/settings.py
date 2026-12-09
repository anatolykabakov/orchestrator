"""Слоёный конфиг (план §10) + мини-YAML-парсер (zero-dep).

Слои (низко→высоко): code default < settings.yaml < settings.local.yaml < env < overrides.
Доступ по dotted-пути: ctx.settings.get("review.max_mrs_per_run", 3).

Поддерживаемый YAML-поднабор: вложенные мапы (отступ 2 пробела), списки скаляров
(`- item`), скаляры (bool/int/float/null/str), комментарии `#`. Этого хватает на
settings.yaml и jobs.yaml; списки-из-мап не поддерживаются намеренно.
"""

from __future__ import annotations

from orchestrator import paths
import re

import os
from typing import Any


def _flow(t: str) -> Any:
    """Однострочные `[a, b]` и `{k: v, k2: v2}` без вложенности. 09.12: `new_ticket: {other: notify}` читалось
    строкой — рамка автономии не действовала, а `[]` / `[gitlab, jira]` были строками, не списками."""
    body = t[1:-1].strip()
    parts = [x.strip() for x in body.split(",")] if body else []
    if t.startswith("["):
        return [_scalar(x) for x in parts]
    out = {}
    for x in parts:
        k, sep, v = x.partition(":")
        if not sep:
            raise ValueError(f"settings: в {t!r} нет «ключ: значение»")
        out[k.strip()] = _scalar(v)
    return out


def _scalar(token: str) -> Any:
    t = token.strip()
    if (t.startswith("[") and t.endswith("]")) or (t.startswith("{") and t.endswith("}")):
        return _flow(t)
    if (t.startswith('"') and t.endswith('"')) or (t.startswith("'") and t.endswith("'")):
        return t[1:-1]
    low = t.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", ""):
        return None
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _strip_comment(line: str) -> str:
    """Срезать комментарий: первый '#' вне кавычек ('"…"' / "'…'"). '#' внутри кавычек — часть значения.
    Раньше при любой кавычке в строке комментарий не резался вовсе: `status: "Готово"  # …` давал статус
    с хвостом комментария (jira_close: no transition matching '"Готово"  # имя статуса…')."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def parse_yaml(text: str) -> dict:
    """Разбор YAML-поднабора: вложенные мапы, списки скаляров, скаляры, комментарии."""
    root: dict = {}
    stack: list[tuple[int, Any]] = [(-2, root)]

    for raw in text.splitlines():
        if "#" in raw:
            raw = _strip_comment(raw)
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        body = raw.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if body.startswith("- "):
            item = _scalar(body[2:])
            if not isinstance(container, (list, _Undecided)):
                raise ValueError(f"'- ' в не-списке: {raw!r}")
            container.append(item)
            continue

        if ":" not in body:
            raise ValueError(f"нет ':' в строке: {raw!r}")
        key, _, val = body.partition(":")
        key, val = key.strip(), val.strip()
        if not isinstance(container, (dict, _Undecided)):
            raise ValueError(f"ключ в списке: {raw!r}")

        if val == "":
            child = _Undecided(indent)
            container[key] = child
            stack.append((indent, child))
        else:
            container[key] = _scalar(val)

    return _finish(root)


class _Undecided:
    """Блок без решённого типа: решаем по первой дочерней строке."""

    def __init__(self, indent):
        self.indent = indent
        self.map: dict = {}
        self.lst: list = []

    def __setitem__(self, k, v):
        self.map[k] = v

    def append(self, v):
        self.lst.append(v)


def _finish(node):
    if isinstance(node, _Undecided):
        if node.lst:
            return [_finish(v) for v in node.lst]
        if not node.map:
            return None  # `key:` без вложенного блока = null (YAML-семантика)
        return {k: _finish(v) for k, v in node.map.items()}
    if isinstance(node, dict):
        return {k: _finish(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_finish(v) for v in node]
    return node


def _deep_merge(base: dict, overlay: dict) -> dict:
    out = dict(base)
    for k, v in (overlay or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self, data: dict | None = None):
        self._data = data or {}

    def get(self, path: str, default=None):
        node: Any = self._data
        for part in path.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node

    def merged(self, *overlays: dict) -> "Settings":
        data = self._data
        for ov in overlays:
            data = _deep_merge(data, ov or {})
        return Settings(data)

    def with_env(self, prefix: str = "ORC_") -> "Settings":
        """ORC_REVIEW__MAX_MRS=3 → review.max_mrs=3 (двойной '__' = уровень)."""
        overlay: dict = {}
        for k, v in os.environ.items():
            if not k.startswith(prefix):
                continue
            path = k[len(prefix) :].lower().split("__")
            cur = overlay
            for p in path[:-1]:
                cur = cur.setdefault(p, {})
            cur[path[-1]] = _scalar(v)
        return self.merged(overlay)

    @property
    def data(self) -> dict:
        return self._data


def load_settings(*yaml_texts: str, env_prefix: str = "ORC_") -> Settings:
    s = Settings({})
    for text in yaml_texts:
        if text:
            s = s.merged(parse_yaml(text))
    return s.with_env(env_prefix)


_KNOWN_KEYS: tuple | None = None


def known_keys() -> tuple[set, set, set]:
    """(известные «секция.ключ», секции со свободными ключами, известные секции) — O5. Известные: ключи поставляемого
    config/settings.yaml + литералы «секция.ключ» в коде + `limit(ctx, "секция", "ключ")`. Свободные — секции,
    которые код берёт целиком словарём (`settings.get("checkouts", {})`): ключи там — имена реп/юзкейсов. Секции —
    из того же скана (27.11, ревью: ручной список отстал на 11 секций — ложные «опечатка?» на старте)."""
    global _KNOWN_KEYS
    if _KNOWN_KEYS is not None:
        return _KNOWN_KEYS
    import os

    root = paths.ROOT
    keys, free, sections, texts = set(), set(), set(), []
    try:
        shipped = parse_yaml(open(os.path.join(root, "config", "settings.yaml"), encoding="utf-8").read())
        sections |= {sec for sec, v in shipped.items() if isinstance(v, dict)}
        keys |= {f"{sec}.{k}" for sec, v in shipped.items() if isinstance(v, dict) for k in v}
    except OSError:
        pass
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in ("tests", "var", ".git", "__pycache__", ".claude")]
        texts += [
            open(os.path.join(d, f), encoding="utf-8", errors="ignore").read() for f in files if f.endswith(".py")
        ]
    get = re.compile(r"""settings(?:\(\))?\.get\(\s*f?["'](\w+)[."'{]""")
    lim = re.compile(r"""limit\(\s*\w+\s*,\s*["'](\w+)["']\s*,\s*["'](\w+)["']""")
    for text in texts:
        sections |= set(get.findall(text)) | {a for a, _ in lim.findall(text)}
    secs = "|".join(sorted(sections, key=len, reverse=True))
    lit = re.compile(rf"""["']({secs})\.(\w+)""")
    whole = re.compile(rf"""settings\.get\(\s*["']({secs})["']""")
    for text in texts:
        keys |= {f"{a}.{b}" for a, b in lit.findall(text)} | {f"{a}.{b}" for a, b in lim.findall(text)}
        free |= set(whole.findall(text))
    _KNOWN_KEYS = (keys, free, sections)
    return _KNOWN_KEYS


def validate(settings: "Settings") -> list[str]:
    """Проблемы конфига → строки для лога (пусто — всё в порядке): неизвестные секции и ключи секций (O5:
    опечатка во вложенном ключе молча давала умолчание), нет user.login."""
    data = getattr(settings, "_data", {}) or {}
    # секция — словарь; скаляр верхнего уровня — флаг окружения ORC_<ИМЯ> (ORC_NO_PROXYCHAINS…), не опечатка
    keys, free, sections = known_keys()
    out = [
        f"settings: неизвестная секция `{k}` — опечатка? (известные: config/settings.yaml)"
        for k in sorted(data)
        if k not in sections and isinstance(data[k], dict)
    ]
    for sec in sorted(data):
        if sec in sections and sec not in free and isinstance(data[sec], dict):
            out += [
                f"settings: неизвестный ключ `{sec}.{k}` — опечатка? (известные: config/settings.yaml)"
                for k in sorted(data[sec])
                if f"{sec}.{k}" not in keys
            ]
    if not settings.get("user.login"):
        out.append("settings: не задан user.login — логин в GitLab/Jira/Mattermost (config/settings.yaml)")
    return out
