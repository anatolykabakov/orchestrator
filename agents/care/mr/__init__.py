"""care.mr — доводка MR: ревью, CI и ребейз, слияние, линт, пины и сабмодули, сценарии рутины, предпроверка."""

from orchestrator.agents.care.mr import (  # noqa: F401 — регистрация в реестре
    review,
    pipeline,
    merge,
    lint,
    bump_deps,
    dep_pin,
    subdrift,
    scenarios,
    precheck,
)
