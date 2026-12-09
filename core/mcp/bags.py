#!/usr/bin/env python3
"""stdio-MCP «orcbags»: бэги проездов для opencode-агентов — найти, скачать нужное, прочитать.

Бэг целиком не качается: только params.json, meta/ и сегменты нужных топиков в окне (core/services/bags.py).
Читаются скачанные — read / grep / stats по полям proto (core/services/bags/read.py). Время: «10:30:37.9»
(UTC, день бэга), «+195» (секунды от первого сообщения) или epoch.

Запуск (регистрируется в opencode): python3 orchestrator/core/mcp/bags.py
"""

from __future__ import annotations

import datetime as dt
import os
import sys

sys.path.insert(0, os.path.expanduser("~/atom"))  # чтобы импортировать orchestrator вне cwd

from orchestrator.core.services.bags import read as bagread  # noqa: E402
from orchestrator.core.services.bags import BagStore, passport
from orchestrator.core.mcp.server import serve  # noqa: E402

ROOT = bagread.env_root()
MAX_FETCH_MB = int(os.environ.get("ORC_BAGS_MAX_FETCH_MB", "4096"))


def _store():
    return BagStore(ROOT)


def _list(a, key):
    v = a.get(key) or []
    if isinstance(v, str):
        v = [x.strip() for x in v.replace(",", " ").split() if x.strip()]
    return v


def _find(a):
    name = (a.get("name") or "").strip()
    if name:
        from orchestrator.core.services.bags import DEFAULT_API, find

        r = find(DEFAULT_API, name)
        rows = [r]
    else:
        from orchestrator.core.services.bags import DEFAULT_API, catalog

        since = dt.date.fromisoformat(a.get("since") or dt.date.today().isoformat())
        until = dt.date.fromisoformat(a.get("until") or since.isoformat()) + dt.timedelta(days=1)
        rows = catalog(DEFAULT_API, since, until, a.get("vehicle", ""), int(a.get("limit") or 30))
    return (
        "\n".join(
            f"{r.get('bag_name')}  {r.get('vehicle', '')}  {r.get('start_time', '')}–{r.get('stop_time', '')}"
            f"  {int(r.get('duration') or 0)} с  {int(r.get('bag_size') or 0) >> 20} МБ"
            for r in rows
        )
        or "не найдено"
    )


def _by_build(a):
    from orchestrator.core.services.bags import DEFAULT_API, by_build, catalog
    from orchestrator.core.services.gitlab_api.live import GitlabLive

    since, until = by_build.window(a.get("since") or "", a.get("until") or "")
    rows = catalog(DEFAULT_API, since, until, a.get("vehicle", ""), 2000)
    return by_build.find(GitlabLive(), a["what"], rows)


def _topics(a):
    rows = _store().topics(a["bag"])
    q = (a.get("filter") or "").lower()
    rows = [r for r in rows if q in r["topic"].lower()] if q else rows
    return (
        "\n".join(
            f"{r['topic']}  {r['files']} файлов  {_mb(r['bytes'])}"
            + (f"  [скачано {_mb(r['local_bytes'])}]" if r["local_bytes"] else "")
            for r in rows
        )
        or "топиков нет"
    )


def _mb(n: int) -> str:
    return f"{n / 2**20:.1f} МБ" if n >= 2**20 else f"{max(1, n >> 10)} КБ"


def _fetch(a):
    w = (a.get("t0"), a.get("t1"))
    s = _store().fetch(
        a["bag"],
        _list(a, "topics"),
        window=w if all(w) else None,
        pad_s=float(a.get("pad_s") or 10),
        max_bytes=MAX_FETCH_MB << 20,
    )
    return (
        f"{s['bag']} → {s['path']}: топики {', '.join(s['topics'])}; сегментов {s['segments']}, "
        f"скачано {s['downloaded_mb']} МБ; первое сообщение бэга {s['start']} UTC"
        + (f"\nнет в бэге: {', '.join(s['missing'])}" if s["missing"] else "")
    )


def _build(a):
    return passport(_store(), a["bag"], os.environ.get("ORC_ADCU_REPO", os.path.expanduser("~/atom/adcu_soc_sw")))


def _nodehealth(a):
    return bagread.nodehealth(ROOT, a["bag"], a.get("node") or "", a.get("t0"), a.get("t1"))


