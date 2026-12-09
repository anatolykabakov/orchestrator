"""Чтение скачанных бэгов: proto по топику, плоские поля, read / grep / stats по окну.

Нужны `player_api_py` и `adas_spec` (ставятся в образ). Сообщение раскладывается в плоские поля
`current_lane.right.line.a0` (повторяющиеся — с индексом `objects[3].x`); выбор полей — маски
со звёздочкой (`host_line[*].confi`, `*.const_coeff`). Условие grep — маленькое выражение над полями: `f('a.b')` — значение,
`d('a.b')` — изменение с прошлого кадра, `abs/min/max`, сравнения и арифметика. Выражение
разбирается по AST — только эти конструкции, никаких атрибутов/импортов/вызовов кода.
"""

from __future__ import annotations

from orchestrator import paths
import ast
import re
import importlib
import json
import os
import pkgutil
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from orchestrator.core.services.bags import BagError, dir_topic, fmt_ms, parse_time, topic_dir

_OVERRIDES = Path(paths.ROOT) / "config" / "bags" / "topics.json"


# --- proto по топику --------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _messages() -> dict[str, list]:
    """Все сообщения adas_spec: имя → [классы] (вложенные — тоже, по полному имени и короткому)."""
    import adas_spec

    out: dict[str, list] = {}
    for mod in pkgutil.walk_packages(adas_spec.__path__, "adas_spec."):
        if not mod.name.endswith("_pb2"):
            continue
        try:
            m = importlib.import_module(mod.name)
        except Exception:  # noqa: BLE001 — битый/лишний модуль не мешает остальным
            continue
        for name in dir(m):
            cls = getattr(m, name)
            if hasattr(cls, "DESCRIPTOR") and hasattr(cls, "FromString"):
                out.setdefault(name, []).append(cls)
                out.setdefault(cls.DESCRIPTOR.full_name, []).append(cls)
    return out


def _overrides() -> dict[str, str]:
    try:
        return json.loads(_OVERRIDES.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


@lru_cache(maxsize=8)
def _bag_pool(params_path: str, mtime: float):
    """Классы сообщений из самого бэга: params.json несёт FileDescriptorProto своей версии
    adas-spec (descriptor_blobs) и тип каждого топика (config.topicsConfig.<topic>.type)."""
    import base64

    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    d = json.loads(Path(params_path).read_text())
    pool = descriptor_pool.DescriptorPool()
    pending = []
    for blob in (d.get("descriptor_blobs") or {}).values():
        fdp = descriptor_pb2.FileDescriptorProto()
        fdp.ParseFromString(base64.b64decode(blob))
        pending.append(fdp)
    for _ in range(len(pending) + 1):  # зависимости — в любом порядке: добавляем, пока добавляется
        rest = []
        for fdp in pending:
            try:
                pool.Add(fdp)
            except Exception:  # noqa: BLE001 — зависимость ещё не в пуле
                rest.append(fdp)
        if not rest or len(rest) == len(pending):
            break
        pending = rest
    by_name: dict[str, list] = {}

    def walk(msgs):
        for m in msgs:
            by_name.setdefault(m.name, []).append(m)
            by_name.setdefault(m.full_name, []).append(m)
            walk(m.nested_types)

    for fdp in [
        descriptor_pb2.FileDescriptorProto.FromString(base64.b64decode(b))
        for b in (d.get("descriptor_blobs") or {}).values()
    ]:
        try:
            walk(pool.FindFileByName(fdp.name).message_types_by_name.values())
        except KeyError:
            continue
    types = {t: (c or {}).get("type", "") for t, c in ((d.get("config") or {}).get("topicsConfig") or {}).items()}
    return by_name, types, message_factory


def mqtt_message_name(topic: str) -> str:
    """MQTT-топик машины → сообщение adas-spec vehicle_api.proto: vehicle/<VIN>/assist/adaptiveHighBeam/operationState →
    VehicleAssistAdaptiveHighBeamOperationState (24.11: в params.json у части топиков тип не записан)."""
    parts = [p for p in topic.split("/")[2:] if p]
    return "Vehicle" + "".join(p[:1].upper() + p[1:] for p in parts)


def _from_bag(root: str, bag: str, topic: str):
    pp = Path(root) / bag / "params.json"
    if not pp.is_file():
        return None
    try:
        by_name, types, mf = _bag_pool(str(pp), pp.stat().st_mtime)
    except Exception:  # noqa: BLE001 — нет/битые дескрипторы — к adas_spec
        return None
    t = dir_topic(topic_dir(topic))
    tname = types.get(t) or types.get(topic) or ""
    if not tname and t.startswith("vehicle/"):  # MQTT: тип часто записан под маской VIN — vehicle/#/… (24.11)
        parts = t.split("/")
        tname = next(
            (
                types.get("/".join([parts[0], w] + parts[2:]))
                for w in ("#", "*", "+")
                if types.get("/".join([parts[0], w] + parts[2:]))
            ),
            "",
        )
    if not tname and t.startswith("vehicle/"):  # тип не записан (None) — имя из пути: vehicle_api.proto
        tname = mqtt_message_name(t)
    if tname in ("string", "std::string", "text"):  # текстовый топик (DADebugMessages)
        return TextMessage
    ov = next((v for k, v in _overrides().items() if t.endswith(k)), None)
    if ov and by_name.get(ov):  # имя типа в params не совпадает с proto (DaDebug → DaDebugSnapshot)
        tname = ov
    descs = {d.full_name: d for d in by_name.get(tname, [])}
    if len(descs) != 1:  # типа нет в дескрипторах бэга: тот же тип в adas_spec, потом обёртки protobuf
        return _by_type_name(tname)
    desc = next(iter(descs.values()))
    wider = _wider_installed(desc)
    if wider is not None:
        return wider
    get = getattr(mf, "GetMessageClass", None)
    return get(desc) if get else mf.MessageFactory(desc.file.pool).GetPrototype(desc)


def _compat(bag_d, inst_d, seen: set) -> tuple[bool, bool]:
    """Тип установленного adas_spec совместим с типом из бэга (каждое поле бэга — тот же номер, имя и тип; вложенные
    — так же) → (совместим, шире: есть поля, которых в бэге нет)."""
    if bag_d.full_name in seen:
        return True, False
    seen.add(bag_d.full_name)
    wider = len(inst_d.fields) > len(bag_d.fields)
    for f in bag_d.fields:
        g = inst_d.fields_by_number.get(f.number)
        if g is None or g.name != f.name or g.type != f.type:
            return False, False
        if f.message_type is not None:
            if g.message_type is None or g.message_type.full_name != f.message_type.full_name:
                return False, False
            ok, w = _compat(f.message_type, g.message_type, seen)
            if not ok:
                return False, False
            wider = wider or w
    return True, wider


def _wider_installed(desc):
    """04.12: прошивка пишет новые поля (mono_ts_us в Imu/шасси — adas-spec 1.28.0), а params.json бэга несёт схему
    1.24.2 — поле читалось как неизвестное и в плоских полях не появлялось. Установленный adas_spec знает тот же тип
    шире и совместимо — читаем им; несовместим или не шире — схемой бэга, как раньше."""
    try:
        uniq = {c.DESCRIPTOR.full_name: c for c in _messages().get(desc.full_name, [])}
    except Exception:  # noqa: BLE001 — adas_spec нет/битый — схема бэга
        return None
    cls = uniq.get(desc.full_name)
    if cls is None:
        return None
    ok, wider = _compat(desc, cls.DESCRIPTOR, set())
    return cls if ok and wider else None


class TextMessage:
    """Топик с типом string: payload — текст, отдаём полем `text`."""

    def __init__(self, text: str):
        self.text = text

    @classmethod
    def FromString(cls, data: bytes):  # noqa: N802 — интерфейс protobuf-класса
        return cls(data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data))


