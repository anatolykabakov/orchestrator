"""Кэш бэгов на диске: индекс tar (один раз), скачивание только нужных топиков и окна."""

from __future__ import annotations

import concurrent.futures as cf
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path

from orchestrator.core.services.bags.names import (
    CAMERA_DIRS,
    BagError,
    _is_topic_dir,
    _stamps_ns,
    dir_topic,
    fmt_ms,
    parse_time,
    seg_utc,
    topic_dir,
    zone_h,
)
from orchestrator.core.services.bags.navigator import DEFAULT_API, find, nav_index, presign
from orchestrator.core.services.bags.tar import _curl, tar_index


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