def _read(a):
    return bagread.read(
        ROOT,
        a["bag"],
        a["topic"],
        a.get("t0"),
        a.get("t1"),
        _list(a, "fields") or None,
        int(a.get("every") or 1),
        int(a.get("limit") or 60),
        int(a.get("offset") or 0),
    )


def _agg(a):
    return bagread.agg(
        ROOT,
        a["bag"],
        a["topic"],
        a["expr"],
        a.get("t0"),
        a.get("t1"),
        a.get("by") or None,
        a.get("bucket_s") or None,
        a.get("where") or None,
        int(a.get("limit") or 100),
    )


def _grep(a):
    return bagread.grep(
        ROOT,
        a["bag"],
        a["topic"],
        a["where"],
        a.get("t0"),
        a.get("t1"),
        _list(a, "fields") or None,
        int(a.get("limit") or 60),
    )


def _stats(a):
    if not _list(a, "fields"):  # все поля большого сообщения — до 17 тыс. знаков (аудит сессий 21.11): сначала выбор
        frames = bagread.frames(ROOT, a["bag"], a["topic"], a.get("t0"), a.get("t1"))
        first = next(iter(frames), None)
        shape = bagread._shape(first[1]) if first else "(кадров в окне нет)"
        return f"укажи fields (маски через запятую) — поля топика: {shape[:3000]}"
    return bagread.stats(
        ROOT,
        a["bag"],
        a["topic"],
        _list(a, "fields") or None,
        a.get("t0"),
        a.get("t1"),
        a.get("band") or None,
        a.get("period") or None,
        float(a["nominal_ms"]) if a.get("nominal_ms") else None,
    )


def _plot(a):
    from orchestrator.core.services.bags import plot as BP

    path, text = BP.plot(
        ROOT,
        _list(a, "bags"),
        a["topic"],
        _list(a, "fields"),
        (a.get("kind") or "period").strip(),
        a.get("t0"),
        a.get("t1"),
        float(a["nominal_ms"]) if a.get("nominal_ms") else None,
        a.get("title") or "",
    )
    return f"картинка: {path}\n{text}"


def _export(a):
    from orchestrator.core.services.bags import export as BE

    path, text = BE.export(
        ROOT,
        _list(a, "bags"),
        _list(a, "topics"),
        _list(a, "fields"),
        (a.get("format") or "csv").strip().lower(),
        a.get("t0"),
        a.get("t1"),
    )
    return f"файл: {path}\n{text}"


def _da_windows(a):
    from orchestrator.core.services.bags import steer as SM

    return SM.find_windows(
        ROOT,
        a["bag"],
        float(a.get("v_min") or 45),
        float(a.get("v_max") or 65),
        float(a.get("kappa_max") or 1e-3),
        float(a.get("min_s") or 15),
    )


def _steer(a):
    from orchestrator.core.services.bags import steer as SM

    return SM.window_metrics(ROOT, a["bag"], a["t0"], a["t1"])


def _smoke(a):
    from orchestrator.core.services.bags.smoke import smoke

    return smoke(ROOT, a["bag"], os.environ.get("ORC_ADCU_REPO", os.path.expanduser("~/atom/adcu_soc_sw")))


def _ab(a):
    from orchestrator.core.services.bags.ab import ab
    from orchestrator.core.services.gitlab_api.live import GitlabLive

    return ab(
        GitlabLive(),
        ROOT,
        a["bag_a"],
        a["bag_b"],
        a.get("target") or "",
        float(a.get("v_min") or 45),
        float(a.get("v_max") or 65),
    )


def _replay(a):
    from orchestrator.core.services.bags import steer as SM

    if not a.get("stand"):
        return "стенды: " + ", ".join(f"{k} (navigation {v})" for k, v in SM.stands().items())
    return SM.replay(ROOT, a["stand"], a["bag"], a["t0"], a["t1"], a.get("params") or "", a.get("env") or "")


def _rt():
    from orchestrator.core.services.replay import tool as replay_tool

    return replay_tool


def _r_stand(a):
    pins = _list(a, "pins")
    if not pins and not a.get("build"):
        return _rt().stands()
    return _rt().stand(pins, ROOT, a.get("bag") or "")


def _r_run(a):
    return _rt().run(
        ROOT,
        a["stand"],
        a["bag"],
        a["t0"],
        a["t1"],
        a.get("live") or "",
        float(a.get("lead_s") or 15),
        rrd=_yes(a.get("rrd")),
        calib=a.get("calib") or "",
        set_speed=a.get("set_speed") or "auto",
    )


