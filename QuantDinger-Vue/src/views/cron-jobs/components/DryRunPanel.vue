<!--
  views/cron-jobs/components/DryRunPanel.vue — 条件历史回放（dry-run）面板
  作用：提交前用历史 kline 试跑条件/形态（设计 §13.3#9）：调 POST /api/cron/jobs/dry-run
        展示「过去 N 天触发 M 次、每次时间与价位」（表格 + 轻量时间轴打点）。
  坑点：
   1. 降级优先：dry-run 后端未就绪（404/5xx/网络错误）时显示"暂不可用"提示，
      绝不阻塞创建/保存流程——这是契约要求的验收点。
   2. 请求体 {spec, days}：spec=trigger_spec（契约 §B），condition 作为同级附加键携带。
   3. 回放触发点字段以契约 §F {triggers:[{ts, price, ...}]} 为准，多余字段（pct_chg 等）
      动态渲染成附加列；时间轴只是示意打点，不是回测图。
   4. days 入参上限 365（与 once 型校验口径一致），防止傻瓜式拖垮后端。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="dry-run-panel">
    <div class="dry-run-bar">
      <span class="bar-label">回放天数：</span>
      <a-input-number v-model="innerDays" :min="1" :max="365" size="small" style="width: 90px" />
      <a-button
        size="small"
        type="primary"
        ghost
        :loading="loading"
        style="margin-left: 8px"
        @click="run"
      >
        <a-icon type="history" /> 回放试跑（dry-run）
      </a-button>
      <span class="bar-hint">用历史 K 线试跑条件，看看过去会触发几次</span>
    </div>

    <a-alert
      v-if="unavailable"
      type="warning"
      show-icon
      message="条件回放服务暂不可用（后端 dry-run 接口未就绪）"
      description="不影响任务创建与保存，可先提交，待后端就绪后再回放验证条件质量。"
      style="margin-top: 8px"
    />

    <a-alert
      v-if="error && !unavailable"
      type="error"
      show-icon
      :message="'回放失败：' + error"
      style="margin-top: 8px"
    />

    <div v-if="result" class="dry-run-result">
      <div class="result-summary">
        <a-icon type="info-circle" />
        过去 <b>{{ innerDays }}</b> 天触发 <b class="hit-count">{{ triggers.length }}</b> 次
        <span v-if="triggers.length" class="summary-range">
          （{{ firstTs }} ~ {{ lastTs }}）
        </span>
      </div>

      <!-- 轻量时间轴打点 -->
      <div v-if="triggers.length" class="timeline">
        <div class="timeline-track">
          <div
            v-for="(t, i) in triggers"
            :key="i"
            class="timeline-dot"
            :style="{ left: dotLeft(t, i) }"
            :title="fmtTs(t.ts) + ' @ ' + (t.price != null ? t.price : '-')"
          />
        </div>
        <div class="timeline-labels">
          <span>{{ timelineStart }}</span>
          <span>{{ timelineEnd }}</span>
        </div>
      </div>

      <a-table
        :columns="resultColumns"
        :data-source="triggers"
        size="small"
        row-key="ts"
        :pagination="triggers.length > 20 ? { pageSize: 20 } : false"
        style="margin-top: 8px"
      />
    </div>
  </div>
</template>

<script>
import { dryRunTask } from '@/api/task'
import { fmtTs } from '../taskCenter'

export default {
  name: 'DryRunPanel',
  props: {
    // trigger_spec（契约 §B）
    spec: { type: Object, default: null },
    // 复合条件（安全表达式，可空）
    condition: { type: String, default: '' },
    days: { type: Number, default: 30 }
  },
  data () {
    return {
      innerDays: this.days,
      loading: false,
      unavailable: false,
      error: '',
      result: null
    }
  },
  computed: {
    triggers () {
      const t = (this.result && (this.result.triggers || this.result.data)) || []
      return Array.isArray(t) ? t : []
    },
    firstTs () {
      return this.triggers.length ? fmtTs(this.triggers[0].ts) : ''
    },
    lastTs () {
      return this.triggers.length ? fmtTs(this.triggers[this.triggers.length - 1].ts) : ''
    },
    timelineStart () {
      return this.firstTs.slice(0, 10)
    },
    timelineEnd () {
      return this.lastTs.slice(0, 10)
    },
    resultColumns () {
      const cols = [
        { title: '触发时间', dataIndex: 'ts', customRender: (t) => fmtTs(t) },
        { title: '价位', dataIndex: 'price' }
      ]
      // 契约 {ts, price, ...} 的多余字段动态补列
      const extraKeys = {}
      this.triggers.forEach((t) => {
        Object.keys(t).forEach((k) => {
          if (k !== 'ts' && k !== 'price') extraKeys[k] = true
        })
      })
      Object.keys(extraKeys).slice(0, 4).forEach((k) => {
        cols.push({ title: k, dataIndex: k })
      })
      return cols
    }
  },
  watch: {
    days (v) {
      this.innerDays = v
    }
  },
  methods: {
    fmtTs,

    async run () {
      if (!this.spec) {
        this.$message.warning('请先填写触发定义')
        return
      }
      this.loading = true
      this.error = ''
      this.unavailable = false
      this.result = null
      try {
        const res = await dryRunTask({
          spec: this.spec,
          condition: this.condition || null,
          days: this.innerDays
        })
        this.result = res || {}
      } catch (e) {
        const status = e && e.response && e.response.status
        const msg = (e.response && e.response.data && e.response.data.error) || e.message || '未知错误'
        if (status === 404 || status === 501 || status === 503 || !e.response) {
          // 接口未就绪/网络不可达 → 优雅降级，不阻塞创建
          this.unavailable = true
        } else {
          this.error = msg
        }
      } finally {
        this.loading = false
      }
    },

    dotLeft (t, i) {
      if (!this.triggers.length) return '0%'
      const ts = new Date(t.ts).getTime()
      const t0 = new Date(this.triggers[0].ts).getTime()
      const t1 = new Date(this.triggers[this.triggers.length - 1].ts).getTime()
      if (!isFinite(ts) || !isFinite(t0) || !isFinite(t1) || t1 === t0) {
        return `${(i / Math.max(this.triggers.length - 1, 1)) * 100}%`
      }
      return `${((ts - t0) / (t1 - t0)) * 100}%`
    }
  }
}
</script>

<style scoped>
.dry-run-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}

.bar-label {
  color: #666;
  font-size: 13px;
}

.bar-hint {
  margin-left: 12px;
  color: #999;
  font-size: 12px;
}

.dry-run-result {
  margin-top: 12px;
  padding: 12px;
  background: #fafafa;
  border: 1px solid #f0f0f0;
  border-radius: 4px;
}

.result-summary {
  font-size: 13px;
  color: #333;
}

.hit-count {
  color: #1890ff;
  font-size: 16px;
}

.summary-range {
  color: #999;
  font-size: 12px;
}

.timeline {
  margin-top: 12px;
}

.timeline-track {
  position: relative;
  height: 18px;
  background: #e8e8e8;
  border-radius: 9px;
}

.timeline-dot {
  position: absolute;
  top: 2px;
  width: 14px;
  height: 14px;
  margin-left: -7px;
  background: #1890ff;
  border: 2px solid #fff;
  border-radius: 50%;
  cursor: pointer;
}

.timeline-dot:hover {
  background: #fa541c;
}

.timeline-labels {
  display: flex;
  justify-content: space-between;
  color: #999;
  font-size: 12px;
  margin-top: 4px;
}
</style>
