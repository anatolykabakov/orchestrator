// Плагин opencode 2.x для ходов оркестратора (default {id, setup(ctx)}; хуки ctx.tool.hook — найдены по коду
// opencode 2.2.5, в типах @opencode-ai/plugin их нет). Хук after получает {tool, input, status, result};
// текст, который видит модель, — result.content[].text (у edit/execute result.output — объект).
//
// 1. Обрезка огромных ответов shell / grep / glob (ревью сессий 21.11: `grep -rn …` вернул 51 тыс. знаков одним
//    ответом — контекст 165k → 188k токенов): модель видит начало и подсказку сузить запрос.
// 2. (22.11) Та же обрезка для MCP: вызов из execute приходит в хук отдельным инструментом orcgitlab_* /
//    orcbags_* (jira_issue 36 тыс., bag_stats 47 тыс., mr_diff 45 тыс. — ревью сессий).
// 3. Ожидание MCP перед execute: при старте хода серверы orcgitlab / orcbags ещё подключаются, и первый вызов
//    `tools.orcgitlab.*` падал «Unknown tool». Перед execute, который обращается к tools.orc…, ждём (до 20 с),
//    пока нужные серверы станут connected. Полностью не спасает (22.11 видели и после ожидания) — правило
//    повтора в instructions.md остаётся.
// 4. (22.11) Ответ edit — с diff правки (result.output.files[].patch, ±3 строки контекста): «Edited … (1
//    replacement)» без контекста — модель перечитывала файл целиком после каждой правки (stand_test.cpp ×5).
// Отладка: ORC_PLUGIN_DEBUG=<файл> — пишет, что пришло в хуки.
import fs from "node:fs"

const LIMIT = 12000
const TOOLS = new Set(["bash", "shell", "grep", "glob", "read"])  // read — 23.11: целиком 35 тыс. знаков (publishers.md)
const WAIT_MS = 20000
const PATCH_MAX = 2500

function cut(s) {
  if (typeof s !== "string" || s.length <= LIMIT) return s
  const lines = s.split("\n").length
  return (
    s.slice(0, LIMIT) +
    `\n… [обрезано: показано ${LIMIT} из ${s.length} знаков, всего строк ${lines}. ` +
    "Сузь запрос: путь или --include, grep -l / -c, | head -n 50, read с offset/limit, параметры инструмента]"
  )
}

function editPatch(res) {
  const files = (res && res.output && Array.isArray(res.output.files) && res.output.files) || []
  const body = files
    .map((f) => String(f.patch || "").replace(/^Index:.*\n=+\n/m, ""))
    .join("\n")
    .trim()
  if (!body || body.length > PATCH_MAX) return ""
  return "\nDiff правки (файл не перечитывай для проверки):\n" + body
}

function debug(rec) {
  if (!process.env.ORC_PLUGIN_DEBUG) return
  try {
    fs.appendFileSync(process.env.ORC_PLUGIN_DEBUG, JSON.stringify(rec) + "\n")
  } catch (e) {}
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
      debug({ before: r && r.tool, input: r && r.input })
      if (!r || r.tool !== "execute") return
      const code = String((r.input && r.input.code) || "")
      const names = [...new Set([...code.matchAll(/tools\.(orc[a-z]+)\./g)].map((m) => m[1]))]
      if (names.length) await waitMcp(ctx, names)
    })
    await ctx.tool.hook("execute.after", (r) => {
      debug({ tool: r && r.tool, status: r && r.status, result: r && r.result })
      if (!r || r.status === "error" || !r.result) return
      const res = r.result
      if (r.tool === "edit") {
        const extra = Array.isArray(res.content) ? editPatch(res) : ""
        if (!extra) return
        const c = res.content.slice()
        const i = c.findIndex((x) => x && x.type === "text")
        if (i >= 0) c[i] = { ...c[i], text: c[i].text + extra }
        r.result = { ...res, content: c }
        return
      }
      if (!(TOOLS.has(r.tool) || /^orc[a-z]+_/.test(r.tool))) return
      const out = { ...res }
      if (typeof res.output === "string") out.output = cut(res.output)
      if (Array.isArray(res.content))
        out.content = res.content.map((c) => (c && c.type === "text" ? { ...c, text: cut(c.text) } : c))
      r.result = out
    })
  },
}
