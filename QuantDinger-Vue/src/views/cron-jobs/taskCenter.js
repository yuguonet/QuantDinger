// ══════════════════════════════════════════════════════════
// views/cron-jobs/taskCenter.js — 任务中心共享常量与纯函数
// 作用：形态/状态元数据、trigger_spec ⇄ 表单映射、cron 表达式校验与下次触发预览、
//       危险动作识别、运行史标记工具。供 index.vue 与 components/ 下各组件共用。
// 坑点：
//  1. trigger_spec 字段口径以契约 §B（schema_version=1）为准：type 七型、cron 5 段支持
//     `|` 多段、周字段 7=周日须归一化为 0（审计 M7）、at 为 "YYYY-MM-DD HH:mm"。
//  2. 日(dom)+周(dow) 同时限定时按 AND 语义（审计 L11，与标准 cron 的 OR 不同），
//     预览逻辑必须跟后端一致，否则"下次触发"会骗人。
//  3. 本文件只做「预览/校验辅助」，真校验在后端（契约：非法即拒绝，不猜）。
//  4. 运行史的预警态/风控拒绝原因字段后端尚未定型（eval_trace JSONB），
//     这里做多候选字段的容错识别，见 isPreviewRun / riskRejectReason。
// 来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
// ══════════════════════════════════════════════════════════
import moment from 'moment'

// ── 形态元数据（七型）─────────────────────────────────────

export const TASK_TYPES = [
  { value: 'cron', label: '定时周期', icon: 'clock-circle', color: '#1890ff', desc: 'cron 表达式定时触发，支持 | 多段与工作日语义' },
  { value: 'interval', label: '固定间隔', icon: 'hourglass', color: '#13c2c2', desc: '每隔 N 秒循环触发一次' },
  { value: 'once', label: '单次时间点', icon: 'field-time', color: '#722ed1', desc: '指定未来时刻触发一次（≤365 天）' },
  { value: 'price', label: '价格条件', icon: 'stock', color: '#fa8c16', desc: '行情字段满足阈值即触发（tick 条件扫描）' },
  { value: 'indicator', label: '技术形态', icon: 'line-chart', color: '#eb2f96', desc: '指标/形态表达式命中即触发（如 MA 上穿）' },
  { value: 'agent', label: 'Agent 分析', icon: 'robot', color: '#52c41a', desc: 'Agent 分析结论满足过滤条件时触发' },
  { value: 'event', label: '事件驱动', icon: 'thunderbolt', color: '#faad14', desc: '数据事件（mark_event）就绪时触发' }
]

export const TASK_TYPE_MAP = TASK_TYPES.reduce((m, t) => { m[t.value] = t; return m }, {})

// ── 运行史元数据（契约 §D qd_job_runs）────────────────────

export const RUN_STATUS = {
  ok: { label: '成功', color: 'green' },
  error: { label: '失败', color: 'red' },
  skipped: { label: '跳过', color: 'default' },
  blocked: { label: '风控拒绝', color: 'orange' },
  undecidable: { label: '条件未定', color: 'purple' }
}

export const TRIGGER_SOURCE = {
  cron: '定时',
  catchup: '补跑',
  manual: '手动',
  data_event: '数据事件',
  agent_event: 'Agent 事件',
  market_event: '行情事件'
}

export const DATA_QUALITY = {
  confirmed: { label: '数据正常', color: 'green' },
  degraded: { label: '数据存疑', color: 'orange' },
  blocked: { label: '数据缺失', color: 'red' }
}

// ── 条件表达式 DSL 词表（契约 §C，供 ExpressionEditor 辅助输入）──

export const DSL_FIELDS = [
  { value: 'price', label: 'price（最新价）' },
  { value: 'open', label: 'open（开盘价）' },
  { value: 'high', label: 'high（最高价）' },
  { value: 'low', label: 'low（最低价）' },
  { value: 'close', label: 'close（收盘价）' },
  { value: 'volume', label: 'volume（成交量）' },
  { value: 'amount', label: 'amount（成交额）' },
  { value: 'pct_chg', label: 'pct_chg（涨跌幅%）' }
]

export const DSL_INDICATORS = [
  { value: 'MA(CLOSE,5)', label: 'MA(CLOSE,5) 5 均线' },
  { value: 'MA(CLOSE,20)', label: 'MA(CLOSE,20) 20 均线' },
  { value: 'EMA(CLOSE,12)', label: 'EMA(CLOSE,12)' },
  { value: 'MACD()', label: 'MACD()' },
  { value: 'RSI(14)', label: 'RSI(14)' },
  { value: 'BOLL(20)', label: 'BOLL(20)' }
]

