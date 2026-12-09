"""Каталог bag-navigator (https://bag-navigator.adas.e-kama.com/): строки каталога, presigned URL tar бэга,
готовый индекс архива. Веб-интерфейс за OAuth, API бэкенда открыт в корпоративной сети."""

from __future__ import annotations

import datetime as dt
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from orchestrator.core.services.bags.names import _DATE_RE, BagError

DEFAULT_API = "https://bag-navigator-api.adas.e-kama.com"
USER_AGENT = "orchestrator/bags"
API_PAGE_SIZE = 20  # сервер режет page_size до 20 независимо от запроса


def _api_get(api: str, path: str, query: dict[str, str] | None = None) -> Any:
    url = api.rstrip("/") + path + ("?" + urllib.parse.urlencode(query) if query else "")
    last: Exception | None = None
    for attempt in range(1, 5):
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                break
        except (TimeoutError, urllib.error.URLError, json.JSONDecodeError) as e:
            last = e
        time.sleep(0.4 * attempt)
    raise BagError(f"bag-navigator недоступен: {url}: {last}")


def _unwrap(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        inner = payload["data"]
        if isinstance(inner, dict) and "data" in inner and set(inner) <= {"data", "meta", "pagination"}:
            return inner["data"]
        return inner
    return payload


def _rows(payload: Any) -> list[dict]:
    inner = _unwrap(payload)
    if isinstance(inner, dict) and isinstance(inner.get("results"), list):
        inner = inner["results"]
    return [b for b in inner if isinstance(b, dict)] if isinstance(inner, list) else []


def _name(row: dict) -> str:
    return str(row.get("bag_name") or row.get("file_name") or row.get("name") or "").removesuffix(".tar")


def catalog(api: str, since: dt.date, until: dt.date, vehicle: str = "", limit: int = 50) -> list[dict]:
    """Бэги за даты [since, until] (опц. одной машины), постранично."""
    out: list[dict] = []
    page = 1
    while page <= 50 and len(out) < limit:
        chunk = _rows(
            _api_get(
                api,
                "/api/v1/bag_catalog/get_bags/",
                {
                    "record_date_gte": since.isoformat(),
                    "record_date_lte": until.isoformat(),
                    "page_size": str(API_PAGE_SIZE),
                    "page": str(page),
                },
            )
        )
        out += [
            r for r in chunk if not vehicle or vehicle.replace("-", "") in str(r.get("vehicle", "")).replace("-", "")
        ]
        if len(chunk) < API_PAGE_SIZE:
            break
        page += 1
    return out[:limit]


def find(api: str, name: str) -> dict:
    """Строка каталога по имени (поиск каталога ненадёжен — по дате из имени)."""
    m = _DATE_RE.search(name)
    if not m:
        raise BagError(f"в имени бэга нет даты: {name}")
    day = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    for row in catalog(api, day, day + dt.timedelta(days=1), limit=1000):
        if _name(row) == name:
            return row
    raise BagError(f"бэг не найден в каталоге: {name}")


def presign(api: str, row: dict) -> tuple[str, int]:
    uuid = row.get("bag_id") or row.get("id") or row.get("uuid")
    info = _unwrap(_api_get(api, f"/api/v1/bag_catalog/bags/{uuid}/presigned_url/"))
    if not isinstance(info, dict) or not info.get("url"):
        raise BagError(f"нет presigned url для {_name(row)}")
    return str(info["url"]), int(info.get("size") or row.get("bag_size") or 0)


def nav_index(api: str, row: dict) -> list[tuple[str, int, int]] | None:
    """Индекс архива от бег-навигатора (archive_index → index.json: dirs + files [i, имя, смещение, размер, …]) —
    секунды вместо обхода tar (24.11: обход — 125 тыс. range-запросов, 10–25 мин на бег, параллельные прогоны
    ждали на локе бега). None — индекса нет / не скачался: обходим tar."""
    bid = row.get("bag_id")
    if not bid:
        return None
    try:
        info = _unwrap(_api_get(api, f"/api/v1/bag_catalog/bags/{bid}/archive_index/"))
        url = (info or {}).get("url") if isinstance(info, dict) else None
        if not url:
            return None
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=120) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        dirs = d["dirs"]
        return [
            (f"{dirs[f[0]]}/{f[1]}" if f[0] is not None and dirs[f[0]] else f[1], int(f[2]), int(f[3]))
            for f in d["files"]
        ]
    except (BagError, OSError, ValueError, KeyError, IndexError, TypeError):
        return None
