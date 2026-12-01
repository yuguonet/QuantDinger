<!--
  views/cron-jobs/components/RunHistory.vue — 运行史 + 实时事件（任务级/全局）
  作用：runs 列表（契约 §D qd_job_runs：status/trigger_source/is_misfire/data_quality/
        eval_trace/action_results），行展开看 eval_trace 求值快照、数据质量态、风控拒绝
        原因、预警态标记；顶部实时事件流（SSE），跨进程降级用轮询 runs 表（设计 §12.9）。
  坑点：
   1. SSE 跨进程事件不全是已知限制（§12.9）——SSE 只当"提鲜"，真源永远是 runs 表；
      sseMode=polling/offline 时 UI 明示降级状态，别让用户以为实时流坏了。
   2. 预警态/风控拒绝原因字段在 eval_trace JSONB 里，后端定型前用 taskCenter 的
      容错识别（多候选字段），展示为角标 + 展开详情。
   3. 列表只按 limit 拉取（契约仅提供 limit，无分页游标），默认 100 条 + 手动加载更多；
      勿做假分页。
   4. action_results 是动作级结果数组（含幂等键/风控拒绝原因），展开区完整 JSON 展示，
      不要在模板里硬解析每个字段。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="run-history">
    <!-- 实时事件流 -->
    <div class="live-bar">
      <span class="live-title">
        <a-icon type="thunderbolt" /> 实时事件
        <a-tag :color="sseMode === 'sse' ? 'green' : (sseMode === 'polling' ? 'orange' : 'red')" size="small">
          {{ sseMode === 'sse' ? 'SSE 实时推送' : (sseMode === 'polling' ? '轮询降级（15s）' : '未连接') }}
        </a-tag>
      </span>
      <span class="live-hint">跨进程/多 worker 场景 SSE 可能缺事件，以运行史表为真源（设计 §12.9）</span>
    </div>
    <transition-group name="ev" tag="div" class="event-feed">
      <div v-for="ev in liveEvents" :key="ev.id" :class="['event-item', 'ev-' + (ev.type || 'info')]">
        <a-icon :type="eventIcon(ev.type)" />
        <span class="event-time">{{ fmtTs(ev.timestamp) }}</span>
        <span class="event-name">{{ ev.job_name || ('#' + (ev.job_id || '')) }}</span>
        <span class="event-msg">{{ eventMsg(ev) }}</span>
      </div>
      <div v-if="!liveEvents.length" key="empty" class="event-empty">暂无实时事件</div>
    </transition-group>

    <!-- 范围与筛选 -->
    <div class="filter-bar">
      <a-tag v-if="scopeJob" color="blue" closable @close="$emit('clearScope')">
        仅看任务：{{ scopeJob.name }} (#{{ scopeJob.id }})
      </a-tag>
      <a-select v-model="filters.status" class="f-select" placeholder="全部状态">
        <a-select-option value="">全部状态</a-select-option>
        <a-select-option v-for="(m, k) in runStatus" :key="k" :value="k">{{ m.label }}</a-select-option>
      </a-select>
      <a-select v-model="filters.source" class="f-select" placeholder="全部来源">
        <a-select-option value="">全部来源</a-select-option>
        <a-select-option v-for="(m, k) in triggerSource" :key="k" :value="k">{{ m }}</a-select-option>
      </a-select>
      <a-select v-model="filters.quality" class="f-select" placeholder="数据质量">
        <a-select-option value="">数据质量</a-select-option>
        <a-select-option v-for="(m, k) in dataQuality" :key="k" :value="k">{{ m.label }}</a-select-option>
      </a-select>
      <a-button size="small" :loading="loading" @click="$emit('refresh')">
        <a-icon type="reload" /> 刷新
      </a-button>
      <span class="f-count">共 {{ filteredRuns.length }} 条</span>
    </div>

    <a-table
      :columns="columns"
      :data-source="filteredRuns"
      :loading="loading"
      row-key="id"
      :pagination="false"
      size="small"
    >
      <template slot="expandedRowRender" slot-scope="record">
        <div class="run-detail">
          <div class="detail-section">
            <span class="detail-label">eval_trace（求值快照）：</span>
            <span v-if="isPreview(record)" class="warn-badge">预警态（盘中命中，仅放行 alert）</span>
            <pre class="json-block">{{ jsonPretty(record.eval_trace || {}) }}</pre>
          </div>
          <div class="detail-section">
            <span class="detail-label">action_results（动作结果）：</span>
            <pre class="json-block">{{ jsonPretty(record.action_results || []) }}</pre>
          </div>
          <div v-if="record.status === 'blocked'" class="detail-section">
            <span class="detail-label">风控拒绝原因：</span>
            <span class="risk-reason">{{ rejectReason(record) || '（未提供，见 action_results）' }}</span>
          </div>
          <div class="detail-meta">
            <span>run_id: {{ record.id }}</span>
            <span>claimed_by: {{ record.claimed_by || '-' }}</span>
            <span>started_at: {{ fmtTs(record.started_at) }}</span>
            <span>finished_at: {{ fmtTs(record.finished_at) }}</span>
          </div>
          <div v-if="record.error" class="detail-error">error: {{ record.error }}</div>
        </div>
      </template>

      <!-- 时间 -->
      <template #time="text, record">
        {{ fmtTs(record.finished_at || record.started_at || record.created_at) }}
      </template>

      <!-- 状态 -->
      <template #status="text">
        <a-tag :color="(runStatus[text] && runStatus[text].color) || 'default'">
          {{ (runStatus[text] && runStatus[text].label) || text }}
        </a-tag>
      </template>

      <!-- 触发来源 -->
      <template #source="text">
        {{ triggerSource[text] || text || '-' }}
      </template>

      <!-- 数据质量 -->
      <template #quality="text">
        <a-tag v-if="text" :color="(dataQuality[text] && dataQuality[text].color) || 'default'">
          {{ (dataQuality[text] && dataQuality[text].label) || text }}
        </a-tag>
        <span v-else class="text-muted">-</span>
      </template>

      <!-- 标记列 -->
      <template #flags="text, record">
        <a-tag v-if="isPreview(record)" color="orange" class="mini-tag">预警</a-tag>
        <a-tag v-if="record.is_misfire" color="purple" class="mini-tag">补跑</a-tag>
        <span v-if="!isPreview(record) && !record.is_misfire" class="text-muted">-</span>
      </template>

      <!-- 错误摘要 -->
      <template #error="text, record">
        <span v-if="record.status === 'blocked'" class="err-text" :title="rejectReason(record)">
          {{ rejectReason(record) || '风控拒绝' }}
        </span>
        <span v-else-if="record.error" class="err-text" :title="record.error">{{ record.error }}</span>
        <span v-else class="text-muted">-</span>
      </template>
    </a-table>

    <div v-if="filteredRuns.length >= limit" class="load-more">
      <a-button size="small" :loading="loading" @click="$emit('refresh', true)">
        加载更多（已显示最近 {{ limit }} 条）
      </a-button>
    </div>
  </div>
</template>

<script>
import {
  RUN_STATUS,
  TRIGGER_SOURCE,
  DATA_QUALITY,
  fmtTs,
  jsonPretty,
  isPreviewRun,
  riskRejectReason
} from '../taskCenter'

export default {
  name: 'RunHistory',
  props: {
    runs: { type: Array, default: () => [] },
    loading: { type: Boolean, default: false },
    liveEvents: { type: Array, default: () => [] },
    // 'sse' | 'polling' | 'offline'
    sseMode: { type: String, default: 'offline' },
    // 任务级过滤（{id, name}），空=全局
    scopeJob: { type: Object, default: null },
    limit: { type: Number, default: 100 }
  },
  data () {
    return {
      runStatus: RUN_STATUS,
      triggerSource: TRIGGER_SOURCE,
      dataQuality: DATA_QUALITY,
      filters: {
        status: '',
        source: '',
        quality: ''
      },
      columns: [
        { title: '时间', dataIndex: 'time', width: 155, scopedSlots: { customRender: 'time' } },
        { title: '任务', dataIndex: 'job_name', width: 150, ellipsis: true },
        { title: '状态', dataIndex: 'status', width: 90, scopedSlots: { customRender: 'status' } },
        { title: '触发来源', dataIndex: 'trigger_source', width: 90, scopedSlots: { customRender: 'source' } },
        { title: '数据质量', dataIndex: 'data_quality', width: 90, scopedSlots: { customRender: 'quality' } },
        { title: '标记', dataIndex: 'flags', width: 100, scopedSlots: { customRender: 'flags' } },
        { title: '错误/拒绝原因', dataIndex: 'error', ellipsis: true, scopedSlots: { customRender: 'error' } }
      ]
    }
  },
  computed: {
    filteredRuns () {
      return (this.runs || []).filter((r) => {
        if (this.scopeJob && r.job_id !== this.scopeJob.id) return false
        if (this.filters.status && r.status !== this.filters.status) return false
        if (this.filters.source && r.trigger_source !== this.filters.source) return false
        if (this.filters.quality && r.data_quality !== this.filters.quality) return false
        return true
      })
    }
  },
  methods: {
    fmtTs,
    jsonPretty,
    isPreview (run) {
      return isPreviewRun(run)
    },
    rejectReason (run) {
      return riskRejectReason(run)
    },
    eventIcon (type) {
      return {
        connected: 'check-circle',
        job_start: 'loading',
        job_success: 'check-circle',
        job_error: 'close-circle'
      }[type] || 'info-circle'
    },
    eventMsg (ev) {
      if (ev.type === 'connected') return '事件流已连接'
      if (ev.type === 'job_start') return '开始执行…'
      if (ev.type === 'job_success') return ev.result_preview || '执行成功'
      if (ev.type === 'job_error') return ev.error || '执行失败'
      return JSON.stringify(ev)
    }
  }
}
</script>

<style scoped>
.live-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
}

