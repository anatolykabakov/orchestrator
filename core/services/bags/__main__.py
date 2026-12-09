"""Бэги из bag-navigator руками — тот же код, что у инструментов модели (orcbags bag_find/bag_topics/bag_fetch).

    python -m orchestrator.core.services.bags list --since 2026-11-20 --vehicle pt-1045
    python -m orchestrator.core.services.bags topics BAG_2026_11_20_10_09_24 --grep LocalMap
    python -m orchestrator.core.services.bags fetch BAG_2026_11_20_10_09_24 objects/VisionLaneMarkList localmap/LocalMap
    python -m orchestrator.core.services.bags fetch BAG_... localmap/LocalMap --t0 10:30:00 --t1 10:31:00   # окно ±pad
    python -m orchestrator.core.services.bags url BAG_...                                                    # presigned (1 ч)

Качается не весь tar: params.json, meta/ и сегменты нужных топиков в окне (Range по индексу архива).
Каталог — ORC_BAGS_ROOT (по умолчанию ~/atom/bags), формат бэга (открывает player_api_py.BinaryBag).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from orchestrator.core.services.bags.names import BagError
from orchestrator.core.services.bags.navigator import DEFAULT_API, _name, catalog, find, presign
from orchestrator.core.services.bags.read import env_root
from orchestrator.core.services.bags.store import BagStore


def _mb(n) -> str:
    return f"{int(n or 0) / 2**20:.0f} МБ"


def cmd_list(a) -> None:
    since = dt.date.fromisoformat(a.since)
    until = dt.date.fromisoformat(a.until) if a.until else since
    # record_date_lte сервер понимает как «до начала дня» — until включительно: +1 день (как find)
    for row in catalog(a.api, since, until + dt.timedelta(days=1), a.vehicle, a.limit):
        print(f"{_name(row)}  {row.get('vehicle', '')}  {_mb(row.get('bag_size'))}")


def cmd_topics(a) -> None:
    for t in BagStore(a.root, a.api).topics(a.bag):
        if a.grep.lower() in t["topic"].lower():
            have = f"  (на диске {_mb(t['local_bytes'])})" if t["local_bytes"] else ""
            print(f"{t['topic']}  {t['files']} файлов  {_mb(t['bytes'])}{have}")


def cmd_fetch(a) -> None:
    window = (a.t0, a.t1) if a.t0 and a.t1 else None
    got = BagStore(a.root, a.api).fetch(a.bag, a.topics, window, a.pad, int(a.max_gb * (1 << 30)))
    print(json.dumps(got, ensure_ascii=False, indent=1))


def cmd_url(a) -> None:
    url, size = presign(a.api, find(a.api, a.bag))
    print(f"{url}\n# {_mb(size)}, ссылка живёт ~1 ч")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m orchestrator.core.services.bags",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--api", default=DEFAULT_API)
    p.add_argument("--root", default=env_root(), help="каталог бэгов (ORC_BAGS_ROOT)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("list", help="бэги каталога за даты")
    s.add_argument("--since", required=True, help="YYYY-MM-DD")
    s.add_argument("--until", default="", help="YYYY-MM-DD включительно (по умолчанию = since)")
    s.add_argument("--vehicle", default="")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("topics", help="топики бэга без скачивания")
    s.add_argument("bag")
    s.add_argument("--grep", default="", help="подстрока топика")
    s.set_defaults(fn=cmd_topics)
    s = sub.add_parser("fetch", help="params/meta + сегменты топиков (окно — t0/t1)")
    s.add_argument("bag")
    s.add_argument(
        "topics", nargs="*", help="топики (objects/…, /engineering/…, vehicle/<VIN>/…); пусто — params и meta"
    )
    s.add_argument("--t0", default="", help="HH:MM:SS[.fff] UTC, ISO, epoch или +секунды от начала")
    s.add_argument("--t1", default="")
    s.add_argument("--pad", type=float, default=10.0, help="запас окна, с")
    s.add_argument("--max-gb", type=float, default=4.0)
    s.set_defaults(fn=cmd_fetch)
    s = sub.add_parser("url", help="presigned URL всего tar")
    s.add_argument("bag")
    s.set_defaults(fn=cmd_url)
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except BagError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
