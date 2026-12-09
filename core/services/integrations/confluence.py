"""Боевой Confluence — через atom_services_suite, тем же входом, что Jira (пароль из env, форма Seraph).

02.12 ADAS-55753: флеймграфы и трейсы perf лежали вложениями на страницах Confluence Тимура, а у демона не было
ни инструмента, ни входа — разложение сделали по LinuxStats и «попросили Тимура выложить». Здесь: страница
текстом, список вложений, скачивание вложения в var/confluence/<id страницы>/.
"""

from __future__ import annotations

import html
import os
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote_plus, urlparse

from orchestrator import paths
from orchestrator.core.services.integrations.jira import atlassian_cfg

DOWNLOAD_MAX = 200 << 20  # трейсы perf — десятки МБ; больше — не в рабочий каталог модели


class _Text(HTMLParser):
    """storage-формат страницы → текст: абзацы и заголовки строками, таблицы — `| a | b |`, макросы — без разметки."""

    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []
        elif tag in self.BLOCK and self.cell is None:
            self.out.append("\n")
        if tag.startswith("h") and len(tag) == 2 and tag[1].isdigit() and self.cell is None:
            self.out.append("#" * int(tag[1]) + " ")
        if tag == "li" and self.cell is None:
            self.out.append("- ")
        if tag == "ri:attachment":  # ссылка на вложение — имя файла в тексте (его и скачивают)
            name = dict(attrs).get("ri:filename")
            if name:
                (self.cell if self.cell is not None else self.out).append(f"[вложение: {name}]")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.out.append("\n| " + " | ".join(self.row) + " |")
            self.row = None

    def handle_data(self, data):
        (self.cell if self.cell is not None else self.out).append(data)


def storage_to_text(storage: str) -> str:
    p = _Text()
    p.feed(storage or "")
    text = html.unescape("".join(p.out))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()


def parse_ref(ref: str) -> dict:
    """Ссылка или id страницы → {"id"} | {"space", "title"}. Формы: /display/SPACE/Title+With+Pluses,
    /pages/viewpage.action?pageId=N, /spaces/SPACE/pages/N/…, голый номер."""
    ref = (ref or "").strip()
    if ref.isdigit():
        return {"id": ref}
    u = urlparse(ref)
    q = parse_qs(u.query)
    if q.get("pageId"):
        return {"id": q["pageId"][0]}
    m = re.search(r"/spaces/[^/]+/pages/(\d+)", u.path)
    if m:
        return {"id": m.group(1)}
    m = re.search(r"/display/([^/]+)/(.+)$", u.path)
    if m:
        return {"space": m.group(1), "title": unquote_plus(m.group(2))}
    raise ValueError(f"не понял ссылку на страницу Confluence: {ref!r} (нужны /display/SPACE/Title, ?pageId=N или id)")


class ConfluenceLive:
    def __init__(self):
        self._client = None

    def _http(self):
        if self._client is None:
            cfg = atlassian_cfg()  # до импорта suite: кладёт его src в sys.path
            from atom_services_suite.clients.factory import build_confluence

            self._client = build_confluence(cfg)
            # Протухшая кука даёт анонимный ответ; suite ловит его только на 2xx (нет X-AUSERNAME), а страница
            # анонимно отвечает 404 «No space» — вход не запускался. user/current анонимно — 200: он и запускает вход.
            self._client._http.request_json("GET", "/rest/api/user/current")
        return self._client._http

    def page_id(self, ref: str) -> str:
        r = parse_ref(ref)
        if "id" in r:
            return r["id"]
        found = (
            self._http().request_json("GET", f"/rest/api/content?spaceKey={r['space']}&title={_q(r['title'])}&limit=1")
            or {}
        )
        rows = found.get("results") or []
        if not rows:
            raise LookupError(f"страница «{r['title']}» в пространстве {r['space']} не найдена")
        return str(rows[0]["id"])

    def page(self, ref: str) -> dict:
        pid = self.page_id(ref)
        d = self._http().request_json("GET", f"/rest/api/content/{pid}?expand=body.storage,version,space") or {}
        return {
            "id": pid,
            "title": d.get("title", ""),
            "space": (d.get("space") or {}).get("key", ""),
            "version": (d.get("version") or {}).get("number"),
            "updated": (d.get("version") or {}).get("when", ""),
            "text": storage_to_text(((d.get("body") or {}).get("storage") or {}).get("value", "")),
        }

    def attachments(self, ref: str) -> tuple[str, list[dict]]:
        pid = self.page_id(ref)
        out, start = [], 0
        while True:
            d = (
                self._http().request_json(
                    "GET", f"/rest/api/content/{pid}/child/attachment?limit=100&start={start}&expand=version"
                )
                or {}
            )
            rows = d.get("results") or []
            for a in rows:
                out.append(
                    {
                        "name": a.get("title", ""),
                        "size": int((a.get("extensions") or {}).get("fileSize") or 0),
                        "type": (a.get("extensions") or {}).get("mediaType", ""),
                        "when": (a.get("version") or {}).get("when", "")[:10],
                        "download": (a.get("_links") or {}).get("download", ""),
                    }
                )
            if len(rows) < 100:
                return pid, out
            start += 100

    def download(self, ref: str, name: str) -> str:
        pid, rows = self.attachments(ref)
        hit = next((a for a in rows if a["name"] == name), None)
        if hit is None:
            raise LookupError(f"вложения {name!r} на странице {pid} нет")
        if hit["size"] > DOWNLOAD_MAX:
            raise ValueError(f"{name}: {hit['size'] >> 20} МБ — больше {DOWNLOAD_MAX >> 20} МБ, не качаю")
        dest_dir = os.path.join(paths.ROOT, "var", "confluence", pid)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(name))
        if os.path.exists(dest) and os.path.getsize(dest) == hit["size"]:
            return dest  # уже скачан
        data = self._http().request_bytes("GET", hit["download"], timeout=600)
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        return dest


def _q(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="")
