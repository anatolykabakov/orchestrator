"""CI: пайплайн на head MR, джобы, классификация падения, трейсы, публикации пакетов, теги,
ручные джобы и перезапуск."""

from __future__ import annotations

import re

_COMPILER_ERR = re.compile(r"[\w./-]+\.(?:hpp|cpp|h|c|cc|cxx):\d+:\d+: (?:fatal )?error:", re.I)
# прочие признаки падения кода (не инфраструктуры): сборка ninja/make остановилась на ошибке, тесты упали
_CODE_FAIL = re.compile(
    r"ninja: build stopped: subcommand failed|make(?:\[\d+\])?: \*\*\* .*Error|"
    r"\d+% tests passed, \d+ tests? failed|FAILED: .*\.(?:o|obj)\b|undefined reference to|"
    # скрипт проверки упал в своём коде (dataset_check в local_map_builder!186: нет модуля биндингов)
    r"^(?:ModuleNotFoundError|ImportError|SyntaxError|NameError|AttributeError|TypeError|KeyError|AssertionError): ",
    re.I | re.M,
)


# failure_reason джобы GitLab, при которых падение — не код: раннер оборвал или не запустил джобу
_INFRA_REASONS = frozenset(
    {
        "job_execution_timeout",
        "stuck_or_timeout_failure",
        "runner_system_failure",
        "runner_unsupported",
        "api_failure",
        "scheduler_failure",
        "data_integrity_failure",
        "missing_dependency_failure",
    }
)


_NET_FAIL = re.compile(
    r"Read timed out|Could not resolve host|Temporary failure in name resolution|Connection (?:refused|reset|timed out)"
    r"|TLS handshake timeout|No matching distribution found|Could not find a version that satisfies"
    r"|failed to download|error pulling image|i/o timeout|503 Service Unavailable|502 Bad Gateway"
)
_TEST_FAIL = re.compile(
    r"\*\*\*(Failed|Exception|Timeout)|\(Failed\)|\(Timeout\)|Not Run|tests failed out of|\[  FAILED  \]|: Failure$"
)


def trace_errors(text: str, limit: int = 25) -> str:
    """Строки ошибок из трейса CI, отсортированные по полезности.

    Сначала компиляторские («файл:строка:col: error:» — в них причина), затем
    прочие error:/FAILED. Хвост after_script («No files to upload», «exit code
    1») — тень падения, в самый конец; на неё диагносты лечили CI вместо кода.
    """
    tests: list[str] = []
    comp: list[str] = []
    other: list[str] = []
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if _TEST_FAIL.search(l):
            # упавшие тесты — первыми: ревью сессий 21.11 (ADAS-54976) — трейс дал «Internal error: 73», а строки
            # ctest «Test #16: …***Failed» фильтр не брал, и модель сама выясняла, какой тест упал
            tests.append(l.strip()[:220])
            if l.rstrip().endswith(": Failure"):  # gtest: пояснение — на следующих строках
                tests += [x.strip()[:220] for x in lines[i + 1 : i + 4] if x.strip()]
        elif _COMPILER_ERR.search(l):
            comp.append(l.strip()[:220])
        elif "error:" in l.lower() or "FAILED" in l:
            other.append(l.strip()[:220])
    body = list(dict.fromkeys(tests)) + comp + other
    if not body:
        body = [l.strip()[:220] for l in text.splitlines()[-40:]]
    return "\n".join(body[:limit])


def _is_publish(name: str, names) -> bool:
    """Джоба публикации пакета: из fix_pipeline.publish_jobs или любая `publish*` (sfs: publish_only_src,
    publish_arm8, publish_asan)."""
    return name in (names or []) or name.startswith("publish")



_LINT = ("lint", "clang", "format", "style")


def _is_lint(name: str) -> bool:
    """Джоба линта/формата по имени (code-style, clang-format, lint…)."""
    return any(k in name.lower() for k in _LINT)

