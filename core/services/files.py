"""Скачанные вложения (Mattermost, Confluence): безопасная распаковка архивов и обзор содержимого.

Модели tar/unzip/xz закрыты белым списком bash (deploy/opencode-agents.json) — распаковывает демон: без выхода за
папку (абсолютные пути, «..», ссылки наружу, устройства), с потолком размера и числа файлов; вложенные архивы
(архив перф-трейсов: .tar.xz → 11 × perf_traces.tar, 03.12) — тоже, до depth уровней.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import shutil
import tarfile
import zipfile

MAX_BYTES = 4 << 30  # распакованного на один архив (вместе с вложенными)
MAX_FILES = 20_000
_TAR = (".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2")
_ONE = {".gz": gzip.open, ".xz": lzma.open, ".bz2": bz2.open}  # одиночный сжатый файл (не tar)
_DONE = ".unpacked"  # метка: распаковано целиком — повторно не распаковываем


def is_archive(path: str) -> bool:
    p = path.lower()
    return p.endswith(_TAR) or p.endswith(".zip") or os.path.splitext(p)[1] in _ONE


def _inside(root: str, name: str) -> str:
    """Путь элемента архива внутри root или исключение (абсолютный путь / «..»)."""
    dest = os.path.realpath(os.path.join(root, name))
    if dest != root and not dest.startswith(root + os.sep):
        raise ValueError(f"элемент архива вне папки: {name}")
    return dest


class _Budget:
    def __init__(self):
        self.bytes = self.files = 0

    def take(self, size: int) -> None:
        self.bytes += max(0, size)
        self.files += 1
        if self.bytes > MAX_BYTES or self.files > MAX_FILES:
            raise ValueError(f"архив больше {MAX_BYTES >> 30} ГБ или {MAX_FILES} файлов — распаковку прервал")


def _untar(path: str, root: str, budget: _Budget, skipped: list[str]) -> None:
    with tarfile.open(path) as tf:  # сжатие (gz/xz/bz2) tarfile определяет сам
        for m in tf:
            if not (m.isfile() or m.isdir()):  # ссылки, устройства, fifo — не нужны и опасны
                skipped.append(f"{m.name} (не файл)")
                continue
            dest = _inside(root, m.name)
            if m.isdir():
                os.makedirs(dest, exist_ok=True)
                continue
            budget.take(m.size)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            src = tf.extractfile(m)
            with src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)


def _unzip(path: str, root: str, budget: _Budget, skipped: list[str]) -> None:
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            dest = _inside(root, info.filename)
            if info.is_dir():
                os.makedirs(dest, exist_ok=True)
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:  # симлинк в zip
                skipped.append(f"{info.filename} (ссылка)")
                continue
            budget.take(info.file_size)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)


def _one(path: str, root: str, budget: _Budget) -> None:
    name = os.path.splitext(os.path.basename(path))[0]
    dest = _inside(root, name)
    with _ONE[os.path.splitext(path.lower())[1]](path, "rb") as src, open(dest, "wb") as out:
        while chunk := src.read(1 << 20):
            budget.bytes += len(chunk)
            if budget.bytes > MAX_BYTES:
                raise ValueError(f"распакованный файл больше {MAX_BYTES >> 30} ГБ — прервал")
            out.write(chunk)
    budget.take(0)


def unpack(path: str, dest: str = "", depth: int = 3) -> dict:
    """Архив → папка (по умолчанию <архив>.d/), вложенные архивы — рядом в <имя>.d/ (до depth уровней).
    → {"dir", "archives": [распакованные], "skipped": [пропущенные элементы]}. Уже распакованное — не трогает."""
    root = os.path.realpath(dest or path + ".d")
    out = {"dir": root, "archives": [], "skipped": []}
    if os.path.exists(os.path.join(root, _DONE)):
        out["archives"].append(f"{path} (распакован раньше)")
        return out
    os.makedirs(root, exist_ok=True)
    budget = _Budget()
    queue = [(path, root, depth)]
    while queue:
        arc, into, left = queue.pop(0)
        low = arc.lower()
        if low.endswith(_TAR):
            _untar(arc, into, budget, out["skipped"])
        elif low.endswith(".zip"):
            _unzip(arc, into, budget, out["skipped"])
        else:
            _one(arc, into, budget)
        out["archives"].append(arc)
        if left <= 1:
            continue
        for d, _, files in os.walk(into):
            for f in sorted(files):
                p = os.path.join(d, f)
                if is_archive(p) and p != arc and not os.path.exists(p + ".d"):
                    queue.append((p, p + ".d", left - 1))
    open(os.path.join(root, _DONE), "w").close()
    return out


def listing(root: str, limit: int = 80) -> str:
    """Файлы папки с размерами (сначала итог: файлов, МБ), до limit строк."""
    rows, total, count = [], 0, 0
    for d, dirs, files in os.walk(root):
        dirs.sort(key=lambda x: (len(x), x))
        for f in sorted(files):
            if f == _DONE:
                continue
            p = os.path.join(d, f)
            size = os.path.getsize(p)
            total += size
            count += 1
            rows.append((os.path.relpath(p, root), size))
    lines = [f"{root}: файлов {count}, {total / 1e6:.1f} МБ"]
    for rel, size in rows[:limit]:
        lines.append(f"  {rel} · {_size(size)}")
    if len(rows) > limit:
        lines.append(f"  … ещё {len(rows) - limit} файлов (find {root} -type f)")
    return "\n".join(lines)


def _size(n: int) -> str:
    return f"{n / 1e6:.1f} МБ" if n >= 1e5 else f"{n / 1e3:.1f} КБ" if n >= 1e3 else f"{n} Б"
