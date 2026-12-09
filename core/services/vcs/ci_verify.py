"""Проверка сборки через CI — для реп, которые локально не собрать (adcu_soc_sw на appware 2.7: `bev` не
линкуется вне CI). Запускается verify-скриптом репы (config/verify/<slug>.sh) в рабочем дереве MR:

  python3 -m orchestrator.core.services.vcs.ci_verify --project <group/proj> --job "<имя джобы сборки>"

1. Состояние рабочего дерева (с незакоммиченной правкой — во временный коммит, ветка не двигается).
2. push во временную ветку `orc/verify/<sha12>` без MR → GitLab создаёт push-пайплайн (workflow adcu:
   push без открытого MR), джоба сборки в нём ручная — нажимаем.
3. Ждём результата; деплой/тесты на стендах в таком пайплайне только ручные — не запускаются, но
   пайплайн после сборки всё равно отменяем и ветку удаляем.
Код выхода: 0 — сборка зелёная, 1 — красная/не дождались, 2 — не удалось запустить.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from urllib.parse import quote


def _git(*a, env=None):
    from orchestrator.core.services.vcs.repo import git

    return git(".", *a, env=env)  # рабочее дерево MR — cwd скрипта verify


def snapshot_sha() -> str:
    """HEAD, если дерево чистое; иначе временный коммит текущего состояния (индекс отдельный, HEAD и
    рабочее дерево не меняются; чужое неотслеживаемое — как в stage_all)."""
    if not _git("status", "--porcelain").stdout.strip():
        return _git("rev-parse", "HEAD").stdout.strip()
    from orchestrator.core.services.vcs.repo import _FOREIGN, _gitdir

    gd = _gitdir(".")
    idx = os.path.join(gd, "orc-verify-index")
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    _git("read-tree", "HEAD", env=env)
    foreign = []
    fpath = os.path.join(gd, _FOREIGN)
    if os.path.isfile(fpath):
        foreign = [ln.rstrip("/") for ln in open(fpath, encoding="utf-8").read().splitlines() if ln.strip()]
    _git("add", "-A", "--", ".", *(f":(exclude){p}" for p in foreign), env=env)
    tree = _git("write-tree", env=env).stdout.strip()
    os.remove(idx)
    from orchestrator.core.services.identity import git_author

    name, email = git_author()
    return _git(
        "-c", f"user.name={name}", "-c", f"user.email={email}", "commit-tree", tree, "-p", "HEAD", "-m", "orc verify"
    ).stdout.strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--timeout-min", type=int, default=90)
    a = ap.parse_args(argv)

    from orchestrator.core.services.gitlab_api.live import GitlabLive
    from orchestrator.core.services.vcs.repo import git_authurl, git_net

    gl = GitlabLive()
    P = gl._enc(a.project)
    sha = snapshot_sha()
    if not sha:
        print("ci_verify: не получил sha рабочего дерева", file=sys.stderr)
        return 2
    branch = f"orc/verify/{sha[:12]}"
    r = git_net(["git", "push", "-q", git_authurl(gl, a.project), f"{sha}:refs/heads/{branch}"], what="push verify")
    if r.returncode != 0:
        print(f"ci_verify: push {branch} упал: {(r.stderr or '')[-200:]}", file=sys.stderr)
        return 2
    print(f"ci_verify: {sha[:12]} → {branch}, жду пайплайн…", flush=True)
    pid, deadline = None, time.time() + a.timeout_min * 60
    try:
        while time.time() < deadline:
            pls = gl.cli.json("GET", f"/api/v4/projects/{P}/pipelines?ref={quote(branch, safe='')}&per_page=5") or []
            pl = next((p for p in pls if p.get("sha") == sha), None)
            if pl:
                pid = pl["id"]
                jobs = gl.cli.json("GET", f"/api/v4/projects/{P}/pipelines/{pid}/jobs?per_page=100") or []
                job = next((j for j in jobs if j.get("name") == a.job), None)
                st = (job or {}).get("status", "")
                if job and st == "manual":
                    gl.cli.json("POST", f"/api/v4/projects/{P}/jobs/{job['id']}/play")
                    print(f"ci_verify: нажал «{a.job}» {job.get('web_url', '')}", flush=True)
                elif st == "success":
                    print(f"ci_verify: сборка зелёная {job.get('web_url', '')}")
                    return 0
                elif st in ("failed", "canceled", "skipped") or pl.get("status") in ("failed", "canceled"):
                    # сборка пропущена (упала ранняя джоба: conan-lock-check, линт) или пайплайн упал —
                    # сборка уже не запустится, ждать нечего
                    bad = next((j for j in jobs if j.get("status") == "failed" and not j.get("allow_failure")), None)
                    why = f"упала «{bad['name']}» {bad.get('web_url', '')}" if bad else f"{st or pl.get('status')}"
                    print(f"ci_verify: сборка {st or pl.get('status')} — {why}", file=sys.stderr)
                    return 1
            time.sleep(30)
        print(f"ci_verify: не дождался за {a.timeout_min} мин", file=sys.stderr)
        return 1
    finally:
        if pid:
            gl.cli.json("POST", f"/api/v4/projects/{P}/pipelines/{pid}/cancel")
        try:
            gl.cli.json("DELETE", f"/api/v4/projects/{P}/repository/branches/{quote(branch, safe='')}")
        except Exception:  # noqa: BLE001 — ветку подчистим руками, сборка уже известна
            pass


if __name__ == "__main__":
    sys.exit(main())
