"""AW-миграция atom_app (adcu_soc_sw): паспорт ноды, гейт «нода мигрирована», статус всех нод — кодом, без модели.

ROADMAP: ~/atom/aw_migration_roadmap.md (инициатива ADAS-52330). Модель в 3000-строчном atomApptoCAN_node.cpp
пропускает вызовы (ручной подсчёт DOF 3 → 9), поэтому всё, что можно посчитать, считает этот модуль:
- паспорт (S1): создание ноды и ключ конфига, регистрация в AW, каждый вызов из легаси-цикла с номером строки и
  функцией, входные CAN-кадры (и есть ли они на шине BSW AW-адаптера), мосты, файлы ноды, потоки, тесты;
- гейт (S5) — критерий ADAS-52330: наследование aw::node::Node, AddNode, 0 ручных вызовов, мосты удалены;
- статус: все ноды atom_app — мигрирована / хвосты / легаси.
Источник — клон демона .orc/adcu_soc_sw на ref (master, «!N» — head MR, ветка); разбор — чистые функции над
текстом (тесты подают текст).
"""

from __future__ import annotations

import os
import re
import subprocess

PROJECT = "adas/mw/adcu/adcu_soc_sw"
APP = "app/common/src/TDA4VH/A72/atom_app"
MAIN = f"{APP}/atomApptoCAN_node.cpp"
ADAPTER = ("app/atom/adapter/bsw_aw_adapter.h", "app/atom/adapter/bsw_aw_adapter.cpp")
LIFECYCLE = {"Start", "Stop", "Init", "Initialize", "Shutdown"}
_FRAME = re.compile(
    r"FT_DBC_[A-Za-z0-9_]+?(?=_Recv\b|_Received\b|Impl|\b)|FT_TDA4_[A-Za-z]+|S_Vision[A-Za-z]+|CameraImage"
    r"|(?<![A-Za-z0-9])(?:FVR|RCVR_[LR]|FCVR_[LR])(?![A-Za-z0-9])"
)
_NOT_NODES = {"phmif", "frame_manager_", "aw_manager"}
# кадр камеры приходит в ноду этими методами (колбэк камеры в цикле) — на шине это CameraFrameAdapter (zero-copy)
_CAMERA_METHODS = {"PushImage", "HandleImage", "SendFrame"}
# короткие имена радарных кадров в хендлерах ↔ тип кадра в BSW AW-адаптере
_ALIAS = {
    "FVR": "FT_TDA4_FrontRadarObjectData",
    "RCVR_L": "FT_TDA4_CornerRadarObjectData",
    "RCVR_R": "FT_TDA4_CornerRadarObjectData",
    "FCVR_L": "FT_TDA4_CornerRadarObjectData",
    "FCVR_R": "FT_TDA4_CornerRadarObjectData",
}


# --- источник: клон демона на ref ----------------------------------------------------------------------------


class Src:
    """Файлы репы на ref без чекаута: git show / ls-tree / grep в клоне демона."""

    def __init__(self, base: str, ref: str):
        self.base, self.ref = base, ref

    def _git(self, *a) -> str:
        return subprocess.run(["git", "-C", self.base, *a], capture_output=True, text=True).stdout

    def show(self, path: str) -> str:
        return self._git("show", f"{self.ref}:{path}")

    def files(self, path: str) -> list[str]:
        return [x for x in self._git("ls-tree", "-r", "--name-only", self.ref, "--", path).splitlines() if x]

    def dirs(self, path: str) -> list[str]:
        return [x for x in self._git("ls-tree", "-d", "--name-only", self.ref, f"{path.rstrip('/')}/").splitlines()]

    def grep(self, pattern: str, path: str) -> list[str]:
        out = self._git("grep", "-lE", pattern, self.ref, "--", path)
        return [x.split(":", 1)[1] for x in out.splitlines() if ":" in x]

    def sha(self) -> str:
        return self._git("rev-parse", "--short", self.ref).strip()


