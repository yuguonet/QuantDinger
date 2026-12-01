<!--
  views/cron-jobs/index.vue — 多形态任务调度「任务中心」
  作用：任务中心四块的组装层——
        ① 任务列表（形态徽标/启用开关/下次触发/最近状态/失败计数/危险标识/筛选）
        ② 创建/编辑四步向导（形态→触发→动作→风控，产出契约 §B trigger_spec）
        ③ 表达式编辑器 + dry-run 条件回放（向导内，后端未就绪优雅降级）
        ④ 运行史 + 风控面板（SSE 实时推送 GET /api/cron/sse，降级轮询 runs 表）
  坑点：
   1. 本页是 views/cron-jobs/ 的重写版（原单文件定时任务页已升级为任务中心）；
      路由 /cron-jobs（config/router.config.js）无需改动，组件名沿用目录默认入口。
   2. SSE 断流自动降级轮询（15s 拉 runs/jobs，设计 §12.9：跨进程以 runs 表为真源），
      sseMode 三态贯穿到 RunHistory 展示，别静默降级。
   3. 列表响应容错解包（res.jobs || res.data），错误统一 e.response.data.error——
      与 api/task.js 的"现状信封口径"注释配套。
   4. 启用开关失败必须回滚本地状态（catch 里反置），否则 UI 与后端漂移。
   5. live 交易危险任务在列表红标 + 手动触发前再弹确认（真实资金）。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="task-center">
    <!-- 顶部状态栏 -->
    <div class="status-bar">
      <div class="status-left">
        <a-icon type="clock-circle" class="header-icon" />
        <span class="header-title">任务中心</span>
        <a-tag :color="healthOk ? 'green' : 'red'" class="status-tag">
          {{ healthOk ? '调度引擎运行中' : '调度引擎状态未知' }}
        </a-tag>
        <a-tag v-if="health && health.leader != null" color="blue" class="status-tag">
          Leader: {{ health.leader }}
        </a-tag>
        <span class="job-count">
          共 {{ jobs.length }} 个任务，{{ enabledCount }} 个启用，{{ failedCount }} 个失败中
        </span>
      </div>
      <div class="status-right">
        <a-button type="primary" @click="openCreate">
          <a-icon type="plus" /> 新建任务
        </a-button>
        <a-button style="margin-left: 8px" :loading="loading" @click="refreshAll">
          <a-icon type="reload" /> 刷新
        </a-button>
      </div>
    </div>

    <!-- 主体选项卡 -->
    <a-tabs v-model="activeTab" class="main-tabs">
      <a-tab-pane key="list" tab="任务列表">
        <task-list
          :jobs="jobs"
          :loading="loading"
          @toggle="onToggle"
          @edit="openEdit"
          @run="onRun"
          @delete="onDelete"
          @viewRuns="onViewRuns"
        />
      </a-tab-pane>

      <a-tab-pane key="runs" tab="运行史">
        <run-history
          :runs="runs"
          :loading="runsLoading"
          :live-events="liveEvents"
          :sse-mode="sseMode"
          :scope-job="scopeJob"
          :limit="runsLimit"
          @refresh="onRefreshRuns"
          @clearScope="onClearScope"
        />
      </a-tab-pane>

      <a-tab-pane key="risk" tab="风控面板">
        <risk-panel :health="health" />
      </a-tab-pane>
    </a-tabs>

    <!-- 创建/编辑向导 -->
    <task-wizard
      :visible="wizardVisible"
      :edit-job="editingJob"
      :submitting="submitting"
      @cancel="closeWizard"
      @submit="onWizardSubmit"
    />
  </div>
</template>

<script>
import {
  getTaskJobs,
  createTaskJob,
  updateTaskJob,
  deleteTaskJob,
  toggleTaskJob,
  runTaskJob,
  getTaskJobRuns,
  getTaskRuns,
  getTaskHealth,
  createTaskEventStream
} from '@/api/task'
import { inspectActions, unwrapList, errText } from './taskCenter'
import TaskList from './components/TaskList.vue'
import TaskWizard from './components/TaskWizard.vue'
import RunHistory from './components/RunHistory.vue'
import RiskPanel from './components/RiskPanel.vue'

const POLL_INTERVAL_MS = 15000