export const DSL_SHAPE_OPS = [
  { value: 'CROSSUP(a,b)', label: 'CROSSUP(a,b) 上穿' },
  { value: 'CROSSDOWN(a,b)', label: 'CROSSDOWN(a,b) 下穿' }
]

export const DSL_STATUS_WORDS = [
  { value: 'ST', label: 'ST（ST 股）' },
  { value: 'ZT', label: 'ZT（涨停）' },
  { value: 'DT', label: 'DT（跌停）' },
  { value: 'SUSPENDED', label: 'SUSPENDED（停牌）' }
]

export const DSL_AGGREGATES = [
  { value: 'LIMIT_UP_COUNT()', label: 'LIMIT_UP_COUNT() 涨停家数' },
  { value: 'LIMIT_DOWN_COUNT()', label: 'LIMIT_DOWN_COUNT() 跌停家数' },
  { value: 'SECTOR_HOT()', label: 'SECTOR_HOT(板块) 板块热度' }
]

export const DSL_OPERATORS = ['and', 'or', 'not', '>', '>=', '<', '<=', '==', '!=', '+', '-', '*', '/', '(', ')']

// 事件名下拉建议（backend app/market_cn/auto/events.py::KNOWN_EVENTS 现值；
// 允许自定义输入——契约 §B event 字段不限于已知集）
export const KNOWN_EVENTS = ['daily_1d', 'minute_1m', 'lhb', 'fund_flow', 'index_fflow']

export const OP_CHOICES = [
  { value: '<=', label: '<=  小于等于' },
  { value: '>=', label: '>=  大于等于' },
  { value: '<', label: '<   小于' },
  { value: '>', label: '>   大于' },
  { value: '==', label: '==  等于' },
  { value: '!=', label: '!=  不等于' }
]

export const METRIC_CHOICES = [
  { value: 'price', label: 'price 最新价' },
  { value: 'open', label: 'open 开盘价' },
  { value: 'high', label: 'high 最高价' },
  { value: 'low', label: 'low 最低价' },
  { value: 'close', label: 'close 收盘价' },
  { value: 'volume', label: 'volume 成交量' },
  { value: 'amount', label: 'amount 成交额' },
  { value: 'pct_chg', label: 'pct_chg 涨跌幅%' }
]

// ── 通用小工具 ────────────────────────────────────────────

/** ISO 时间串 → 'YYYY-MM-DD HH:mm:ss' 展示 */
export function fmtTs (ts) {
  if (!ts) return ''
  return String(ts).replace('T', ' ').slice(0, 19)
}

