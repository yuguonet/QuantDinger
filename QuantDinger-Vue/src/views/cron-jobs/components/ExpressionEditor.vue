<!--
  views/cron-jobs/components/ExpressionEditor.vue — 条件/形态表达式编辑器
  作用：安全表达式 DSL（契约 §C）的输入框 + 字段/指标/形态算子/状态词/运算符下拉辅助插入 +
        轻量客户端校验（括号配平/非法字符/未知函数提示，仅提示不拦截——真校验在后端编译）。
  坑点：
   1. 服务端为准：前端只做「人话提示」，不允许自由代码；提交仍以后端编译结果为准（契约 §C
      "非法即拒绝，不猜"），不要把这里的 lint 当权威。
   2. 插入光标位置用 textarea 的 selectionStart/End，插入后手动恢复焦点与光标。
   3. 聚合函数（LIMIT_UP_COUNT 等）是 market-level 条件（设计 §13.5#16），后端走独立求值
      路径，编辑器只负责提示词表。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="expr-editor">
    <div class="expr-toolbar">
      <a-select
        size="small"
        class="tool-select"
        placeholder="行情字段"
        :value="undefined"
        @change="(v) => insert(v)"
      >
        <a-select-option v-for="f in fields" :key="f.value" :value="f.value">{{ f.label }}</a-select-option>
      </a-select>
      <a-select
        size="small"
        class="tool-select"
        placeholder="指标函数"
        :value="undefined"
        @change="(v) => insert(v)"
      >
        <a-select-option v-for="f in indicators" :key="f.value" :value="f.value">{{ f.label }}</a-select-option>
      </a-select>
      <a-select
        size="small"
        class="tool-select"
        placeholder="形态算子"
        :value="undefined"
        @change="(v) => insert(v)"
      >
        <a-select-option v-for="f in shapeOps" :key="f.value" :value="f.value">{{ f.label }}</a-select-option>
      </a-select>
      <a-select
        size="small"
        class="tool-select"
        placeholder="状态词"
        :value="undefined"
        @change="(v) => insert(v)"
      >
        <a-select-option v-for="f in statusWords" :key="f.value" :value="f.value">{{ f.label }}</a-select-option>
      </a-select>
      <a-select
        size="small"
        class="tool-select"
        placeholder="市场聚合"
        :value="undefined"
        @change="(v) => insert(v)"
      >
        <a-select-option v-for="f in aggregates" :key="f.value" :value="f.value">{{ f.label }}</a-select-option>
      </a-select>
    </div>

    <a-textarea
      ref="ta"
      :value="value"
      :rows="rows"
      :placeholder="placeholder"
      :disabled="disabled"
      class="expr-input"
      @input="onInput"
      @blur="runLint"
    />

    <div class="expr-ops">
      <span class="ops-label">运算符：</span>
      <a-tag
        v-for="op in operators"
        :key="op"
        class="op-tag"
        @click="insert(op === 'and' || op === 'or' ? ' ' + op + ' ' : op)"
      >{{ op }}</a-tag>
    </div>

    <div v-if="lintMessages.length" class="expr-lint">
      <div v-for="(m, i) in lintMessages" :key="i" class="lint-item">
        <a-icon type="exclamation-circle" /> {{ m }}
      </div>
    </div>
  </div>
</template>

<script>
import {
  DSL_FIELDS,
  DSL_INDICATORS,
  DSL_SHAPE_OPS,
  DSL_STATUS_WORDS,
  DSL_AGGREGATES,
  DSL_OPERATORS
} from '../taskCenter'

const KNOWN_FUNCS = ['MA', 'EMA', 'MACD', 'RSI', 'BOLL', 'CROSSUP', 'CROSSDOWN', 'ZT', 'DT', 'SUSPENDED', 'LIMIT_UP_COUNT', 'LIMIT_DOWN_COUNT', 'SECTOR_HOT', 'CONFIRMED']

export default {
  name: 'ExpressionEditor',
  props: {
    value: { type: String, default: '' },
    placeholder: { type: String, default: '如：price <= 1650 and not ST' },
    rows: { type: Number, default: 3 },
    disabled: { type: Boolean, default: false }
  },
  data () {
    return {
      fields: DSL_FIELDS,
      indicators: DSL_INDICATORS,
      shapeOps: DSL_SHAPE_OPS,
      statusWords: DSL_STATUS_WORDS,
      aggregates: DSL_AGGREGATES,
      operators: DSL_OPERATORS,
      lintMessages: []
    }
  },
  methods: {
    onInput (e) {
      this.$emit('input', e.target.value)
    },

    /** 在光标处插入辅助词表片段 */
    insert (text) {
      if (!text || this.disabled) return
      const ta = this.$refs.ta
      const el = (ta && (ta.$refs && ta.$refs.textarea ? ta.$refs.textarea : ta.$el)) || null
      const cur = this.value || ''
      if (!el || typeof el.selectionStart !== 'number') {
        this.$emit('input', cur + text)
        return
      }
      const s = el.selectionStart
      const ePos = el.selectionEnd
      const next = cur.slice(0, s) + text + cur.slice(ePos)
      this.$emit('input', next)
      this.$nextTick(() => {
        try {
          el.focus()
          el.selectionStart = el.selectionEnd = s + text.length
        } catch (err) { /* ignore */ }
      })
    },

    /**
     * 轻量 lint（仅提示）：括号配平 / 非法字符 / 未知函数 / 引号配平。
     */
    runLint () {
      const msgs = []
      const v = (this.value || '').trim()
      if (!v) {
        this.lintMessages = []
        return
      }
      // 非法字符白名单（契约 §C：字面量/布尔/比较/算术/括号/引号）
      // ⚠ 正则里的 / 必须写成 \/，否则正则字面量提前闭合（曾踩过的解析坑）
      if (/[^0-9a-zA-Z_.,()\s+\-*\/<>=!'"\u4e00-\u9fa5]/.test(v)) {
        msgs.push('表达式含非法字符（仅允许数字/字符串/布尔、and or not、比较与算术运算、括号）')
      }
      // 括号配平
      let depth = 0
      for (const ch of v) {
        if (ch === '(') depth++
        if (ch === ')') depth--
        if (depth < 0) break
      }
      if (depth !== 0) msgs.push('括号不配平，请检查 ( 与 ) 数量')
      // 引号配平
      const quoteCount = (v.match(/'/g) || []).length + (v.match(/"/g) || []).length
      if (quoteCount % 2 !== 0) msgs.push('引号不配平')
      // 未知函数提示（写法：NAME(）
      const fnRe = /([A-Za-z_][A-Za-z0-9_]*)\s*\(/g
      let m
      while ((m = fnRe.exec(v)) !== null) {
        const fn = m[1].toUpperCase()
        if (KNOWN_FUNCS.indexOf(fn) < 0) {
          msgs.push(`未知函数 ${m[1]}()——服务端将拒绝，白名单见词表下拉`)
        }
      }
      this.lintMessages = msgs
    }
  }
}
</script>

<style scoped>
.expr-editor {
  width: 100%;
}

.expr-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}

.tool-select {
  width: 118px;
}

.expr-input {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace;
  font-size: 13px;
}

.expr-ops {
  margin-top: 4px;
  line-height: 26px;
}

.ops-label {
  color: #999;
  font-size: 12px;
  margin-right: 4px;
}

.op-tag {
  cursor: pointer;
  user-select: none;
}

.op-tag:hover {
  color: #1890ff;
  border-color: #1890ff;
}

.expr-lint {
  margin-top: 6px;
}

.lint-item {
  color: #fa541c;
  font-size: 12px;
  line-height: 20px;
}
</style>
