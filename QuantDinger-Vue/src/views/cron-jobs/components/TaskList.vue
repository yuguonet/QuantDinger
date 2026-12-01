<!--
  views/cron-jobs/components/TaskList.vue — 任务列表
  作用：七型形态徽标、启用开关、下次触发（服务端 next_run 缺失时前端预览兜底）、
        最近运行状态、失败计数、按形态/状态/关键词筛选；live 交易类与 function 动作
        红/橙色危险标识（设计方案 §7 资金安全）。
  坑点：
   1. job 结构双代并存：旧 cron 表（last_error/error_count/last_run_at）与新 qd_jobs
      （fail_streak/last_fire_at/next_run）字段名不同，展示层做容错合并，勿写死单一口径。
   2. "下次触发"优先展示后端 next_run（真源），缺失时仅对时间型做前端预览
      （cron→nextCronFires / once→at / interval→last_fire_at+interval），行情型显示"—"。
   3. actions 形态用 taskCenter.inspectActions 判定；live trade 必红标，不能只靠 enabled 判断。
   4. 开关切换失败要回滚 UI 状态（emit 由父级调 API，父级失败时回写 checked）。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="task-list">
    <!-- 筛选条 -->
    <div class="filter-bar">
      <a-input
        v-model="filters.keyword"
        class="filter-keyword"
        placeholder="按名称/ID 搜索"
        allow-clear
      >
        <a-icon slot="prefix" type="search" />
      </a-input>
      <a-select v-model="filters.type" class="filter-select" placeholder="全部形态">
        <a-select-option value="">全部形态</a-select-option>
        <a-select-option v-for="t in taskTypes" :key="t.value" :value="t.value">{{ t.label }}</a-select-option>
      </a-select>
      <a-select v-model="filters.status" class="filter-select" placeholder="全部状态">
        <a-select-option value="">全部状态</a-select-option>
        <a-select-option value="enabled">已启用</a-select-option>
        <a-select-option value="disabled">已停用</a-select-option>
        <a-select-option value="failed">失败中</a-select-option>
        <a-select-option value="danger">含危险动作</a-select-option>
      </a-select>
      <span class="filter-count">共 {{ filteredJobs.length }} / {{ jobs.length }} 个</span>
    </div>

    <a-table
      :columns="columns"
      :data-source="filteredJobs"
      :loading="loading"
      row-key="id"
      :pagination="filteredJobs.length > 20 ? { pageSize: 20, showSizeChanger: true } : false"
      size="middle"
    >
      <!-- 形态徽标 -->
      <template #type="text, record">
        <a-tag :color="(typeMap[typeOf(record)] && typeMap[typeOf(record)].color) || '#999'" class="type-badge">
          <a-icon :type="(typeMap[typeOf(record)] && typeMap[typeOf(record)].icon) || 'question'" />
          {{ (typeMap[typeOf(record)] && typeMap[typeOf(record)].label) || typeOf(record) }}
        </a-tag>
      </template>

      <!-- 名称 + 危险标识 -->
      <template #name="text, record">
        <div class="name-cell">
          <span class="job-name">{{ text }}</span>
          <a-tag v-if="dangerInfo(record).live" color="red" class="mini-tag">LIVE 实盘</a-tag>
          <a-tag v-if="dangerInfo(record).hasFunction" color="orange" class="mini-tag">函数执行</a-tag>
          <a-tag v-if="record.one_shot" color="purple" class="mini-tag">一次性</a-tag>
        </div>
      </template>

      <!-- 启用开关 -->
      <template #enabled="text, record">
        <a-switch
          :checked="!!record.enabled"
          size="small"
          :loading="record._toggling"
          @change="(checked) => $emit('toggle', record, checked)"
        />
      </template>

      <!-- 触发摘要 -->
      <template #trigger="text, record">
        <code class="trigger-code">{{ describe(record) }}</code>
      </template>

      <!-- 下次触发 -->
      <template #next="text, record">
        <span v-if="record.next_run">{{ fmtTs(record.next_run) }}</span>
        <span v-else-if="nextFirePreview(record)" class="preview-next">
          {{ nextFirePreview(record) }} <span class="preview-mark">(预估)</span>
        </span>
        <span v-else class="text-muted">—</span>
      </template>

      <!-- 最近运行状态 -->
      <template #lastStatus="text, record">
        <a-tag v-if="isFailed(record)" color="red">
          失败 ×{{ failCount(record) }}
        </a-tag>
        <a-tag v-else-if="lastFireAt(record)" color="green">
          正常 · {{ fmtTs(lastFireAt(record)) }}
        </a-tag>
        <a-tag v-else color="default">待执行</a-tag>
      </template>

      <!-- 失败计数 -->
      <template #failStreak="text, record">
        <span :class="['fail-count', { 'fail-bad': failCount(record) > 0 }]">{{ failCount(record) }}</span>
      </template>

      <!-- 操作 -->
      <template #action="text, record">
        <a-space>
          <a-button size="small" :loading="record._running" @click="$emit('run', record)">
            <a-icon type="play-circle" /> 手动触发
          </a-button>
          <a-button size="small" @click="$emit('viewRuns', record)">
            <a-icon type="history" /> 运行史
          </a-button>
          <a-button size="small" @click="$emit('edit', record)">
            <a-icon type="edit" />
          </a-button>
          <a-popconfirm title="确定删除此任务？删除后运行史保留。" @confirm="$emit('delete', record)">
            <a-button size="small" type="danger">
              <a-icon type="delete" />
            </a-button>
          </a-popconfirm>
        </a-space>
      </template>
    </a-table>
  </div>
