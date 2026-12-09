"""Удалённый tar бэга по presigned URL: обход индекса Range-запросами и докачка отдельных членов (curl)."""

from __future__ import annotations

import re
import subprocess
import time
import urllib.request
from pathlib import Path

from orchestrator.core.services.bags.names import BagError
from orchestrator.core.services.bags.navigator import USER_AGENT

BLOCK = 512
INDEX_READAHEAD = 4 << 20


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
