"""selfcheck — раз в сутки: окружение демона не сломалось молча.

10.11: обновление protobuf до 7 в ~/.local (общий HOME-маунт) молча сломало чтение бэгов — каждый кадр
падал, инструменты отдавали пустоту. Проверяем то, что ломается без нашего участия:
- тесты оркестратора (как в CI репы);
- чтение кадра из уже скачанного бэга (protobuf, player_api, дескрипторы бэга);
- версии ключевых Python-пакетов — сравнение с прошлой проверкой.
Сломалось — ❗ в канал; поменялась версия — строка; всё в порядке — молчим.
"""

from __future__ import annotations

from orchestrator import paths
import importlib.metadata as md
import json
import os
import subprocess
import sys

from orchestrator.core import Produce, registry

PREFERRED = ("ChassisCommand", "LinuxStats", "ACCPlannerState")
PACKAGES = ("protobuf", "numpy", "pyyaml", "mattermostdriver", "jira", "python-gitlab")
_PKG_ROOT = paths.ROOT


def _versions() -> dict[str, str]:
    out = {}
    for p in PACKAGES:
        try:
            out[p] = md.version(p)
        except md.PackageNotFoundError:
            continue
    return out


def _tests() -> tuple[bool, str]:
    r = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "orchestrator/tests", "-t", "."],
        cwd=os.path.dirname(_PKG_ROOT),
        capture_output=True,
        text=True,
        timeout=600,
    )
    tail = (r.stderr or "").strip().splitlines()[-1:] or [""]
    if r.returncode == 0:
        return True, tail[0]
    bad = [ln for ln in (r.stderr or "").splitlines() if ln.startswith(("FAIL:", "ERROR:"))][:3]
    return False, "; ".join(bad) or tail[0]


def _bag_frame() -> tuple[bool, str]:
    """Первый кадр первого скачанного топика самого свежего бэга."""
    from orchestrator.services.bags import read as bagread

    root = bagread.env_root()
    try:
        bags = sorted(
            (
                b
                for b in os.listdir(root)
                if b.startswith("BAG_") and os.path.isfile(os.path.join(root, b, "params.json"))
            ),
            reverse=True,
        )
    except OSError:
        return True, "бэгов в кэше нет — пропуск"
    for bag in bags[:5]:
        topics = sorted(
            (d for d in os.listdir(os.path.join(root, bag)) if d.startswith("__")),
            key=lambda d: (not any(k in d for k in PREFERRED), d),
        )
        for t in topics[:5]:
            topic = t.replace("__", "/")
            try:
                for _ms, flat in bagread.frames(root, bag, topic):
                    if "_error" in flat:
                        return False, f"{bag} {topic}: кадр не читается — {flat['_error']}"
                    return True, f"{bag} {topic}: {len(flat)} полей"
            except bagread.BagError as e:
                if "не знаю proto" in str(e):
                    continue  # сырой CAN и т.п. — proto нет по природе, не поломка
                return False, f"{bag} {topic}: {str(e)[:160]}"
            except Exception as e:  # noqa: BLE001
                return False, f"{bag} {topic}: {type(e).__name__}: {str(e)[:160]}"
    return True, "кадров для проверки нет — пропуск"


@registry.agent("selfcheck.run")
def run(ctx, _v):
    from orchestrator.agents.infra.netcheck import probe

    net = probe()
    checks = {
        "тесты": _tests(),
        "чтение бэга": _bag_frame(),
        "корп-сеть (NetBird)": (net["ok"], "; ".join(net["problems"]) or "GitLab и Jira достижимы"),
    }
    for name, (ok, detail) in checks.items():
        ctx.log.info(f"selfcheck {name}: {'ok' if ok else 'СЛОМАНО'} — {detail}")
        if not ok:
            ctx.report("selfcheck", f"❗ {name}: {detail}")
    cur = _versions()
    prev = json.loads(ctx.ledger.get_state("selfcheck.versions", "") or "{}")
    changed = [f"{p} {prev.get(p, '—')} → {v}" for p, v in cur.items() if prev and prev.get(p) != v]
    if changed:
        ctx.report("selfcheck", "версии пакетов поменялись: " + ", ".join(changed))
    if not ctx.dry_run:
        ctx.ledger.set_state("selfcheck.versions", json.dumps(cur))
    return {"checks": {k: v[0] for k, v in checks.items()}, "versions": cur, "changed": changed}


selfcheck = registry.pipeline("selfcheck", [Produce(lambda ctx: None), run])
