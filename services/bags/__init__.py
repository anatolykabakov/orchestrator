"""Бэги проездов: найти в каталоге, скачать только нужные топики и окно, прочитать и грепнуть.

Бэг — tar на 3–7 ГБ (камера — бо́льшая часть). Целиком не качаем: один раз обходим индекс tar
Range-запросами (кэш `<root>/.index/<BAG>.json`), дальше тянем ОТДЕЛЬНЫЕ члены архива — `params.json`,
`meta/` и сегменты нужных топиков, у которых время пересекает окно (по их `.idx`). На диске —
каталог в формате бэга (`<root>/<BAG>/__engineering__…/…`), который открывает `player_api_py.BinaryBag`;
повторный запрос докачивает только недостающее.

Каталог и индекс — по мотивам local_map_builder/docs/neuroslope/tools/fetch_bags.py и
fetch_bag_window.py (перенесено сюда: чекаут LMB переключается между ветками).
Время — UTC epoch-мс; окно можно задать «HH:MM:SS[.fff]» (UTC, дата из имени бэга), epoch или
«+секунды» от первого сообщения бэга (не от имени — имя ≠ время первого сообщения).
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import fcntl
import json
import os
import re
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEFAULT_API = "https://bag-navigator-api.adas.e-kama.com"
USER_AGENT = "orchestrator/bags"
API_PAGE_SIZE = 20  # сервер режет page_size до 20 независимо от запроса
BLOCK = 512
INDEX_READAHEAD = 4 << 20
PREFIX = "/engineering/adcu/debug/ZMQ/"
_SEG_TS = re.compile(r"(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)")


def zone_h(params: dict) -> float:
    """Пояс бэга, часы: zone_delta_hours из params.json (имена сегментов и метки — местное время)."""
    return float((params or {}).get("zone_delta_hours") or 0)


def seg_utc(name: str, zone: float = 0.0) -> float | None:
    """Имя сегмента/бэга с местным временем «2026_09_03_13_27_23…» → секунды UTC (пояс zone, часы); нет метки — None.
    Одно место на весь код (раньше — три разбора: окно сегментов, _utc, старт плеера replay; ADAS-51624)."""
    m = _SEG_TS.search(name or "")
    if not m:
        return None
    return dt.datetime(*map(int, m.groups()), tzinfo=dt.timezone.utc).timestamp() - zone * 3600


BAG_RE = re.compile(r"BAG_\d{4}(?:_\d\d){5}")  # имя бэга в тексте (тикет, тред, ссылка)
_DATE_RE = re.compile(r"_(\d{4})_(\d{2})_(\d{2})_")
CAMERA_DIRS = ("__J3__debug__ZMQ__camera", "__J3__debug__ZMQ__camera_meta")


class BagError(RuntimeError):
    pass


# --- каталог bag-navigator ---------------------------------------------------------------------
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


# --- удалённый tar: индекс и члены ---------------------------------------------------------------
def _range_get(url: str, start: int, end: int, attempts: int = 5) -> bytes:
    last = ""
    for _ in range(attempts):
        req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end - 1}", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read()
            if len(data) == end - start:
                return data
            last = f"short read {len(data)} != {end - start}"
        except Exception as e:  # noqa: BLE001 — сетевые ошибки разные, повторяем
            last = str(e)
    raise BagError(f"range get @{start}+{end - start}: {last}")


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
        return [(f"{dirs[f[0]]}/{f[1]}" if f[0] is not None and dirs[f[0]] else f[1], int(f[2]), int(f[3])) for f in d["files"]]
    except (BagError, OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def tar_index(url: str, total: int) -> list[tuple[str, int, int]]:
    """Обход удалённого tar → [(имя члена, смещение данных, размер)]; заголовки — с read-ahead."""
    members: list[tuple[str, int, int]] = []
    base, buf = 0, b""

    def get(start: int, size: int) -> bytes:
        nonlocal base, buf
        if base <= start and start + size <= base + len(buf):
            return buf[start - base : start - base + size]
        want = max(size, INDEX_READAHEAD)
        if total:
            want = min(want, max(size, total - start))
        buf, base = _range_get(url, start, start + want), start
        return buf[:size]

    pos, long_name, pax_name = 0, None, None
    while not (total and pos >= total):
        hdr = get(pos, BLOCK)
        if hdr == b"\0" * BLOCK:
            break
        name = hdr[0:100].split(b"\0", 1)[0].decode("utf-8", "replace")
        size = int(hdr[124:136].split(b"\0", 1)[0].strip() or b"0", 8)
        flag = hdr[156:157]
        prefix = hdr[345:500].split(b"\0", 1)[0].decode("utf-8", "replace")
        name = f"{prefix}/{name}" if prefix else name
        data = pos + BLOCK
        if flag == b"L":
            long_name = get(data, size).split(b"\0", 1)[0].decode("utf-8", "replace")
        elif flag == b"x":
            m = re.search(r"\d+ path=([^\n]+)\n", get(data, size).decode("utf-8", "replace"))
            pax_name = m.group(1) if m else None
        elif flag in (b"0", b"\0", b""):
            members.append((pax_name or long_name or name, data, size))
            long_name = pax_name = None
        else:
            long_name = pax_name = None
        pos = data + ((size + BLOCK - 1) // BLOCK) * BLOCK
    return members


def _curl(url: str, dest: Path, start: int, end: int) -> None:
    """Один диапазон байт с докачкой (HTTP/1.1 — без h2 stream reset под нагрузкой)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    want = end - start + 1
    for attempt in range(1, 13):
        have = dest.stat().st_size if dest.is_file() else 0
        if have >= want:
            return
        with open(dest, "ab") as fh:
            rc = subprocess.run(
                [
                    "curl",
                    "-sS",
                    "--fail",
                    "--http1.1",
                    "--connect-timeout",
                    "30",
                    "--speed-limit",
                    "10240",
                    "--speed-time",
                    "60",
                    "-r",
                    f"{start + have}-{end}",
                    "-o",
                    "-",
                    url,
                ],
                check=False,
                stdout=fh,
            ).returncode
        if rc == 0 and dest.stat().st_size >= want:
            return
        time.sleep(min(attempt * 2, 20))
    raise BagError(f"не скачался {dest.name}")


