"""Доводка моих MR до мержабельного: детерминированно, модель — только на код.

    wake / полный обход -> мои MR (не пустые, не на паузе), которым нужен хоть один шаг -> cap
      -> (на MR: первый нужный шаг — subfollow · subdrift · rebase · bump · play · retry_job · ci) -> отчёт

Порядок шагов — несущий: один шаг за прогон, после него CI перезапустится на новом head.
- subfollow / subdrift — указатели подмодулей: за MR подмодуля; откат ботом CI — вернуть;
- rebase — через API GitLab; конфликт — merge target, dev по конфликтным файлам, сборка (local_lock), merge-fix;
- bump — пин @atom/mr-N на сборку head источника (dep_pin.head_build), lock — local_lock; не вышел — дальше;
- play / retry_job — ручные джобы из fix_pipeline.play_manual, повтор инфра-сбоя;
- ci — lock-check -> conan-lock-update · линт -> code-style-apply · код -> dev, посадка work.land.
"""

from orchestrator.agents.care.mr import pipeline as FP
from orchestrator.core import ForEach, Limit, registry

fix_pipeline = registry.pipeline(
    "fix_pipeline",
    [FP.select_mrs, Limit("review.max_mrs_per_run", 3), ForEach(FP.fix_pipeline_one, on_error="collect"), FP.report],
    "Мои MR до мержабельного: ребейз, пины, кнопки CI, retry, починка кода",
)