def fetch(ctx, ref: str = "master") -> Src | None:
    """Клон демона adcu на ref: master / «!N» (head MR) / ветка. fetch под repo_lock (как остальные джобы)."""
    from orchestrator.services.vcs.repo import daemon_path, git_authurl, git_net, repo_lock

    base = daemon_path(ctx.settings, PROJECT)
    if not os.path.isdir(base):
        return None
    ref = (ref or "master").strip()
    m = re.fullmatch(r"!?(\d+)", ref)
    src, local = (
        (f"refs/merge-requests/{m.group(1)}/head", f"refs/orc-aw/mr-{m.group(1)}")
        if m
        else (
            f"refs/heads/{ref}",
            "refs/orc-aw/" + ref.replace("/", "-"),
        )
    )
    remote = git_authurl(ctx.services.gitlab, PROJECT) or "origin"
    lockdir = os.path.join(os.path.dirname(ctx.ledger.path) or "/tmp", "locks")
    from orchestrator.services.vcs.repo import RepoBusy

    try:  # только чтение: репу держит кодер (десятки минут) — не ждём, берём последний загруженный ref
        with repo_lock(lockdir, PROJECT, wait=False):
            r = git_net(["git", "-C", base, "fetch", "-q", remote, f"+{src}:{local}"], log=ctx.log, what=f"fetch {ref}")
    except RepoBusy:
        have = subprocess.run(["git", "-C", base, "rev-parse", "-q", "--verify", local], capture_output=True)
        return Src(base, local) if have.returncode == 0 else None
    return Src(base, local) if r.returncode == 0 else None


# --- разбор atomApptoCAN_node.cpp -------------------------------------------------------------------------------


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def functions(text: str) -> list[tuple[int, str]]:
    """Начала определений функций (строка, имя «Класс::метод» или «функция») — к какой функции относится вызов."""
    out = []
    for m in re.finditer(r"^[ \t]*(?:[\w:<>,\*&~]+[ \t]+)+((?:\w+::)*~?\w+)[ \t]*\([^;{]*?\)[^;{]*?\{", text, re.M):
        name = m.group(1)
        if name in ("if", "for", "while", "switch", "return") or name.endswith(("if", "while")):
            continue
        out.append((_line(text, m.start()), name))
    return out


def _enclosing(funcs: list[tuple[int, str]], line: int) -> str:
    name = ""
    for ln, n in funcs:
        if ln > line:
            break
        name = n
    return name


def _inside(text: str, start: int, pos: int) -> bool:
    """pos внутри первого {…} после start (тело лямбды makeNodeFromConfigOrDefault)."""
    i = text.find("{", start)
    if i < 0 or i > pos:
        return False
    depth = 0
    for j in range(i, pos):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return False
    return depth > 0


def nodes(text: str) -> dict[str, dict]:
    """Ноды atom_app: переменная → {class, key, default, line, registered, calls, bridges}."""
    keys = [
        (m.start(), m.group(1), m.group(2) == "true")
        for m in re.finditer(r'makeNodeFromConfigOrDefault\(\s*confDoc\s*,\s*"(\w+)"\s*,\s*(true|false)', text)
    ]
    registered = set(re.findall(r"AddNodes?\(\s*(?:this->)?(\w+)", text))
    funcs = functions(text)
    out: dict[str, dict] = {}
    for m in re.finditer(r"(?:this->)?(\w+)\s*=\s*std::make_(?:unique|shared)<([\w:]+)>\s*\(", text):
        var, cls = m.group(1), m.group(2)
        if var in _NOT_NODES or var in out:
            continue
        if not (
            re.search(r"(_node_?|_bridge_?|_injector_?)$", var) or var in registered or cls.endswith(("Node", "Bridge"))
        ):
            continue
        key = next(((k, d) for p, k, d in reversed(keys) if p < m.start() and _inside(text, p, m.start())), ("", None))
        out[var] = {
            "var": var,
            "class": cls,
            "key": key[0],
            "default": key[1],
            "line": _line(text, m.start()),
            "registered": var in registered,
        }
    for var, n in out.items():
        calls = []
        pats = [
            re.compile(rf"\b{re.escape(var)}(?:\.get\(\))?\s*->\s*(\w+)\s*\("),
            re.compile(rf"\b((?:\w+::)*\w+)\(\s*(?:this->)?{re.escape(var)}\s*,"),
        ]
        for pat in pats:
            for c in pat.finditer(text):
                method = c.group(1).split("::")[-1]
                if method in ("AddNode", "AddNodes", "make_unique", "make_shared", "move"):
                    continue
                ln = _line(text, c.start())
                end = text.find(";", c.start())
                calls.append(
                    {
                        "line": ln,
                        "func": _enclosing(funcs, ln),
                        "method": method,
                        "kind": "lifecycle" if method in LIFECYCLE else "data",
                        "args": " ".join(
                            text[c.start() : end if 0 < end < c.start() + 800 else c.start() + 800].split()
                        ),
                    }
                )
        n["calls"] = sorted(calls, key=lambda x: x["line"])
    lines = text.splitlines()
    for var, n in out.items():  # мосты, которые трогают ноду: строка с обоими именами
        n["bridges"] = sorted(
            b
            for b in out
            if "bridge" in b
            and b != var
            and "bridge" not in var
            and (
                any(re.search(rf"\b{re.escape(var)}\b", ln) and re.search(rf"\b{re.escape(b)}\b", ln) for ln in lines)
                or any(re.search(rf"\b{re.escape(b)}\b", c["args"]) for c in n["calls"])
            )
        )
    return out


