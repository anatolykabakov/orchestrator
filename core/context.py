"""Context — сквозной конфиг прогона + dry-гейт acting() (план §2, §7)."""

from __future__ import annotations

import collections
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any


class Logger:
    """Структурный логгер: stderr + память (тесты) + опц. файл (демон)."""

    def __init__(self, quiet: bool = False, logfile: str | None = None):
        self.quiet = quiet
        # память — для тестов и разборов прогона; в демоне — последние строки, не всё с запуска (26.11: рос без предела)
        self.records = collections.deque(maxlen=20000)
        self._fh = None
        self._path = logfile
        self._lock = threading.Lock()  # джобы пишут из своих потоков — строки не перемешиваются
        if logfile:
            os.makedirs(os.path.dirname(logfile), exist_ok=True)
            self._fh = open(logfile, "a", encoding="utf-8")

    def reopen(self) -> None:
        """Файл лога повернули (housekeeping) — писать в новый."""
        if not self._path:
            return
        with self._lock:
            if self._fh:
                self._fh.close()
            self._fh = open(self._path, "a", encoding="utf-8")

    def _emit(self, level: str, msg: str):
        th = threading.current_thread()
        # поток джобы назван её именем (core/runtime/loop) — в параллельном логе видно, чья строка
        who = f"[{th.name}] " if th is not threading.main_thread() and th.name.startswith("job:") else ""
        line = f"[{level}] {who}{msg}"
        with self._lock:
            self.records.append((level, msg))
            if not self.quiet:
                print(line, file=sys.stderr)
            if self._fh:
                self._fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
                self._fh.flush()

    def info(self, msg: str):
        self._emit("info", msg)

    def warn(self, msg: str):
        self._emit("warn", msg)

    def error(self, msg: str):
        self._emit("error", msg)


# Services — duck-typed контейнер адаптеров (llm, gitlab, store, ...).
# В тестах подменяется фейками один-в-один.
Services = SimpleNamespace


# «❗ к тебе» → обработчики (agents/open_items.capture: открытый пункт с правилом закрытия) — ядро не
# импортирует agents (27.11, ревью: core → agents было обратной зависимостью); регистрирует сам обработчик
HUMAN_HOOKS: list = []


def mr_short(mr_id: str) -> str:
    """`group/sub/ldw!29` → `ldw!29` — ссылка на MR в уведомлениях и коммитах."""
    proj, _, iid = str(mr_id).rpartition("!")
    return f"{proj.rsplit('/', 1)[-1]}!{iid}" if proj else str(mr_id)