def _by_type_name(tname: str):
    if not tname:
        return None
    uniq = {c.DESCRIPTOR.full_name: c for c in _messages().get(tname, [])}
    if len(uniq) == 1:
        return next(iter(uniq.values()))
    from google.protobuf import wrappers_pb2

    return getattr(wrappers_pb2, tname, None)  # FloatValue, DoubleValue, Int64Value…


def proto_for(topic: str, root: str | None = None, bag: str | None = None):
    """Класс сообщения для топика: из самого бэга (params.json — типы и дескрипторы его версии) →
    переопределение (config/bags/topics.json) → последний сегмент имени среди adas_spec."""
    if root and bag:
        cls = _from_bag(root, bag, topic)
        if cls is not None:
            return cls
    t = dir_topic(topic_dir(topic))
    msgs = _messages()
    ov = _overrides()
    want = next((v for k, v in ov.items() if t.endswith(k)), None) or (
        mqtt_message_name(t) if t.startswith("vehicle/") else t.rsplit("/", 1)[-1]
    )
    cands = msgs.get(want) or []
    uniq = {c.DESCRIPTOR.full_name: c for c in cands}
    if len(uniq) == 1:
        return next(iter(uniq.values()))
    if not uniq:
        raise BagError(f"не знаю proto для {t}: добавь в config/bags/topics.json «суффикс топика: Message»")
    raise BagError(f"неоднозначно для {t}: {sorted(uniq)} — уточни в config/bags/topics.json")


# --- плоские поля -----------------------------------------------------------------------------
def _repeated(fd) -> bool:
    """protobuf ≥ 7 убрал FieldDescriptor.label — есть is_repeated; старые версии — через label."""
    rep = getattr(fd, "is_repeated", None)
    return bool(rep) if rep is not None else fd.label == fd.LABEL_REPEATED


# Предел элементов повторяющегося поля. Был 64 — у atom_app в LinuxStats >64 потоков, потоки navigation
# и пула AW оказывались за границей. Объём вывода режут маска fields и FRAME_CAP, не этот предел.
MAX_REP = 4096


