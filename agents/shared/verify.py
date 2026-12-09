"""verify для новой репы — один шаг: нет скрипта сборки → ход модели по .gitlab-ci.yml пишет var/verify/<репа>.sh.

Как Environment Setup в SWE-Cycle (arXiv 2605.13139): из кода репы — воспроизводимый скрипт сборки и тестов.
Источник — CI репы: какие джобы собирают и тестируют, теми же командами. Дальше скрипт — обычный build-gate
(core/services/vcs/build_gate.verify_cmd: config/verify → var/verify → settings.builds → _conan.sh): красный —
правка не пушится, как с ручным. Правила:
  * verify уже есть (свой, settings.builds, conan по умолчанию) — шага нет;
  * нет .gitlab-ci.yml — собирать не из чего: «нет verify», как раньше;
  * один ход на версию CI: не вышло — повтор, только когда .gitlab-ci.yml поменялся (не жжём ход каждый тик);
  * скрипт — bash, синтаксис проверен (bash -n); ручной в config/verify всегда главнее;
  * собрал — строка мне (путь и какие джобы CI повторяет): переложить в config/verify, если устраивает.
"""

from __future__ import annotations

import hashlib
import os
import subprocess

from orchestrator import paths
from orchestrator.core.services.vcs import repo
from orchestrator.core.services.vcs.build_gate import GEN_VERIFY_DIR, verify_slug
from orchestrator.agents.shared import inbox, prompts
from orchestrator.agents.shared.session import READER, tracedir

_HELPERS = ("_conan.sh", "_ctest.sh")
_EXAMPLE = "adas__replay.sh"  # образец: conan build с тестами + ctest_retry


def ensure_verify(ctx, project: str, wt: str) -> bool:
    """verify для репы есть или собран сейчас из .gitlab-ci.yml → True; собрать не из чего / не вышло → False."""
    if repo.build_configured(ctx.settings, project, wt):  # через repo: тесты подменяют его там
        return True
    ci_path = os.path.join(wt or "", ".gitlab-ci.yml")
    if not os.path.isfile(ci_path):
        ctx.log.info(f"verify {project}: нет .gitlab-ci.yml — собрать скрипт не из чего")
        return False
    ci = open(ci_path, encoding="utf-8", errors="replace").read()
    key, sig = f"verify.gen.{project}", hashlib.sha1(ci.encode()).hexdigest()[:12]
    if ctx.ledger.get_state(key, "") == sig:
        return False  # этот CI уже пробовали — ждём его правки или ручного скрипта
    ctx.log.info(f"verify {project}: нет скрипта сборки — собираю из .gitlab-ci.yml")
    data, _ = ctx.services.engine.run_json(
        prompts.render("verify.from_ci", project=project, ci=ci[:30000], **_samples()),
        cwd=wt,
        agent=READER,
        stream_path=os.path.join(tracedir(ctx), f"oc-verify-{ctx.run_id}.jsonl"),
    )
    data = data if isinstance(data, dict) else {}
    script, covers = str(data.get("script") or "").strip(), str(data.get("covers") or "").strip()
    bad = _bad(script)
    if ctx.dry_run:
        ctx.log.info(f"[dry] verify {project}: " + (f"не вышло — {bad}" if bad else f"собран ({covers[:120]})"))
        return False
    ctx.ledger.set_state(key, sig)
    if bad:
        inbox.to_human(ctx, "verify", project, f"verify из .gitlab-ci.yml не собрался: {bad}", once=f"{key}@{sig}")
        return False
    path = os.path.join(GEN_VERIFY_DIR, verify_slug(project))
    os.makedirs(GEN_VERIFY_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(script + "\n")
    os.chmod(path, 0o755)
    ctx.report(
        "verify",
        f"собрал verify для {project} из .gitlab-ci.yml: {os.path.relpath(path, paths.ROOT)} — {covers[:200]}"
        " (устраивает — переложи в config/verify)",
    )
    return True


def _samples() -> dict:
    """Образцы для промпта: общие хелперы и один ручной скрипт."""
    d = os.path.join(paths.ROOT, "config", "verify")

    def read(name: str) -> str:
        try:
            return open(os.path.join(d, name), encoding="utf-8").read()
        except OSError:
            return ""

    return {"helpers": "\n".join(f"# --- {h}\n{read(h)}" for h in _HELPERS), "example": read(_EXAMPLE)}


def _bad(script: str) -> str:
    """Что не так со скриптом ('' — годен): bash, синтаксис, есть хоть одна команда сборки."""
    if not script.startswith("#!"):
        return "нет скрипта (ответ модели без #!)"
    r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
    if r.returncode:
        return f"синтаксис bash: {r.stderr.strip()[:200]}"
    body = [ln for ln in script.splitlines()[1:] if ln.strip() and not ln.strip().startswith(("#", "set "))]
    return "" if body else "в скрипте нет команд"
