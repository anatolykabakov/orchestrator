"""Бэги проездов: найти в каталоге, скачать только нужные топики и окно, прочитать и грепнуть.

Бэг — tar на 3–7 ГБ (камера — бо́льшая часть). Целиком не качаем: один раз обходим индекс tar
Range-запросами (кэш `<root>/.index/<BAG>.json`), дальше тянем ОТДЕЛЬНЫЕ члены архива — `params.json`,
`meta/` и сегменты нужных топиков, у которых время пересекает окно (по их `.idx`). На диске —
каталог в формате бэга (`<root>/<BAG>/__engineering__…/…`), который открывает `player_api_py.BinaryBag`;
повторный запрос докачивает только недостающее.

Каталог и индекс — по мотивам local_map_builder/docs/neuroslope/tools/fetch_bags.py и
fetch_bag_window.py (перенесено сюда: чекаут LMB переключается между ветками).
Время — UTC epoch-мс; окно можно задать «HH:MM:SS[.fff]» (UTC, дата из имени бэга), epoch или
«+секунды» от первого сообщения бэга (не от имени — имя ≠ время первого сообщения).

Модули: `names` (имена топиков, время), `navigator` (каталог bag-navigator), `tar` (удалённый tar), `store`
(кэш на диске — BagStore), `build` (паспорт сборки бэга); чтение — `read`, CLI — `python -m
orchestrator.core.services.bags` (`__main__`). Этот модуль — фасад прежних имён.
"""

from __future__ import annotations

from orchestrator.core.services.bags.names import (
    BAG_RE,
    CAMERA_DIRS,
    MQTT_ROOT,
    PREFIX,
    _DATE_RE,
    _SEG_TS,
    BagError,
    _is_topic_dir,
    _stamps_ns,
    bag_day,
    dir_topic,
    fmt_ms,
    parse_time,
    seg_utc,
    topic_dir,
    zone_h,
)  # noqa: F401
from orchestrator.core.services.bags.navigator import (
    API_PAGE_SIZE,
    DEFAULT_API,
    USER_AGENT,
    _api_get,
    _name,
    _rows,
    _unwrap,
    catalog,
    find,
    nav_index,
    presign,
)  # noqa: F401
from orchestrator.core.services.bags.tar import BLOCK, INDEX_READAHEAD, _curl, _range_get, tar_index  # noqa: F401
from orchestrator.core.services.bags.store import BagStore  # noqa: F401
from orchestrator.core.services.bags.build import (
    PASSPORT_PKGS,
    _CFG_RE,
    _KEY_TOPICS,
    _utc,
    build_info,
    lock_pins,
    passport,
)  # noqa: F401
