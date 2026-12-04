"""Прогон окна бэга через pyreplay с TapNode → CSV выбранных полей сообщений (зовёт replay_tool.tap).

Запускается отдельным процессом в окружении стенда: PYTHONPATH = <стенд>/build/Release (pyreplay) и
<стенд>/scripts (replay_sim.make_config), cwd = стенд. Вход — JSON-файл (argv[1]):
  config, node_config, calibration, bag_dir, start, end, topics (короткие имена tap), fields
  ({короткое имя: [пути полей]}), out (CSV), schema_out (JSON со схемой, если полей не задано).

Путь поля — от корня сообщения через точку: host_lane.left.valid, host_lane.left.line.length; повторяемое поле —
с индексом (coefficients[0]) или целиком без индекса — число элементов; «линия@x» — y полинома PolyLine
(coefficients от старшей степени, start_x, length) на x м, пусто вне [start_x, start_x + length]. Строка CSV —
одно сообщение: все его поля в одном кадре (формулы replay_tool считают по кадру).
"""

from __future__ import annotations

import csv
import importlib
import json
import pkgutil
import re
import sys

# короткое имя tap → полное имя proto (tap_node.cpp: POD-топики пересериализуются, отладочные идут как есть)
TYPES = {
    "LocalMap": "adas.localmap.LocalMap",
    "VisionLaneMarkList": "horizon.j3.VisionLaneMarkList",
    "FusedObjectList/acc": "adas.dynamic_object_fusion.FusedObjectList",
    "ACCPlannerState": "adas.navigation_api.ACCPlannerState",
    "odom": "adas.common.EgoPose",
    "fused_odom": "adas.localization.EgoPoseFused",
    "localization": "adas.assist_debug.LocalizationDebug",
    "ldw": "adas.assist_debug.LdwDebug",
    "tsr": "adas.assist_debug.TsrDebug",
    "tlr": "adas.assist_debug.TlrDebug",
    "sea": "adas.assist_debug.SeaDebug",
    "ta": "adas.assist_debug.TaDebug",
    "blis": "adas.assist_debug.BlisDebug",
    "rcta": "adas.assist_debug.RctaDebug",
    "ahb": "adas.assist_debug.AhbDebug",
}
_STEP = re.compile(r"^(\w+)(?:\[(\d+)\])?$")
# ITC-топики, у которых хвост — не имя типа (tap_node.h): одометрия и отладка локализации
KNOWN = {
    "localization": ("/vehicle/atom/adcu/Localization/Debug",),
    "odom": ("/vehicle/atom/adcu/Localization/Odometry",),
    "fused_odom": ("/vehicle/atom/adcu/Localization/FusedOdometry",),
}


def short_of(topic: str, wanted: list[str]) -> str | None:
    """ITC-топик сообщения → короткое имя tap. Таблица KNOWN, иначе хвост топика = простое имя proto-типа
    (GenerateTopic<T>: …/LdwDebug, …/LocalMap; объекты ACC — …/FusedObjectList/acc) или само короткое имя.
    Не сопоставилось — None: вызывающий считает такие топики, а не отбрасывает молча."""
    for t in wanted:
        if topic in KNOWN.get(t, ()):
            return t
    for t in sorted(wanted, key=len, reverse=True):
        name = TYPES[t].rsplit(".", 1)[1]
        tails = {name + ("/acc" if t.endswith("/acc") else ""), t}
        if any(topic == "/" + x or topic.endswith("/" + x) for x in tails):
            return t
    return None


def _classes(names):
    import adas_spec
    from google.protobuf import descriptor_pool, message_factory

    for m in pkgutil.walk_packages(adas_spec.__path__, "adas_spec."):
        if m.name.endswith("_pb2"):
            try:
                importlib.import_module(m.name)
            except Exception:  # noqa: BLE001 — модуль другой версии/зависимости: его типы просто не будут найдены
                pass
    pool = descriptor_pool.Default()
    out = {}
    for short in names:
        try:
            out[short] = message_factory.GetMessageClass(pool.FindMessageTypeByName(TYPES[short]))
        except KeyError:
            out[short] = None
    return out


def _poly_at(line, x):
    c, x0, n = list(line.coefficients), line.start_x, line.length
    if not c or x < x0 or x > x0 + n:
        return None
    y = 0.0
    for k in c:  # от старшей степени (LMB PolyLine)
        y = y * x + k
    return y


