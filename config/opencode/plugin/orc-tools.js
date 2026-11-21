// Плагин opencode 2.x для ходов оркестратора (default {id, setup(ctx)}; хуки ctx.tool.hook — найдены по коду
// opencode 2.2.5, в типах @opencode-ai/plugin их нет).
//
// 1. Обрезка огромных ответов shell / grep / glob (ревью сессий 21.11: `grep -rn …` вернул 51 тыс. знаков одним
//    ответом — контекст 165k → 188k токенов): модель видит начало и подсказку сузить запрос.
// 2. Ожидание MCP перед execute: при старте хода серверы orcgitlab / orcbags ещё подключаются, и первый вызов
//    `tools.orcgitlab.*` в ~10% ходов падал «Unknown tool» (21 из 200 трасс 21.11). Перед execute, который
//    обращается к tools.orc…, ждём (до 20 с), пока нужные серверы станут connected.
const LIMIT = 12000
const TOOLS = new Set(["bash", "shell", "grep", "glob"])
const WAIT_MS = 20000

function cut(s) {
  if (typeof s !== "string" || s.length <= LIMIT) return s
  const lines = s.split("\n").length
  return (
    s.slice(0, LIMIT) +
    `\n… [обрезано: показано ${LIMIT} из ${s.length} знаков, всего строк ${lines}. ` +
    "Сузь запрос: путь или --include, grep -l / -c, | head -n 50, read с offset/limit]"
  )
}

async function waitMcp(ctx, names) {
  const t0 = Date.now()
  while (Date.now() - t0 < WAIT_MS) {
    try {
      const data = (await ctx.mcp.list()).data || []
      const ok = new Set(data.filter((s) => s.status && s.status.status === "connected").map((s) => s.name))
      if (names.every((n) => ok.has(n))) return
    } catch (e) {
      return // нет API — не мешаем ходу
    }
    await new Promise((r) => setTimeout(r, 250))
  }
}

export default {
  id: "orc-tools",
  setup: async (ctx) => {
    await ctx.tool.hook("execute.before", async (r) => {
      if (!r || r.tool !== "execute") return
      const code = String((r.input && r.input.code) || "")
      const names = [...new Set([...code.matchAll(/tools\.(orc[a-z]+)\./g)].map((m) => m[1]))]
      if (names.length) await waitMcp(ctx, names)
    })
    await ctx.tool.hook("execute.after", (r) => {
      if (!r || r.status === "error" || !TOOLS.has(r.tool) || !r.result) return
      const res = r.result
      const out = { ...res }
      if (typeof res.output === "string") out.output = cut(res.output)
      if (Array.isArray(res.content))
        out.content = res.content.map((c) => (c && c.type === "text" ? { ...c, text: cut(c.text) } : c))
      r.result = out
    })
  },
}