def _r_read(a):
    return _rt().read(
        a["run"],
        a["columns"],
        a.get("t0") or "",
        a.get("t1") or "",
        int(a.get("every") or 1),
        int(a.get("limit") or 40),
    )


def _over(a) -> float | None:
    """over — порог |x| для счёта превышений (критерий тикета: «изгиб ≤ 0.3 м»); пусто — без счёта; «0.3 м» — 0.3;
    не число — ошибка (раньше молча без критерия, ревью 26.11)."""
    import re

    raw = a.get("over")
    if raw in (None, ""):
        return None
    m = re.match(r"^\s*([-+]?\d+(?:[.,]\d+)?)\s*[a-zA-Zа-яА-Я%]*\s*$", str(raw))
    if not m:
        raise ValueError(f"over: «{raw}» — нужен порог числом (например 0.3)")
    return float(m.group(1).replace(",", "."))


def _r_stats(a):
    return _rt().stats(a["run"], a["columns"], a.get("t0") or "", a.get("t1") or "", _over(a))


def _r_diff(a):
    return _rt().diff_text(a["run_a"], a["run_b"], a["columns"], a.get("t0") or "", a.get("t1") or "")


def _r_ab(a):
    kw = dict(
        bag=a["bag"],
        t0=a["t0"],
        t1=a["t1"],
        a=a["a"],
        b=a["b"],
        live=a.get("live") or "",
        columns=a.get("columns") or "",
        lead_s=float(a.get("lead_s") or 15),
        rrd=_yes(a.get("rrd")),
        calib=a.get("calib") or "",
        over=_over(a),
    )
    if _yes(a.get("wait")):
        return _rt().ab(ROOT, **kw)
    return _rt().ab_start(ROOT, **kw)


def _r_fix_check(a):
    return _rt().fix_check(
        ROOT,
        a["mr"],
        a["bag"],
        a["t0"],
        a["t1"],
        a.get("with") or "",
        a.get("live") or "",
        a.get("columns") or "",
        rrd=_yes(a.get("rrd")),
        over=_over(a),
    )


def _r_tap(a):
    return _rt().tap(
        ROOT,
        a["stand"],
        a["bag"],
        a["t0"],
        a["t1"],
        a["topics"],
        a.get("fields") or "",
        a.get("live") or "",
        float(a.get("lead_s") or 5),
        a.get("calib") or "",
    )


def _r_prune(a):
    return _rt().prune(float(a.get("days") or 7), dry=_yes(a.get("dry")))


def _r_ab_status(a):
    return _rt().ab_status(a["job"])


def _yes(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "да")