def flatten(msg, prefix: str = "", out: dict | None = None, max_rep: int = MAX_REP) -> dict[str, Any]:
    out = {} if out is None else out
    if isinstance(msg, TextMessage):
        out[f"{prefix}text"] = msg.text
        return out
    for fd, val in msg.ListFields():
        key = f"{prefix}{fd.name}"
        if fd.message_type and fd.message_type.GetOptions().map_entry:  # map<k, v> → key[k]
            vfd = fd.message_type.fields_by_name["value"]
            out[f"{key}.len"] = len(val)
            for k in sorted(val, key=str)[:max_rep]:
                if vfd.message_type:
                    flatten(val[k], f"{key}[{k}].", out, max_rep)
                else:
                    out[f"{key}[{k}]"] = _scalar(vfd, val[k])
        elif _repeated(fd):
            out[f"{key}.len"] = len(val)
            for i, v in enumerate(list(val)[:max_rep]):
                if fd.message_type:
                    flatten(v, f"{key}[{i}].", out, max_rep)
                else:
                    out[f"{key}[{i}]"] = _scalar(fd, v)
        elif fd.message_type:
            flatten(val, key + ".", out, max_rep)
        else:
            out[key] = _scalar(fd, val)
    return out


def _scalar(fd, v):
    if fd.enum_type is not None:
        ev = fd.enum_type.values_by_number.get(v)
        return ev.name if ev else v
    if isinstance(v, float):
        return round(v, 4)
    if isinstance(v, bytes):
        return f"<{len(v)} bytes>"
    return v


def _mask_re(masks: list[str]):
    """Маска поля: `*` — любая подстрока, остальное буквально (`host_line[*].confi`)."""
    return re.compile("|".join("^" + re.escape(m).replace(r"\*", ".*") + "$" for m in masks))


def _select(flat: dict, masks: list[str] | None) -> dict:
    """Поля по маскам; маска без индексов («host_line.confi») подходит ко всем элементам массива."""
    if not masks:
        return flat
    rx = _mask_re(masks)
    return {k: v for k, v in flat.items() if rx.match(k) or rx.match(re.sub(r"\[\d+\]", "", k))}


# --- безопасное условие ----------------------------------------------------------------------
_ALLOWED = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Call,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.Tuple,
    ast.List,
)
_FUNCS = {"f", "d", "abs", "min", "max", "len"}


def safe_compile(tree, allowed: tuple, funcs: set, on_name, bad_node, bad_call, label: str = "<expr>"):
    """Белый список узлов AST → код для eval с пустыми builtins. Общее у условий бэгов (compile_where) и формул
    replay (replay/tool._compile): узлы — allowed, вызовы — только funcs, прочие имена — on_name(id) (может
    бросить). Целые константы — во float: 9**9**9 целыми считалось бы часами (однопоточный MCP), float —
    сразу OverflowError (ревью 26.11)."""
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise BagError(bad_node(type(node).__name__))
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in funcs):
            raise BagError(bad_call)
        if isinstance(node, ast.Constant) and type(node.value) is int:
            node.value = float(node.value)
        if isinstance(node, ast.Name) and node.id not in funcs:
            on_name(node.id)
    return compile(tree, label, "eval")


def compile_where(expr: str):
    def name(i):
        if i not in ("True", "False", "None"):
            raise BagError(f"неизвестное имя {i}: поля — через f('путь.к.полю')")

    return safe_compile(
        ast.parse(expr, mode="eval"),
        _ALLOWED,
        _FUNCS,
        name,
        lambda t: f"в условии нельзя: {t}",
        "в условии можно звать только f, d, abs, min, max, len",
        "<where>",
    )


# --- чтение окна ------------------------------------------------------------------------------
_BAGS: dict = {}


