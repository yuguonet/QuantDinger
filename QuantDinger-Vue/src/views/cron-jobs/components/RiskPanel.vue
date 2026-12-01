<!--
  views/cron-jobs/components/RiskPanel.vue — admin 风控面板
  作用：风险规则查看/编辑（PATCH /api/cron/risk/rules）、当日额度消耗、熔断状态与重置、
        调度引擎健康（扫描器/leader/事件积压/预算余量，GET /api/cron/health）。
        风控语义依据契约 §H：live开关→频率→仓位→标的状态→熔断→全局预算，状态持久化。
  坑点：
   1. 契约只给了 GET /risk/state + PATCH /risk/rules 两个口，熔断"重置"没有独立端点——
      这里复用 PATCH rules 带 reset_circuit_breaker:true（报告已记偏离），后端可换成独立
      POST 时前端只需改 doReset 一处。
   2. 后端返回结构未冻结，所有字段做容错读取（state.risk_rules || state.rules || state），
      未知字段不渲染但保留在原始 JSON 兜底区。
   3. live_enabled 是全局实盘总开关（契约 §H 双重确认的环境侧），编辑时强制二次确认。
   4. 本面板假定页面本身已由路由 permission:['admin'] 把关；若后端另做角色校验，
      以 403 响应为准（request.js 有 Demo Mode 提示）。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <div class="risk-panel">
    <!-- 顶部：额度 + 熔断 -->
    <div class="state-row">
      <div class="state-card">
        <div class="state-title"><a-icon type="gauge" /> 当日额度消耗</div>
        <div v-if="quota" class="quota-body">
          <a-progress
            :percent="quotaPercent"
            :status="quotaPercent >= 100 ? 'exception' : 'active'"
          />
          <div class="quota-text">
            触发 {{ quota.used != null ? quota.used : '-' }} / {{ quota.limit != null ? quota.limit : '不限' }}
            <span v-if="quota.budget_remaining != null" class="quota-sub">
              风暴预算剩余 {{ quota.budget_remaining }}
            </span>
          </div>
        </div>
        <div v-else class="state-empty">状态接口未返回额度信息</div>
      </div>

      <div class="state-card">
        <div class="state-title"><a-icon type="warning" /> 熔断状态</div>
        <div v-if="breaker">
          <a-tag :color="breaker.triggered ? 'red' : 'green'" class="breaker-tag">
            {{ breaker.triggered ? '已熔断' : '正常' }}
          </a-tag>
          <div v-if="breaker.triggered" class="breaker-info">
            <div v-if="breaker.reason">原因：{{ breaker.reason }}</div>
            <div v-if="breaker.since">自 {{ fmtTs(breaker.since) }}</div>
          </div>
          <a-popconfirm
            title="确认重置熔断状态？将解除对 live 任务的全局停用。"
            @confirm="doReset"
          >
            <a-button size="small" danger :loading="resetting" :disabled="!breaker.triggered">
              <a-icon type="undo" /> 重置熔断
            </a-button>
          </a-popconfirm>
        </div>
        <div v-else class="state-empty">状态接口未返回熔断信息</div>
      </div>

      <div class="state-card">
        <div class="state-title"><a-icon type="dashboard" /> 引擎健康</div>
        <div v-if="health" class="health-body">
          <div class="health-line">扫描器/Leader：{{ healthText('scanner', 'leader') }}</div>
          <div class="health-line">事件积压：{{ healthText('event_backlog', 'backlog') }}</div>
          <div class="health-line">扫描延迟：{{ healthText('scan_lag', 'scan_lag_sec') }}</div>
          <div class="health-line">每日触发数：{{ healthText('fires_today', 'daily_fires') }}</div>
          <div class="health-line">风控拒绝数：{{ healthText('risk_rejects', 'risk_rejected') }}</div>
        </div>
        <div v-else class="state-empty">健康接口未就绪（GET /api/cron/health）</div>
      </div>
    </div>

    <!-- 风险规则 -->
    <a-divider orientation="left">风险规则（全局横切层，契约 §H）</a-divider>
    <a-spin :spinning="loading">
      <a-form-model
        :model="rules"
        :label-col="{ span: 5 }"
        :wrapper-col="{ span: 12 }"
        class="rules-form"
      >
        <a-form-model-item label="live 实盘总开关">
          <a-switch v-model="rules.live_enabled" />
          <div class="field-hint">
            全局实盘开关（叠加环境变量 QD_ALLOW_LIVE_TRADING 与管理员白名单，三者齐开才放行）——
            默认关闭，先模拟盘观察
          </div>
        </a-form-model-item>
        <a-form-model-item label="全局每日触发上限">
          <a-input-number v-model="rules.global_max_fires_per_day" :min="1" :max="100000" style="width: 160px" />
          <div class="field-hint">所有任务合计的每日触发预算，超额分级降载（低优先级丢弃并告警）</div>
        </a-form-model-item>
        <a-form-model-item label="单笔金额上限">
          <a-input-number v-model="rules.max_amount_per_order" :min="0" style="width: 160px" />
          <div class="field-hint">单笔买入金额/占比上限（仓位闸，复用 qd_budgeting 约束口径）</div>
        </a-form-model-item>
        <a-form-model-item label="当日累计买入上限">
          <a-input-number v-model="rules.max_daily_buy_amount" :min="0" style="width: 160px" />
          <div class="field-hint">当日全部交易动作累计买入上限，持久化在 qd_risk_state（重启不丢）</div>
        </a-form-model-item>
        <a-form-model-item label="默认冷却秒数">
          <a-input-number v-model="rules.default_cooldown_sec" :min="0" :max="86400" style="width: 160px" />
          <div class="field-hint">未单独配置 cooldown 的任务的默认值（抑抖动，不替代信号确认语义）</div>
        </a-form-model-item>
        <a-form-model-item label="连亏熔断阈值">
          <a-input-number v-model="rules.circuit_breaker_losses" :min="1" :max="100" style="width: 160px" />
          <div class="field-hint">连续亏损 N 次 → 自动停用全部 live 任务并告警（熔断闸）</div>
        </a-form-model-item>
        <a-form-model-item label="当日亏损熔断阈值">
          <a-input-number v-model="rules.circuit_breaker_daily_loss" :min="0" style="width: 160px" />
          <div class="field-hint">当日累计亏损超阈值 → 同上</div>
        </a-form-model-item>
        <a-form-model-item label="paper 滑点">
          <a-input-number v-model="rules.paper_slippage_bps" :min="0" :max="1000" style="width: 160px" />
          <span class="field-unit">bps</span>
          <div class="field-hint">模拟盘撮合口径：触发参考价 ± 滑点（契约 §H）</div>
        </a-form-model-item>
        <a-form-model-item :wrapper-col="{ span: 12, offset: 5 }">
          <a-button type="primary" :loading="saving" @click="saveRules">
            保存规则
          </a-button>
          <a-button style="margin-left: 8px" :loading="loading" @click="loadAll">
            刷新
          </a-button>
        </a-form-model-item>
      </a-form-model>
    </a-spin>

    <!-- 原始状态兜底 -->
    <a-collapse v-if="rawState" ghost>
      <a-collapse-panel key="raw" header="原始风控状态 JSON（未识别字段兜底）">
        <pre class="json-block">{{ jsonPretty(rawState) }}</pre>
      </a-collapse-panel>
    </a-collapse>
  </div>