/** Date → 本地 'YYYY-MM-DD HH:mm'（勿用 toISOString，UTC 会偏移） */
export function fmtDateLocal (d) {
  if (!d) return ''
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

/** 秒 → 人话时长 */
export function fmtDur (sec) {
  if (sec == null) return ''
  const s = Number(sec)
  if (!isFinite(s)) return String(sec)
  if (s < 60) return `${s} 秒`
  if (s < 3600) return `${Math.round(s / 60)} 分钟`
  if (s < 86400) return `${Math.round(s / 3600)} 小时`
  return `${Math.round(s / 86400)} 天`
}

export function jsonPretty (obj) {
  try {
    return JSON.stringify(obj, null, 2)
  } catch (e) {
    return String(obj)
  }
}

/**
 * 响应信封容错解包：现状口径混杂两种——
 *  扁平 {jobs:[...]}（routes/cron.py 一系）与 {code:1, data, msg}（community 一系）。
 * 新接口后端未冻结，这里统一容错取列表。
 */
export function unwrapList (res, key) {
  if (!res) return []
  if (Array.isArray(res)) return res
  if (Array.isArray(res[key])) return res[key]
  if (res.data && Array.isArray(res.data[key])) return res.data[key]
  if (Array.isArray(res.data)) return res.data
  return []
}

/** 错误文案统一提取（error / msg / message） */
export function errText (e) {
  const d = e && e.response && e.response.data
  return (d && (d.error || d.msg || d.message)) || (e && e.message) || '未知错误'
}

// ── 危险动作识别（live 交易类红色标识）────────────────────

/**
 * @returns {{live: boolean, hasFunction: boolean, hasTrade: boolean, hasAgentPrompt: boolean}}
 */
export function inspectActions (actions) {
  const list = Array.isArray(actions) ? actions : []
  return {
    live: list.some(a => a && a.type === 'trade' && a.mode === 'live'),
    hasTrade: list.some(a => a && a.type === 'trade'),
    hasFunction: list.some(a => a && a.type === 'function'),
    hasAgentPrompt: list.some(a => a && a.type === 'agent_prompt')
  }
}

// ── 运行史标记（字段未定型，容错识别）──────────────────────

/** 预警态：盘中命中、bar 未定型只放行 alert（设计 §4 两态语义） */
export function isPreviewRun (run) {
  if (!run) return false
  const t = run.eval_trace || {}
  return run.warning === true ||
    run.preview === true ||
    t.warning === true ||
    t.preview === true ||
    t.signal_state === 'preview' ||
    t.confirm_state === 'preview' ||
    t.confirm === 'pending'
}

/** 风控拒绝原因（run.status=blocked 时展示） */
export function riskRejectReason (run) {
  if (!run) return ''
  const t = run.eval_trace || {}
  const ar = Array.isArray(run.action_results) ? run.action_results : []
  const fromAction = ar.map(r => (r && (r.reason || r.reject_reason || r.error)) || '').filter(Boolean)[0]
  return run.risk_reason || run.blocked_reason || t.risk_reason || t.reject_reason || fromAction || run.error || ''
}

// ── trigger_spec 摘要（列表列展示）────────────────────────

export function describeTrigger (spec) {
  if (!spec) return ''
  const syms = (spec.symbols || []).join(',')
  switch (spec.type) {
    case 'cron': return `cron: ${spec.cron || ''}`
    case 'interval': return `每 ${fmtDur(spec.interval_sec)}`
    case 'once': return `单次 ${spec.at || ''}`
    case 'price': return `${syms} ${spec.metric} ${spec.op} ${spec.value}`
    case 'indicator': return `${syms} ${spec.expr || ''} (${spec.timeframe || ''})`
    case 'event': return `事件 ${spec.event || ''}`
    case 'agent': {
      const f = spec.agent_filter || {}
      return `Agent 结论「${f.conclusion || ''}」置信≥${f.min_confidence != null ? f.min_confidence : '-'}`
    }
    default: return spec.type || ''
  }
}

// ── cron 表达式：校验 + 下次触发预览 ──────────────────────

const DOW_NAMES = { sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6 }
const MONTH_NAMES = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12 }

function replaceNames (part, kind) {
  let p = part
  const map = kind === 'dow' ? DOW_NAMES : (kind === 'month' ? MONTH_NAMES : null)
  if (map) {
    Object.keys(map).forEach((name) => {
      p = p.replace(new RegExp(name, 'gi'), String(map[name]))
    })
  }
  return p
}

/**
 * 解析单个 cron 字段为值集合。
 * @returns {{set: Set<number>, isStar: boolean}}
 */
function parseCronField (field, min, max, kind) {
  const raw = String(field || '').trim().toLowerCase()
  const set = new Set()
  let isStar = true
  raw.split(',').forEach((piece) => {
    piece = piece.trim()
    if (!piece) throw new Error('cron 字段存在空段')
    if (piece === '*' || piece === '?') {
      for (let v = min; v <= max; v++) set.add(v)
      return
    }
    isStar = false
    const parts = piece.split('/')
    const step = parts[1] != null ? parseInt(parts[1], 10) : 1
    if (!isFinite(step) || step < 1) throw new Error(`步长非法: ${piece}`)
    const rangePart = replaceNames(parts[0], kind)
    let lo
    let hi
    if (rangePart === '*') {
      lo = min
      hi = max
    } else if (rangePart.indexOf('-') >= 0) {
      const seg = rangePart.split('-')
      lo = parseInt(seg[0], 10)
      hi = parseInt(seg[1], 10)
    } else {
      lo = parseInt(rangePart, 10)
      // `a/n` 语义：从 a 起到 max 每隔 n（APScheduler 口径）
      hi = parts[1] != null ? max : lo
    }
    if (!isFinite(lo) || !isFinite(hi) || lo < min || hi > max || lo > hi) {
      throw new Error(`字段值越界: ${piece}（允许 ${min}-${max}）`)
    }
    for (let v = lo; v <= hi; v += step) {
      // 周字段 7=周日归一化为 0（审计 M7）
      set.add(kind === 'dow' && v === 7 ? 0 : v)
    }
  })
  return { set, isStar }
}

