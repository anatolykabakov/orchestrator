"""Боевой GitLab-адаптер — PAT (PRIVATE-TOKEN), по контракту FakeGitlab (план «граница MVP↔прод»).

Та же авторизация, что у local_coder: PAT из env ATOM_GITLAB_PAT или
~/.services_data_cache/tokens.json. Чтение всегда; запись — только через acting-гейт
в агенте (здесь методы просто вызывают API, решение «писать ли» принимает ctx.acting).

Реализация разнесена по core/services/gitlab_api/ (транспорт и кэш, модель MR, выборки, файлы,
CI, запись); этот модуль — фасад: GitlabLive и прежние имена модуля импортируются отсюда.
"""

from __future__ import annotations

from orchestrator.core.services.gitlab_api.base import GITLAB, GitlabBase, _pat, _Pat, iso_ts
from orchestrator.core.services.gitlab_api.ci import CiMixin, trace_errors
from orchestrator.core.services.gitlab_api.files import RepoFilesMixin
from orchestrator.core.services.gitlab_api.mr_model import MrModelMixin
from orchestrator.core.services.gitlab_api.queries import MrQueriesMixin
from orchestrator.core.services.gitlab_api.write import WriteMixin


class GitlabLive(MrModelMixin, MrQueriesMixin, RepoFilesMixin, WriteMixin, CiMixin, GitlabBase):
    """Duck-typed под FakeGitlab. targets — список URL/ref, которые отдаёт open_mrs."""

    def __init__(self, targets: list[str] | None = None, pat: str | None = None):
        self.cli = _Pat(GITLAB, pat or _pat())
        self.targets = targets or []
        self._me = None
        # журнал действий процесса — для тестов и отладки; демон живёт днями: последние 100, а не всё (27.11, ревью)
        from collections import deque

        self.replies: deque = deque(maxlen=100)
        self.resolved: deque = deque(maxlen=100)
        self.descriptions: dict[str, str] = {}
        self.rebased: deque = deque(maxlen=100)
        self.retried: deque = deque(maxlen=100)
        self.played: deque = deque(maxlen=100)
