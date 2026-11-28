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
// 5. (25.11, ревью сессий ADAS-55514/55323) read режется по целой строке с точной строкой продолжения
//    (раньше — посреди строки и без номера: модель перечитывала файл с начала, ~12 тыс. знаков за раз), а тот же
//    фрагмент того же файла в той же сессии, пока файл не менялся, второй раз не выдаётся — ссылка и offset дальше.
// 6. (25.11, ревью сессий ADAS-55514/55322: по 10–11 отказов shell за сессию, git tag — 6 попыток разной записью)
//    «Permission denied: shell» дополняется заменой для отклонённой команды и коротким белым списком:
//    «не пробуй» в instructions.md не работало — модель не связывала отказ с правилом.
//    28.11: подсказка не доходила вовсе (отказ — Permission.BlockedError внутри Tool.Error) — см. execute.after.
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

// read: «Read file <path>, lines A-B» + строки «N: текст». Режем по целой строке и говорим, откуда продолжать.
function cutRead(s, input) {
  if (typeof s !== "string" || s.length <= LIMIT) return s
  const lines = s.split("\n")
  let size = 0
  let last = 0
  let i = 0
  for (; i < lines.length; i++) {
    if (size + lines[i].length + 1 > LIMIT) break
    size += lines[i].length + 1
    const m = /^(\d+): /.exec(lines[i])
    if (m) last = Number(m[1])
  }
  const total = (/lines \d+-(\d+)/.exec(lines[0] || "") || [])[1]
  const path = (input && (input.path || input.filePath)) || "<файл>"
  const next = last ? last + 1 : 0
  return (
    lines.slice(0, i).join("\n") +
    `\n… [обрезано по ${LIMIT} знаков: показаны строки до ${last || "?"}${total ? ` из ${total}` : ""}. ` +
    (next ? `Продолжение — read {path: "${path}", offset: ${next}, limit: 200}. ` : "") +
    "Показанное уже у тебя — с начала не перечитывай; нужен кусок — grep -n и read с offset/limit]"
  )
}

// Повтор того же read (сессия, путь, offset, limit) при неизменном файле — ссылка вместо тела.
const seenReads = new Map() // sessionID -> Map(key -> {n, mtime})
function readKey(r) {
  const inp = r.input || {}
  if (!r.sessionID) return null
  if (/gitlab_file$/.test(r.tool)) {
    // файл чужой репы по ref — неизменен на коммите; ветка может сдвинуться, но в пределах сессии это редкость
    if (!inp.project || !inp.path) return null
    const key = `gl:${inp.project}|${inp.path}|${inp.ref || "HEAD"}|${inp.start || 1}|${inp.end || 0}`
    return { sid: r.sessionID, key, mtime: 0, path: `${inp.project}:${inp.path}@${inp.ref || "HEAD"}`, inp: { offset: inp.start, limit: inp.end } }
  }
  const path = inp.path || inp.filePath
  if (!path) return null
  let mtime = 0
  try {
    mtime = fs.statSync(path).mtimeMs
  } catch (e) {
    return null
  }
  return { sid: r.sessionID, key: `${path}|${inp.offset || 0}|${inp.limit || 0}`, mtime, path, inp }
}
function repeatRead(r) {
  const k = readKey(r)
  if (!k) return ""
  let m = seenReads.get(k.sid)
  if (!m) {
    if (seenReads.size > 200) seenReads.delete(seenReads.keys().next().value)
    m = new Map()
    seenReads.set(k.sid, m)
  }
  const prev = m.get(k.key)
  m.set(k.key, { n: (prev ? prev.n : 0) + 1, mtime: k.mtime })
  if (!prev || prev.mtime !== k.mtime) return ""
  const from = k.inp.offset && k.inp.offset > 1 ? `с строки ${k.inp.offset}` : "с начала"
  return (
    `[этот фрагмент ${k.path} (${from}${k.inp.limit ? `, limit ${k.inp.limit}` : ""}) уже выдан в этой сессии ` +
    "и файл с тех пор не менялся — смотри выше. Нужно дальше — read с большим offset; нужна строка — grep -n]"
  )
}