/**
 * 校验 cron 表达式（支持 | 多段；5 段：分 时 日 月 周）。
 * @returns {{ok: boolean, error?: string, segs?: Array}}
 */
export function validateCronExpr (expr) {
  const segs = String(expr || '').split('|').map(s => s.trim()).filter(Boolean)
  if (!segs.length) return { ok: false, error: 'cron 表达式不能为空' }
  const parsed = []
  for (const seg of segs) {
    const parts = seg.split(/\s+/)
    if (parts.length !== 5) {
      return { ok: false, error: `「${seg}」需要 5 段（分 时 日 月 周），当前 ${parts.length} 段` }
    }
    try {
      parsed.push({
        minute: parseCronField(parts[0], 0, 59, 'min'),
        hour: parseCronField(parts[1], 0, 23, 'hour'),
        dom: parseCronField(parts[2], 1, 31, 'dom'),
        month: parseCronField(parts[3], 1, 12, 'month'),
        dow: parseCronField(parts[4], 0, 7, 'dow')
      })
    } catch (e) {
      return { ok: false, error: `「${seg}」${e.message}` }
    }
  }
  return { ok: true, segs: parsed }
}

function matchDomDow (seg, date) {
  const domHit = seg.dom.set.has(date.getDate())
  const dowHit = seg.dow.set.has(date.getDay())
  if (seg.dom.isStar && seg.dow.isStar) return true
  if (seg.dom.isStar) return dowHit
  if (seg.dow.isStar) return domHit
  // ⚠ 审计 L11：day+weekday 为 AND 语义（与标准 cron 的 OR 不同，后端取舍，预览须一致）
  return domHit && dowHit
}

/**
 * 计算下 count 次触发时刻（本地时区）。多段 `|` 取最早（OrTrigger 语义）。
 * @returns {Date[]}
 */
export function nextCronFires (expr, from = new Date(), count = 3) {
  const v = validateCronExpr(expr)
  if (!v.ok) return []
  const results = []
  const start = new Date(from.getTime())
  start.setSeconds(0, 0)
  const startMs = start.getTime() + 60000 // 严格向后（next_fire 边界语义）
  const limitDays = 800

  v.segs.forEach((seg) => {
    // 预计算该段匹配的「时:分」组合（≤1440 个）
    const hm = []
    seg.hour.set.forEach((h) => {
      seg.minute.set.forEach((m) => {
        hm.push({ h, m })
      })
    })
    hm.sort((a, b) => (a.h - b.h) || (a.m - b.m))
    const fires = []
    const day = new Date(startMs)
    day.setHours(0, 0, 0, 0)
    for (let d = 0; d < limitDays && fires.length < count; d++) {
      const cur = new Date(day.getTime() + d * 86400000)
      if (!seg.month.set.has(cur.getMonth() + 1)) continue
      if (!matchDomDow(seg, cur)) continue
      for (const t of hm) {
        const ts = cur.getTime() + t.h * 3600000 + t.m * 60000
        if (ts >= startMs) {
          fires.push(ts)
          if (fires.length >= count) break
        }
      }
    }
    results.push(...fires)
  })

  const uniq = Array.from(new Set(results)).sort((a, b) => a - b)
  return uniq.slice(0, count).map(ts => new Date(ts))
}

// ── 表单 ⇄ trigger_spec（契约 §B）─────────────────────────

/**
 * 向导表单 → 创建/更新请求体。
 * 兼容策略（报告有述）：trigger_spec 完整承载契约 §B 字段；同时把 DDL §D 的同名列
 * （trigger_mode/confirm_mode/priority/one_shot/max_fires_per_day/cooldown_sec 等）
 * 平铺到 body 顶层做「双写」，后端取哪份都能落列，多余键后端可忽略。
 */