def bus_frames(adapter_text: str) -> set[str]:
    """CAN-кадры, которые BSW AW-адаптер публикует на шину."""
    return {m.group(0) for m in _FRAME.finditer(adapter_text)}


def inputs(n: dict, frames: set[str]) -> list[dict]:
    """Входные кадры ноды по её вызовам (Handle_FT_DBC_*, PushData в радарных хендлерах) и есть ли они на шине."""
    seen: dict[str, dict] = {}
    for c in n["calls"]:
        if c["kind"] != "data":
            continue
        found = {m.group(0) for m in _FRAME.finditer(f"{c['method']} {c['func']} {c.get('args', '')}")}
        if c["method"] in _CAMERA_METHODS:
            found.add("CameraImage")
        for f in found:
            g = _ALIAS.get(f, f)
            on_bus = g in frames or any(g.startswith(x) or x.startswith(g) for x in frames)
            row = seen.setdefault(f, {"frame": f, "on_bus": on_bus, "lines": []})
            if c["line"] not in row["lines"]:
                row["lines"].append(c["line"])
    return list(seen.values())


# --- паспорт и гейт ---------------------------------------------------------------------------------------------


def find(all_nodes: dict[str, dict], name: str) -> dict | None:
    """Нода по имени: переменная, ключ конфига, класс или «AW-миграция: X» → X (rc, RC, rc_node, RCNode)."""
    q = re.sub(r"^.*?:\s*", "", name.strip()).lower()
    q = re.sub(r"[^a-z0-9_]", "", q.replace(" ", "_"))
    if not q:
        return None
    for n in all_nodes.values():
        cands = {n["var"].lower(), n["key"].lower(), n["class"].split("::")[-1].lower()}
        base = re.sub(r"_?(aw_)?node_?$|_$", "", n["var"].lower())
        cands |= {base, base.replace("_", "")}
        if q in cands or q.replace("_", "") in cands:
            return n
    return None


def node_files(src: Src, cls: str) -> tuple[str, list[str]]:
    """(каталог, файлы) ноды в adcu; в корне atom_app — только её файлы. Класса в adcu нет — внешний пакет."""
    short = cls.split("::")[-1]
    hits = [f for f in src.grep(rf"class\s+{short}\b", "app") if f.endswith((".h", ".hpp", ".cpp"))]
    if not hits:
        return "", []
    d = os.path.dirname(hits[0])
    if d == APP:
        stems = {os.path.splitext(h)[0] for h in hits}
        return d, [f for f in src.files(d) if os.path.splitext(f)[0] in stems and os.path.dirname(f) == d]
    return d, [f for f in src.files(d) if f.endswith((".h", ".hpp", ".cpp")) and "/test" not in f]


def passport(src: Src, name: str, main: str | None = None, adapter: str | None = None) -> dict | None:
    """Паспорт ноды (S1): всё, что кодер должен перенести, и всё, что проверяет гейт."""
    text = main if main is not None else src.show(MAIN)
    all_nodes = nodes(text)
    n = find(all_nodes, name)
    if not n:
        return None
    frames = bus_frames(adapter if adapter is not None else "\n".join(src.show(f) for f in ADAPTER))
    d, files = node_files(src, n["class"])
    body = "\n".join(src.show(f) for f in files)
    short = n["class"].split("::")[-1]
    tests = [
        t for t in src.dirs("tests") if os.path.basename(t) in {os.path.basename(d), re.sub(r"_?node_?$", "", n["var"])}
    ]
    literals = re.findall(
        r'"((?:/?[A-Za-z0-9_#]+/){1,6}[A-Za-z0-9_#]+)"',
        "\n".join(ln for ln in body.splitlines() if re.search(r"(?i)publish|subscri|topic", ln)),
    )
    # строковые литералы-топики; пути файловой системы — не топики
    topics = sorted({t for t in literals if not re.match(r"/?(tmp|opt|dev|etc|var|proc|sys|usr|home|data)/", t)})
    tree = [t for t in src.files("app") if t.endswith((".h", ".hpp"))]
    inc_dirs, inc_ext = include_dirs(src, files, tree)
    return {
        **n,
        "proto": proto_types(topics, vehicle_api()) if topics else {},
        "include_dirs": inc_dirs,
        "include_external": inc_ext[:15],
        "build_sites": build_sites(src, files)
        or ([f"{APP}/CMakeLists.txt (глоб каталога atom_app)"] if d == APP else []),
        "ref": src.sha(),
        "dir": d or "(внешний пакет)",
        "files": files,
        "inherits_aw": bool(re.search(rf"class\s+{short}\b[^{{;]*aw::node::Node", body))
        or (n["registered"] and not files),
        "threads": len(re.findall(r"std::j?thread\b", body)),
        "inputs": inputs(n, frames),
        "topics": topics,
        "tests": tests,
        "lines_of_code": body.count("\n"),
    }


