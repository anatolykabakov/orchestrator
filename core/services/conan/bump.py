"""Пины conan-пакетов: что опубликовала джоба и где это пинится. Чистые функции, без сети и git.

Схема имён сборок MR: `<имя>/<git describe>@atom/mr-<iid>`, ревизия рецепта — коммит head
(`ldw/0.2.0-4-g01f9150@atom/mr-29#01f9150a…`). Источник правды — лог `conan upload` джобы публикации.
"""

from __future__ import annotations

import re

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# загружен сейчас или уже лежал на сервере (09.12 lmb 0.16.0: пайплайн тега выгрузил рецепт раньше, cpp_publish
# написал «already in server, skipping upload» — пакет есть, но не узнавался: adcu!3047 остался на сборке lmb!201)
_UPLOAD = re.compile(r"Uploading recipe '([^'#\s]+)#([0-9a-f]+)'|Recipe '([^'#\s]+)#([0-9a-f]+)' already in server")
# Тег, пре-релиз semver (`-rc.2`, `-dev.35`), коммиты после тега git describe (`-22-gacea22e`) или
# метаданные сборки semver (`+gd92df07d`, appware: `2.8.0-dev.35+gd92df07d`).
_VER = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([a-z]+)\.?(\d*))?(?:-(\d+)-g[0-9a-f]+)?(?:\+[0-9A-Za-z.-]+)?$")


def parse_uploads(trace: str) -> list[tuple[str, str]]:
    """Лог джобы → [(ref без ревизии, ревизия)] рецептов на сервере после загрузки — выгруженных или уже бывших
    там («already in server»), без дублей; только если загрузка завершилась («Upload completed»)."""
    text = _ANSI.sub("", trace or "")
    if "Upload completed" not in text:
        return []
    seen, out = set(), []
    for m in _UPLOAD.finditer(text):
        ref, rev = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        if ref not in seen:
            seen.add(ref)
            out.append((ref, rev))
    return out


_BUILT_AT = re.compile(r"[-+]g([0-9a-f]{7,40})$")


def build_sha(ver: str) -> str:
    """Коммит, с которого собрана версия пакета: git describe `…-g<sha>` или semver appware `…+g<sha>`
    (08.12 replay!77: «+g» не узнавался в dep_pin); `@канал` отрезается; релиз — ''."""
    m = _BUILT_AT.search((ver or "").split("@", 1)[0])
    return m.group(1) if m else ""


def from_head(ver: str, head_sha: str) -> bool:
    """Сборка собрана с этого head MR. Внутри канала @atom/mr-N только она и актуальна: число коммитов после
    тега после сквоша/ребейза уменьшается (navigation!254: 0.15.0-22-gacea22ec → 0.15.0-3-g9812325e)."""
    sha = build_sha(ver)
    return bool(sha and head_sha and head_sha.startswith(sha))


def split_ref(ref: str) -> tuple[str, str, str]:
    """`ldw/0.2.0-4-g01f9150@atom/mr-29` → ('ldw', '0.2.0-4-g01f9150', 'atom/mr-29')."""
    name, rest = ref.split("/", 1)
    ver, _, chan = rest.partition("@")
    return name, ver, chan


def _pin_re(name: str):
    # необязательная ревизия рецепта `#<hash>` (sfs: канал публикует под той же версией — ревизию закрепляют)
    return re.compile(r"""(["'])""" + re.escape(name) + r"""/([^"'@\s/]+)@([^"'\s#]+)(?:#[0-9a-f]+)?(\1)""")


def pins(conanfile: str, name: str) -> list[tuple[str, str]]:
    """Пины пакета в conanfile.py → [(версия, канал)] («navigation/*» в options — не пин)."""
    return [(m.group(2), m.group(3)) for m in _pin_re(name).finditer(conanfile or "")]


def replace_pin(conanfile: str, name: str, old_ver: str, old_chan: str, new_ver: str, new_chan: str) -> str:
    def sub(m):
        if (m.group(2), m.group(3)) != (old_ver, old_chan):
            return m.group(0)
        # ревизия снимается: у новой версии своя (lock закрепит её при перегенерации)
        return f"{m.group(1)}{name}/{new_ver}@{new_chan}{m.group(4)}"

    return _pin_re(name).sub(sub, conanfile)


def version_key(ver: str):
    """Ключ сравнения: (тег, релиз?, номер пре-релиза, коммиты после тега). Нераспознанное — None.
    `0.14.1-20-geebca02` → ((0,14,1), 1, 0, 20); `0.2.0` → ((0,2,0), 1, 0, 0);
    `2.8.0-dev.35+gd92df07d` → ((2,8,0), 0, 35, 0) — пре-релиз раньше релиза той же версии."""
    m = _VER.match(ver or "")
    if not m:
        return None
    tag = tuple(int(x) for x in m.group(1).split("."))
    return tag, 0 if m.group(2) else 1, int(m.group(3) or 0), int(m.group(4) or 0)


def is_forward(old_ver: str, new_ver: str) -> bool:
    """Новая версия не старее текущей пина (тег, затем число коммитов после тега)."""
    a, b = version_key(old_ver), version_key(new_ver)
    return a is not None and b is not None and b > a


def drop_from_lock(lock_text: str, name: str, old_ver: str) -> str:
    """Перед перегенерацией lock от базы: убрать из базового conan.lock старую версию бампнутого пакета
    (requires/build_requires/python_requires) и его записи overrides. Иначе база держит старое
    разрешение (`adas-spec/1.26.3 → 1.25.1` в overrides), и новый пин в conanfile не действует
    (adcu !2841, 12.11). Не JSON / нечего убирать — текст как есть."""
    import json

    try:
        lock = json.loads(lock_text)
    except ValueError:
        return lock_text
    if not isinstance(lock, dict):
        return lock_text
    old = f"{name}/{old_ver}@"
    changed = False
    for key in ("requires", "build_requires", "python_requires"):
        refs = lock.get(key)
        if isinstance(refs, list):
            kept = [r for r in refs if not str(r).startswith(old)]
            changed |= len(kept) != len(refs)
            lock[key] = kept
    ov = lock.get("overrides")
    if isinstance(ov, dict):
        kept = {k: v for k, v in ov.items() if not str(k).startswith(f"{name}/")}
        changed |= len(kept) != len(ov)
        lock["overrides"] = kept
    return json.dumps(lock, indent=4) + "\n" if changed else lock_text