.live-title {
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 6px;
}

.live-hint {
  color: #999;
  font-size: 12px;
}

.event-feed {
  max-height: 180px;
  overflow-y: auto;
  margin-bottom: 12px;
  background: #fafafa;
  border: 1px solid #f0f0f0;
  border-radius: 4px;
  padding: 6px;
}

.event-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  border-radius: 3px;
  font-size: 12px;
}

.ev-job_start { background: #e6f7ff; color: #1890ff; }
.ev-job_success { background: #f6ffed; color: #52c41a; }
.ev-job_error { background: #fff2f0; color: #ff4d4f; }
.ev-connected { background: #f6ffed; color: #52c41a; }

.event-empty {
  color: #bbb;
  text-align: center;
  padding: 12px;
  font-size: 12px;
}

.event-time {
  color: #999;
  min-width: 120px;
  font-family: Consolas, Menlo, monospace;
}

.event-name {
  font-weight: 500;
  min-width: 110px;
}

.event-msg {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ev-enter-active { transition: all 0.3s; }
.ev-enter { opacity: 0; transform: translateX(-16px); }

.filter-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.f-select {
  width: 120px;
}

.f-count {
  color: #999;
  font-size: 12px;
  margin-left: auto;
}

.run-detail {
  background: #fafafa;
  border-radius: 4px;
  padding: 10px 14px;
  font-size: 12px;
}

.detail-section {
  margin-bottom: 10px;
}

.detail-label {
  color: #666;
  font-weight: 600;
  display: block;
  margin-bottom: 4px;
}

.warn-badge {
  color: #fa8c16;
  border: 1px solid #fa8c16;
  border-radius: 3px;
  padding: 0 6px;
  font-size: 11px;
  margin-left: 8px;
}

.json-block {
  background: #fff;
  border: 1px solid #eee;
  border-radius: 3px;
  padding: 8px;
  max-height: 220px;
  overflow: auto;
  font-size: 11px;
  margin: 0;
}

.risk-reason {
  color: #fa541c;
}

.detail-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  color: #999;
  margin-top: 6px;
}

.detail-error {
  color: #ff4d4f;
  margin-top: 6px;
}

.mini-tag {
  font-size: 11px;
  line-height: 16px;
  padding: 0 4px;
}

.err-text {
  color: #ff4d4f;
}

.text-muted {
  color: #bbb;
}

.load-more {
  margin-top: 12px;
  text-align: center;
}
</style>