</template>

<script>
import { getRiskState, patchRiskRules } from '@/api/task'
import { fmtTs, jsonPretty, errText } from '../taskCenter'

function defaultRules () {
  return {
    live_enabled: false,
    global_max_fires_per_day: 500,
    max_amount_per_order: null,
    max_daily_buy_amount: null,
    default_cooldown_sec: 600,
    circuit_breaker_losses: 3,
    circuit_breaker_daily_loss: null,
    paper_slippage_bps: 5
  }
}

export default {
  name: 'RiskPanel',
  props: {
    // 来自 index.vue 的 /api/cron/health 返回（可空）
    health: { type: Object, default: null }
  },
  data () {
    return {
      loading: false,
      saving: false,
      resetting: false,
      rawState: null,
      rules: defaultRules()
    }
  },
  computed: {
    quota () {
      const s = this.rawState || {}
      return s.daily_quota || s.quota || s.budget || null
    },
    quotaPercent () {
      const q = this.quota
      if (!q || q.limit == null || !q.limit) return 0
      return Math.min(100, Math.round(((q.used || 0) / q.limit) * 100))
    },
    breaker () {
      const s = this.rawState || {}
      return s.circuit_breaker || s.circuit || null
    }
  },
  mounted () {
    this.loadAll()
  },
  methods: {
    fmtTs,
    jsonPretty,

    /** 容错读取 health 里的多个候选键 */
    healthText (...keys) {
      const h = this.health || {}
      for (const k of keys) {
        if (h[k] != null) {
          return typeof h[k] === 'object' ? jsonPretty(h[k]) : String(h[k])
        }
      }
      return '-'
    },

    async loadAll () {
      this.loading = true
      try {
        const res = await getRiskState()
        this.rawState = res || {}
        const r = res.risk_rules || res.rules || res.data || res
        this.rules = Object.assign(defaultRules(), {
          live_enabled: !!r.live_enabled,
          global_max_fires_per_day: r.global_max_fires_per_day,
          max_amount_per_order: r.max_amount_per_order,
          max_daily_buy_amount: r.max_daily_buy_amount,
          default_cooldown_sec: r.default_cooldown_sec,
          circuit_breaker_losses: r.circuit_breaker_losses,
          circuit_breaker_daily_loss: r.circuit_breaker_daily_loss,
          paper_slippage_bps: r.paper_slippage_bps
        })
      } catch (e) {
        this.$message.warning('风控状态获取失败：' + errText(e))
      } finally {
        this.loading = false
      }
    },

    saveRules () {
      // 开全局 live 总开关 → 二次确认（⚠ antd-vue 1.x $confirm 回调式，不可 await）
      if (this.rules.live_enabled && !(this.rawState && this.rawState.live_enabled)) {
        this.$confirm({
          title: '开启全局 live 实盘总开关？',
          content: '开启后 live 任务在环境开关与白名单同时满足时将真实下单。请确认已充分理解风险。',
          okText: '确认开启',
          okType: 'danger',
          cancelText: '取消',
          onOk: () => this.doSaveRules()
        })
        return
      }
      this.doSaveRules()
    },

    async doSaveRules () {
      this.saving = true
      try {
        await patchRiskRules(Object.assign({}, this.rules))
        this.$message.success('风险规则已保存')
        this.loadAll()
      } catch (e) {
        this.$message.error(errText(e))
      } finally {
        this.saving = false
      }
    },

    async doReset () {
      this.resetting = true
      try {
        await patchRiskRules({ reset_circuit_breaker: true })
        this.$message.success('熔断状态已重置')
        this.loadAll()
      } catch (e) {
        this.$message.error(errText(e))
      } finally {
        this.resetting = false
      }
    }
  }
}
</script>

<style scoped>
.state-row {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 16px;
}

.state-card {
  border: 1px solid #f0f0f0;
  border-radius: 6px;
  padding: 14px 16px;
  background: #fafafa;
  min-height: 130px;
}

.state-title {
  font-weight: 600;
  margin-bottom: 10px;
}

.state-empty {
  color: #bbb;
  font-size: 12px;
}

.quota-text {
  font-size: 12px;
  color: #666;
}

.quota-sub {
  color: #999;
  margin-left: 8px;
}

.breaker-tag {
  margin-bottom: 8px;
}

.breaker-info {
  color: #fa541c;
  font-size: 12px;
  margin-bottom: 8px;
}

.health-body {
  font-size: 12px;
}

.health-line {
  line-height: 22px;
  color: #555;
}

.rules-form {
  margin-top: 8px;
}

.field-hint {
  color: #999;
  font-size: 12px;
  line-height: 1.7;
}

.field-unit {
  margin-left: 8px;
  color: #666;
  font-size: 12px;
}

.json-block {
  background: #fafafa;
  border: 1px solid #eee;
  border-radius: 3px;
  padding: 10px;
  max-height: 300px;
  overflow: auto;
  font-size: 11px;
}
</style>