# --- имена топиков и время ---------------------------------------------------------------------
MQTT_ROOT = "vehicle"  # MQTT-топики машины (vehicle/<VIN>/assist/…, …/hardware/…) — каталоги vehicle__<VIN>__…


def _is_topic_dir(p: str) -> bool:
    """Каталог топика в tar бэга: ZMQ — «__engineering__…», MQTT — «vehicle__<VIN|*>__…» (24.11: MQTT не видели)."""
    return p.startswith("__") or p.startswith(f"{MQTT_ROOT}__")


def topic_dir(topic: str) -> str:
    """Каталог топика в бэге: «objects/VisionLaneMarkList» → __engineering__adcu__debug__ZMQ__objects__…;
    MQTT «vehicle/<VIN>/assist/x» → vehicle__<VIN>__assist__x."""
    t = topic.strip()
    if _is_topic_dir(t):
        return t
    if t.startswith(f"{MQTT_ROOT}/"):
        return t.replace("/", "__")
    full = t if t.startswith("/") else PREFIX + t
    return full.replace("/", "__")


def dir_topic(d: str) -> str:
    return d.replace("__", "/")


def _stamps_ns(idx: Path) -> list[int]:
    raw = idx.read_bytes()
    n = len(raw) // 8
    return list(struct.unpack(f"<{n}q", raw[: n * 8])) if n else []


def bag_day(bag: str) -> dt.date:
    m = _DATE_RE.search(bag)
    if not m:
        raise BagError(f"в имени бэга нет даты: {bag}")
    return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_time(spec: str | float | int, bag: str, start_ms: int | None) -> int:
    """Момент → UTC epoch-мс. «10:30:37.905» — UTC в день бэга; «2026-09-03T10:30:37.9Z» — ISO UTC;
    «+195.2» — секунды от первого сообщения бэга; число > 1e12 — epoch-мс, > 1e9 — epoch-с."""
    s = str(spec).strip()
    if s.startswith("+"):
        if start_ms is None:
            raise BagError("относительное время: сначала скачайте хоть один топик (нужен старт бэга)")
        return start_ms + int(float(s) * 1000)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]00:?00)?$", s)
    if m:  # ISO «2026-09-03T10:30:28.5Z» — UTC
        day = dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.timezone.utc)
        hms = [float(x) for x in m.group(2).split(":")]
        return int(day.timestamp() * 1000 + (hms[0] * 3600 + hms[1] * 60 + (hms[2] if len(hms) > 2 else 0)) * 1000)
    if re.match(r"^\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?$", s):
        parts = [float(x) for x in s.split(":")]
        h, m_, sec = parts[0], parts[1], parts[2] if len(parts) > 2 else 0.0
        day = dt.datetime.combine(bag_day(bag), dt.time(0), tzinfo=dt.timezone.utc)
        return int(day.timestamp() * 1000 + (h * 3600 + m_ * 60 + sec) * 1000)
    v = float(s)
    if v < 1e9:  # 22.11 (ревью сессий ADAS-55322): t0="1670" принималось как 1970 год — окно молча пустое
        raise BagError(
            f"время «{s}» — не epoch и не смещение: смещение от начала бэга — «+{s}», время дня UTC — HH:MM:SS, "
            "или ISO 2026-09-03T10:30:28"
        )
    return int(v) if v > 1e12 else int(v * 1000)


