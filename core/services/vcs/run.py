"""Запуск git и команд с границей времени и окружением без секретов демона."""

from __future__ import annotations

import os
import subprocess


def _safe(**extra) -> dict:
    from orchestrator.core.services.identity import safe_env

    return safe_env(**extra)


_ENV = _safe(GIT_TERMINAL_PROMPT="0")  # не висеть на запросе кредов (headless); без паролей демона


def git(path: str, *args: str, env=None, timeout=None) -> subprocess.CompletedProcess:
    """`git -C path …` — одна функция на все локальные команды по чекауту (27.11, ревью: было 5 хелперов и 42 прямых
    subprocess.run(["git", …])). Сеть с повтором без прокси — git_net; таймаут — как у subprocess (TimeoutExpired)."""
    # без env — окружение без паролей демона (ревью 28.11: git по клону, где модель правила файлы, мог запустить чужую
    # команду через конфиг/hooks — с ATOM_*_PASSWORD в окружении)
    env = env if env is not None else _safe(GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, env=env, timeout=timeout)


run_git = git  # имя для модулей со своей внутренней git() (precommit_fix, ride_pin) — без рекурсии


def git_out(path: str, *args: str) -> str:
    return git(path, *args).stdout


def git_ok(path: str, *args: str, timeout: int = 30) -> str:
    """Вывод git без хвостовых пробелов; ошибка, таймаут или нет git — ''."""
    try:
        r = git(path, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _run(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    r = _bounded(args, timeout=timeout, env=_ENV)
    return r if r is not None else subprocess.CompletedProcess(args, 124, "", f"таймаут {timeout} с")


def _bounded(cmd, *, timeout: int, shell: bool = False, cwd=None, env=None):
    """subprocess с потолком времени: зависшая сборка/fetch держала поток джобы и repo_lock навсегда (ревью
    кода, M7). Своя группа процессов — по таймауту гасим всё дерево (shell=True: иначе живут дети). None — таймаут."""
    import signal

    p = subprocess.Popen(
        cmd,
        shell=shell,
        cwd=cwd,
        env=env if env is not None else _safe(),  # сборки/lock-скрипты гоняют код модели — без паролей демона
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.communicate()
        return None
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