def value(msg, path: str):
    """Значение поля по пути → число/строка или None (поля нет в этом сообщении / в этой версии adas-spec)."""
    path, _, at = path.partition("@")
    cur = msg
    for step in path.split("."):
        m = _STEP.match(step)
        if not m or cur is None:
            return None
        name, idx = m[1], m[2]
        field = cur.DESCRIPTOR.fields_by_name.get(name)
        if field is None:
            return None
        repeated = getattr(field, "is_repeated", None)
        repeated = repeated if repeated is not None else field.label == field.LABEL_REPEATED
        if repeated:
            seq = getattr(cur, name)
            if idx is None:
                return len(seq) if not at else None
            i = int(idx)
            cur = seq[i] if i < len(seq) else None
        else:
            if field.message_type is not None and not cur.HasField(name):
                return None  # подсообщение не заполнено — не «нули по умолчанию»
            cur = getattr(cur, name)
    if at:
        try:
            return _poly_at(cur, float(at))
        except (AttributeError, ValueError):
            return None
    if hasattr(cur, "DESCRIPTOR"):
        return None  # путь кончился на сообщении — нужен лист
    return cur


def schema(cls, depth: int = 4) -> list[str]:
    """Пути листьев сообщения (повторяемые — с [0]) до глубины depth: из них выбирают fields."""
    out = []

    def walk(d, pre, lvl):
        for f in d.fields:
            repeated = getattr(f, "is_repeated", None)
            repeated = repeated if repeated is not None else f.label == f.LABEL_REPEATED
            p = pre + f.name + ("[0]" if repeated and f.message_type else "")
            if f.message_type is None:
                out.append(p)
            elif lvl < depth:
                walk(f.message_type, p + ".", lvl + 1)
            else:
                out.append(p + ".…")

    walk(cls.DESCRIPTOR, "", 1)
    return out


def epoch_s(stamp: int) -> float:
    """Время сообщения → секунды эпохи. TapMessage.timestamp_us — собственный timestamp POD, а у POD он в разных
    единицах (LocalMap — мс эпохи); различаем по величине: нс / мкс / мс / с."""
    for scale, unit in ((1e17, 1e9), (1e14, 1e6), (1e11, 1e3)):
        if stamp > scale:
            return stamp / unit
    return float(stamp)


def cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"  # bool — до int: True это int; статистика и формулы — по числам
    return f"{v:.6g}" if isinstance(v, float) else str(v)


def main() -> int:
    spec = json.load(open(sys.argv[1]))
    import pyreplay
    from replay_sim import make_config

    topics = spec["topics"]
    classes = _classes(topics)
    if spec.get("schema_out"):
        json.dump({t: schema(c) if c else None for t, c in classes.items()}, open(spec["schema_out"], "w"))
        return 0
    config = make_config(
        spec["config"], spec["calibration"], spec["bag_dir"], play_start=spec["start"], play_end=spec["end"]
    )
    flags = pyreplay.FeatureFlags.load(spec["node_config"])
    flags.enable_bag_player = True
    flags.enable_tap_node = True
    flags.enable_rerun_node = False
    if hasattr(flags, "enable_plotjuggler_node"):
        flags.enable_plotjuggler_node = False
    config.feature_flags = flags
    bp = config.bag_player
    bp.manual_stepping = True  # step_bag — кадр за кадром, выход каждого кадра забирается до следующего
    config.bag_player = bp
    config.tap_topics = list(topics)

    fields = spec["fields"]
    cols = [(t, p) for t in topics for p in fields.get(t, [])]
    counts = {t: 0 for t in topics}
    unparsed = {t: 0 for t in topics}
    unmatched: dict[str, int] = {}
    replay = pyreplay.Replay(config)
    replay.start()
    with open(spec["out"], "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", *[f"tap/{t}/{p}" for t, p in cols]])
        try:
            while replay.step_bag():
                for msg in replay.pop_messages():
                    short = short_of(msg.topic, topics)
                    if short is None:
                        unmatched[msg.topic] = unmatched.get(msg.topic, 0) + 1
                        continue
                    counts[short] += 1
                    cls = classes.get(short)
                    if cls is None:
                        unparsed[short] += 1
                        continue
                    m = cls()
                    try:
                        m.ParseFromString(msg.data)
                    except Exception:  # noqa: BLE001 — битое/чужое сообщение: считаем и идём дальше
                        unparsed[short] += 1
                        continue
                    row = [f"{epoch_s(msg.timestamp_us):.6f}"]
                    row += [cell(value(m, p)) if t == short else "" for t, p in cols]
                    w.writerow(row)
        finally:
            replay.stop()
    print(
        json.dumps(
            {
                "unmatched": unmatched,
                "counts": counts,
                "unparsed": unparsed,
                "types_missing": [t for t, c in classes.items() if c is None],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
