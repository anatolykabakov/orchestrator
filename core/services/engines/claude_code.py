"""ClaudeCodeService — Claude Code (`claude -p`) как движок ходов, с тем же интерфейсом, что OpencodeService.

Работает по подписке, под которой залогинен `claude` (без API-ключа). Сессии — родные Claude Code
(`--resume`, `--fork-session`), лежат в ~/.claude/projects/<cwd>/<id>.jsonl. Инструменты:
наши MCP (orcgitlab, orcbags) через --mcp-config + --strict-mcp-config (без личных коннекторов),
роли orc-reader/orc-dev → --allowedTools/--disallowedTools + --permission-mode. Личные хуки и
настройки Claude Code в автоматике не участвуют (--setting-sources project).
Промпт — через stdin (длинные промпты не упираются в лимит аргумента).
"""

from __future__ import annotations

from orchestrator import paths
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from orchestrator.core.slots import model_turn
from orchestrator.core.services.engines.base import EngineBase
from orchestrator.core.services.engines.opencode import _extract_json

_HERE = Path(paths.ROOT) / "core" / "mcp"  # MCP-серверы (запуск файлом)

# bash только на чтение — тот же смысл, что permission.bash у orc-reader/orc-dev в opencode
_READ_BASH = [
    "git log",
    "git diff",
    "git show",
    "git status",
    "git blame",
    "git grep",
    "git branch",
    "git rev-parse",
    "git ls-files",
    "git ls-tree",
    "git cat-file",
    "git merge-base",
    "git describe",
    "git rev-list",
    "rg",
    "grep",
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "sed -n",
    "sort",
    "uniq",
    "cut",
    "tr",
    "nl",
    "stat",
    "file",
    "tree",
    "du",
    "pwd",
    "echo",
    "realpath",
    "diff",
    "jq",
    "python3 -m json.tool",
]  # git в другом каталоге («git -C repo», «cd repo && git») Claude Code сам требует подтвердить —
# для этого MCP git_read (orcgitlab): подкоманды на чтение по белому списку
_READ = ["Read", "Grep", "Glob", "Skill", "TodoWrite", "mcp__orcgitlab", "mcp__orcbags"] + [
    f"Bash({c}:*)" for c in _READ_BASH
]
_EDIT = ["Edit", "MultiEdit", "Write", "NotebookEdit"]


def _claude_env() -> dict:
    """Окружение claude: без паролей демона (27.11, ревью: разрешён Bash(echo:*) — пароль читался бы), ANTHROPIC_* —
    его собственная авторизация."""
    from orchestrator.core.services.identity import safe_env

    return safe_env(**{k: v for k, v in os.environ.items() if k.startswith("ANTHROPIC_")})


# id сессии Claude Code — UUID; у opencode — ses_…
_SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _linked_dirs(cwd: str) -> list[str]:
    """Реальные пути каталогов-симлинков в cwd (и в cwd/.orc): Claude Code пускает запись только в cwd, а путь через
    симлинк наружу считает чужим. 05.12 (adas-zomb-4): чекауты ~/atom/.orc → /data/…/orc — фикс в MR отклонён
    «resolves through a symlink … outside the allowed». → для --add-dir."""
    out = []
    for base in (cwd, os.path.join(cwd, ".orc")):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for p in [base] + [os.path.join(base, n) for n in names]:
            if os.path.islink(p) and os.path.isdir(p):
                real = os.path.realpath(p)
                if real not in out and not real.startswith(os.path.realpath(cwd) + os.sep):
                    out.append(real)
    return out