// Отказ shell по белому списку → чем заменить именно эту команду.
const SHELL_SUBST = [
  [/(^|[;&|]\s*)git\s+-C\b/, "git -C <клон> → cd <клон> && git …, или tools.orcgitlab.git_read({repo, args})"],
  [/(^|[;&|]\s*)git\s+(fetch|checkout|switch|reset|commit|push|pull|stash|clean|tag\s+\w)/, "запись в git — не твоя: правки делай edit/write, коммит и push делает оркестратор"],
  [/(^|[;&|]\s*)(sed|awk)\b/, "sed/awk → диапазон файла: read {path, offset, limit}; фильтр строк: rg/grep + cut/sort"],
  [/(^|[;&|]\s*)(python3?|node|perl|bash|sh)\b/, "интерпретаторы запрещены: JSON → jq; счёт/фильтр → rg -c, wc, sort|uniq -c; данные бэга → tools.orcbags.*"],
  [/(^|[;&|]\s*)grep\s+-[a-zA-Z]*r/, "рекурсивный grep → инструмент grep (pattern, path, include) или rg -n <шаблон> <клон>"],
  [/(^|[;&|]\s*)(od|xxd|hexdump|strings)\b/, "бинарные дампы недоступны: формат сообщения — по proto/pod в коде, данные бэга — tools.orcbags.*"],
  [/(^|[;&|]\s*)(make|cmake|ctest|conan|ninja|\.\/|build\/)/, "сборка/тесты/запуск → tools.orcgitlab.build_check({path: <репа>})"],
  [/\$HOME|\benv\b|printenv|\/root\/|\.conan2|secrets|tokens\.json/, "окружение, домашние каталоги, conan-кэш и секреты закрыты: зависимость — tools.orcgitlab.gitlab_file/gitlab_grep по её репе"],
  [/(^|\s)(>|>>|tee)\s/, "запись в файл из shell запрещена — edit/write"],
  [/\b(for|while)\b.*\bdo\b/, "циклы в shell запрещены — одна команда на вызов, перечень — rg -l / git ls-files"],
]
const SHELL_OK =
  "Разрешено (только чтение): cd <каталог> && git log|show|diff|status|blame|ls-files|ls-tree|cat-file|merge-base|rev-parse|describe|rev-list|branch|" +
  "tag -l/--contains|submodule status|for-each-ref; " +
  "rg, grep (без -r), ls, cat, head, tail, wc, sort, uniq, cut, tr, nl, stat, file, tree, du, diff, cmp, comm, jq, column, echo, which, realpath; пайп в head/tail/grep/wc."
