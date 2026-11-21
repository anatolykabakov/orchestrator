// Обрезка огромных ответов shell / grep / glob (ревью сессий 21.11: `grep -rn … --include='*.md'` вернул 51 тыс.
// знаков одним ответом — контекст 165k → 188k токенов). Модель видит начало и подсказку сузить запрос.
// opencode 2.x: плагин — default {id, setup(ctx)}; хук ctx.tool.hook("execute.after"), вывод — r.result.output /
// r.result.content[] (найдено по коду opencode 2.2.5, в типах @opencode-ai/plugin его нет).
const LIMIT = 12000
const TOOLS = new Set(["bash", "shell", "grep", "glob"])

function cut(s) {
  if (typeof s !== "string" || s.length <= LIMIT) return s
  const lines = s.split("\n").length
  return (
    s.slice(0, LIMIT) +
    `\n… [обрезано: показано ${LIMIT} из ${s.length} знаков, всего строк ${lines}. ` +
    "Сузь запрос: путь или --include, grep -l / -c, | head -n 50, read с offset/limit]"
  )
}

export default {
  id: "orc-truncate",
  setup: async (ctx) => {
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