@dataclass
class Context:
    settings: Any  # Settings
    services: Any  # Services (llm, gitlab, store, ...)
    ledger: Any  # Ledger
    log: Logger = field(default_factory=Logger)
    dry_run: bool = True
    run_id: str = "-"
    agent: str = "-"
    reports: list = field(default_factory=list)  # строки «что сделал» за прогон (общий список на bind)
    once_keys: list = field(default_factory=list)
    report_items: list = field(default_factory=list)  # те же строки с единицей работы — core/runtime/notify (треды)
    item_errors: list = field(
        default_factory=list
    )  # упавшие элементы ForEach за прогон → статус partial  # ключи дедупа строк — метятся ПОСЛЕ доставки (runner._notify)

    @staticmethod
    def links(mr, note_ids, label: str = "", after: str = "") -> str:
        """«label N: [#1](url#note_…), [#2](…)» — ссылки на ноты MR для уведомления в Mattermost.
        Без web_url или id — просто число."""
        ids = [str(i) for i in note_ids or [] if i]
        n = len(note_ids or [])
        url = mr.get("web_url", "") if isinstance(mr, dict) else ""
        head = (f"{label} {n}" if label else str(n)) + after
        if not (url and ids):
            return head
        return head + ": " + ", ".join(f"[#{k}]({url}#note_{i})" for k, i in enumerate(ids, 1))

    def report(self, mr, text: str, *, once: str = ""):
        """Строка в уведомление прогона: «<MR> — что сделал». Runner шлёт их одним сообщением
        (`notify.channel`). once — ключ дедупа (❗ «к человеку» — раз на head/тред, не каждый тик);
        в dry метку не ставим."""
        if once:
            # метка «доставлено» — после отправки (runner._notify): сбой Mattermost не теряет ❗ (ревью кода, M1)
            if self.ledger.done("notify", once) or once in self.once_keys:
                return
            if not self.dry_run:
                self.once_keys.append(once)
        if isinstance(mr, dict):
            short = mr_short(mr.get("id") or f"{mr.get('project', '')}!{mr.get('iid', '')}")
            ref = f"[{short}]({mr['web_url']})" if mr.get("web_url") else short
        else:
            ref = str(mr or "")
            if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", ref):  # тикет — ссылкой, как MR
                base = str(self.settings.get("jira.url", "https://jira.e-kama.com")).rstrip("/")
                ref = f"[{ref}]({base}/browse/{ref})"
        self.reports.append(f"{ref} — {text}" if ref else text)
        self.report_items.append(
            {
                "ref": ref,
                "text": text,
                "unit": self._unit_of(mr),
                **({"once": once} if once and not self.dry_run else {}),
            }
        )
        self._card_event(mr, text)
        if "❗ к тебе" in text and not self.dry_run:
            for hook in HUMAN_HOOKS:
                try:
                    hook(self, mr, text, once)
                except Exception:  # noqa: BLE001 — отчёт не ломаем
                    pass

    @staticmethod
    def _unit_of(mr) -> str:
        """Единица работы строки отчёта (тикет / mr:<id>) или '' — для тредов в канале (core/runtime/notify)."""
        try:
            from orchestrator.core.services import units

            if isinstance(mr, dict) and mr.get("id"):
                return units.unit(mr)
        except Exception:  # noqa: BLE001
            return ""
        return mr if isinstance(mr, str) and re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", mr) else ""

    def _card_event(self, mr, text: str) -> None:
        """Каждое «что сделал» по MR / тикету — и в журнал карточки единицы работы (core/services/units): так трекается
        вся работа (CI, ревью, комментарии, задачи, сценарии), а не только то, что прошло через чат."""
        if self.dry_run:
            return
        try:
            from orchestrator.core.services import units

            if isinstance(mr, dict) and mr.get("id"):
                unit, link = units.unit(mr), mr.get("web_url", "")
            elif isinstance(mr, str) and re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", mr):
                unit, link = mr, ""
            else:
                return
            src = (self.agent or "-").split(".", 1)[0]
            units.event(self.ledger, unit, src if src != "-" else "демон", text, link)
        except Exception:  # noqa: BLE001 — журнал вторичен, отчёт не ломаем
            pass

    def acting(self, action: str, target: str = "") -> bool:
        """Гейт побочных эффектов: dry → лог намерения + False; live → лог + True."""
        tail = f" {target}".rstrip()
        if self.dry_run:
            self.log.info(f"[dry] would {action}{tail}")
            return False
        self.log.info(f"{action}{tail}")
        return True

    def effect(
        self,
        action: str,
        target: str,
        fn,
        *,
        audit: str = "",
        audit_target: str = "",
        detail="",
        mark: tuple | None = None,
    ):
        """Шлюз внешнего действия (архитектура a): одна последовательность вместо своей в каждом модуле —
          уже сделано (`mark` = (kind, key) в done) → None без вызова;
          dry → лог намерения, None;
          live → fn() → mark → audit(audit, audit_target|target, ok, detail) → результат fn.
        Сбой fn → audit error с причиной и проброс (mark не ставится — следующий проход повторит).
        detail — строка или callable(результат) → строка."""
        if mark and self.ledger.done(*mark):
            self.log.info(f"{action} {target}: уже сделано ({mark[0]})")
            return None
        if not self.acting(action, target):
            return None
        where = audit_target or target
        try:
            res = fn()
        except Exception as e:
            if audit:
                self.ledger.audit(audit, where, "error", f"{type(e).__name__}: {str(e)[:300]}", run_id=self.run_id)
            raise
        if mark:
            self.ledger.mark(*mark)
        if audit:
            text = detail(res) if callable(detail) else detail
            self.ledger.audit(audit, where, "ok", str(text or "")[:300], run_id=self.run_id)
        return res

    def bind(self, **overrides) -> "Context":
        """Дочерний контекст с доп. полями (имя агента для логов)."""
        return replace(self, **overrides)