def fmt_ms(ms: int) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)
    return t.strftime("%H:%M:%S.") + f"{ms % 1000:03d}"


# --- хранилище --------------------------------------------------------------------------------
class BagStore:
    """Кэш бэгов на диске (<root>/<BAG>/) + индексы tar (<root>/.index/)."""

    def __init__(self, root: str = "~/atom/bags", api: str = DEFAULT_API, log=None, jobs: int = 8):
        self.root = Path(os.path.expanduser(root))
        self.api, self.log, self.jobs = api, log, jobs

    def _info(self, msg: str) -> None:
        if self.log:
            self.log.info(f"bags: {msg}")

    @contextmanager
    def _lock(self, bag: str):
        (self.root / ".locks").mkdir(parents=True, exist_ok=True)
        with open(self.root / ".locks" / f"{bag}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def index(self, bag: str) -> tuple[dict, list[tuple[str, int, int]]]:
        """(строка каталога, члены tar); индекс кэшируется — обход 3-ГБ tar минуты, повторно — нет."""
        cache = self.root / ".index" / f"{bag}.json"
        if cache.is_file():
            d = json.loads(cache.read_text())
            return d.get("catalog") or {}, [tuple(m) for m in d["members"]]
        row = find(self.api, bag)
        members = nav_index(self.api, row)
        if not members:
            url, size = presign(self.api, row)
            self._info(f"{bag}: обход индекса tar ({size >> 20} МБ) — один раз")
            members = tar_index(url, size)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"bag": bag, "catalog": row, "members": members}))
        return row, members

    def topics(self, bag: str) -> list[dict]:
        """Топики бэга без скачивания: {topic, dir, files, bytes, local_bytes}."""
        _, members = self.index(bag)
        by: dict[str, list[int]] = {}
        for name, _off, size in members:
            parts = name.split("/")
            d = next((p for p in parts[:-1] if _is_topic_dir(p)), None)
            if d:
                by.setdefault(d, [0, 0])
                by[d][0] += 1
                by[d][1] += size
        out = []
        for d, (n, sz) in sorted(by.items()):
            local = self.root / bag / d
            have = sum(f.stat().st_size for f in local.glob("*") if f.is_file()) if local.is_dir() else 0
            out.append({"topic": dir_topic(d), "dir": d, "files": n, "bytes": sz, "local_bytes": have})
        return out

    def params(self, bag: str) -> dict:
        try:
            return json.loads((self.root / bag / "params.json").read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def start_ms(self, bag: str) -> int | None:
        """Время первого сообщения бэга, epoch-мс: params.json start_time, иначе мин. по .idx."""
        st = self.params(bag).get("start_time")
        if st:
            return int(st) // 1_000_000
        first = None
        for idx in (self.root / bag).glob("*/*.idx"):
            if idx.parent.name in CAMERA_DIRS:
                continue
            st = _stamps_ns(idx)
            if st:
                first = st[0] if first is None else min(first, st[0])
        return first // 1_000_000 if first is not None else None

    def fetch(
        self,
        bag: str,
        topics: list[str],
        window: tuple[str, str] | None = None,
        pad_s: float = 10.0,
        max_bytes: int = 4 << 30,
    ) -> dict:
        """Скачать params.json, meta/ и сегменты топиков, пересекающие окно (+pad до/после).
        Без окна — топики целиком. Уже скачанное не тянем. → сводка."""
        with self._lock(bag):
            row, members = self.index(bag)
            url, _ = presign(self.api, row) if row else presign(self.api, find(self.api, bag))
            out = self.root / bag
            dirs = {topic_dir(t) for t in topics}
            known = {next((p for p in m[0].split("/")[:-1] if _is_topic_dir(p)), "") for m in members}
            missing = sorted(d for d in dirs if d not in known)
            base = [m for m in members if m[0].split("/")[-1] == "params.json" or "/meta/" in f"/{m[0]}"]
            self._get(url, base, out)  # params.json: время старта, пояс имён сегментов, типы топиков
            seg = [m for m in members if any(f"/{d}/" in f"/{m[0]}" for d in dirs)]
            data = seg
            if window:
                start = self.start_ms(bag)
                lo = parse_time(window[0], bag, start) - int(pad_s * 1000)
                hi = parse_time(window[1], bag, start) + int(pad_s * 1000)
                data = self._window(seg, lo, hi, zone_h(self.params(bag)))
            need = sum(m[2] for m in data if not self._have(out, m))
            if need > max_bytes:
                raise BagError(f"слишком много: {need >> 20} МБ > {max_bytes >> 20} МБ — сузь окно/топики")
            got = self._get(url, data, out)
            return {
                "bag": bag,
                "path": str(out),
                "topics": sorted(dir_topic(d) for d in dirs if d in known),
                "missing": [dir_topic(d) for d in missing],
                "segments": len(data),
                "downloaded_mb": round(got / 2**20, 1),
                "start": fmt_ms(self.start_ms(bag) or 0),
            }

    @staticmethod
    def _window(seg, lo: int, hi: int, zone_h: int) -> list:
        """Сегменты (.bin+.idx), пересекающие [lo, hi]: имя сегмента — местное время его начала
        («2026_09_03_13_27_23», пояс — zone_delta_hours из params.json), конец — начало следующего.
        Без скачивания всех .idx: тысячи мелких запросов — минуты."""
        by_dir: dict[str, dict[int, list]] = {}
        for m in seg:
            d, stem = m[0].split("/")[-2], Path(m[0]).stem
            t = seg_utc(stem[:19], zone_h)
            if t is None:
                continue
            ms = int(t * 1000)
            by_dir.setdefault(d, {}).setdefault(ms, []).append(m)
        keep = []
        for starts in by_dir.values():
            order = sorted(starts)
            for i, st in enumerate(order):
                end = order[i + 1] if i + 1 < len(order) else st + 3_600_000
                if st <= hi and end >= lo:
                    keep += starts[st]
        return keep

    @staticmethod
    def _rel(name: str) -> Path:
        """Путь члена внутри каталога бэга (без корневой папки архива, если она есть)."""
        parts = name.split("/")
        for i, p in enumerate(parts):
            if _is_topic_dir(p) or p == "meta":
                return Path(*parts[i:])
        return Path(parts[-1])

    def _have(self, out: Path, m) -> bool:
        dest = out / self._rel(m[0])
        return dest.is_file() and dest.stat().st_size == m[2]

    def _get(self, url: str, members, out: Path) -> int:
        todo = [m for m in members if not self._have(out, m)]

        def one(m):
            dest = out / self._rel(m[0])
            if dest.is_file():
                dest.unlink()
            if m[2]:
                _curl(url, dest, m[1], m[1] + m[2] - 1)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.touch()
            return m[2]

        with cf.ThreadPoolExecutor(max_workers=self.jobs) as ex:
            return sum(ex.map(one, todo))


# --- сборка бэга -------------------------------------------------------------------------------
_KEY_TOPICS = (
    "navigation_api/PlanningMode",
    "navigation_api/VehicleControlsStatus",
    "node_health/NodeHealth",
    "LinuxStats",
    "PerfStats",
)


def _utc(ts: str, zone_h: float = 0.0) -> dt.datetime | None:
    """«2026_11_10_11_04_16» / «2026-11-10T14:01:10» (местное, zone_h) → UTC."""
    t = seg_utc(ts, zone_h) if re.fullmatch(r"\d{4}(?:_\d\d){5}", ts or "") else None
    if t is not None:
        return dt.datetime.fromtimestamp(t, dt.timezone.utc)
    try:
        return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc) - dt.timedelta(hours=zone_h)
    except (ValueError, TypeError):
        return None


