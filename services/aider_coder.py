"""Боевой кодер-порт — aider + qwen в реальном чекауте (план «граница MVP↔прод»).

Интерфейс .implement(worktree, prompt, system) — как у scripted Coder, поэтому
агенты (fix_comments/task/fix_pipeline) не меняются. Портировано с local_coder Aider
(проверенные флаги: edit-format по размеру, --read CONVENTIONS, --yes-always, no-attribution).
aider сам коммитит правку в ветку; мы возвращаем изменённые файлы и diff-stat для ревью.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess

# пути исходников в тексте задания → целевые файлы для aider
_SRC_RE = re.compile(r"`?([\w./-]+\.(?:cpp|hpp|hh|cc|cxx|[ch]|proto|cmake|py|txt|json|ya?ml))`?")


def _model_str(m: str) -> str:
    """Модель → строка для aider/litellm (кастомный OpenAI base → префикс openai/)."""
    m = str(m)
    for pfx, prov in (("oai:", "openai"), ("openrouter:", "openrouter"), ("ollama:", "ollama")):
        if m.startswith(pfx):
            return f"{prov}/{m.split(':', 1)[1]}"
    if "/" in m:
        return m                      # уже provider/model
    return "openai/" + m


def _nlines(p) -> int:
    try:
        with open(p, "rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _git(wt, *args) -> str:
    return subprocess.run(["git", *args], cwd=str(wt), capture_output=True,
                          text=True).stdout.strip()


class AiderCoder:
    def __init__(self, base_url: str, model: str, api_key: str = "x",
                 bin: str = "aider", timeout: int = 3000):
        self.base = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.bin = os.environ.get("AIDER_BIN", bin)
        self.timeout = timeout

    def _files(self, prompt: str, wt) -> list[str]:
        wt = pathlib.Path(wt)
        seen = []
        for m in _SRC_RE.finditer(prompt or ""):
            rel = m.group(1)
            cand = rel if (wt / rel).exists() else self._resolve(wt, rel)
            if cand and cand not in seen:
                seen.append(cand)
        return seen

    @staticmethod
    def _resolve(wt, name: str) -> str | None:
        """Голое имя файла из коммента → путь в репо (git ls-files по basename)."""
        base = os.path.basename(name)
        out = subprocess.run(["git", "ls-files", "*" + base], cwd=str(wt),
                             capture_output=True, text=True).stdout.split()
        exact = [p for p in out if os.path.basename(p) == base]
        return exact[0] if len(exact) == 1 else None

    def implement(self, worktree: str, prompt: str, system: str = "", model=None) -> dict:
        wt = pathlib.Path(worktree)
        model = model or self.model
        files = self._files(prompt, wt)
        (wt / "CONVENTIONS.md").write_text(system or "")
        (wt / ".aider_msg.txt").write_text(prompt or "")
        try:  # служебное aider — не коммитить
            excl = wt / ".git" / "info" / "exclude"
            excl.parent.mkdir(parents=True, exist_ok=True)
            with open(excl, "a") as fh:
                fh.write("\nCONVENTIONS.md\n.aider_msg.txt\n.aider*\n")
        except OSError:
            pass

        base = _git(wt, "rev-parse", "HEAD")
        big = (not files) or any(_nlines(wt / f) > 150 for f in files)
        cmd = [
            self.bin, "--model", _model_str(model),
            "--edit-format", "diff" if big else "whole",
            "--no-stream", "--yes-always", "--no-check-update", "--no-analytics",
            "--no-show-release-notes", "--no-show-model-warnings", "--no-gitignore",
            "--no-attribute-author", "--no-attribute-committer", "--no-attribute-co-authored-by",
            "--read", "CONVENTIONS.md", "--message-file", ".aider_msg.txt", *files,
        ]
        env = {**os.environ, "OPENAI_API_BASE": self.base, "OPENAI_API_KEY": self.api_key}
        try:
            r = subprocess.run(cmd, cwd=str(wt), env=env, capture_output=True,
                               text=True, timeout=self.timeout)
            log = ((r.stdout or "") + (r.stderr or ""))
        except subprocess.TimeoutExpired:
            return {"ok": False, "files": [], "diff_summary": "aider timeout"}
        except FileNotFoundError:
            return {"ok": False, "files": [], "diff_summary": f"кодер '{self.bin}' не установлен"}

        head = _git(wt, "rev-parse", "HEAD")
        changed = head != base
        names = _git(wt, "diff", "--name-only", f"{base}..{head}").split() if changed else []
        summary = (_git(wt, "diff", "--stat", f"{base}..{head}") if changed
                   else "\n".join(l for l in log.splitlines()
                                  if "it/s]" not in l and "Scanning repo" not in l)[:800])
        return {"ok": changed, "files": names, "diff_summary": summary}
