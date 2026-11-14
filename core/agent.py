"""Модель исполнения: агент `(ctx, value) -> value` + комбинаторы (план §2).

Любой комбинатор — тоже агент, поэтому любая композиция подставляется туда,
где ждут агента. Дохлые комбинаторы (Bracket и пр.) не тащим.
"""

from __future__ import annotations

import concurrent.futures
import time
from typing import Any, Callable, Iterable

from .errors import SkipItem, Transient


class Agent:
    name: str | None = None

    def run(self, ctx, value):  # noqa: D401
        raise NotImplementedError

    def __call__(self, ctx, value):
        return self.run(ctx, value)

    def __or__(self, other):  # a | b -> Pipeline
        return Pipeline(None, [self, _coerce(other)])


class FunctionAgent(Agent):
    """Оборачивает plain-callable `(ctx, value) -> value` в агента."""

    def __init__(self, fn: Callable, name: str | None = None):
        self.fn = fn
        self.name = name or getattr(fn, "__name__", None)

    def run(self, ctx, value):
        return self.fn(ctx, value)


def agent_fn(name: str | None = None):
    """Декоратор: функция `(ctx, value) -> value` становится агентом."""

    def deco(fn):
        return FunctionAgent(fn, name=name or fn.__name__)

    return deco


def _coerce(x) -> Agent:
    if isinstance(x, Agent):
        return x
    if callable(x):
        return FunctionAgent(x)
    raise TypeError(f"не агент и не callable: {x!r}")


class Pipeline(Agent):
    """Прогнать value слева направо (выход одного = вход следующего)."""

    def __init__(self, name: str | None, steps: Iterable):
        self.name = name
        self.steps = [_coerce(s) for s in steps]

    def run(self, ctx, value):
        for s in self.steps:
            child = ctx.bind(agent=s.name) if s.name else ctx
            value = s(child, value)
        return value

    def __or__(self, other):
        return Pipeline(self.name, self.steps + [_coerce(other)])


class ForEach(Agent):
    """Применить inner к каждому элементу списка.

    on_error="collect" (деф.): упавший элемент пропускается, проход не рушится;
    on_error="raise": любое исключение (включая SkipItem) пробрасывается.
    parallel>1: ThreadPoolExecutor для независимых I/O-шагов (порядок сохраняется).
    """

    def __init__(self, inner, on_error: str = "collect", parallel: int = 1):
        self.inner = _coerce(inner)
        self.on_error = on_error
        self.parallel = parallel

    def _one(self, ctx, item):
        return self.inner(ctx, item)

    def run(self, ctx, items):
        items = list(items or [])
        if self.parallel > 1 and items:
            return self._run_parallel(ctx, items)
        out = []
        for it in items:
            try:
                out.append(self._one(ctx, it))
            except SkipItem as e:
                if self.on_error == "raise":
                    raise
                ctx.log.info(f"ForEach skip: {e}")
                continue
            except Exception as e:  # noqa: BLE001 — collect: элемент пах, проход живёт
                if self.on_error == "raise":
                    raise
                _item_error(ctx, e)
                continue
        return out

    def _run_parallel(self, ctx, items):
        results: list[Any] = [_MISSING] * len(items)
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.parallel) as ex:
            futs = {ex.submit(self._one, ctx, it): i for i, it in enumerate(items)}
            for fut in concurrent.futures.as_completed(futs):
                i = futs[fut]
                try:
                    results[i] = fut.result()
                except SkipItem as e:
                    if self.on_error == "raise":
                        raise
                    ctx.log.info(f"ForEach skip: {e}")
                    results[i] = _MISSING
                except Exception as e:  # noqa: BLE001
                    if self.on_error == "raise":
                        raise
                    _item_error(ctx, e)
                    results[i] = _MISSING
        return [r for r in results if r is not _MISSING]


_MISSING = object()


def _item_error(ctx, e: Exception) -> None:
    """Упавший элемент ForEach: строка в лог + трейсбек в audit (раньше — 160 символов в лог, и только);
    счётчик ctx.item_errors — runner ставит прогону partial (ревью кода, O1/O2)."""
    import traceback

    ctx.log.warn(f"ForEach: элемент не прошёл — {type(e).__name__}: {str(e)[:160]}")
    tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
    try:
        ctx.ledger.audit("foreach.error", getattr(ctx, "agent", "-"), "error", tb[-3000:], run_id=getattr(ctx, "run_id", None))
    except Exception:  # noqa: BLE001 — диагностика не роняет проход
        pass
    errs = getattr(ctx, "item_errors", None)
    if isinstance(errs, list):
        errs.append(f"{type(e).__name__}: {str(e)[:200]}")


class Branch(Agent):
    """Развилка: pred(value) ? then : otherwise."""

    def __init__(self, pred: Callable, then, otherwise=None):
        self.pred = pred
        self.then = _coerce(then)
        self.otherwise = _coerce(otherwise) if otherwise is not None else None

    def run(self, ctx, value):
        if self.pred(value):
            return self.then(ctx, value)
        if self.otherwise is not None:
            return self.otherwise(ctx, value)
        return value


class Filter(Agent):
    """Оставить элементы списка, где pred(x)."""

    def __init__(self, pred: Callable):
        self.pred = pred

    def run(self, ctx, items):
        return [x for x in (items or []) if self.pred(x)]


class Limit(Agent):
    """Первые n элементов (n может быть callable(ctx)->int)."""

    def __init__(self, n):
        self.n = n

    def run(self, ctx, items):
        n = self.n(ctx) if callable(self.n) else self.n
        return list(items or [])[:n]


class Tap(Agent):
    """Побочный эффект fn(ctx, value); value проходит насквозь."""

    def __init__(self, fn: Callable):
        self.fn = fn

    def run(self, ctx, value):
        self.fn(ctx, value)
        return value


class Produce(Agent):
    """Игнорирует входной value, создаёт новый fn(ctx) — источник пайплайна."""

    def __init__(self, fn: Callable):
        self.fn = fn

    def run(self, ctx, _value):
        return self.fn(ctx)


class Parallel(Agent):
    """Фан-ин: несколько агентов на один вход → {key: result}."""

    def __init__(self, mapping: dict):
        self.mapping = {k: _coerce(v) for k, v in mapping.items()}

    def run(self, ctx, value):
        out = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self.mapping) or 1) as ex:
            futs = {ex.submit(a, ctx, value): k for k, a in self.mapping.items()}
            for fut in concurrent.futures.as_completed(futs):
                out[futs[fut]] = fut.result()
        return out


class Retry(Agent):
    """Ретраит ТОЛЬКО Transient с экспоненциальным backoff."""

    def __init__(
        self,
        inner,
        attempts: int = 3,
        backoff: float = 2.0,
        on: tuple = (Transient,),
        sleep: Callable = time.sleep,
    ):
        self.inner = _coerce(inner)
        self.attempts = attempts
        self.backoff = backoff
        self.on = on
        self.sleep = sleep

    def run(self, ctx, value):
        delay = 0.0
        for attempt in range(1, self.attempts + 1):
            try:
                return self.inner(ctx, value)
            except self.on:
                if attempt == self.attempts:
                    raise
                delay = self.backoff if delay == 0 else delay * self.backoff
                self.sleep(delay)
        raise AssertionError("unreachable")