export function buildJobPayload (form) {
  const spec = {
    schema_version: 1,
    type: form.type,
    trigger_mode: form.triggerMode,
    confirm: form.confirm,
    priority: form.priority
  }
  if (form.triggerMode === 'level') {
    spec.remind_interval_sec = form.remindIntervalSec
  }
  switch (form.type) {
    case 'cron':
      spec.cron = (form.cron || '').trim()
      break
    case 'interval':
      spec.interval_sec = form.intervalSec
      break
    case 'once':
      spec.at = form.at ? form.at.format('YYYY-MM-DD HH:mm') : ''
      break
    case 'price':
      spec.symbols = form.symbols
      spec.timeframe = form.timeframe
      spec.metric = form.metric
      spec.op = form.op
      spec.value = form.value
      spec.session = form.session
      break
    case 'indicator':
      spec.symbols = form.symbols
      spec.timeframe = form.timeframe
      spec.expr = (form.expr || '').trim()
      spec.session = form.session
      break
    case 'event':
      spec.event = (form.event || '').trim()
      break
    case 'agent':
      spec.agent_filter = {
        conclusion: (form.agentConclusion || '').trim(),
        min_confidence: form.agentMinConfidence
      }
      break
  }

  const actions = []
  form.actionTypes.forEach((t) => {
    if (t === 'alert') actions.push({ type: 'alert', channel: form.alertChannel })
    if (t === 'agent_prompt') actions.push({ type: 'agent_prompt', prompt: form.agentPrompt })
    if (t === 'function') actions.push({ type: 'function', function_path: form.functionPath })
    if (t === 'trade') {
      actions.push({
        type: 'trade',
        side: form.tradeSide,
        mode: form.tradeMode,
        amount: { kind: form.tradeAmountKind, value: form.tradeAmountValue }
      })
    }
  })

  const risk = {
    max_fires_per_day: form.maxFiresPerDay,
    cooldown_sec: form.cooldownSec,
    circuit_breaker: form.circuitBreaker
  }

  return {
    name: (form.name || '').trim(),
    trigger_spec: spec,
    condition: (form.condition || '').trim() || null,
    actions,
    risk,
    // ── DDL §D 同名列双写（防御性，见文件头）──
    one_shot: form.oneShot,
    enabled: true,
    trigger_mode: form.triggerMode,
    remind_interval_sec: form.triggerMode === 'level' ? form.remindIntervalSec : null,
    confirm_mode: form.confirm,
    priority: form.priority,
    max_fires_per_day: form.maxFiresPerDay,
    cooldown_sec: form.cooldownSec
  }
}

/** 编辑回填：任务记录 → 向导表单 */
export function jobToForm (job) {
  const spec = job.trigger_spec || {}
  const actions = Array.isArray(job.actions) ? job.actions : []
  const risk = job.risk || {}
  const find = (t) => actions.find(a => a && a.type === t) || null
  const alert = find('alert')
  const agentPrompt = find('agent_prompt')
  const fn = find('function')
  const trade = find('trade')

  return {
    name: job.name || '',
    type: spec.type || 'cron',
    cron: spec.cron || '',
    intervalSec: spec.interval_sec || 300,
    at: spec.at ? moment(spec.at, 'YYYY-MM-DD HH:mm') : null,
    symbols: spec.symbols || [],
    timeframe: spec.timeframe || '1m',
    session: spec.session || 'trading',
    expr: spec.expr || '',
    metric: spec.metric || 'price',
    op: spec.op || '<=',
    value: spec.value != null ? spec.value : null,
    event: spec.event || '',
    agentConclusion: (spec.agent_filter && spec.agent_filter.conclusion) || '',
    agentMinConfidence: (spec.agent_filter && spec.agent_filter.min_confidence != null) ? spec.agent_filter.min_confidence : 0.7,
    condition: job.condition || '',
    actionTypes: actions.map(a => a.type),
    alertChannel: (alert && alert.channel) || 'app',
    agentPrompt: (agentPrompt && agentPrompt.prompt) || '',
    functionPath: (fn && fn.function_path) || '',
    tradeSide: (trade && trade.side) || 'buy',
    tradeMode: (trade && trade.mode) || 'paper',
    tradeAmountKind: (trade && trade.amount && trade.amount.kind) || 'fixed_cash',
    tradeAmountValue: (trade && trade.amount && trade.amount.value) || 10000,
    maxFiresPerDay: risk.max_fires_per_day != null ? risk.max_fires_per_day : (job.max_fires_per_day != null ? job.max_fires_per_day : 3),
    cooldownSec: risk.cooldown_sec != null ? risk.cooldown_sec : (job.cooldown_sec != null ? job.cooldown_sec : 600),
    priority: spec.priority != null ? spec.priority : (job.priority != null ? job.priority : 5),
    triggerMode: spec.trigger_mode || job.trigger_mode || 'edge',
    remindIntervalSec: spec.remind_interval_sec || job.remind_interval_sec || 1800,
    confirm: spec.confirm || job.confirm_mode || 'bar_close',
    oneShot: !!job.one_shot,
    circuitBreaker: risk.circuit_breaker != null ? !!risk.circuit_breaker : true
  }
}
