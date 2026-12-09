"""ci — довести СВОЙ MR до мёржабл (пайплайн fix_pipeline, оглавление — pipelines/fix_pipeline.py).

Модули — по стадиям, в порядке шагов (one.STEPS):
  queue      — что брать: мои MR, которым нужен хоть один шаг, не на паузе;
  submodules — указатели подмодулей: за MR подмодуля (subfollow), откатанные ботом CI (subdrift);
  rebase     — нужен ли ребейз и сам ребейз (серверный / локальный с lockfile'ами);
  merge      — конфликт в коде: merge target, модель разрешает, lock, сборка, ремонт, push;
  bump       — пины пакетов (bump_deps);
  jobs       — ручные джобы (play_manual) и перезапуск упавших по стенду (retry_jobs);
  ci         — красный CI: lock-update, общая поломка, инфра-retry, lint;
  code_fix   — код-поломка → ход кодера в сессии задачи → land.land;
  bump_deps, dep_pin, subdrift, lint, scenarios — шаги CI, общие с задачами и чатом;
  one        — таблица шагов, сценарий для одного MR и его правила;
  models / report — итог хода (Outcome со status), журнал, «❗ к тебе», итог прогона.
"""