def _raise_nofile() -> None:
    """BinaryBag держит открытыми файлы сегментов; на разборе целого бэга (метрики, A/B) мягкий лимит 1024
    кончался — «Too many open files». Поднимаем до жёсткого."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < hard:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except (ImportError, ValueError, OSError):
        pass


def _bag(root: str, bag: str):
    """Один BinaryBag на (бэг, поток): новый на каждый frames() копил открытые файлы. Перекачали meta
    (mtime params.json сменился) — открываем заново."""
    import threading

    import player_api_py as p

    p.disable_logging()
    params = Path(root) / bag / "params.json"
    if not params.is_file():
        raise BagError(f"{bag} не скачан: сначала bag_fetch")
    _raise_nofile()
    key = (str(root), bag, threading.get_ident())
    # докачали топик или сегменты (bag_fetch) — меняется mtime каталога бэга или каталога топика: открываем заново
    d = Path(root) / bag
    stamp = (d.stat().st_mtime, max((c.stat().st_mtime for c in d.iterdir() if c.is_dir()), default=0.0))
    hit = _BAGS.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        b = p.BinaryBag(bag, str(Path(root)) + "/")
    except RuntimeError as e:
        if "not convertible to string" not in str(e):
            raise
        b = p.BinaryBag(bag, _shadow(Path(root), bag) + "/")
    _BAGS[key] = (stamp, b)
    return b


def _shadow(root: Path, bag: str) -> str:
    """Рекордер с 13.11 (ветка «live capture health») пишет в config.variables списки адресов
    (ZMQ_ADCU_HOST: [..5554, ..6554, ..]), а player_api 2.1.11 ждёт строку — «Type is not convertible to string».
    Для чтения кадров переменные рекордера не нужны: теневой каталог — ссылки на сегменты бэга + params.json,
    где списки заменены первым элементом. Бэг в хранилище не трогаем. → корень для BinaryBag."""
    import json
    import shutil

    import os

    src = root / bag
    # 24.11: каталог свой у процесса — общий .shadow/<бэг> пересоздавался под читающим соседом (параллельные
    # прогоны одного бэга: «Failed to open file …/.shadow/…», «Table directory does not exist»)
    base = root / ".shadow"
    sroot = base / str(os.getpid())
    if base.is_dir():
        for old in base.iterdir():
            if old.name.isdigit() and old.name != str(os.getpid()) and not Path(f"/proc/{old.name}").exists():
                shutil.rmtree(old, ignore_errors=True)
    d = sroot / bag
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    for c in src.iterdir():
        if c.name != "params.json":
            (d / c.name).symlink_to(c.resolve())
    params = json.loads((src / "params.json").read_text())
    var = (params.get("config") or {}).get("variables") or {}
    for k, v in list(var.items()):
        if isinstance(v, list):
            var[k] = str(v[0]) if v else ""
        elif not isinstance(v, str):
            var[k] = json.dumps(v) if isinstance(v, (dict, bool)) or v is None else str(v)
    (d / "params.json").write_text(json.dumps(params))
    return str(sroot)


def frames(root: str, bag: str, topic: str, t0: str | None = None, t1: str | None = None) -> Iterator[tuple[int, dict]]:
    """(epoch-мс, плоские поля) по кадрам топика в окне."""
    from orchestrator.core.services.bags import BagStore

    b = _bag(root, bag)
    name = next((t for t in b.get_topics() if topic_dir(t) == topic_dir(topic)), None)
    if not name:
        raise BagError(f"топика {topic} нет в скачанном {bag} — bag_fetch его")
    from orchestrator.core.services.bags.raw import decode as raw_decode, layout_for

    raw = layout_for(name)  # сырая C++-структура (DaDebug) — раскладка по длине кадра
    try:
        cls = proto_for(name, root, bag)
    except BagError:
        cls = None if raw else guess_type(b, name, root, bag)
        if cls is None and not raw:
            raise
    start = BagStore(root).start_ms(bag)
    lo = parse_time(t0, bag, start) if t0 else None
    hi = parse_time(t1, bag, start) if t1 else None
    ts = [int(x) for x in b.topic_timestamps(name)]
    sel = [x for x in ts if (lo is None or x // 1_000_000 >= lo) and (hi is None or x // 1_000_000 <= hi)]
    if ts and not sel:  # 22.11 (ревью сессий ADAS-55322): «кадров в окне нет» без причины — модель перебирала t0/t1
        raise BagError(
            f"0 кадров в [{fmt_ms(lo) if lo else 'начало'} – {fmt_ms(hi) if hi else 'конец'}] UTC; у топика "
            f"{len(ts)} кадров, {fmt_ms(ts[0] // 1_000_000)}–{fmt_ms(ts[-1] // 1_000_000)} UTC"
        )
    for _read_ts, pub_ts, data in b.single_type_generator_by_ts(name, sel):
        ms = int(pub_ts.total_seconds() * 1000) if hasattr(pub_ts, "total_seconds") else int(pub_ts) // 1_000_000
        flat = raw_decode(raw, bytes(data)) if raw else None
        if flat is not None:
            yield ms, flat
            continue
        if cls is None:
            yield ms, {"_error": f"сырой кадр {len(data)} байт — раскладки такой длины нет (core/services/bags/raw.py)"}
            continue
        try:
            yield ms, flatten(cls.FromString(data))
        except Exception as e:  # noqa: BLE001 — битая запись не роняет окно
            yield ms, {"_error": str(e)[:80]}


_GUESSED: dict[tuple[str, str], Any] = {}


def _candidates(root: str, bag: str) -> list:
    """Классы сообщений, которыми может быть топик: дескрипторы самого бэга (его версия adas-spec) + adas_spec."""
    out, seen = [], set()
    pp = Path(root) / bag / "params.json"
    if pp.is_file():
        try:
            by_name, _types, mf = _bag_pool(str(pp), pp.stat().st_mtime)
            get = getattr(mf, "GetMessageClass", None)
            for descs in by_name.values():
                for d in descs:
                    if d.full_name not in seen:
                        seen.add(d.full_name)
                        out.append(get(d) if get else mf.MessageFactory(d.file.pool).GetPrototype(d))
        except Exception:  # noqa: BLE001
            pass
    for cls_list in _messages().values():
        for c in cls_list:
            if c.DESCRIPTOR.full_name not in seen:
                seen.add(c.DESCRIPTOR.full_name)
                out.append(c)
    return out


def _fit(cls, samples: list[bytes]) -> int:
    """Сколько полей заполнено во всех образцах, если каждый разобрался этим типом без неизвестных полей
    (на любом уровне вложенности); -1 — не подходит."""
    total = 0
    for data in samples:
        try:
            m = cls.FromString(data)
        except Exception:  # noqa: BLE001
            return -1
        if _has_unknown(m):
            return -1
        total += len(flatten(m, max_rep=4))
    return total


def _has_unknown(m) -> bool:
    try:
        if m.UnknownFields():
            return True
    except Exception:  # noqa: BLE001 — upb: UnknownFields недоступен — по ByteSize
        pass
    for fd, v in m.ListFields():
        if fd.message_type is None:
            continue
        for sub in v if _repeated(fd) else [v]:
            if hasattr(sub, "ListFields") and _has_unknown(sub):
                return True
    return False


def guess_type(b, name: str, root: str, bag: str):
    """Тип топика не записан в бэге (UnknownBlobData) и не задан в config/bags/topics.json: перебор типов из
    дескрипторов бэга и adas_spec по образцам кадров. Берём единственного лидера по числу заполненных полей,
    без неизвестных полей и с точной длиной. Ничья или нет подходящих — None (20.11: FusedOdometry = EgoPoseFused
    угадывался бы так без ручного маппинга)."""
    key = (bag, topic_dir(name))
    if key in _GUESSED:
        return _GUESSED[key]
    ts = [int(x) for x in b.topic_timestamps(name)]
    if not ts:
        return None
    pick = ts[:: max(1, len(ts) // 20)][:20]
    samples = [bytes(d) for _r, _p, d in b.single_type_generator_by_ts(name, pick) if d]
    samples = [x for x in samples if x][:20]
    if not samples:
        return None
    scored = sorted(((_fit(c, samples), c) for c in _candidates(root, bag)), key=lambda x: -x[0])
    # тип, названный как топик (…/ChassisPacket → ChassisPacket), — если он вообще подходит: структурно
    # совместимое вложенное сообщение (DBC_CH_TimeCnt) иначе может набрать больше полей
    leaf = name.rstrip("/").rsplit("/", 1)[-1].lower()  # имя топика, не каталог (topic_dir — с «__»)
    named = [(f, c) for f, c in scored if f > 0 and c.DESCRIPTOR.name.lower() == leaf]
    if named:
        cls = named[0][1]
    else:
        best = scored[0] if scored else (-1, None)
        second = scored[1][0] if len(scored) > 1 else -1
        cls = best[1] if best[0] > 0 and best[0] > second else None
    _GUESSED[key] = cls
    return cls


FRAME_CAP = 6000  # символов на кадр в bag_read


def _shape(flat: dict) -> str:
    """Структура полей без индексов — чтобы выбрать маску fields: `nodes[*].name` (31) …"""
    from collections import Counter

    c = Counter(re.sub(r"\[[^\]]*\]", "[*]", k) for k in flat)
    top = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:25]
    return "задай fields=маска; поля: " + ", ".join(f"{k} ({n})" if n > 1 else k for k, n in top)


def _guess_note(bag: str, topic: str) -> list[str]:
    cls = _GUESSED.get((bag, topic_dir(topic)))
    return (
        [f"(тип в бэге не записан — угадан по данным: {cls.DESCRIPTOR.full_name}; проверь по смыслу полей)"]
        if cls
        else []
    )


def read(root, bag, topic, t0=None, t1=None, fields=None, every=1, limit=60, offset=0) -> str:
    out, n = [], 0
    for i, (ms, flat) in enumerate(frames(root, bag, topic, t0, t1)):
        if i % max(1, int(every)):
            continue
        if n < offset:
            n += 1
            continue
        sel = _select(flat, fields)
        line = f"{fmt_ms(ms)}  " + " ".join(f"{k}={v}" for k, v in sel.items())
        if len(line) > FRAME_CAP:  # большой кадр (NodeHealth — сотни КБ): обрезать и подсказать маску
            line = line[:FRAME_CAP] + f" … обрезано ({len(sel)} полей): {_shape(sel)}"
        out.append(line)
        n += 1
        if len(out) >= limit:
            out.append(f"... ещё есть — offset={n}")
            break
    return "\n".join(_guess_note(bag, topic) + out) if out else "кадров в окне нет"


def grep(root, bag, topic, where, t0=None, t1=None, fields=None, limit=60) -> str:
    code = compile_where(where)
    prev: dict = {}
    out, hits = [], 0
    n = bad = noeval = 0
    shape = ""
    for ms, flat in frames(root, bag, topic, t0, t1):
        n += 1
        if "_error" in flat:
            bad += 1
            prev = flat
            continue
        shape = shape or _shape(flat)

        def f(k, _flat=flat):
            return _flat.get(k)

        def d(k, _flat=flat):
            a, b = _flat.get(k), prev.get(k)
            return a - b if isinstance(a, (int, float)) and isinstance(b, (int, float)) else 0

        try:
            ok = eval(code, {"__builtins__": {}}, {"f": f, "d": d, "abs": abs, "min": min, "max": max, "len": len})
        except Exception:  # noqa: BLE001 — нет поля/тип — кадр не подходит
            ok = False
            noeval += 1
        if ok:
            hits += 1
            if len(out) < limit:
                sel = _select(flat, fields) if fields else {}
                out.append(f"{fmt_ms(ms)}  " + " ".join(f"{k}={v}" for k, v in sel.items()))
        prev = flat
    if hits:
        return f"совпадений: {hits}\n" + "\n".join(out)
    # 22.11 (ревью сессий ADAS-55322): «совпадений нет» и при недекодированных кадрах, и при неверном поле
    why = [f"кадров {n}"]
    if bad:
        why.append(f"не декодировано {bad}")
    if noeval:
        why.append(f"условие не вычислилось на {noeval} (нет поля или не число?); поля кадра: {shape}")
    return "совпадений нет (" + "; ".join(why) + ")"


def agg(root, bag, topic, expr, t0=None, t1=None, by=None, bucket_s=None, where=None, limit=100) -> str:
    """Сводка выражения по кадрам: count/min/max/mean/sum, по группам (значение поля by или окно bucket_s секунд).
    22.11 (ревью сессий ADAS-55322): посчитать «сколько сбросов по каждому R» можно было только python по бэгу —
    shell его отбивает; bag_grep считает одно условие, без групп."""
    code = compile_where(expr)
    cond = compile_where(where) if where else None
    groups: dict = {}
    prev: dict = {}
    t_first = None
    n = skipped = 0
    for ms, flat in frames(root, bag, topic, t0, t1):
        if "_error" in flat:
            skipped += 1
            continue
        t_first = ms if t_first is None else t_first

        def f(k, _flat=flat):
            return _flat.get(k)

        def d(k, _flat=flat, _prev=prev):
            a, b = _flat.get(k), _prev.get(k)
            return a - b if isinstance(a, (int, float)) and isinstance(b, (int, float)) else 0

        env = {"f": f, "d": d, "abs": abs, "min": min, "max": max, "len": len}
        prev = flat
        try:
            if cond is not None and not eval(cond, {"__builtins__": {}}, env):
                continue
            v = eval(code, {"__builtins__": {}}, env)
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
        if isinstance(v, bool):
            v = int(v)
        if not isinstance(v, (int, float)):
            skipped += 1
            continue
        n += 1
        if by:
            key = flat.get(by)
        elif bucket_s:
            k = int((ms - t_first) // (float(bucket_s) * 1000))
            key = fmt_ms(t_first + int(k * float(bucket_s) * 1000))
        else:
            key = "всё окно"
        g = groups.setdefault(key, {"n": 0, "sum": 0.0, "min": v, "max": v})
        g["n"] += 1
        g["sum"] += v
        g["min"], g["max"] = min(g["min"], v), max(g["max"], v)
    if not groups:
        return f"нет значений (кадров с ошибкой или нечисловых: {skipped})"
    rows = sorted(groups.items(), key=lambda kv: str(kv[0]))
    head = f"{expr}" + (f" по {by}" if by else f" окнами {bucket_s} с" if bucket_s else "") + f": кадров {n}"
    head += f", пропущено {skipped}" if skipped else ""
    lines = [head] + [
        f"{k}: n={g['n']} sum={round(g['sum'], 4)} min={g['min']} max={g['max']} mean={round(g['sum'] / g['n'], 4)}"
        for k, g in rows[: int(limit)]
    ]
    if len(rows) > int(limit):
        lines.append(f"… ещё групп {len(rows) - int(limit)}")
    return "\n".join(lines)


def parse_band(band: str) -> tuple[float, float]:
    m = re.fullmatch(r"\s*([\d.]+)\s*[-–:]\s*([\d.]+)\s*", str(band or ""))
    if not m or not 0 <= float(m.group(1)) < float(m.group(2)):
        raise BagError(f"band — полоса в Гц «0.2-3», получено {band!r}")
    return float(m.group(1)), float(m.group(2))


def spectrum(ts_ms: list[int], vals: list[float], lo: float, hi: float) -> str:
    """Доминирующая частота поля в полосе lo..hi Гц. Ряд → равномерная сетка (медианный шаг) →
    минус линейный тренд → окно Ханна → БПФ. Амплитуда — синусоиды (половина размаха)."""
    import numpy as np

    t = (np.asarray(ts_ms, dtype=float) - ts_ms[0]) / 1000.0
    v = np.asarray(vals, dtype=float)
    keep = np.concatenate(([True], np.diff(t) > 0))  # одинаковые метки (пачки) — первая
    t, v = t[keep], v[keep]
    if len(t) < 16:
        return "мало кадров для спектра"
    dt = float(np.median(np.diff(t)))
    dur = t[-1] - t[0]
    if dur < 2.0 / max(lo, 1e-3):
        return f"окно {dur:.1f} с короче двух периодов {lo} Гц — расширь окно"
    grid = np.arange(t[0], t[-1], dt)
    y = np.interp(grid, t, v)
    y = y - np.polyval(np.polyfit(grid, y, 1), grid)
    w = np.hanning(len(y))
    spec = np.fft.rfft(y * w)
    fr = np.fft.rfftfreq(len(y), dt)
    pw = np.abs(spec) ** 2
    inb = (fr >= lo) & (fr <= hi)
    if not inb.any() or pw[1:].sum() == 0:
        return "в полосе нет бинов (окно короткое или ряд постоянный)"
    i = int(np.argmax(np.where(inb, pw, -1)))
    amp = 2 * abs(spec[i]) / w.sum()
    share = pw[inb].sum() / pw[1:].sum()
    return (
        f"пик {fr[i]:.2f} Гц (период {1 / fr[i]:.1f} с), амплитуда {amp:.3g}, "
        f"доля мощности в {lo:g}–{hi:g} Гц {share:.0%}, разрешение {1 / dur:.2f} Гц"
    )


PERIOD_BINS_REL = (0.5, 0.9, 1.1, 1.5, 2.5)  # границы корзин в долях номинала: пачки | норма | пропуски


def _unit_us(vals: list[float], name: str = "") -> float:
    """Единица поля времени → множитель в мкс. По суффиксу имени (_us/_ms/_ns/_s): часы ADCU бывают
    от загрузки (timestamp_us ~1e9), по величине их не отличить от epoch-секунд. Без суффикса —
    по величине epoch."""
    n = name.rsplit(".", 1)[-1].lower()
    for suf, k in (("_ns", 1e-3), ("_us", 1.0), ("_ms", 1e3), ("_sec", 1e6), ("_s", 1e6)):
        if n.endswith(suf):
            return k
    v = max(abs(x) for x in vals)
    return 1e6 if v < 1e11 else 1e3 if v < 1e14 else 1.0 if v < 1e17 else 1e-3


def period_stats(stamps: list[float], nominal_ms: float | None = None, name: str = "") -> str:
    """Интервалы между соседними сообщениями по полю времени ADCU (не времени записи бэга):
    перцентили, гистограмма относительно номинала (медиана, если не задан), пропуски и пачки."""
    import numpy as np

    if len(stamps) < 3:
        return "мало сообщений для распределения"
    us = np.asarray(stamps, dtype=float) * _unit_us(stamps, name)
    d = np.diff(us) / 1000.0  # мс
    back = int((d < 0).sum())
    d = d[d >= 0]
    nom = float(nominal_ms) if nominal_ms else float(np.median(d))
    pct = np.percentile(d, [1, 5, 50, 95, 99])
    edges = [0.0, *(nom * k for k in PERIOD_BINS_REL), float("inf")]
    hist = np.histogram(d, bins=edges)[0]
    names = [f"<{edges[1]:.0f}", *(f"{a:.0f}–{b:.0f}" for a, b in zip(edges[1:-2], edges[2:-1])), f">{edges[-2]:.0f}"]
    share = ", ".join(f"{n} мс {c / len(d):.1%}" for n, c in zip(names, hist))
    dur_min = (us[-1] - us[0]) / 6e7 or 1e-9
    return (
        f"интервалы по полю ({len(d)} шт., номинал {nom:.1f} мс): p1={pct[0]:.2f} p5={pct[1]:.2f} "
        f"p50={pct[2]:.2f} p95={pct[3]:.2f} p99={pct[4]:.2f} max={d.max():.2f} мс, std={d.std():.2f}; "
        f"гистограмма: {share}; пропуски >{1.5 * nom:.0f} мс {(d > 1.5 * nom).sum() / dur_min:.1f}/мин, "
        f"пачки <{0.5 * nom:.0f} мс {(d < 0.5 * nom).sum() / dur_min:.1f}/мин"
        + (f"; назад во времени {back}" if back else "")
    )


def stats(root, bag, topic, fields, t0=None, t1=None, band=None, period=None, nominal_ms=None) -> str:
    agg: dict[str, dict] = {}
    times, prev = [], {}
    rng = parse_band(band) if band else None
    series: dict[str, tuple[list, list]] = {}
    stamps: list[float] = []
    for ms, flat in frames(root, bag, topic, t0, t1):
        times.append(ms)
        if period and isinstance(flat.get(period), (int, float)):
            stamps.append(float(flat[period]))
        for k, v in _select(flat, fields).items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            if rng:
                s_t, s_v = series.setdefault(k, ([], []))
                s_t.append(ms)
                s_v.append(float(v))
            a = agg.setdefault(k, {"n": 0, "min": v, "max": v, "sum": 0.0, "jump": 0.0, "at": ms})
            a["n"] += 1
            a["min"], a["max"], a["sum"] = min(a["min"], v), max(a["max"], v), a["sum"] + v
            if isinstance(prev.get(k), (int, float)) and abs(v - prev[k]) > abs(a["jump"]):
                a["jump"], a["at"] = v - prev[k], ms
        prev = flat
    if not times:
        return "кадров в окне нет"
    gaps = sorted(((b - a, a) for a, b in zip(times, times[1:])), reverse=True)[:3]
    lines = [
        f"кадров {len(times)}, {fmt_ms(times[0])}–{fmt_ms(times[-1])}, макс. дыры: "
        + ", ".join(f"{g} мс @ {fmt_ms(t)}" for g, t in gaps)
    ]
    if period:
        lines.append(f"{period}: " + (period_stats(stamps, nominal_ms, period) if stamps else "поля нет в кадрах"))
    for k, a in sorted(agg.items()):
        lines.append(
            f"{k}: min={a['min']} max={a['max']} mean={round(a['sum'] / a['n'], 4)} "
            f"скачок={round(a['jump'], 4)} @ {fmt_ms(a['at'])}"
            + (f"; спектр: {spectrum(*series[k], *rng)}" if rng and k in series else "")
        )
    return "\n".join(lines[:200])


def env_root() -> str:
    return os.path.expanduser(os.environ.get("ORC_BAGS_ROOT", "~/atom/bags"))


# --- NodeHealth по ноде -----------------------------------------------------------------------
NODE_HEALTH = "/engineering/adcu/debug/ZMQ/node_health/NodeHealth"
_NH = re.compile(
    r"nodes\[(\d+)\]\.(self|(timers|subscriptions|publishers)\[(\d+)\])\.(name|status|"
    r"counters\[(.+)\]|gauges\[(.+)\])$"
)
_KEY_COUNTERS = (
    "timer.fired_total",
    "timer.missed_total",
    "sub.received_total",
    "sub.delivered_total",
    "sub.dropped_total",
    "sub.conflated_total",
    "sub.max_interval_misses_total",
    "sub.lifespan_drops_total",
    "sub.callback_exceptions_total",
    "pub.published_total",
    "pub.failed_total",
    "node.callback_exceptions_total",
)
_KEY_GAUGES = (
    "timer.interval_us",
    "timer.p95_cb_us",
    "timer.window_max_cb_us",
    "timer.max_drift_us",
    "sub.p95_cb_us",
    "sub.window_max_cb_us",
    "sub.max_interval_in_gap",
)


def _nh_frame(flat: dict) -> dict:
    """Кадр NodeHealth → {нода: {"status","reasons", ents: {сущность: {status, counters, gauges}}}}."""
    nodes: dict[str, dict] = {}
    idx_name = {m.group(1): v for k, v in flat.items() if (m := re.fullmatch(r"nodes\[(\d+)\]\.name", k))}
    for i, name in idx_name.items():
        nodes[name] = {
            "status": flat.get(f"nodes[{i}].status", ""),
            "ents": {},
            "reasons": [v for k, v in flat.items() if re.fullmatch(rf"nodes\[{i}\]\.reasons\[\d+\]", k)],
        }
    ents: dict[tuple, dict] = {}
    for k, v in flat.items():
        m = _NH.match(k)
        if not m or m.group(1) not in idx_name:
            continue
        key = (idx_name[m.group(1)], m.group(2))
        e = ents.setdefault(key, {"name": "", "kind": m.group(3) or "self", "status": "", "counters": {}, "gauges": {}})
        if m.group(5) == "name":
            e["name"] = v
        elif m.group(5) == "status":
            e["status"] = v
        elif m.group(6):
            e["counters"][m.group(6)] = v
        elif m.group(7):
            e["gauges"][m.group(7)] = v
    for (node, _slot), e in ents.items():
        nodes[node]["ents"][(e["kind"], e["name"] or "self")] = e
    return nodes


def nodehealth(root, bag, node: str = "", t0=None, t1=None, topic: str = NODE_HEALTH) -> str:
    """NodeHealth за окно. Без node — какие ноды не в норме (статус, причины). С node (подстрока
    имени) — по каждому таймеру/подписке/публикации: приращение счётчиков за окно (пропуски тиков,
    потери, недоставки), максимум gauges (p95 и максимум колбэка, дрейф таймера)."""
    first: dict = {}
    last: dict = {}
    gmax: dict = {}
    bad: dict[str, set] = {}
    n = 0
    t_first = t_last = None
    for ms, flat in frames(root, bag, topic, t0, t1):
        fr = _nh_frame(flat)
        if not fr:
            continue
        n += 1
        t_first = t_first or ms
        t_last = ms
        for name, nd in fr.items():
            if nd["status"] and nd["status"] != "STATUS_OK":
                bad.setdefault(name, set()).update(nd["reasons"] or [nd["status"]])
            if node and node.lower() not in name.lower():
                continue
            for ek, e in nd["ents"].items():
                key = (name, ek)
                first.setdefault(key, e)
                last[key] = e
                g = gmax.setdefault(key, {})
                for gk, gv in e["gauges"].items():
                    if isinstance(gv, (int, float)):
                        g[gk] = max(g.get(gk, gv), gv)
    if not n:
        return "кадров NodeHealth в окне нет"
    head = f"NodeHealth {fmt_ms(t_first)}–{fmt_ms(t_last)}, кадров {n}"
    if not node:
        if not bad:
            return head + "\nвсе ноды STATUS_OK"
        return head + "\nне в норме:\n" + "\n".join(f"  {k}: {', '.join(sorted(v))}" for k, v in sorted(bad.items()))
    if not last:
        return head + f"\nноды с «{node}» в имени нет"
    out = [head]
    for key in sorted(
        last, key=lambda k: (k[0], ("self", "timers", "subscriptions", "publishers").index(k[1][0]), k[1][1])
    ):
        nd, (kind, ename) = key
        a, b = first[key]["counters"], last[key]["counters"]
        d = {c: b[c] - a.get(c, 0) for c in _KEY_COUNTERS if isinstance(b.get(c), (int, float))}
        g = {c: v for c, v in gmax[key].items() if c in _KEY_GAUGES}
        short = ename.split("//", 1)[-1] if "//" in ename else ename
        parts = []
        if kind == "timers" and d.get("timer.fired_total"):
            parts.append(
                f"тиков {d['timer.fired_total']}, пропущено {d.get('timer.missed_total', 0)} "
                f"({100 * d.get('timer.missed_total', 0) / max(1, d['timer.fired_total']):.2f}%)"
            )
        parts += [
            f"{c.split('.', 1)[1]} +{v}"
            for c, v in d.items()
            if v and c not in ("timer.fired_total", "timer.missed_total")
        ]
        parts += [f"{c.split('.', 1)[1]} max {v:g}" for c, v in g.items()]
        st = last[key]["status"]
        out.append(
            f"  {nd} · {kind if kind != 'self' else 'нода'} {short}"
            + (f" [{st}]" if st and st != "STATUS_OK" else "")
            + ": "
            + ("; ".join(parts) or "без событий")
        )
    if bad:
        out.append(
            "не в норме за окно: "
            + "; ".join(
                f"{k}: {', '.join(sorted(v))}" for k, v in sorted(bad.items()) if not node or node.lower() in k.lower()
            )
        )
    return "\n".join(out[:200])
