"""Replay как инструмент: воспроизвести поведение машины на окне бэга и проверить фикс A/B.

Схема — разомкнутый стенд: входы из бэга, «живым» запускается только проверяемый модуль (live: lmb,
localization), остальное — записанные топики. Одинаковые входы, разная версия модуля → разные данные
в его выходных топиках; их пишет CSV replay (колонки sim/…, ADAS-54817).

- стенд = replay (SRC — клон adas/replay на master) + пины модулей (`build_with.sh --set`); кэш по хешу пинов;
- прогон = окно бэга [t0−lead, t1+tail] на стенде; CSV и лог — в каталоге прогона;
- A/B = запись (стенд A, всё из бэга) · A (стенд A, live) · B (стенд B, live) по колонкам в окне t0..t1;
  гейт: A должен повторять запись — иначе вывод по B не делается."""

from __future__ import annotations

# импорты исходного модуля — имена, к которым обращаются MCP и тесты (R.BagError, R.fmt_ms…)
import csv
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from orchestrator.services.bags import BagError, BagStore, fmt_ms, parse_time

# Фасад: части — по задачам (common, stand, run, tap, results, ab); MCP orcbags и тесты обращаются сюда.
from orchestrator.services.replay.table import (  # noqa: F401
    _pick,
    _short,
    _FUNCS,
    _FORMULA,
    _split_cols,
    _resolve_col,
    _compile,
    _formulas,
    _window,
    SPAN_GAP_S,
    _over,
    _col_stats,
    _fmt_over,
    _fmt_stats,
    _on_grid,
    _fmt_diff,
)
from orchestrator.services.replay.common import (  # noqa: F401
    CAMERA,
    FOCUS,
    HEAVY,
    HOME,
    INFRA,
    LIVE,
    RECORDED,
    RUNS,
    RUN_WAIT_S,
    SRC,
    STANDS,
    TRIGGERS,
    _STAMP,
    _alive,
    _host_path,
    _params_tag,
    _store,
    _zone_s,
    node_flags,
)
from orchestrator.services.replay.stand import (  # noqa: F401
    ALIASES,
    BG_ID,
    LOCKS,
    _bag_pins,
    _build_errors,
    _busy,
    _lock_of,
    _replay_ref,
    _resolve,
    bg_state,
    prune,
    stand,
    stands,
)
from orchestrator.services.replay.run import (  # noqa: F401
    RECORDED_PLANNER,
    SIGNAL_GAP_S,
    _abs0,
    _bag_days,
    _player_start,
    _prepare,
    _recorded_set_speed,
    _summary,
    _topics_to_fetch,
    input_gaps,
    run,
)
from orchestrator.services.replay.results import (  # noqa: F401
    _LOADED,
    _cols,
    _load,
    _load_files,
    _series,
    column_stats,
    diff,
    diff_text,
    read,
    stats,
)
from orchestrator.services.replay.tap import (  # noqa: F401
    DEFAULT_CALIB,
    TAP_RUNNER,
    TAP_TOPICS,
    _PY_ERR,
    _pyreplay,
    _python_build,
    _tap_fields,
    _tap_runner,
    tap,
)
from orchestrator.services.replay.ab import (  # noqa: F401
    LIVE_BY_PKG,
    _ab_job,
    _live_for,
    _over_lines,
    _same,
    ab,
    ab_start,
    ab_status,
    fix_check,
)
