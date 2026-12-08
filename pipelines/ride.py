"""Накат — выключенные джобы; накат по просьбе идёт заданием ride.merge в work (pipelines/work).

    ride_bot:    пост бота наката -> мои готовые и помеченные работы -> задания ride.merge
    aw_ride:     пост ~adas-aw -> MR из треда (гейт: апрувы, CI, ABI) -> ветка appware, пакет, MR в накат adcu
    ride_review: беги наката -> разбор по ехавшим задачам -> правки в MR / итог в канал
    rides:       заезды -> разбор
"""
from orchestrator.agents.care.ride import aw_ride as AW
from orchestrator.agents.care.ride import ride_bot as RB
from orchestrator.agents.care.ride import ride_review as RR
from orchestrator.agents.care.ride import rides as RI
from orchestrator.core import ForEach, Limit, registry

ride_bot = registry.pipeline(
    "ride_bot", [RB.poll, ForEach(RB.one, on_error="collect"), RB.report], "Пост наката: мои работы в ветку наката"
)
aw_ride = registry.pipeline("aw_ride", [AW.select, ForEach(AW.one, on_error="collect")], "Накат AW")
ride_review = registry.pipeline(
    "ride_review", [RR.select, ForEach(RR.one, on_error="collect"), RR.announce], "Разбор бегов наката по задачам"
)
rides = registry.pipeline(
    "rides", [RI.select, Limit("rides.max_per_run", 2), ForEach(RI.one, on_error="collect"), RI.report], "Заезды"
)