_S = {"type": "string"}
TOOLS = {
    "bag_find": (
        {"name": _S, "since": _S, "until": _S, "vehicle": _S, "limit": _S},
        [],
        "Бэги в каталоге: по имени (BAG_YYYY_MM_DD_HH_MM_SS) или за даты since/until (YYYY-MM-DD), "
        "опц. машина. → имя, машина, время, длительность, размер.",
        _find,
    ),
    "bag_by_build": (
        {"what": _S, "since": _S, "until": _S, "vehicle": _S},
        ["what"],
        "Беги, записанные на прошивке, в которой есть what: версия наката (2026.49.4 — сборка ветки наката), "
        "коммит adcu, MR (ссылка, группа/проект!N или имя сабмодуля adcu: ft_project_atom_addon!346; MR пакета — "
        "по пину сборки MR @atom/mr-N в conan) или задача (ADAS-NNNNN — любой её MR). Окно каталога since/until "
        "(YYYY-MM-DD, деф. последние 14 дней), опц. машина. Бег не качает. → имя, машина, время, длительность, "
        "сборка и почему подходит.",
        _by_build,
    ),
    "bag_topics": (
        {"bag": _S, "filter": _S},
        ["bag"],
        "Топики бэга БЕЗ скачивания (из индекса архива): размер, сколько уже скачано. " "filter — подстрока имени.",
        _topics,
    ),
    "bag_fetch": (
        {"bag": _S, "topics": _S, "t0": _S, "t1": _S, "pad_s": _S},
        ["bag", "topics"],
        "Скачать только нужные топики (через запятую; «objects/VisionLaneMarkList» или полный путь) "
        "и только окно t0..t1 (+pad_s, деф. 10 с). Время: «10:30:37.9» UTC, «+195» с от начала "
        "бэга, epoch. Повторно не качает скачанное.",
        _fetch,
    ),
    "bag_build": (
        {"bag": _S},
        ["bag"],
        "Сборка ПО бэга одним вызовом, с доказательствами: время записи, старт сеанса ПО (bev), "
        "все meta/versions_adas с пометкой, какой до начала бэга и в текущем сеансе (meta пишется "
        "при выгрузке и бывает от следующей установки), ключевые топики, включённые ноды и режим DA, дата, ветки и тег коммита, версии ключевых пакетов "
        "(navigation, appware, adas-spec, LMB…) из conan.lock коммита. Начинай разбор сборок с него: "
        "подпись версии в тикете («2.6.5») сверяй с ним — она бывает неверной.",
        _build,
    ),
    "bag_nodehealth": (
        {"bag": _S, "node": _S, "t0": _S, "t1": _S},
        ["bag"],
        "NodeHealth за окно без масок. Без node — какие ноды не в норме и почему. node — подстрока "
        "имени (Control, ACCPlanner, navigation_node): по каждому таймеру, подписке и публикации — "
        "приращение счётчиков за окно (пропущенные тики и их доля, dropped, conflated, "
        "max_interval_misses, published) и максимумы (p95 и максимум колбэка, дрейф таймера).",
        _nodehealth,
    ),
    "bag_read": (
        {"bag": _S, "topic": _S, "t0": _S, "t1": _S, "fields": _S, "every": _S, "limit": _S, "offset": _S},
        ["bag", "topic"],
        "Кадры топика в окне: время UTC + поля в плоском виде (a.b[0].c=…). fields — маски через "
        "запятую (*.right.*, current_lane.*); every=N — каждый N-й; limit/offset — страницы.",
        _read,
    ),
    "bag_grep": (
        {"bag": _S, "topic": _S, "where": _S, "t0": _S, "t1": _S, "fields": _S, "limit": _S},
        ["bag", "topic", "where"],
        "Кадры по условию: f('поле') — значение, d('поле') — изменение с прошлого кадра, abs/min/max, "
        "сравнения: abs(d('current_lane.right.line.a0'))>1. fields — что показать в совпадениях.",
        _grep,
    ),
    "bag_agg": (
        {"bag": _S, "topic": _S, "expr": _S, "by": _S, "bucket_s": _S, "where": _S, "t0": _S, "t1": _S, "limit": _S},
        ["bag", "topic", "expr"],
        "Посчитать по кадрам: expr — число или условие (f('поле'), d('поле'), abs/min/max; условие = 1/0) → "
        "n/sum/min/max/mean, по группам: by=<поле> (значение поля) или bucket_s=<сек> (окна времени); where — "
        "фильтр кадров. Пример: сбросы по ряду — expr=\"abs(d('pose.x'))>5\", by='lane_id' (sum = число сбросов). "
        "Вместо python по бэгу.",
        _agg,
    ),
    "bag_stats": (
        {"bag": _S, "topic": _S, "fields": _S, "t0": _S, "t1": _S, "band": _S, "period": _S, "nominal_ms": _S},
        ["bag", "topic"],
        "Сводка по полям в окне: min/max/mean, наибольший скачок и когда, дыры во времени — "
        "быстро понять, где смотреть. band=«0.2-3» (Гц) — ещё спектр каждого поля: доминирующая "
        "частота в полосе, амплитуда, доля мощности в полосе (колебания руля/рыскания; окно — "
        "не меньше двух периодов нижней частоты). period=«timestamp_us» — распределение интервалов между "
        "сообщениями по этому полю времени ADCU (не времени записи бэга): p1/p5/p50/p95/p99/max, "
        "гистограмма относительно номинала (nominal_ms, иначе медиана), пропуски и пачки в минуту — "
        "сравнивать такт нод между сборками.",
        _stats,
    ),
    "bag_plot": (
        {
            "bags": _S,
            "topic": _S,
            "fields": _S,
            "kind": _S,
            "t0": _S,
            "t1": _S,
            "nominal_ms": _S,
            "title": _S,
        },
        ["bags", "topic", "fields"],
        "График по одному или нескольким бэгам (подряд на одной оси времени, каждый своим цветом) → PNG и цифры. "
        "kind=period (по умолчанию) — интервалы между сообщениями по каждому полю времени ADCU во времени + "
        "гистограмма (гладкость такта, сравнить два источника времени: fields=«timestamp,mono_ts_us»); "
        "kind=diff — расхождение двух полей времени (второе − первое, мс, от начала бэга): дрейф и скачки одних "
        "часов относительно других; kind=series — значения полей во времени. Топик сначала bag_fetch по каждому "
        'бэгу. Картинку в ответ чата — блоком действий {"attach": "<путь из ответа>"}.',
        _plot,
    ),
    "bag_export": (
        {"bags": _S, "topics": _S, "fields": _S, "format": _S, "t0": _S, "t1": _S},
        ["bags", "topics", "fields", "format"],
        "Выгрузка полей бэгов файлом для человека: format=csv — CSV для PlotJuggler (колонка time — секунды epoch "
        "записи, «<топик>/<поле>», строка = сообщение), format=rrd — запись Rerun 0.35 (таймлайн record, ряд на "
        "поле). К полям времени ADCU (…_us/_ms, timestamp) — ещё «<поле>/interval_ms». fields — маски полей "
        "(обязательно: весь топик — десятки МБ). Топики сначала bag_fetch по каждому бэгу. Файл в ответ чата — "
        'блоком действий {"attach": "<путь из ответа>"}.',
        _export,
    ),
    "bag_da_windows": (
        {"bag": _S, "v_min": _S, "v_max": _S, "kappa_max": _S, "min_s": _S},
        ["bag"],
        "Окна, где DA рулит (da_status 12 + lat_active) на прямой/пологой при v_min–v_max км/ч "
        "(деф. 45–65), не короче min_s (деф. 15 с) — сопоставимые участки для сравнения заездов.",
        _da_windows,
    ),
    "bag_steer_metrics": (
        {"bag": _S, "t0": _S, "t1": _S},
        ["bag", "t0", "t1"],
        "Качание руля DA в окне одной метрикой: rms в полосе 0.35–0.7 Гц и частота команды, "
        "факт. руля, рыскания и a0; передаточные a0→команда, команда→факт. руль, "
        "команда→рыскание (|H|, фаза: + = выход опережает; по взаимному спектру, НЕ по "
        "корреляции — та путает знак со сдвигом на полпериода); возраст кадра камеры. "
        "Знаки: a0 — центр полосы относительно машины, + влево; команда + влево.",
        _steer,
    ),
    "bag_smoke": (
        {"bag": _S},
        ["bag"],
        "Первый разбор заезда одной таблицей: сборка (паспорт), сколько DA рулил и сколько раз выходил из "
        "активного, скорость, дыры записи, телеметрия (LinuxStats/PerfStats/NodeHealth), ноды не в норме. "
        "Только наблюдения с цифрами. На «что по заезду / скинь саммари по бэгам» — сначала это.",
        _smoke,
    ),
    "bag_ab": (
        {"bag_a": _S, "bag_b": _S, "target": _S, "v_min": _S, "v_max": _S},
        ["bag_a", "bag_b"],
        "A/B двух заездов одним вызовом: разница сборок (пакеты, ноды, конфиги — по git_info на момент записи), "
        "окна активного DA на прямой при сопоставимой скорости и метрика качания бок о бок. target — пакет, "
        "чей регресс проверяем: если сборки отличаются ещё чем-то — предупреждение. На «есть регресс или нет "
        "между A и B» — это, затем bag_replay для подтверждения.",
        _ab,
    ),
    "bag_replay": (
        {"stand": _S, "bag": _S, "t0": _S, "t1": _S, "params": _S, "env": _S},
        [],
        "Replay окна бэга через реальные ноды navigation на x86 (разомкнуто: движение машины из "
        "записи) и сравнение команды с записью. Без stand — список собранных стендов с версией "
        "navigation. params — параметры нод на прогон: «Control.yaw_rate_damp_s=0.1»; env — для "
        "инструментированных стендов: «ADAS54813_PP_LATENCY_COMP=0». Прогон — минуты; новый стенд "
        "под другую версию navigation сам не собирает.",
        _replay,
    ),
    "replay_stand": (
        {"pins": _S, "bag": _S, "build": _S},
        [],
        "Стенд replay под версию проверяемого модуля. Без pins — список стендов. pins через запятую: "
        "«local_map_builder@bag» — версия из сборки бэга (нужен bag; это стенд A — «как было на машине»), "
        "«local_map_builder@mr-150» — пакет, опубликованный пайплайном MR (стенд B — с фиксом), "
        "«pkg/ver@channel» — точная; «replay@!71» / «replay@<ветка>» — версия самого replay (по умолчанию master); «lock@adcu!2830» — версии всех пакетов из conan.lock этого MR на его head "
        "(сборка ADCU целиком — например переезд на новый appware); «lock@adcu» — то же с головы master: "
        "стенд A для проверки MR adcu на регресс. build=1 без pins — стенд на пинах replay. Готов — id стенда; нет — "
        "запускает сборку в фоне (5–20 мин), повтори тот же вызов.",
        _r_stand,
    ),
    "replay_run": (
        {"stand": _S, "bag": _S, "t0": _S, "t1": _S, "live": _S, "lead_s": _S, "rrd": _S, "calib": _S, "set_speed": _S},
        ["stand", "bag", "t0", "t1"],
        "Воспроизвести окно бэга на стенде. Разомкнуто: входы из записи; live — какие ноды работают "
        "вживую (любой флаг ноды в node_run_config стенда: lmb, localization, tsr, tlr, sea, ldw, ta, blis, rcta, ahb, "
        "parking…), их выход — от версии стенда, остальное — записанные топики. Без live — "
        "всё из записи (так видно, что было на машине). Старт за lead_s (деф. 15) до t0, DA включается "
        "командой IVI. → id прогона, что опубликовали ноды; колонки читать replay_stats/replay_read. "
        "Колонки: lmb/probe/{host,j3}_{left,right}_y_at_{10..100} (граница полосы LMB/сырого J3 на "
        "дистанции, м), *_range_m (докуда линия), ACCPlannerState/cipv_id, DaDebug/{da_status,lat_active,"
        "cipv_exists,cipv_distance_m}, navigation/ChassisCommand/*, lmb/LocalMap/*. rrd=1 — ещё запись rerun "
        "для человека (кадр J3 с наложенными линиями J3/LMB, объекты, траектория): качает видео окна; calib — машина для калибровки камеры (PT-1015), иначе PT-1011 — "
        "проекция линий на кадр может съехать. set_speed — целевая скорость DA: по умолчанию как на машине "
        "(записанный ACCPlannerState), число км/ч или off.",
        _r_run,
    ),
    "replay_tap": (
        {"stand": _S, "bag": _S, "t0": _S, "t1": _S, "topics": _S, "fields": _S, "live": _S, "lead_s": _S, "calib": _S},
        ["stand", "bag", "t0", "t1", "topics"],
        "Окно бэга на стенде с перехватом сообщений целиком (pyreplay tap) — когда пробы CSV replay_run мало: "
        "валидность и статусы сторон полосы, дуга (start_x, length, коэффициенты), объекты, отладка функций. "
        "topics — через запятую из: LocalMap, VisionLaneMarkList, FusedObjectList/acc, ACCPlannerState, odom, "
        "fused_odom, localization, ldw, tsr, tlr, sea, ta, blis, rcta, ahb. fields — пути полей «Топик.путь» через "
        "запятую (LocalMap.host_lane.left.valid, LocalMap.host_lane.left.line.length; [i] — элемент повторяемого, "
        "без [i] — их число; «линия@20» — y полинома PolyLine на 20 м, пусто за её концом). Без fields или "
        "«Топик.ветка.*» — список путей. live — как в replay_run (lmb, …). → id прогона: строка CSV = одно "
        "сообщение, дальше replay_read/replay_stats/replay_diff с масками, формулами и over. Первый вызов на стенде "
        "собирает биндинги (2–3 мин) — повтори. DA через tap не включается: ACCPlannerState — с выключенным DA.",
        _r_tap,
    ),
    "replay_read": (
        {"run": _S, "columns": _S, "t0": _S, "t1": _S, "every": _S, "limit": _S},
        ["run", "columns"],
        "Значения колонок прогона во времени (UTC бэга). columns — маски через запятую "
        "(host_left_range_m, lmb/probe/j3_*_y_at_60, cipv_id) и/или формулы «имя=выражение» над колонками "
        "(имя колонки — последний сегмент пути, неоднозначно — хвост пути через __; числа, + - * / **, abs/min/max): "
        "bend=host_left_y_at_20-host_left_y_at_10. Значения формулы — из одного кадра (то же время): чего в кадре нет, "
        "то пусто, а не прошлое; колонки разных топиков — с допуском «имя~0.2=…» (с). Формулы работают во всех "
        "replay_* с columns.",
        _r_read,
    ),
    "replay_stats": (
        {"run": _S, "columns": _S, "t0": _S, "t1": _S, "over": _S},
        ["run", "columns"],
        "Сводка колонок прогона в окне: медиана [min…max]; для id/статусов — значения и моменты смены. "
        "columns — маски и формулы (как в replay_read). over — порог |x| (критерий тикета): сколько кадров его "
        "превышают, худший и когда, интервалы превышения.",
        _r_stats,
    ),
    "replay_diff": (
        {"run_a": _S, "run_b": _S, "columns": _S, "t0": _S, "t1": _S},
        ["run_a", "run_b", "columns"],
        "Покадрово два прогона на общей сетке 50 мс: непрерывные колонки — corr, rms и max |B−A| и где; "
        "статусы и id — доля совпавших кадров и первое расхождение. Для регресса: одинаковые входы, разный "
        "софт — совпадение должно быть полным, отличие показывает, где поведение разошлось.",
        _r_diff,
    ),
    "replay_fix_check": (
        {"mr": _S, "bag": _S, "t0": _S, "t1": _S, "with": _S, "live": _S, "columns": _S, "rrd": _S, "over": _S},
        ["mr", "bag", "t0", "t1"],
        "Проверить фикс MR модуля по бэгу одним вызовом: A — сборка ADCU с master, B — то же + пакет из "
        "пайплайна этого MR (и with — зависимости фикса через запятую, «adas-spec@mr-129»). Окно t0..t1 — "
        "момент проблемы из тикета. Стенды не готовы — ответ «повтори через несколько минут»; готовы — "
        "A/B в фоне, итог replay_ab_status. columns + over — критерий тикета (колонка или формула, как в "
        "replay_read, и порог |x|): итог "
        "скажет, сколько превышений в записи, A и B и стало ли в B меньше. Порядок и разбор ответа — рунбук "
        "config/runbooks/usecases/fix_check.md.",
        _r_fix_check,
    ),
    "replay_prune": (
        {"days": _S, "dry": _S},
        [],
        "Удалить прогоны replay старше days (деф. 7) и стенды, которыми "
        "столько не пользовались; dry=1 — только показать, что и сколько места.",
        _r_prune,
    ),
    "replay_ab_status": (
        {"job": _S},
        ["job"],
        "Итог A/B, запущенного replay_ab (id задания): таблица и гейт — " "или «идёт», сколько прогонов окна готово.",
        _r_ab_status,
    ),
    "replay_ab": (
        {
            "bag": _S,
            "t0": _S,
            "t1": _S,
            "a": _S,
            "b": _S,
            "live": _S,
            "columns": _S,
            "lead_s": _S,
            "rrd": _S,
            "calib": _S,
            "wait": _S,
            "over": _S,
        },
        ["bag", "t0", "t1", "a", "b", "live"],
        "Проверка фикса по бэгу одним вызовом: три прогона окна — запись (стенд a, всё из бэга), A (стенд "
        "a, модуль live), B (стенд b, модуль live) — и таблица «запись | A | B» по колонкам в окне t0..t1. "
        "Гейт: A должен повторять запись (баг воспроизведён); не повторяет — вывод по B не делать. "
        "a — стенд с версией модуля из бэга (replay_stand pins=<pkg>@bag), b — с фиксом (<pkg>@mr-N). "
        "columns — по умолчанию для live=lmb: дальность и пробы полосы LMB, cipv_id, дистанция до цели. "
        "columns — маски и формулы (как в replay_read). over — порог |x| для columns (критерий тикета): сколько кадров превышают его в записи / A / B и "
        "стало ли меньше в B. rrd=1 — для A и B ещё rrd (rerun) и CSV для ручной проверки глазами — пути в ответе. Идёт в фоне "
        "(минуты на окно): ответ — id задания, итог — replay_ab_status; wait=1 — ждать итога в этом вызове.",
        _r_ab,
    ),
}


if __name__ == "__main__":
    serve(TOOLS, "orc-bags")
