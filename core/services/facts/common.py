"""Факты: общие — пакеты из settings, резолв сборки adcu, сырой файл репы, пины пакетов в lock."""

from __future__ import annotations

import re
from orchestrator.core.services.bags import BAG_RE as _BAG
from urllib.parse import quote

ADCU = "adas/mw/adcu/adcu_soc_sw"


_PIN = re.compile(r'"([A-Za-z0-9_.+-]+)/([^"@#%]+)@([^"#%]+)')


def _enc(p: str) -> str:
    return quote(p, safe="")


def _settings():
    from orchestrator.core.services import identity

    return identity.settings()


def packages() -> dict:
    """пакет conan → репо GitLab (fix_pipeline.packages)."""
    return dict(_settings().get("fix_pipeline.packages", {}) or {})


def _ver(v: str) -> tuple:
    """«0.14.1» / «0.14.1-26-gec907d2f» / «v2.7.0-rc.2» → кортеж для сравнения (−1 у rc, чтобы rc < релиз)."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(?:-rc\.?(\d+))?(?:-(\d+)-g[0-9a-f]+)?", v or "")
    if not m:
        return ()
    a, b, c, rc, n = m.groups()
    return (int(a), int(b), int(c), -1000 + int(rc) if rc else 0, int(n or 0))


# --- сборка → коммит adcu ----------------------------------------------------------------------------
def resolve(gl, ref: str) -> tuple[str, str]:
    """ref → (sha коммита adcu_soc_sw, откуда взят). ('', причина) — не определить."""
    ref = (ref or "").strip()
    bag = _BAG.search(ref)
    if bag:
        try:
            from orchestrator.core.services.bags.read import env_root
            from orchestrator.core.services.bags import BagStore, build_info

            text = build_info(BagStore(env_root()), bag.group(0))
        except Exception as e:  # noqa: BLE001
            return "", f"паспорт бэга не собрался: {type(e).__name__}: {e}"
        m = re.search(r"СБОРКА[^:]*: adcu_soc_sw ([0-9a-f]{7,40})", text)
        return (
            (m.group(1), f"бэг {bag.group(0)} (git_info на момент записи)") if m else ("", "сборку бэга не определить")
        )
    m = re.search(r"/jobs/(\d+)", ref) or re.match(r"(?i)job\s*#?(\d+)$", ref)
    if m:
        j = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/jobs/{m.group(1)}") or {}
        sha = (j.get("commit") or {}).get("id", "")
        return (
            (sha, f"джоба {m.group(1)} ({j.get('name', '')}, ветка {j.get('ref', '')})")
            if sha
            else ("", "джоба не найдена")
        )
    m = re.search(r"/pipelines/(\d+)", ref) or re.match(r"(?i)(?:pipeline|пайплайн)\s*#?(\d+)$", ref)
    if m:
        p = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/pipelines/{m.group(1)}") or {}
        return (
            (p.get("sha", ""), f"пайплайн {m.group(1)} (ветка {p.get('ref', '')})")
            if p.get("sha")
            else ("", "пайплайн не найден")
        )
    try:
        c = (
            gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/commits/{quote(ref or 'master', safe='')}")
            or {}
        )
    except Exception:  # noqa: BLE001
        c = {}
    return (
        (c.get("id", ""), f"{ref or 'master'} → {c.get('short_id', '')} «{(c.get('title') or '')[:60]}»")
        if c.get("id")
        else ("", f"не нашёл в adcu_soc_sw: {ref}")
    )


def _raw(gl, project: str, path: str, ref: str) -> str:
    try:
        return gl.cli.raw(
            "GET", f"/api/v4/projects/{_enc(project)}/repository/files/{_enc(path)}/raw?ref={quote(ref, safe='')}"
        )
    except Exception:  # noqa: BLE001
        return ""


def pins(gl, sha: str) -> dict:
    """{пакет: версия@канал} из conan.lock (иначе conanfile.py) коммита adcu."""
    text = _raw(gl, ADCU, "conan/conan.lock", sha) or _raw(gl, ADCU, "conan/conanfile.py", sha)
    return {n: f"{v}@{ch}" for n, v, ch in _PIN.findall(text)}


def _addon_sha(gl, sha: str) -> str:
    t = gl.cli.json("GET", f"/api/v4/projects/{_enc(ADCU)}/repository/tree?path=depend&ref={sha}&per_page=100") or []
    return next((x["id"] for x in t if x.get("name") == "atom_addon" and x.get("type") == "commit"), "")


# --- конфиг сборки --------------------------------------------------------------------------------------
ADDON = "adas/mw/adcu/ft_project_atom_addon"
