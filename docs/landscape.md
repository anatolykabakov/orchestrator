# Похожие роботы-разработчики — обзор (26.11.2026)

Зачем: понять, есть ли готовые аналоги оркестратора, чем он отличается и что можно у них взять.
Источник — поиск в интернете; это в основном блоги вендоров и сравнения, заявления не проверены руками.

**Итог:** целиком аналога нет — инструмента, где локальная модель работает демоном, сама ведёт задачи, отвечает на
ревью и чинит CI, в поиске не нашлось. Отдельные куски закрыты разными продуктами.

## Что есть

### Тикет → MR (ближе всего по замыслу)
- **GitLab Duo Agent Platform** (коммерческий, внутри GitLab) — главный ориентир для сравнения:
  - Developer Flow с 19.0 (май 2026) ведёт весь жизненный цикл MR, не только «задача → MR»;
  - готовый flow **Fix CI/CD Pipeline**: читает логи джоб, коды выхода и открывает MR с фиксом; обрабатывает только
    последние 150 КиБ лога; рекомендуют agent configuration file с описанием тулчейна проекта;
  - работает с self-hosted моделями (GA с 18.8); что fix-pipeline проверен на них — не подтверждено.
  - Аналог нашего конвейера задач (`agents/task.py`) и `fix-pipeline`.
- **Devin** — коммерческий, Jira + GitLab.
- **ticketagent.dev** — тикет Jira → Claude пишет код, гоняет тесты, открывает PR и сам ревьюит; self-host бесплатно,
  v0.1, под GitHub.
- **GitHub Copilot coding agent** — назначил issue → PR через Actions; только GitHub.

### Агенты-исполнители («руки»)
- **OpenHands** (MIT, 1.0 — апрель 2026; песочница-контейнер на задачу), **SWE-agent** (2.0), **OpenCode** (его
  использует оркестратор). Это исполнители с инструментами; событийности, ожиданий и состояния между запусками у них
  нет — это и делает оркестратор.
- **Bernstein, Emdash** — открытые оркестраторы нескольких агентов: план → мерж, задачи из Jira/GitLab/Linear.

### Ревью MR на локальной модели
- **PR-Agent** — `/review`, `/improve`, Ollama/vLLM; в CI-режиме GitLab не получает события комментариев.
- **Kodus** (AGPLv3) — self-hosted ревью, отслеживает неисправленные замечания и закрывает их, когда фикс пришёл в
  следующем MR.
- **Merlin** — ревью в CI, инлайн-комментарии, 5 платформ включая GitLab, Ollama.
- Самодельный «`@agent fix`» (DEV Community) — по комментарию в PR правит, гоняет линтер, пушит; облачный Gemini +
  GitHub Actions. Ближе всего к нашему `gitlab-comments`.

## Чем оркестратор отличается
- Один демон с памятью: ledger, ожидания «ждём MR/сборку/тег» (`open_items`), события будят задачу и она
  продолжается (`continuation`). У аналогов — разовый запуск на событие.
- Локальная модель, закрытый контур (proxychains/туннель), ничего не уходит в облако.
- Доменные инструменты: conan-пины и lock-файлы, `dep_pin`, бэги и replay, `node_health`.
- Mattermost как интерфейс владельца и правило «публикации от моего имени — только с OK».

## Что взять
1. **Хвост лога CI** (Duo, 150 КиБ) — подтверждает подход `red_excerpt`; их agent configuration file с тулчейном
   проекта — посмотреть, нельзя ли свести к нему наши `config/verify` и рунбуки.
2. **Неисправленные замечания** (Kodus) — отслеживать замечания ревью, не закрытые последующими MR; у нас нет.
3. **Лимит шума ревью** — советуют ≤5–10 инлайн-замечаний на MR; проверить предел в `mr-review`.
4. **Песочница на задачу** (OpenHands) — изоляция исполнения: агент физически не видит токены; сильный ответ на дыры
   прав (`git_read`, shell-права opencode — ревью 26.11, п.1–2).

## Источники
- [9 Open-Source Agent Orchestrators for AI Coding (2026)](https://www.augmentcode.com/tools/open-source-agent-orchestrators)
- [Best AI PR Automation Tools 2026](https://www.augmentcode.com/tools/best-ai-pr-automation-tools)
- [ticketagent.dev](https://ticketagent.dev/)
- [GitLab 19.0 Developer Flow](https://nerova.ai/news/gitlab-19-0-developer-flow-merge-request-agents-may-2026)
- [GitLab Fix CI/CD Pipeline Flow](https://docs.gitlab.com/user/duo_agent_platform/flows/foundational_flows/fix_pipeline/)
- [GitLab Duo Agent Platform](https://docs.gitlab.com/user/duo_workflow)
- [Duo Self-Hosted offline deployment](https://docs.gitlab.com/administration/gitlab_duo_self_hosted/offline_deployment/)
- [GitLab AI Code Review options 2026](https://www.robinreview.dev/blog/gitlab-ai-code-review/)
- [Self-Hosted AI Code Review for MRs](https://eurokommerz.at/blog/self-hosted-ai-code-review-merge-requests/)
- [OpenCode + GitLab CI reviews](https://www.auroria.io/automated-llm-code-reviews-with-opencode-and-gitlab-ci-cd/)
- [deepsense.ai — Junior developer is an agent](https://deepsense.ai/blog/your-next-junior-developer-is-an-agent-coding-tasks-prs-tests-automated/)
- [kodus-ai](https://github.com/kodustech/kodus-ai)
- [merlin-ai-code-review](https://github.com/Arunachalamkalimuthu/merlin-ai-code-review)
- [Agent to fix PR comments (DEV)](https://dev.to/harishrsk/i-built-an-autonomous-ai-agent-to-fix-my-pr-comments-so-i-dont-have-to-436h)
- [Local LLM code review in CI/CD](https://www.promptquorum.com/power-local-llm/local-llm-code-review-ci-cd)
- [pr-agent](https://github.com/dannysteenman/pr-agent)
- [OpenHands — best coding agents 2026](https://www.openhands.dev/blog/best-coding-agents)
- [OpenHands — open-source agents 2026](https://www.openhands.dev/blog/open-source-ai-coding-agents)
- [Open-source coding agents 2026 (DEV)](https://dev.to/jovan_chan_9500711396d4e6/open-source-coding-agents-2026-which-one-to-run-5g14)
- [The Autonomous Developer](https://trilogyai.substack.com/p/the-autonomous-developer)
- [Background coding agents](https://ssojet.com/blog/background-coding-agents)