</template>

<script>
import {
  TASK_TYPE_MAP,
  fmtTs,
  describeTrigger,
  inspectActions,
  nextCronFires,
  fmtDateLocal
} from '../taskCenter'

export default {
  name: 'TaskList',
  props: {
    jobs: { type: Array, default: () => [] },
    loading: { type: Boolean, default: false }
  },
  data () {
    return {
      typeMap: TASK_TYPE_MAP,
      filters: {
        keyword: '',
        type: '',
        status: ''
      },
      taskTypes: Object.values(TASK_TYPE_MAP),
      columns: [
        { title: 'ID', dataIndex: 'id', width: 60 },
        { title: '形态', dataIndex: 'trigger_type', width: 110, scopedSlots: { customRender: 'type' } },
        { title: '名称', dataIndex: 'name', width: 220, scopedSlots: { customRender: 'name' } },
        { title: '启用', dataIndex: 'enabled', width: 70, scopedSlots: { customRender: 'enabled' } },
        { title: '触发定义', dataIndex: 'trigger', width: 220, scopedSlots: { customRender: 'trigger' } },
        { title: '下次触发', dataIndex: 'next', width: 165, scopedSlots: { customRender: 'next' } },
        { title: '最近状态', dataIndex: 'lastStatus', width: 175, scopedSlots: { customRender: 'lastStatus' } },
        { title: '失败', dataIndex: 'failStreak', width: 60, scopedSlots: { customRender: 'failStreak' } },
        { title: '操作', dataIndex: 'action', width: 280, scopedSlots: { customRender: 'action' } }
      ]
    }
  },
  computed: {
    filteredJobs () {
      const kw = this.filters.keyword.trim().toLowerCase()
      return (this.jobs || []).filter((j) => {
        if (this.filters.type) {
          const t = (j.trigger_spec && j.trigger_spec.type) || j.trigger_type || ''
          if (t !== this.filters.type) return false
        }
        if (this.filters.status === 'enabled' && !j.enabled) return false
        if (this.filters.status === 'disabled' && j.enabled) return false
        if (this.filters.status === 'failed' && !this.isFailed(j)) return false
        if (this.filters.status === 'danger' && !this.dangerInfo(j).live) return false
        if (kw) {
          const hay = `${j.id} ${j.name || ''}`.toLowerCase()
          if (hay.indexOf(kw) < 0) return false
        }
        return true
      })
    }
  },
  methods: {
    fmtTs,
    typeOf (job) {
      return (job.trigger_spec && job.trigger_spec.type) || job.trigger_type || ''
    },
    describe (job) {
      return describeTrigger(job.trigger_spec || {})
    },
    dangerInfo (job) {
      return inspectActions(job.actions)
    },
    isFailed (job) {
      return !!(job.last_error) || this.failCount(job) > 0
    },
    failCount (job) {
      return job.fail_streak != null ? job.fail_streak : (job.error_count || 0)
    },
    lastFireAt (job) {
      return job.last_fire_at || job.last_run_at || job.last_success_at || ''
    },
    /** 前端预估下次触发（仅时间型；行情/形态/事件型无意义） */
    nextFirePreview (job) {
      const spec = job.trigger_spec || {}
      if (!job.enabled) return ''
      try {
        if (spec.type === 'cron' && spec.cron) {
          const fires = nextCronFires(spec.cron, new Date(), 1)
          return fires.length ? fmtDateLocal(fires[0]) : ''
        }
        if (spec.type === 'once' && spec.at) return spec.at
        if (spec.type === 'interval' && spec.interval_sec) {
          const base = job.last_fire_at ? new Date(job.last_fire_at) : new Date()
          return fmtDateLocal(new Date(base.getTime() + spec.interval_sec * 1000))
        }
      } catch (e) { /* 预览失败不阻塞列表 */ }
      return ''
    }
  }
}
</script>

<style scoped>
.filter-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.filter-keyword {
  width: 220px;
}

.filter-select {
  width: 130px;
}

.filter-count {
  color: #999;
  font-size: 12px;
  margin-left: auto;
}

.type-badge {
  font-size: 12px;
}

.name-cell {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}

.job-name {
  font-weight: 500;
}

.mini-tag {
  font-size: 11px;
  line-height: 16px;
  padding: 0 4px;
}

.trigger-code {
  font-size: 12px;
  color: #555;
  background: #f5f5f5;
  padding: 1px 6px;
  border-radius: 3px;
}

.preview-next {
  color: #1890ff;
  font-size: 12px;
}

.preview-mark {
  color: #bbb;
}

.fail-count {
  font-weight: 600;
}

.fail-bad {
  color: #ff4d4f;
}

.text-muted {
  color: #bbb;
}
</style>