def _project_dir(cwd: str) -> Path:
    """Каталог сессий Claude Code для cwd: путь с не-[A-Za-z0-9] → '-'."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd))
    return Path.home() / ".claude" / "projects" / slug


class ClaudeCodeService(EngineBase):
    name = "claude"

    def __init__(self, model: str | None = None, timeout: int = 3000, log=None, bin: str = "claude"):
        self.model, self.timeout, self.log, self.bin = model, timeout, log, bin

    # --- запуск ----------------------------------------------------------------------------
    def _mcp_config(self) -> str:
        servers = {
            "orcgitlab": {"command": "python3", "args": [str(_HERE / "gitlab.py")]},
            "orcbags": {"command": "python3", "args": [str(_HERE / "bags.py")]},
        }
        return json.dumps({"mcpServers": servers})

    def _agent_args(self, agent: str | None) -> list[str]:
        if agent == "orc-dev":
            return ["--allowedTools", *(_READ + _EDIT), "--permission-mode", "acceptEdits"]
        # orc-reader и всё прочее — только чтение
        return ["--allowedTools", *_READ, "--disallowedTools", *_EDIT, "--permission-mode", "default"]

    def run(
        self,
        prompt: str,
        *,
        cwd: str,
        agent=None,
        resume: str = "",
        model=None,
        timeout: int | None = None,
        stream_path: str = "",
        fork: bool = False,
    ):
        """Ход агента → (финальный текст, session_id). Ошибка/таймаут → ('', '')."""
        cmd = [
            self.bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--setting-sources",
            "project",
            "--strict-mcp-config",
            "--mcp-config",
            self._mcp_config(),
            *self._agent_args(agent),
        ]
        for d in _linked_dirs(cwd):  # чекауты на другом разделе через симлинк — иначе запись «вне разрешённых»
            cmd += ["--add-dir", d]
        if model or self.model:
            cmd += ["--model", model or self.model]
        if resume and not _SESSION_ID.match(resume):
            # 09.12: ledger хранит сессии, начатые при engine: opencode (ses_…); claude --resume их отвергает (rc=1),
            # и ход пропадал целиком — mm-follow слал «не разобрал: RuntimeError». Чужую сессию не продолжить — новая.
            if self.log:
                self.log.warn(f"claude: сессия {resume[:24]} не от Claude Code — ход в новой сессии")
            resume = ""
        if resume:
            cmd += ["--resume", resume] + (["--fork-session"] if fork else [])
        try:
            with model_turn():  # слот модели на процесс (core/slots): только на время хода
                r = subprocess.run(
                    cmd,
                    cwd=cwd,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=timeout or self.timeout,
                    env=_claude_env(),
                )
        except subprocess.TimeoutExpired:
            if self.log:
                self.log.warn("claude: таймаут")
            return "", ""
        except FileNotFoundError:
            if self.log:
                self.log.warn(f"claude не найден: {self.bin}")
            return "", ""
        if stream_path:
            try:
                os.makedirs(os.path.dirname(stream_path), exist_ok=True)
                with open(stream_path, "w", encoding="utf-8") as f:
                    f.write(r.stdout or "")
            except OSError:
                pass
        final, sid = "", ""
        for line in (r.stdout or "").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = ev.get("session_id") or sid
            if ev.get("type") == "result":
                final = str(ev.get("result") or "")
        if not final and r.returncode and self.log:
            self.log.warn(f"claude rc={r.returncode}: {(r.stderr or '')[-300:]}")
        return final, sid

    def run_json(self, prompt, *, cwd, agent=None, resume="", model=None, timeout=None, stream_path="", fork=False):
        final, sid = self.run(
            prompt,
            cwd=cwd,
            agent=agent,
            resume=resume,
            model=model,
            timeout=timeout,
            stream_path=stream_path,
            fork=fork,
        )
        return _extract_json(final), sid

    def ask(self, prompt: str, *, model=None, timeout: int | None = None) -> str:
        """Чистая трансформация без рабочего дерева (verify, классификация)."""
        with tempfile.TemporaryDirectory(prefix="claude-ask-") as d:
            final, _ = self.run(prompt, cwd=d, agent="orc-reader", model=model, timeout=timeout)
        return final

    def ask_json(self, prompt: str, *, model=None, timeout: int | None = None):
        return _extract_json(self.ask(prompt, model=model, timeout=timeout))

    # --- сессии ----------------------------------------------------------------------------
    def _file(self, sid: str, cwd: str) -> Path:
        return _project_dir(cwd) / f"{sid}.jsonl"

    def session_exists(self, session_id: str, cwd: str) -> bool:
        return bool(session_id) and self._file(session_id, cwd).is_file()

    def delete_session(self, session_id: str, cwd: str) -> None:
        if session_id:
            self._file(session_id, cwd).unlink(missing_ok=True)

    def export_session(self, session_id: str, cwd: str) -> list[dict]:
        f = self._file(session_id, cwd)
        out = []
        if f.is_file():
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def dump_session(self, session_id: str, cwd: str, dest: str) -> str:
        """Транскрипт сессии в md (запросы, текст, вызовы инструментов, краткие результаты)."""
        lines = [f"# claude session {session_id}", ""]
        for ev in self.export_session(session_id, cwd):
            msg = ev.get("message") or {}
            content = msg.get("content")
            role = msg.get("role") or ev.get("type")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for part in content or []:
                t = part.get("type")
                if t == "text" and part.get("text", "").strip():
                    head = "**[запрос]**" if role == "user" else "_(ответ)_"
                    lines += [f"{head} {part['text'].strip()[:6000]}", ""]
                elif t == "thinking" and part.get("thinking", "").strip():
                    lines += [f"_(мысль)_ {part['thinking'].strip()[:2000]}", ""]
                elif t == "tool_use":
                    inp = json.dumps(part.get("input"), ensure_ascii=False)[:600]
                    lines += [f"### {part.get('name')} `{inp}`", ""]
                elif t == "tool_result":
                    res = part.get("content")
                    if isinstance(res, list):
                        res = " ".join(x.get("text", "") for x in res if isinstance(x, dict))
                    lines += ["```", str(res or "")[:1500], "```", ""]
        md = "\n".join(lines)
        if dest:
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "w", encoding="utf-8") as f:
                    f.write(md)
            except OSError:
                pass
        return md