export default {
  name: 'CronJobs',
  components: { TaskList, TaskWizard, RunHistory, RiskPanel },
  data () {
    return {
      activeTab: 'list',
      loading: false,
      runsLoading: false,
      jobs: [],
      runs: [],
      runsLimit: 100,
      health: null,
      healthOk: false,
      liveEvents: [],
      sseMode: 'offline', // 'sse' | 'polling' | 'offline'
      sseConnection: null,
      pollTimer: null,
      scopeJob: null,
      wizardVisible: false,
      editingJob: null,
      submitting: false
    }
  },
  computed: {
    enabledCount () {
      return this.jobs.filter(j => j.enabled).length
    },
    failedCount () {
      return this.jobs.filter(j => j.fail_streak > 0 || j.last_error).length
    }
  },
  mounted () {
    this.refreshAll()
    this.connectSSE()
  },
  beforeDestroy () {
    if (this.sseConnection) this.sseConnection.close()
    if (this.pollTimer) clearInterval(this.pollTimer)
  },
  methods: {
    // ── 数据拉取 ──────────────────────────────────────────

    async refreshAll () {
      this.fetchJobs()
      this.fetchRuns()
      this.fetchHealth()
    },

    async fetchJobs () {
      this.loading = true
      try {
        const res = await getTaskJobs({ include_disabled: 1 })
        this.jobs = unwrapList(res, 'jobs').map(j => ({ ...j, _toggling: false, _running: false }))
      } catch (e) {
        this.$message.error('获取任务列表失败: ' + errText(e))
      } finally {
        this.loading = false
      }
    },

    async fetchRuns () {
      this.runsLoading = true
      try {
        const res = this.scopeJob
          ? await getTaskJobRuns(this.scopeJob.id, { limit: this.runsLimit })
          : await getTaskRuns({ limit: this.runsLimit })
        // 契约只提供 limit（无分页游标）：加载更多=扩大 limit 重拉全量，不做假分页拼接
        this.runs = unwrapList(res, 'runs')
      } catch (e) {
        this.$message.error('获取运行史失败: ' + errText(e))
      } finally {
        this.runsLoading = false
      }
    },

    async fetchHealth () {
      try {
        const res = await getTaskHealth()
        this.health = res || null
        this.healthOk = !!res
      } catch (e) {
        this.health = null
        this.healthOk = false
      }
    },

    // ── SSE + 轮询降级 ────────────────────────────────────

    connectSSE () {
      this.sseConnection = createTaskEventStream({
        onConnected: () => {
          this.sseMode = 'sse'
        },
        onStart: (data) => {
          this.pushEvent(data)
        },
        onSuccess: (data) => {
          this.pushEvent(data)
          this.refreshAll()
        },
        onError: (data) => {
          this.pushEvent(data)
          this.refreshAll()
          this.$notification.warning({
            message: '任务执行失败',
            description: `${data.job_name || '#' + data.job_id}: ${data.error || ''}`,
            duration: 8
          })
        },
        onFallback: () => {
          this.sseMode = 'polling'
          this.startPolling()
        }
      })
    },

    startPolling () {
      if (this.pollTimer) return
      this.pollTimer = setInterval(() => {
        this.refreshAll()
      }, POLL_INTERVAL_MS)
    },

    pushEvent (data) {
      const ev = { ...data, id: Date.now() + Math.random() }
      this.liveEvents.unshift(ev)
      if (this.liveEvents.length > 30) this.liveEvents = this.liveEvents.slice(0, 30)
    },

    // ── 任务操作 ──────────────────────────────────────────

    openCreate () {
      this.editingJob = null
      this.wizardVisible = true
    },

    openEdit (job) {
      this.editingJob = job
      this.wizardVisible = true
    },

    closeWizard () {
      this.wizardVisible = false
      this.editingJob = null
    },

    async onWizardSubmit (payload, opts) {
      this.submitting = true
      try {
        if (this.editingJob) {
          await updateTaskJob(this.editingJob.id, payload)
          this.$message.success('任务已更新')
        } else {
          await createTaskJob(payload)
          this.$message.success(opts && opts.isLive ? '实盘交易任务已创建（等待风控闸放行）' : '任务已创建')
        }
        this.closeWizard()
        this.refreshAll()
      } catch (e) {
        this.$message.error(errText(e))
      } finally {
        this.submitting = false
      }
    },

    async onToggle (job, checked) {
      this.$set(job, '_toggling', true)
      try {
        await toggleTaskJob(job.id, checked)
        job.enabled = checked
        this.$message.success(checked ? '已启用' : '已停用')
      } catch (e) {
        job.enabled = !checked // 回滚 UI
        this.$message.error('切换失败: ' + errText(e))
      } finally {
        this.$set(job, '_toggling', false)
      }
    },

    onRun (job) {
      // live 交易类任务手动触发前二次确认（真实资金）。
      // ⚠ antd-vue 1.x 的 $confirm 是回调式（不返回 Promise，不可 await）
      if (inspectActions(job.actions).live) {
        this.$confirm({
          title: `手动触发「${job.name}」？`,
          content: '该任务包含 live 实盘交易动作，触发即可能真实下单。',
          okText: '确认触发',
          okType: 'danger',
          cancelText: '取消',
          onOk: () => this.doRun(job)
        })
        return
      }
      this.doRun(job)
    },

    async doRun (job) {
      this.$set(job, '_running', true)
      try {
        await runTaskJob(job.id)
        this.$message.success(`已触发: ${job.name}`)
        this.fetchRuns()
      } catch (e) {
        this.$message.error('触发失败: ' + errText(e))
      } finally {
        this.$set(job, '_running', false)
      }
    },

    async onDelete (job) {
      try {
        await deleteTaskJob(job.id)
        this.$message.success('已删除')
        this.refreshAll()
      } catch (e) {
        this.$message.error('删除失败: ' + errText(e))
      }
    },

    onViewRuns (job) {
      this.scopeJob = { id: job.id, name: job.name }
      this.activeTab = 'runs'
      this.fetchRuns()
    },

    onClearScope () {
      this.scopeJob = null
      this.fetchRuns()
    },

    onRefreshRuns (append) {
      if (append) {
        // 无分页游标，加载更多=扩大 limit 重拉全量
        this.runsLimit += 100
      }
      this.fetchRuns()
    }
  }
}
</script>

<style scoped>
.task-center {
  padding: 24px;
}

.status-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  flex-wrap: wrap;
  gap: 8px;
}

.status-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}

.header-icon {
  font-size: 24px;
  color: #1890ff;
}

.header-title {
  font-size: 20px;
  font-weight: 600;
}

.status-tag {
  margin-left: 0;
}

.job-count {
  color: #999;
  font-size: 13px;
}

.main-tabs {
  margin-top: 8px;
}
</style>
