"""Сигналы бега по имени: «ADCU_AHBSts» → ряд [(мс, значение)] — для проверки требований функций (node_health).

Требования ADAS говорят сигналами (ETH/CAN), бег хранит сообщения. Два источника, оба — protobuf adas-spec, у
которых **имя поля = имя сигнала**:
- MQTT машины — `vehicle/<VIN>/assist/*` (статусы функций, команды IVI), `vehicle/<VIN>/hardware/*` (данные
  машины); сообщение `vehicle_api.proto`, имя — из пути топика (bagread.mqtt_message_name);
- CAN ADCU, декодированный в ZMQ — `/engineering/adcu/debug/ZMQ/{ch,bd,pt,et}/<Сообщение>` (can/*.proto).
Каталог «сигнал → (топик, поле)» строится из топиков бега и дескрипторов сообщений, без скачивания данных.
У MQTT топик записан дважды — под VIN и под маской `*` (одни и те же сообщения): берётся VIN.

Значение: enum — именем (`ACTIVE_HIGH_BEAM_ON`), число — числом. Поле со значением по умолчанию proto3 в кадре
отсутствует (CAN-сообщения без optional) — подставляется значение по умолчанию (0 / enum с номером 0).
"""

from __future__ import annotations

from functools import lru_cache

from orchestrator.core.services.bags import BagError, BagStore, PREFIX

CAN_BUSES = ("ch", "bd", "pt", "et")


def _is_signal_topic(topic: str) -> bool:
    t = topic.lstrip("/")
    if t.startswith("vehicle/"):
        return "/assist/" in t or "/hardware/" in t
    rest = topic[len(PREFIX) :] if topic.startswith(PREFIX) else ""
    return rest.split("/", 1)[0] in CAN_BUSES


@lru_cache(maxsize=512)
def _fields(topic: str) -> tuple[tuple[str, object], ...]:
    """Поля сообщения топика: ((имя, значение по умолчанию), …); пусто — тип не известен."""
    from orchestrator.core.services.bags.read import proto_for

    try:
        cls = proto_for(topic)
    except BagError:
        return ()
    out = []
    for fd in cls.DESCRIPTOR.fields:
        if fd.name in ("timestamp", "counter") or fd.message_type is not None:
            continue
        if fd.enum_type is not None:
            ev = fd.enum_type.values_by_number.get(0)
            dflt = norm(fd.name, ev.name) if ev else 0
        elif fd.type in (fd.TYPE_FLOAT, fd.TYPE_DOUBLE):
            dflt = 0.0
        elif fd.type == fd.TYPE_BOOL:
            dflt = False
        elif fd.type == fd.TYPE_STRING:
            dflt = ""
        else:
            dflt = 0
        out.append((fd.name, dflt))
    return tuple(out)


def norm(name: str, v):
    """Enum CAN несёт префикс имени сигнала (ACU_YAWRATESTATUS_INVALID), MQTT — нет (INVALID): приводим к MQTT,
    чтобы критерий не зависел от того, из какого источника каталог взял сигнал в этом беге (24.11)."""
    if isinstance(v, str):
        p = name.upper() + "_"
        if v.startswith(p) and len(v) > len(p):
            return v[len(p) :]
    return v


class Signals:
    """Сигналы одного бега: каталог (без скачивания), докачка нужных топиков, ряды значений."""

    def __init__(self, bag: str, root: str | None = None, store: BagStore | None = None):
        from orchestrator.core.services.bags.read import env_root

        self.bag = bag
        self.root = root or env_root()
        self.store = store or BagStore(self.root)
        self._cat: dict[str, tuple[str, str, object]] | None = None

    def catalog(self) -> dict[str, tuple[str, str, object]]:
        """{сигнал: (топик, поле, по умолчанию)}; MQTT под VIN важнее маски «*», MQTT важнее CAN (тот же сигнал)."""
        if self._cat is not None:
            return self._cat
        cat: dict[str, tuple[str, str, object]] = {}
        rank: dict[str, int] = {}
        for row in self.store.topics(self.bag):
            t = row["topic"]
            if not _is_signal_topic(t):
                continue
            r = 0 if t.startswith("vehicle/") and "/*/" not in t else 1 if t.startswith("vehicle/") else 2
            for name, dflt in _fields(t):
                if name not in cat or r < rank[name]:
                    cat[name], rank[name] = (t, name, dflt), r
        self._cat = cat
        return cat

    def values(self, name: str) -> list[str]:
        """Возможные значения enum-сигнала (номер → имя по порядку номеров); не enum — []."""
        from orchestrator.core.services.bags.read import proto_for

        hit = self.catalog().get(name)
        if not hit:
            return []
        try:
            fd = proto_for(hit[0]).DESCRIPTOR.fields_by_name[name]
        except (BagError, KeyError):
            return []
        return [f"{v.number}={norm(name, v.name)}" for v in fd.enum_type.values] if fd.enum_type else []

    def where(self, name: str) -> tuple[str, str] | None:
        hit = self.catalog().get(name)
        return (hit[0], hit[1]) if hit else None

    def fetch(self, names: list[str], max_bytes: int = 512 << 20) -> list[str]:
        """Скачать топики сигналов → сигналы, которых в беге нет."""
        cat = self.catalog()
        topics = sorted({cat[n][0] for n in names if n in cat})
        if topics:
            self.store.fetch(self.bag, topics, window=None, max_bytes=max_bytes)
        return [n for n in names if n not in cat]

    def series(self, names: list[str]) -> dict[str, list[tuple[int, object]]]:
        """{сигнал: [(мс, значение)]} по времени; сигнала нет в беге — нет ключа. Топики должны быть скачаны."""
        from orchestrator.core.services.bags.read import frames

        cat = self.catalog()
        by_topic: dict[str, list[str]] = {}
        for n in names:
            if n in cat:
                by_topic.setdefault(cat[n][0], []).append(n)
        out: dict[str, list[tuple[int, object]]] = {}
        for t, ns in by_topic.items():
            rows = {n: [] for n in ns}
            try:
                fr = list(frames(self.root, self.bag, t))
            except BagError:  # 24.11: топика нет в читалке бэга — сигнал отсутствует, бег не пропускается
                continue
            for ms, flat in fr:
                if "_error" in flat:
                    continue
                for n in ns:
                    rows[n].append((ms, norm(n, flat.get(n, cat[n][2]))))
            for n in ns:
                rows[n].sort(key=lambda x: x[0])
                out[n] = rows[n]
        return out

    def load(self, names: list[str]) -> tuple[dict[str, list[tuple[int, object]]], list[str]]:
        """fetch + series → (ряды, сигналы, которых в беге нет или не прочитались)."""
        self.fetch(names)
        rows = self.series(names)
        return rows, [n for n in names if not rows.get(n)]


class Series:
    """Ряд сигнала с поиском «значение на момент»: ступенчатый (держится до следующего кадра)."""

    def __init__(self, rows: list[tuple[int, object]], stale_ms: int = 2000):
        self.t = [r[0] for r in rows]
        self.v = [r[1] for r in rows]
        self.stale_ms = stale_ms

    def at(self, ms: int):
        """Последнее значение не позже ms; старше stale_ms (сигнал пропал) — None."""
        import bisect

        i = bisect.bisect_right(self.t, ms) - 1
        if i < 0 or ms - self.t[i] > self.stale_ms:
            return None
        return self.v[i]

    def __len__(self):
        return len(self.t)