function shellRefusal(cmd) {
  const subst = SHELL_SUBST.filter(([re]) => re.test(cmd)).map(([, t]) => "• " + t)
  return (
    "\n[отклонено белым списком shell. " +
    (subst.length ? "Замена:\n" + subst.join("\n") + "\n" : "") +
    SHELL_OK +
    " Ту же команду в другой записи не повторяй — бери замену или MCP-инструмент]"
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

// 26.11 (ревью сессий 25.11, 55526): 43 одиночных edit — 12 подряд в одном файле, 15 в тесте; правило «соседние
// правки одним edit» из промпта не держится. Третья правка того же файла подряд (без других инструментов между) —
// напоминание в ответе edit, один раз на серию.
const editStreak = new Map() // sessionID -> {file, n}
const EDIT_NUDGE_AT = 3
function editNudge(r) {
  if (!r || !r.sessionID) return ""
  if (r.tool !== "edit") {
    editStreak.delete(r.sessionID)
    return ""
  }
  const inp = r.input || {}
  const file = String(inp.filePath || inp.path || "")
  const cur = editStreak.get(r.sessionID)
  const n = cur && cur.file === file ? cur.n + 1 : 1
  editStreak.set(r.sessionID, { file, n })
  if (n !== EDIT_NUDGE_AT) return ""
  return (
    `\n[${n}-я правка ${file.split("/").pop()} подряд: соседние изменения одного файла — одним edit с большим ` +
    "oldString (весь блок от первой до последней правки), или write, если меняешь большую часть файла. Не дроби построчно]"
  )
}

// 26.11 (ревью сессий 25.11, 55526): read заголовка appware в задаче по navigation подставил AGENTS.md appware
// (13,8 тыс. знаков) — правила чужой репы, задача их не касается. Репы задачи — те .orc/<репа>, что названы в
// промптах оркестратора (сообщения user, кроме самих подстановок); AGENTS.md другой репы из .orc в запрос к модели
// не идёт — строка-ссылка вместо текста. В сессии сообщение остаётся (экспорт его покажет), режем только запрос.
const INSTR = /^Instructions from: (\S+)/
const ORC_REPO = /\/?\.orc\/([\w.-]+)(?=\/|\s|$|[`'")])/g
function textOf(m) {
  if (typeof m.content === "string") return m.content
  return Array.isArray(m.content) ? m.content.map((c) => (c && c.type === "text" ? c.text || "" : "")).join("") : ""
}
function dropForeignInstructions(messages) {
  if (!Array.isArray(messages)) return messages
  const repos = new Set()
  for (const m of messages) {
    if (m.role !== "user") continue
    const t = textOf(m)
    if (INSTR.test(t)) continue
    for (const x of t.matchAll(ORC_REPO)) repos.add(x[1])
  }
  if (!repos.size) return messages // не знаем репы задачи — ничего не трогаем
  return messages.map((m) => {
    if (m.role !== "user") return m
    const t = textOf(m)
    const hit = t.match(INSTR)
    if (!hit) return m
    const repo = ([...hit[1].matchAll(/\/\.orc\/([\w.-]+)\//g)].pop() || [])[1] // последняя .orc/<репа> в пути
    if (!repo || repos.has(repo)) return m
    const note = `[AGENTS.md репы ${repo} не подставлен: правила соседней репы, задача — ${[...repos].join(", ")}. ` +
      `Нужны — read ${hit[1]}]`
    return { ...m, content: typeof m.content === "string" ? note : [{ type: "text", text: note }] }
  })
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
    if (ctx.session && ctx.session.hook) {
      await ctx.session.hook("context", async (a) => {
        try {
          debug({ context: (a && a.messages || []).map((m) => m.role + ":" + textOf(m).slice(0, 120)) })
          if (a && Array.isArray(a.messages)) a.messages = dropForeignInstructions(a.messages)
        } catch (e) {
          debug({ contextError: String(e) }) // фильтр вспомогательный — ход не роняем
        }
      })
    }
    await ctx.tool.hook("execute.before", async (r) => {
      debug({ before: r && r.tool, input: r && r.input })
      if (!r || r.tool !== "execute") return
      const code = String((r.input && r.input.code) || "")
      const names = [...new Set([...code.matchAll(/tools\.(orc[a-z]+)\./g)].map((m) => m[1]))]
      if (names.length) await waitMcp(ctx, names)
    })
    await ctx.tool.hook("execute.after", (r) => {
      debug({ tool: r && r.tool, status: r && r.status, result: r && r.result })
      if (r && r.status === "error" && (r.tool === "shell" || r.tool === "bash")) {
        const msg = String((r.error && (r.error.message || r.error)) || "")
        // 28.11: отказ приходит как Tool.Error «Unable to execute command: …» с вложенным Permission.BlockedError,
        // а модель видела только «Permission denied: shell» — подсказка не дошла ни разу (0 из 160 отказов за 3 дня).
        // Текст модели строится из вложенной ошибки, поэтому её убираем, а подсказку пишем в message того же объекта
        // (заменить объект нельзя — harness его бросает дальше: «yield* W.error»). Проверено живым ходом.
        const blocked =
          (r.error && r.error.error && r.error.error._tag === "Permission.BlockedError") ||
          /permission denied|rejected|not allowed/i.test(msg)
        if (blocked && !msg.includes("[отклонено белым списком")) {
          const text = "Permission denied: shell" + shellRefusal(String((r.input && r.input.command) || ""))
          try {
            r.error.message = text
            delete r.error.error
          } catch (e) {
            debug({ refusalError: String(e) })
          }
        }
        return
      }
      const nudge = r && r.status !== "error" ? editNudge(r) : ""
      if (!r || r.status === "error" || !r.result) return
      const res = r.result
      if (r.tool === "edit") {
        const extra = (Array.isArray(res.content) ? editPatch(res) : "") + nudge
        if (!extra || !Array.isArray(res.content)) return
        const c = res.content.slice()
        const i = c.findIndex((x) => x && x.type === "text")
        if (i >= 0) c[i] = { ...c[i], text: c[i].text + extra }
        r.result = { ...res, content: c }
        return
      }
      if (!(TOOLS.has(r.tool) || /^orc[a-z]+_/.test(r.tool))) return
      const out = { ...res }
      if (/gitlab_file$/.test(r.tool)) {
        const again = repeatRead(r)
        if (again) {
          const out2 = { ...res }
          if (typeof res.output === "string") out2.output = again
          if (Array.isArray(res.content))
            out2.content = res.content.map((c) => (c && c.type === "text" ? { ...c, text: again } : c))
          r.result = out2
          return
        }
      }
      if (r.tool === "read") {
        const again = repeatRead(r)
        const fix = (t) => (again ? again : cutRead(t, r.input))
        if (typeof res.output === "string") out.output = fix(res.output)
        if (Array.isArray(res.content))
          out.content = res.content.map((c) => (c && c.type === "text" ? { ...c, text: fix(c.text) } : c))
        r.result = out
        return
      }
      if (typeof res.output === "string") out.output = cut(res.output)
      if (Array.isArray(res.content))
        out.content = res.content.map((c) => (c && c.type === "text" ? { ...c, text: cut(c.text) } : c))
      r.result = out
    })
  },
}