# --- факты для контракт-теста (паспорт): чтобы кодер не искал grep'ом то, что считается кодом -----------------
# 18.11, пилот RC: из 255 вызовов тулз сессии ступени 1 правок было 9; ~115 — разведка CMake теста, публикаций MQTT,
# API appware, имён protobuf. Это знание общее для нод — его даёт паспорт и скилл.

_SPEC = os.path.expanduser("~/atom/.orc/adas-spec")
_VEHICLE_API = "messages/vehicle/atom/vehicle_api.proto"


def proto_types(topics: list[str], proto: str) -> dict[str, str]:
    """MQTT-топик /assist/a/bState → тип сообщения adas-spec VehicleAssistABState (если такой message есть)."""
    have = set(re.findall(r"^message\s+(\w+)\s*\{", proto, re.M))
    out = {}
    for t in topics:
        segs = [x for x in t.strip("/").split("/") if x and x != "#"]
        name = "Vehicle" + "".join(x[:1].upper() + x[1:] for x in segs)
        out[t] = name if name in have else ""
    return out


def vehicle_api() -> str:
    """vehicle_api.proto из клона демона adas-spec (не ручной чекаут)."""
    r = subprocess.run(["git", "-C", _SPEC, "show", f"HEAD:{_VEHICLE_API}"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def include_dirs(src, files: list[str], tree: list[str]) -> tuple[list[str], list[str]]:
    """Заголовки, которые тянут файлы ноды («…»), → (каталоги для include-путей теста, не найденные в adcu — пакеты)."""
    dirs, external = [], []
    for f in files:
        for inc in re.findall(r'#include\s+"([^"]+)"', src.show(f)):
            hit = next((t for t in tree if t.endswith("/" + inc) or t == inc), "")
            if not hit:
                external.append(inc)
                continue
            d = hit[: -len(inc)].rstrip("/") or "."
            if d not in dirs:
                dirs.append(d)
    return dirs, sorted(set(external))


def build_sites(src, files: list[str]) -> list[str]:
    """Где сейчас собираются файлы ноды: CMakeLists / makerules с их именами."""
    out = []
    for f in files:
        name = os.path.basename(f)
        if not name.endswith((".cpp", ".cc")):
            continue
        for b in src.grep(re.escape(name), "."):
            if (b.endswith("CMakeLists.txt") or b.endswith(".mk") or b.endswith(".cmake")) and b not in out:
                out.append(b)
    return out


def gate(p: dict) -> dict:
    """Критерий ADAS-52330 → {ok, items: [(пункт, ok, деталь)], verdict: migrated | tails | legacy}."""
    data = [c for c in p["calls"] if c["kind"] == "data"]
    manual = [c for c in p["calls"]]
    items = [
        ("наследует atom::aw::node::Node", p["inherits_aw"] or p["registered"], p["class"]),
        ("AddNode в makeNodes()", p["registered"], "" if p["registered"] else "не зарегистрирована"),
        (
            "0 ручных вызовов из легаси-цикла",
            not manual,
            ", ".join(f"{c['method']}:{c['line']} ({c['func'].split('::')[-1]})" for c in manual[:12]),
        ),
        ("мост-шим удалён", not p["bridges"], ", ".join(p["bridges"])),
    ]
    ok = all(i[1] for i in items)
    verdict = "migrated" if ok else ("tails" if p["registered"] else "legacy")
    return {"ok": ok, "items": items, "verdict": verdict, "data_calls": len(data), "calls": len(manual)}


# --- вывод ------------------------------------------------------------------------------------------------------


_FRAME_NAME = {"CameraImage": "кадр камеры (CameraFrameAdapter, CameraFrame zero-copy)"}


def render_passport(p: dict) -> str:
    g = gate(p)
    lines = [
        f"# Паспорт ноды {p['var']} ({p['class']}) — adcu @ {p['ref']}",
        f"Конфиг: «{p['key'] or '—'}» (по умолчанию {p['default']}), создаётся :{p['line']}. "
        f"Код: {p['dir']} ({len(p['files'])} файлов, ~{p['lines_of_code']} строк), потоков: {p['threads']}.",
        f"Гейт ADAS-52330: {'✅ мигрирована' if g['ok'] else ('🟡 хвосты' if g['verdict'] == 'tails' else '🔴 легаси')}",
    ]
    lines += [f"- {'✅' if ok else '❌'} {what}" + (f" — {d}" if d and not ok else "") for what, ok, d in g["items"]]
    lines.append(
        f"\n## Вызовы из легаси-цикла ({len(p['calls'])}) — каждый закрыть в плане (заменить подпиской или удалить)"
    )
    lines += [f"- :{c['line']} `{c['method']}` в `{c['func'] or '?'}` [{c['kind']}]" for c in p["calls"]] or ["- нет"]
    lines.append("\n## Входные кадры")
    lines += [
        f"- {_FRAME_NAME.get(i['frame'], i['frame'])} — "
        f"{'на шине (BSW AW-адаптер): подписаться' if i['on_bus'] else 'НЕТ на шине: нужен адаптер'}"
        f" (строки {', '.join(map(str, i['lines']))})"
        for i in p["inputs"]
    ] or ["- CAN-кадров нет (данные от других нод / камер — см. вызовы)"]
    lines.append("\n## Топики в коде ноды (публикации/подписки, по строкам с publish/subscribe/topic — сверить)")
    lines += [f"- {t}" for t in p["topics"][:30]] or ["- не нашёл"]
    if p.get("proto"):
        lines.append("\n## Типы сообщений топиков (adas-spec vehicle_api.proto)")
        lines += [
            f"- {t} → {m or '(типа с таким именем нет — найди по полю в vehicle_api.proto)'}"
            for t, m in p["proto"].items()
        ]
    if p.get("include_dirs") or p.get("build_sites"):
        lines.append("\n## Для контракт-теста: сборка кода ноды")
        if p.get("include_dirs"):
            lines.append(
                "- include-пути (каталоги заголовков, которые тянут файлы ноды): " + ", ".join(p["include_dirs"])
            )
        if p.get("include_external"):
            lines.append("- заголовки из пакетов (линковать их цели): " + ", ".join(p["include_external"]))
        if p.get("build_sites"):
            lines.append("- где собирается сейчас: " + ", ".join(p["build_sites"]))
    lines.append("\n## Тесты в системе adcu")
    lines += [f"- {t}" for t in p["tests"]] or ["- каталога нет: хватает сборки и сверки по бэгам"]
    if p["bridges"]:
        lines.append("\n## Мосты, связанные с нодой (удалить после переезда)")
        lines += [f"- {b}" for b in p["bridges"]]
    return "\n".join(lines)


def status(text: str) -> list[dict]:
    """Все ноды: вердикт гейта без файлов ноды (наследование — по регистрации)."""
    out = []
    for n in nodes(text).values():
        p = {**n, "inherits_aw": n["registered"]}
        g = gate(p)
        out.append({**n, "verdict": g["verdict"], "calls_n": g["calls"], "data_n": g["data_calls"]})
    order = {"legacy": 0, "tails": 1, "migrated": 2}
    return sorted(out, key=lambda r: (order[r["verdict"]], -r["calls_n"], r["var"]))


def render_status(rows: list[dict], sha: str, epics: dict[str, dict] | None = None) -> str:
    """Таблица статуса; epics — {var: {key, status}} из Jira (метка aw-node-migration)."""
    epics = epics or {}
    n = {v: sum(1 for r in rows if r["verdict"] == v) for v in ("migrated", "tails", "legacy")}
    head = (
        f"# AW-миграция atom_app — adcu @ {sha}: мигрировано {n['migrated']} из {len(rows)}, "
        f"с хвостами {n['tails']}, легаси {n['legacy']} (критерий ADAS-52330, кодом)"
    )
    mark = {"legacy": "🔴", "tails": "🟡", "migrated": "✅"}
    lines = [head]
    for r in rows:
        e = epics.get(r["var"])
        ep = f" — {e['key']} [{e['status']}]" if e else ""
        mism = (
            " ⚠ эпик закрыт, а гейт красный"
            if e and r["verdict"] != "migrated" and e["status"] in ("Готово", "Done")
            else ""
        )
        calls = f", ручных вызовов {r['calls_n']}" if r["calls_n"] else ""
        cfg = f" «{r['key']}»" if r["key"] else ""
        lines.append(f"- {mark[r['verdict']]} {r['var']} ({r['class'].split('::')[-1]}){cfg}{calls}{ep}{mism}")
    return "\n".join(lines)


def epic_map(rows: list[dict], epics: list[dict]) -> dict[str, dict]:
    """Эпики «AW-миграция: X» → ноды (по имени X). Мосты — эпики «мост X»."""
    out = {}
    by_var = {r["var"]: r for r in rows}
    for e in epics:
        title = re.sub(r"^.*?AW-миграция:\s*", "", e.get("summary") or "")
        if "ДУБЛЬ" in (e.get("summary") or ""):
            continue
        bridge = title.lower().startswith("мост ")
        name = title[5:] if bridge else title
        cand = {k: v for k, v in by_var.items() if ("bridge" in k) == bridge}
        n = find(cand, name)
        q = re.sub(r"[^a-z0-9_]", "", name.strip().lower().replace(" ", "_"))
        hits = (
            [n] if n else [v for k, v in cand.items() if q and (k.startswith(q + "_") or v["key"].startswith(q + "_"))]
        )
        for h in hits:  # «AW-миграция: DFL» — три ноды dfl_rscl / dfl_rscr / dfl_rmc
            out.setdefault(h["var"], {"key": e["key"], "status": e.get("status", "")})
    return out


# --- контракт-тест полного цикла (формула миграции, ступени 1–2) -------------------------------------------------
# Образец — tests/adapter/da_full_cycle_test.cpp: одни сценарии параметром по двум сборкам (GraphKind::Bridge —
# легаси, GraphKind::AwNodes — AW). Ступень 1 — тест только с легаси-параметром (контракт поведения, зелёный);
# ступень 2 — в тест добавляется AW-параметр, остальное не меняется.

_INST = re.compile(r"INSTANTIATE_TEST_SUITE_P\s*\((.*?)\)\s*;", re.S)
_LEGACY = re.compile(r"\b(Legacy|Bridge|Tw|LegacyNode)\b")
_AW = re.compile(r"\b(Aw|AwNode|AwNodes|Appware)\b")
_PARAM_LINE = re.compile(
    r"INSTANTIATE_TEST_SUITE_P|::testing::Values|Values\(|GraphKind|Legacy|Bridge|\bAw\w*\b|^\s*[),;]*\s*$"
)


_INCLUDE = re.compile(r"\s*#\s*include\s")


def contract_params(text: str) -> dict:
    """Параметры контракт-теста по INSTANTIATE_TEST_SUITE_P: {legacy, aw, instantiated}."""
    inst = " ".join(m.group(1) for m in _INST.finditer(text))
    return {"instantiated": bool(inst), "legacy": bool(_LEGACY.search(inst)), "aw": bool(_AW.search(inst))}


def contract_tests(src, p: dict) -> list[str]:
    """Тесты полного цикла ноды в tests/: упоминают класс (или ключ) ноды и параметризованы (INSTANTIATE)."""
    short = p["class"].split("::")[-1]
    names = {short, p["var"]} | ({p["key"]} if p.get("key") else set())
    hits = set()
    for n in names:
        hits |= {f for f in src.grep(rf"\b{re.escape(n)}\b", "tests") if f.endswith((".cpp", ".cc"))}
    return sorted(f for f in hits if "INSTANTIATE_TEST_SUITE_P" in src.show(f))


def test_drift(src, path: str, base: str) -> list[str]:
    """Изменения теста после коммита контракта, кроме списка параметров (ступень 2 тест не переписывает)."""
    out = src._git("diff", "-U0", base, src.ref, "--", path)
    changed = [ln[1:] for ln in out.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    # #include — пути после переезда в пакет (rc_node.h → atom/rc/node.h), не переписывание сценариев
    return [ln.strip() for ln in changed if ln.strip() and not _PARAM_LINE.search(ln) and not _INCLUDE.match(ln)]


def contract(src, p: dict, base: str = "") -> dict:
    """Состояние контракта ноды на ref: {tests, legacy, aw, drift}."""
    tests = contract_tests(src, p)
    params = {"legacy": False, "aw": False}
    for f in tests:
        c = contract_params(src.show(f))
        params = {k: params[k] or c[k] for k in params}
    drift = [d for f in tests for d in test_drift(src, f, base)] if base and tests else []
    return {"tests": tests, **params, "drift": drift[:8]}


def full_gate(p: dict, c: dict) -> dict:
    """Гейт ступени 2: критерий ADAS-52330 + контракт-тест с обоими параметрами, тест не переписан."""
    g = gate(p)
    items = g["items"] + [
        (
            "контракт-тест полного цикла: AW-параметр (легаси — если оставлен переключатель)",
            bool(c["tests"]) and c["aw"],
            ", ".join(c["tests"]) or "нет теста",
        ),
        ("тест после контракта менялся только списком параметров", not c["drift"], "; ".join(c["drift"][:3])),
    ]
    ok = all(i[1] for i in items)
    return {**g, "items": items, "ok": ok}


# --- гейт формулы: упорядоченные пункты с рецептами (задача догоняет схему в своём MR) ----------------------------
# Красный пункт → секция config/prompts/aw.md с рецептом, как его доделать в текущем MR. Порядок = формула: первый
# красный пункт и есть следующий шаг. Смена схемы — новый пункт + рецепт; задачи на любой ступени догоняют сами.


def oracle_files(src, p: dict) -> list[str]:
    """Оракул легаси в тестах: копия легаси-файлов ноды (tests/<нода>/legacy/) — контракт к уже переехавшей ноде."""
    base = re.sub(r"_?(aw_)?node_?$", "", p["var"])
    return [f for f in src.files(f"tests/{base}/legacy") if f.endswith((".h", ".hpp", ".cpp"))]


def oracle_matches(src, oracle: list[str], legacy: list[str], base_ref: str) -> list[str]:
    """Оракул побайтно равен легаси-файлам на точке ответвления (подменить поведение легаси нельзя) → расхождения."""
    want = {os.path.basename(f): src._git("show", f"{base_ref}:{f}") for f in legacy}
    out = []
    for f in oracle:
        name = os.path.basename(f)
        if name in want and src.show(f) != want[name]:
            out.append(f"{f} ≠ {base_ref[:9]}:{name}")
    missing = sorted(set(want) - {os.path.basename(f) for f in oracle})
    return out + [f"нет копии {m}" for m in missing]


# CAN-вход в обход адаптера: тест сам публикует POD CAN-кадра в топик ноды — это нодовый тест, не полный цикл
# сырой кадр FT_DBC_* (impl_type_ft_dbc_*) — правильный вход, его разбирает адаптер; плохо — POD кадра в топик ноды
_CAN_POD = re.compile(r"atom/messages/pod/vehicle/atom/can/")
_BUS_ADAPTER = re.compile(
    r"bsw_aw_adapter|BswAwAdapter|can_adapter|CANAdapter|CanArbitrator|SimulatedVehicle|simulated_vehicle"
)
_TEST_NAME = re.compile(r"^\s*TEST(?:_F|_P)?\(\s*\w+\s*,\s*(\w+)\s*\)", re.M)


def bus_entry(src, tests: list[str]) -> list[str]:
    """Контракт-тесты, которые кормят ноду CAN-кадром мимо BSW-адаптера (ADAS-54976: POD bd в ITC напрямую)."""
    out = []
    for f in tests:
        text = src.show(f)
        if _CAN_POD.search(text) and not _BUS_ADAPTER.search(text):
            out.append(f"{f}: CAN-вход мимо BSW-адаптера / SimulatedVehicle")
    return out


def test_split(src, package: str, tests: list[str]) -> list[str]:
    """Нодовый тест пакета не повторяет сценарии контракт-теста → нарушения."""
    if not package.startswith("app/atom/"):
        return []
    pkg = [f for f in src.files(f"{package}/tests") if f.endswith((".cpp", ".cc"))]
    full = {n for f in tests for n in _TEST_NAME.findall(src.show(f))}
    same = sorted({n for f in pkg for n in _TEST_NAME.findall(src.show(f))} & full)
    # у пакета внутри adcu своего CI нет: его нодовый тест гоняет ctest adcu (tests/CMakeLists.txt) — это не
    # дублирование, а единственное место запуска (18.11, !2918: rc_node_test убрали из TEST_TARGETS — не гонялся нигде)
    return [f"сценарии и в {package}/tests, и в контракт-тесте: {', '.join(same)}"] if same else []


def _factory(text: str, key: str) -> str:
    """Текст фабрики makeNodeFromConfigOrDefault(confDoc, "<key>", …) — до следующей фабрики."""
    m = re.search(rf'makeNodeFromConfigOrDefault\(\s*confDoc\s*,\s*"{re.escape(key)}"', text)
    if not m:
        return ""
    ends = [i for i in (text.find("makeNodeFromConfigOrDefault(", m.end()), text.find("});", m.end())) if i > 0]
    return text[m.start() : min(ends) if ends else len(text)]


def switch_gate(src, var: str) -> dict:
    """Переезд с переключателем, как DA (18.11): легаси-нода не тронута — фабрика `<ключ>_legacy` (по умолчанию
    false), AW-нода рядом — фабрика `<ключ>` (по умолчанию true), AW не строится, если построен легаси.
    → {ok, items: [(пункт, ok, деталь)], aw: паспорт AW-ноды | None, legacy: узел легаси | None, base}."""
    text = src.show(MAIN)
    allnodes = nodes(text)
    cur = find(allnodes, var) or {}
    key = cur.get("key", "")
    base = key[: -len("_legacy")] if key.endswith("_legacy") else key
    is_aw = lambda n: n.get("registered") and not n.get("calls")  # noqa: E731
    legacy = cur if cur and not is_aw(cur) else None
    aw_node = next(
        (n for n in allnodes.values() if n["var"] != (legacy or {}).get("var") and n["key"] == base and is_aw(n)),
        cur if cur and is_aw(cur) else None,
    )
    pa = passport(src, aw_node["var"]) if aw_node else None
    items = [
        (
            "AW-нода: наследует atom::aw::node::Node, AddNode в makeNodes()",
            bool(pa and pa["registered"] and pa["inherits_aw"]),
            pa["class"] if pa else "AW-ноды рядом с легаси нет",
        ),
        (
            "AW-нода: 0 ручных вызовов из легаси-цикла",
            bool(pa) and not pa["calls"],
            ", ".join(f"{c['method']}:{c['line']}" for c in (pa or {}).get("calls", [])[:8]),
        ),
        (
            f'AW-нода за ключом "{base}", по умолчанию true',
            bool(aw_node) and aw_node["key"] == base and aw_node["default"] is True,
            f'{(aw_node or {}).get("key", "")}={(aw_node or {}).get("default")}',
        ),
        (
            f'легаси-нода не тронута, за ключом "{base}_legacy", по умолчанию false',
            bool(legacy) and legacy["key"] == f"{base}_legacy" and legacy["default"] is False,
            f'{(legacy or {}).get("var", "легаси-ноды нет")} {(legacy or {}).get("key", "")}={(legacy or {}).get("default")}',
        ),
        (
            "взаимоисключение: фабрика AW не строит ноду, если построен легаси",
            bool(legacy) and bool(re.search(rf"\b{re.escape((legacy or {}).get('var', '#'))}\b", _factory(text, base))),
            "",
        ),
        ("мост-шим удалён", bool(pa) and not pa["bridges"], ", ".join((pa or {}).get("bridges", []))),
    ]
    return {"ok": all(i[1] for i in items), "items": items, "aw": pa, "legacy": legacy, "base": base}


def formula_gate(src, p: dict, card: dict) -> list[dict]:
    """Пункты формулы по фактам MR, по порядку: [{id, ok, detail, recipe}]. Рецепт — секция aw.md.
    Один MR: контракт → AW-нода рядом с нетронутым легаси (переключатель `<ключ>_legacy`, по умолчанию AW) →
    контракт legacy | aw на настоящем легаси. Удаление легаси — позже, после чистых заездов (open_items)."""
    c = contract(src, p, card.get("contract_sha", ""))
    sw = switch_gate(src, card.get("node") or p["var"])
    moved = sw["ok"]
    pa = sw["aw"] or p
    oracle = oracle_files(src, p)
    legacy_files, base = card.get("legacy_files") or [], card.get("legacy_sha", "")
    oracle_bad = oracle_matches(src, oracle, legacy_files, base) if oracle and legacy_files and base else []
    contract_ok = bool(c["tests"]) and (c["legacy"] or bool(card.get("contract_sha")))
    gone = sw["aw"] is not None and sw["legacy"] is None  # легаси уже удалён (старая схема) — сверка оракулом
    layout_ok = pa.get("dir", "").startswith("app/atom/") or not pa.get("files")
    bus_bad = bus_entry(src, c["tests"])
    package = card.get("package", "") or "/".join(pa.get("dir", "").split("/")[:3])  # app/atom/<нода>
    split_bad = test_split(src, package, c["tests"])
    items = [
        {
            "id": "contract",
            "ok": contract_ok,
            "detail": ", ".join(c["tests"]) or "нет контракт-теста",
            "recipe": "contract_oracle" if gone else "contract",
        },
        {
            "id": "contract_bus",
            "ok": not bus_bad,
            "detail": "; ".join(bus_bad),
            "recipe": "contract_bus" if sw["aw"] else "contract",
        },
        {
            "id": "criterion",
            "ok": moved,
            "detail": "; ".join(f"{w}: {d}" if d else w for w, ok, d in sw["items"] if not ok),
            "recipe": "impl",
        },
        {"id": "layout", "ok": layout_ok, "detail": pa.get("dir", ""), "recipe": "layout"},
        {
            "id": "aw_param",
            "ok": c["aw"] and c["legacy"],
            "detail": "в INSTANTIATE нужны оба параметра: legacy (настоящий легаси через переключатель) и aw",
            "recipe": "impl",
        },
        {
            "id": "drift",
            "ok": not c["drift"] and not oracle_bad,
            "detail": "; ".join((c["drift"] + oracle_bad)[:3]),
            "recipe": "contract_fix",
        },
        {"id": "test_split", "ok": not split_bad, "detail": "; ".join(split_bad), "recipe": "test_split"},
    ]
    return items


def first_red(items: list[dict]) -> dict | None:
    return next((i for i in items if not i["ok"]), None)