class CiMixin:
    # --- CI / pipeline (fix_pipeline) ------------------------------------
    def _pipeline_jobs(self, proj: str, pipeline_id) -> list[dict]:
        return self._cached(
            ("jobs", proj, pipeline_id),
            lambda: self.cli.json(
                "GET", f"/api/v4/projects/{self._enc(proj)}/pipelines/{pipeline_id}/jobs?per_page=100"
            )
            or [],
        )

    def _latest_pipeline(self, mr_id: str) -> dict | None:
        return self._cached(("pl", mr_id), lambda: self._latest_pipeline_fetch(mr_id))

    def _latest_pipeline_fetch(self, mr_id: str) -> dict | None:
        """Пайплайн на ТЕКУЩЕМ head MR. После force-push новейший по дате пайплайн может
        висеть на уже удалённом коммите — поэтому фильтруем по head-sha MR, а не берём [0]."""
        proj, iid = self._parts(mr_id)
        mr = self.cli.json("GET", f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}") or {}
        hp = mr.get("head_pipeline") or {}
        if hp.get("id"):
            # пайплайн, по которому GitLab сам судит MR (head_pipeline): в репах с merged results это пайплайн
            # merge-коммита (sha ≠ head ветки). 21.11 navigation!418: брали push-пайплайн ветки на head (ручные
            # симуляции metadrive — «manual»), а MR-пайплайн с упавшим test-coverage-report не видели
            return hp
        head = mr.get("sha") or (mr.get("diff_refs") or {}).get("head_sha") or ""
        pls = (
            self.cli.json(
                "GET",
                f"/api/v4/projects/{self._enc(proj)}/merge_requests/{iid}/pipelines?per_page=20",
            )
            or []
        )
        if head:
            for p in pls:  # новейший пайплайн именно на текущем head
                if p.get("sha") == head:
                    return p
        return pls[0] if pls else None

    def _failed_jobs(self, proj: str, pipeline_id) -> list[dict]:
        """Реально упавшие джобы пайплайна (не allow_failure). Агрегатный статус пайплайна
        бывает manual/running при manual-джобах в DAG, даже если ранний job уже упал — поэтому
        красноту определяем по джобам, а не по pl['status']. Линт — красный и при allow_failure: ревьюер его
        смотрит, а чинится он clang-format без модели (08.12 adcu!3047: code-style allow_failure красный на
        новых строках — fix-pipeline его не видел)."""
        jobs = self._pipeline_jobs(proj, pipeline_id)
        return [
            j
            for j in jobs
            if j.get("status") == "failed" and (not j.get("allow_failure") or _is_lint(j.get("name", "")))
        ]

    def ci(self, mr_id: str) -> dict:
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return {"status": "none"}
        proj, _ = self._parts(mr_id)
        out = {"status": pl["status"], "pipeline_id": pl["id"], "failed": [], "kind": None}
        failed = self._failed_jobs(proj, pl["id"])
        if failed:
            out["status"] = "failed"  # есть упавший job → красный, даже если pl=manual/running
            out["failed"] = [j["name"] for j in failed]
            names = " ".join(out["failed"]).lower()
            if any(self._net_failure(proj, j["id"]) for j in failed[:2]):
                # сеть/реестр пакетов в джобе (pypi, apt, docker pull — таймаут, «No matching distribution») —
                # не код: перезапуск. 21.11 navigation!418: test-coverage-report не скачал clang-format с pypi.org
                out["kind"], out["net"] = "infra", True
            elif all(j.get("failure_reason") in _INFRA_REASONS for j in failed):
                # раннер сам оборвал джобу (таймаут, сбой раннера) — не код: перезапуск, а не кодер
                # (navigation!418, 20.11: cpp_build «execution took longer than 1h» ушёл кодеру по имени «build»)
                out["kind"] = "infra"
            elif any(_is_lint(n) for n in out["failed"]) or "conan-lock" in names:
                out["kind"] = "lint"
            elif any(
                k in names
                for k in ("build", "compile", "test", "coverage", "static", "tidy", "analy", "cppcheck", "sanit")
            ):
                # static_analysis (clang-tidy -warnings-as-errors) — ошибка в коде, перезапуск не поможет
                out["kind"] = "code"
            else:
                # имя ничего не говорит (cpp_sd_map_node в local_map_builder!182) — смотрим лог: ошибки компилятора
                # и упавшие тесты — это код, а не инфраструктура (иначе — перезапуск вместо кодера)
                out["kind"] = "code" if any(self._code_failure(proj, j["id"]) for j in failed[:2]) else "infra"
        return out

    def _net_failure(self, proj: str, job_id) -> bool:
        try:
            text = self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/trace")[-400_000:]
        except Exception:  # noqa: BLE001
            return False
        return bool(_NET_FAIL.search(text)) and not (_COMPILER_ERR.search(text) or _CODE_FAIL.search(text))

    def _code_failure(self, proj: str, job_id) -> bool:
        try:
            text = self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/trace")[-2_000_000:]
        except Exception:  # noqa: BLE001 — не прочитали — не знаем: остаётся «инфра»
            return False
        return bool(_COMPILER_ERR.search(text) or _CODE_FAIL.search(text))

    def tags_containing(self, project: str, sha: str) -> list[str]:
        """Теги репы, в истории которых есть коммит sha."""
        enc = self._enc(project)
        refs = self.cli.json("GET", f"/api/v4/projects/{enc}/repository/commits/{sha}/refs?type=tag&per_page=100") or []
        names = [r["name"] for r in refs if r.get("type") == "tag"]
        if names:
            return names
        # индекс «коммит → теги» GitLab заполняет с задержкой: свежий тег (navigation v0.15.0 на мерже !394)
        # API не видит часами — проверяем последние теги напрямую через merge-base
        full = (self.cli.json("GET", f"/api/v4/projects/{enc}/repository/commits/{sha}") or {}).get("id") or ""
        if not full:
            return []
        out = []
        for t in self.cli.json("GET", f"/api/v4/projects/{enc}/repository/tags?per_page=20") or []:
            tip = (t.get("commit") or {}).get("id") or ""
            if not tip:
                continue
            mb = self.cli.json("GET", f"/api/v4/projects/{enc}/repository/merge_base?refs[]={full}&refs[]={tip}") or {}
            if mb.get("id") == full:
                out.append(t["name"])
        return out

    def commit_mrs(self, project: str, sha: str) -> list[dict]:
        """MR, в которые входил коммит: [{iid, state, merge_sha}] (сборка из temp/dev → её MR)."""
        rows = (
            self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/repository/commits/{sha}/merge_requests") or []
        )
        return [
            {
                "iid": m["iid"],
                "state": m.get("state", ""),
                "target": m.get("target_branch", ""),
                "merge_sha": m.get("merge_commit_sha") or m.get("squash_commit_sha") or "",
            }
            for m in rows
        ]

    def has_tag(self, project: str, tag: str) -> bool:
        """Тег есть в репе (404 — нет)."""
        import urllib.error
        from urllib.parse import quote

        try:
            return bool(
                self.cli.json("GET", f"/api/v4/projects/{self._enc(project)}/repository/tags/{quote(tag, safe='')}")
            )
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise

    def tag_published(self, project: str, tag: str, names) -> dict:
        """Публикация пакета пайплайном тега: {status: success|running|failed|none, refs, job_url}."""
        from urllib.parse import quote

        from orchestrator.core.services.conan.bump import parse_uploads

        pls = (
            self.cli.json(
                "GET", f"/api/v4/projects/{self._enc(project)}/pipelines?ref={quote(tag, safe='')}&per_page=5"
            )
            or []
        )
        # у тега бывает несколько пайплайнов (push + ручной перезапуск): пакет есть, если хоть одна
        # успешная джоба публикации в любом из них его выгрузила (navigation v0.15.0: push — ок, ручной — отменён)
        refs, url, statuses = [], "", []
        for pl in pls:
            pub = [j for j in self._pipeline_jobs(project, pl["id"]) if _is_publish(j.get("name", ""), names)]
            statuses += [j.get("status") for j in pub]
            for j in pub:
                if j.get("status") != "success":
                    continue
                trace = self.cli.raw("GET", f"/api/v4/projects/{self._enc(project)}/jobs/{j['id']}/trace") or ""
                got = [r for r, _ in parse_uploads(trace)]
                if got:
                    refs += [r for r in got if r not in refs]
                    url = url or j.get("web_url", "")
        if refs:
            return {"status": "success", "refs": refs, "job_url": url}
        if not statuses:
            return {"status": "none", "refs": [], "job_url": ""}
        if any(st in ("created", "pending", "running", "waiting_for_resource", "preparing") for st in statuses):
            return {"status": "running", "refs": [], "job_url": ""}
        if all(st in ("failed", "canceled") for st in statuses):
            return {"status": "failed", "refs": [], "job_url": ""}
        return {"status": "none", "refs": [], "job_url": ""}

    def published(self, mr_id: str, names) -> list[dict]:
        """Пакеты, загруженные успешными джобами публикации (names) последнего пайплайна MR:
        ссылки из лога conan upload. → [{ref, rev, job_id, job_url}]."""
        from orchestrator.core.services.conan.bump import parse_uploads

        pl = self._latest_pipeline(mr_id)
        if not pl:
            return []
        proj, _ = self._parts(mr_id)
        jobs = self._pipeline_jobs(proj, pl["id"])
        out = []
        for j in jobs:
            if not _is_publish(j.get("name", ""), names) or j.get("status") != "success":
                continue
            trace = self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{j['id']}/trace") or ""
            for ref, rev in parse_uploads(trace):
                out.append({"ref": ref, "rev": rev, "job_id": j["id"], "job_url": j.get("web_url", "")})
        return out

    def manual_jobs(self, mr_id: str) -> list[dict]:
        """Джобы последнего пайплайна MR, ждущие ручного запуска (status=manual: предыдущие стейджи
        прошли, кнопка активна). → [{id, name, stage}]."""
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return []
        proj, _ = self._parts(mr_id)
        jobs = self._pipeline_jobs(proj, pl["id"])
        return [
            {"id": j["id"], "name": j["name"], "stage": j.get("stage", "")} for j in jobs if j.get("status") == "manual"
        ]

    def jobs(self, mr_id: str) -> list[dict]:
        """Джобы последнего пайплайна MR: [{id, name, status, allow_failure, stage}]."""
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return []
        proj, _ = self._parts(mr_id)
        return [
            {
                "id": j["id"],
                "name": j["name"],
                "status": j.get("status", ""),
                "allow_failure": bool(j.get("allow_failure")),
                "stage": j.get("stage", ""),
            }
            for j in self._pipeline_jobs(proj, pl["id"])
        ]

    def retry_job(self, mr_id: str, job_id):
        proj, _ = self._parts(mr_id)
        self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/retry")
        self.retried.append((mr_id, job_id))
        self._invalidate()

    def play_job(self, mr_id: str, job_id):
        proj, _ = self._parts(mr_id)
        self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/play")
        self.played.append((mr_id, job_id))
        self._invalidate()

    def retry_pipeline(self, mr_id: str, pipeline_id=None):
        proj, _ = self._parts(mr_id)
        pid = pipeline_id or (self._latest_pipeline(mr_id) or {}).get("id")
        if pid:
            self.cli.json("POST", f"/api/v4/projects/{self._enc(proj)}/pipelines/{pid}/retry")
            self.retried.append(mr_id)
            self._invalidate()
        return pid

    def failed_trace(self, mr_id: str, job: str = "", why: dict | None = None) -> tuple[dict, str]:
        """(упавшая джоба {name, stage, id}, её полный трейс) — первой упавшей последнего пайплайна (или job — имя/id
        одной из упавших); ({}, '') — нет. why["reason"] ← почему пусто (нет пайплайна / нет упавших / трейс не
        скачался / трейс пуст) — 22.11: «(упавших джоб нет или трейс пуст)» одним текстом на всё."""
        why = why if why is not None else {}
        pl = self._latest_pipeline(mr_id)
        if not pl:
            why["reason"] = "у MR нет пайплайна"
            return {}, ""
        proj, _ = self._parts(mr_id)
        jobs = self._failed_jobs(proj, pl["id"])
        if job:
            jobs = [j for j in jobs if str(j.get("id")) == str(job) or j.get("name") == job] or [
                j for j in jobs if job in str(j.get("name", ""))
            ]
        if not jobs:
            why["reason"] = f"в пайплайне {pl['id']} ({pl.get('status', '?')}) нет упавших джоб" + (
                f" с именем «{job}»" if job else ""
            )
            return {}, ""
        errs = []
        for j in jobs:
            info = {"name": j.get("name", ""), "stage": j.get("stage", ""), "id": j.get("id")}
            try:
                t = self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{j['id']}/trace")[:4_000_000]
            except Exception as e:  # noqa: BLE001
                errs.append(f"{info['name']}: трейс не скачался ({type(e).__name__}: {str(e)[:80]})")
                continue
            if t.strip():
                return info, t
            errs.append(f"{info['name']} (id {info['id']}): трейс пуст")
        why["reason"] = "; ".join(errs)
        return {}, ""

    def job_artifact(self, mr_id: str, job_id, path: str) -> str:
        """Текстовый артефакт джобы (out/tests/full_ctest.log и т.п.) или '' — нет / не скачался."""
        proj, _ = self._parts(mr_id)
        try:
            return self.cli.raw(
                "GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{job_id}/artifacts/{path.lstrip('/')}"
            )[:4_000_000]
        except Exception:  # noqa: BLE001
            return ""

    def trace(self, mr_id: str) -> str:
        pl = self._latest_pipeline(mr_id)
        if not pl:
            return ""
        proj, _ = self._parts(mr_id)
        for j in self._failed_jobs(proj, pl["id"]):  # лог упавшего job (не завязываясь на pl.status)
            try:
                # полный трейс: компиляторская ошибка тонет в хвосте, если
                # резать («[-4000:]» = только after_script-шум). Фильтрует trace_errors.
                return self.cli.raw("GET", f"/api/v4/projects/{self._enc(proj)}/jobs/{j['id']}/trace")[:4_000_000]
            except Exception:  # noqa: BLE001
                continue
        return ""