_CFG_RE = re.compile(r"(?i)(^|/)(config|configs|etc)/.*(da_|navigation|tinyware|control|node_run).*\.(json|cfg|ya?ml)$")
PASSPORT_PKGS = ("navigation", "appware", "adas-spec", "local_map_builder", "parking_node", "ldw")


def lock_pins(text: str, pkgs=PASSPORT_PKGS) -> dict:
    """conan.lock / conanfile → {пакет: версия@канал} для ключевых пакетов (ревизия и время — отброшены)."""
    out = {}
    for name in pkgs:
        m = re.search(rf'"{re.escape(name)}/([^"#%]+)', text or "")
        if m:
            out[name] = m.group(1)
    return out


def passport(store: "BagStore", bag: str, repo: str = "") -> str:
    """Паспорт бэга = build_info с пинами пакетов; кэш в каталоге бэга (meta бэга не меняется). Не кэшируем,
    если сборку не определить или коммита нет в локальной репе — следующий раз репа может догнать."""
    cache = store.root / bag / "passport.txt"
    if cache.exists():
        return cache.read_text()
    text = build_info(store, bag, repo)
    if "пакеты (conan.lock коммита)" in text:
        try:
            cache.write_text(text)
        except OSError:
            pass
    return text


def build_info(store: "BagStore", bag: str, repo: str = "") -> str:
    """Сборка ПО, на которой записан бэг, — с доказательствами. meta/versions_adas пишется при выгрузке
    и бывает от следующей установки; верная — записанная до начала бэга и после старта сеанса ПО
    (старт bev по имени лога в meta/logs/*/tmp_logs/redirected, имя — местное время)."""
    store.fetch(bag, [])  # params.json + meta/
    root = store.root / bag
    p = store.params(bag)
    zone = zone_h(p)
    t0 = dt.datetime.fromtimestamp(int(p["start_time"]) / 1e9, dt.timezone.utc) if p.get("start_time") else None
    t1 = dt.datetime.fromtimestamp(int(p["stop_time"]) / 1e9, dt.timezone.utc) if p.get("stop_time") else None
    hm = lambda t: t.strftime("%H:%M:%S") if t else "?"  # noqa: E731
    lines = [f"{bag}: запись {hm(t0)}–{hm(t1)} UTC"]

    starts: dict[str, set] = {}
    for f in root.glob("meta/logs/*/tmp_logs/redirected/*.log"):
        m = re.match(r"(.+?)_(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", f.stem)
        if m and (t := _utc(m.group(2), zone)):
            starts.setdefault(m.group(1), set()).add(t)
    bev = sorted(starts.get("bev", set()))
    session = max((t for t in bev if not t0 or t <= t0), default=None)
    restart = [t for t in bev if t0 and t1 and t0 < t <= t1]
    lines.append(
        f"сеанс ПО: bev стартовал {hm(session)} UTC"
        + (f"; перезапуск во время записи: {', '.join(map(hm, restart))}" if restart else "; без перезапусков")
        if session
        else "сеанс ПО: логов старта bev нет"
    )

    vers = []
    for f in sorted(root.glob("meta/versions_adas/*.json")):
        try:
            c = json.loads(f.read_text()).get("root") or {}
        except (OSError, json.JSONDecodeError):
            continue
        vers.append((_utc(f.stem), c.get("commit", ""), c.get("date", ""), c.get("message", "")))
    av = p.get("adas_version") or {}
    src = Path(av.get("source_fname") or "").stem
    if (av.get("root") or {}).get("commit") and src not in {f.stem for f in root.glob("meta/versions_adas/*.json")}:
        r = av["root"]  # снимок в params.json — на момент записи (сам файл в meta мог не сохраниться)
        vers.append((_utc(src), r.get("commit", ""), r.get("date", ""), (r.get("message") or "") + " [params.json]"))
    vers.sort(key=lambda v: v[0] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    pick, weak = None, None
    for t, commit, date, msg in vers:
        before = bool(t and (not t0 or t <= t0))
        in_session = bool(t and session and t >= session - dt.timedelta(minutes=5))
        lines.append(
            f"  versions_adas {hm(t)} UTC: {commit[:10]} ({date}) «{msg[:60]}»"
            + (
                "  ← до начала бэга, в текущем сеансе"
                if before and (in_session or not session)
                else (
                    "  — до старта сеанса (ПО могло смениться при перезапуске)"
                    if before
                    else "  — после начала бэга (от следующей установки)"
                )
            )
        )
        if before and (in_session or not session):
            pick = (t, commit)
        elif before:
            weak = (t, commit)
    gi = (av.get("root") or {}).get("commit", "")
    if gi:
        # params.json.adas_version — копия /atom/etc/git_info.json (apmhelper.sh кладёт её в пакет при сборке),
        # снятая рекордером на момент записи: источник правды о прошивке. meta/versions_adas — снимки на момент
        # выгрузки, бывают от следующей установки (BAG_2026_11_13_10_09_24: 12:09 после бэга 10:09)
        other = pick[1] if pick and pick[1] != gi else (weak[1] if not pick and weak and weak[1] != gi else "")
        pick = (_utc(src), gi)
        lines.append(
            f"СБОРКА: adcu_soc_sw {gi} (git_info.json на момент записи — params.json, снимок {src})"
            + (f"; meta/versions_adas до бэга называет {other[:10]} — верь git_info" if other else "")
        )
    elif pick:
        lines.append(f"СБОРКА: adcu_soc_sw {pick[1]} (versions_adas {hm(pick[0])} — до начала бэга, после старта bev)")
    elif weak:
        pick = weak
        lines.append(
            f"СБОРКА (не точно): adcu_soc_sw {weak[1]} — снимок {hm(weak[0])} до старта сеанса {hm(session)}; "
            "подтверди набором топиков и строками логов"
        )
    else:
        lines.append("СБОРКА: не определить по meta — снимков до начала бэга нет; сверяй набор топиков и строки логов")

    have = {t["topic"] for t in store.topics(bag)}
    lines.append(
        "топики: " + ", ".join(f"{k} {'есть' if any(h.endswith(k) for h in have) else 'нет'}" for k in _KEY_TOPICS)
    )
    rnc = (p.get("run_node_config_history") or [{}])[-1].get("config", {}).get("etc", {}).get("config", {})
    if rnc:
        on = sorted(k for k, v in rnc.items() if v is True)
        lines.append("ноды включены (node_run_config): " + ", ".join(on))
        da = {k: rnc[k] for k in sorted(rnc) if k == "da" or k.startswith("da_")}
        if da:  # смысл флагов зависит от сборки: da_legacy в 2.6.x — legacy-нода adcu, в 2.7 — мост navigation
            lines.append("режим DA (node_run_config): " + ", ".join(f"{k}={str(v).lower()}" for k, v in da.items()))
    if pick and repo and Path(repo, ".git").exists():
        import subprocess

        g = lambda *a: subprocess.run(
            ["git", "-C", repo, *a], capture_output=True, text=True
        ).stdout.strip()  # noqa: E731
        info = g("show", "-s", "--format=%cI %s", pick[1])
        if info:
            br = [b.strip() for b in g("branch", "-r", "--contains", pick[1]).splitlines()][:4]
            lines.append(f"коммит {pick[1][:10]}: {info[:90]}; ветки: {', '.join(br) or 'ни в одной (MR/ребейз)'}")
            tag = g("describe", "--tags", pick[1])
            if tag:
                lines.append(f"ближайший тег: {tag}")
            pins = lock_pins(g("show", f"{pick[1]}:conan/conan.lock") or g("show", f"{pick[1]}:conan/conanfile.py"))
            if pins:
                lines.append("пакеты (conan.lock коммита): " + ", ".join(f"{k} {v}" for k, v in pins.items()))
            # конфиги прошивки на этом коммите: blob — чтобы два паспорта сравнивались «тот же файл / другой»
            cfg = [ln.split(None, 3) for ln in g("ls-tree", "-r", pick[1]).splitlines()]
            cfg = [(c[3], c[2][:8]) for c in cfg if len(c) == 4 and _CFG_RE.search(c[3])][:15]
            if cfg:
                lines.append("конфиги DA/навигации в adcu: " + ", ".join(f"{path} @{blob}" for path, blob in cfg))
            subs = av.get("submodules") if gi else None
            addon = next(
                (
                    x.get("commit", "")
                    for x in subs or []
                    if isinstance(x, dict) and x.get("path") == "depend/atom_addon"
                ),
                "",
            )
            if addon and Path(repo, "depend/atom_addon").exists():
                ga = lambda *a: g("-C", "depend/atom_addon", *a)  # noqa: E731
                etc = [ln.split(None, 3) for ln in ga("ls-tree", "-r", addon, "addon/atom/etc").splitlines()]
                etc = [
                    (c[3].removeprefix("addon/atom/etc/"), c[2][:8])
                    for c in etc
                    if len(c) == 4 and re.search(r"\.(json|cfg|ya?ml)$", c[3])
                ]
                lines.append(
                    f"atom_addon {addon[:10]}: "
                    + (", ".join(f"{n} @{b}" for n, b in etc) or "коммита нет в локальном сабмодуле (git fetch)")
                )
        else:
            lines.append(f"коммит {pick[1][:10]} в локальной репе не найден (git_read подтянет)")
    return "\n".join(lines)
