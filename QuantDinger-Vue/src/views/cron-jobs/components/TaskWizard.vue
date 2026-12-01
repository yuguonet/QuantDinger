<!--
  views/cron-jobs/components/TaskWizard.vue — 任务创建/编辑四步向导
  作用：①形态选择（七型卡片）→ ②触发定义（分形态表单 + 条件表达式 + dry-run 回放）
        → ③动作配置（alert/agent_prompt/function/trade 多选，trade 须选 paper|live，
        live 双确认警示）→ ④风控参数（每项带一句话说明）+ trigger_spec JSON 预览。
        产出契约 §B 的 trigger_spec JSON（经 taskCenter.buildJobPayload）。
  坑点：
   1. 字段口径以契约 §B 为准：type 七型、cron 5 段支持 | 多段（周 7=周日）、at 为
      "YYYY-MM-DD HH:mm" 且必须未来 ≤365 天、timeframe 仅 1m|1d、priority 1 高 ~ 9 低。
   2. live 交易双确认：步骤③勾选"已知晓"才允许进下一步 + 提交前红色确认弹窗二次确认；
      后端还有环境开关 + 管理员白名单闸（契约 §H），前端确认不是唯一防线。
   3. function 动作是代码执行原语（§12.2 RCE 边界），表单里常驻警示文案。
   4. 编辑回填走 jobToForm（trigger_spec/actions/risk 三处来源），不要直接拷贝 job 对象。
   5. a-date-picker（ant-design-vue 1.x）必须用 moment 对象；提交时再格式化成字符串。
   6. dry-run 后端未就绪时 DryRunPanel 自行降级，不阻塞提交。
  来源：OpenClaw assistant / 前端D·多形态任务调度任务中心 / 2026-11-28
-->
<template>
  <a-modal
    :visible="visible"
    :width="920"
    :footer="null"
    :mask-closable="false"
    centered
    @cancel="$emit('cancel')"
  >
    <div class="task-wizard">
      <div class="wizard-header">
        <h3 class="wizard-title">
          <a-icon type="clock-circle" />
          {{ isEdit ? '编辑任务' : '新建任务' }}
          <a-tag v-if="isEdit" color="blue">#{{ editJob.id }}</a-tag>
        </h3>
      </div>

      <a-steps :current="currentStep" size="small" class="wizard-steps">
        <a-step title="形态选择" />
        <a-step title="触发定义" />
        <a-step title="动作配置" />
        <a-step title="风控参数" />
      </a-steps>

      <div class="wizard-content">
        <!-- ═══ Step 1：形态选择 ═══ -->
        <div v-show="currentStep === 0">
          <a-form-model
            ref="nameForm"
            :model="form"
            :rules="nameRules"
            :label-col="{ span: 5 }"
            :wrapper-col="{ span: 18 }"
          >
            <a-form-model-item label="任务名称" prop="name" class="name-item">
              <a-input v-model="form.name" placeholder="如：茅台回落自动买" :maxLength="60" />
            </a-form-model-item>
          </a-form-model>

          <div class="type-grid">
            <div
              v-for="t in taskTypes"
              :key="t.value"
              :class="['type-card', { active: form.type === t.value }]"
              @click="form.type = t.value"
            >
              <div class="type-icon" :style="{ color: t.color, background: t.color + '15' }">
                <a-icon :type="t.icon" />
              </div>
              <div class="type-name">{{ t.label }}</div>
              <div class="type-desc">{{ t.desc }}</div>
              <a-icon v-if="form.type === t.value" type="check-circle" class="type-check" />
            </div>
          </div>
        </div>

        <!-- ═══ Step 2：触发定义 ═══ -->
        <div v-show="currentStep === 1">
          <a-form-model
            ref="triggerForm"
            :model="form"
            :rules="stepRules"
            :label-col="{ span: 5 }"
            :wrapper-col="{ span: 18 }"
          >
            <!-- cron -->
            <template v-if="form.type === 'cron'">
              <a-form-model-item label="Cron 表达式" prop="cron">
                <a-input v-model="form.cron" placeholder="30 15 * * 1-5（分 时 日 月 周，可用 | 多段）" />
                <div v-if="cronPreview.length" class="field-hint">
                  <a-icon type="clock-circle" /> 下次触发：
                  <span v-for="(t, i) in cronPreview" :key="i" class="preview-time">{{ t }}</span>
                </div>
                <div class="field-hint">
                  示例：
                  <a @click="form.cron = '0 18 * * 1-5'">工作日18:00</a>
                  <a @click="form.cron = '*/5 9-15 * * 1-5'">盘中每5分钟</a>
                  <a @click="form.cron = '30 9 * * 1-5 | 0 15 * * 1-5'">9:30与15:00两段</a>
                </div>
              </a-form-model-item>
            </template>

            <!-- interval -->
            <template v-else-if="form.type === 'interval'">
              <a-form-model-item label="间隔秒数" prop="intervalSec">
                <a-input-number v-model="form.intervalSec" :min="5" :max="86400" style="width: 180px" />
                <span class="field-unit">秒（约 {{ intervalHuman }}）</span>
                <div class="field-hint">每隔 N 秒触发一次；建议 ≥60 秒，过密会挤占扫描预算</div>
              </a-form-model-item>
            </template>

            <!-- once -->
            <template v-else-if="form.type === 'once'">
              <a-form-model-item label="触发时刻" prop="at">
                <a-date-picker
                  v-model="form.at"
                  show-time
                  format="YYYY-MM-DD HH:mm"
                  placeholder="选择未来时刻"
                  style="width: 220px"
                />
                <div class="field-hint">必须严格在未来，且距今 ≤365 天（契约 §B）；触发一次后自动结束</div>
              </a-form-model-item>
            </template>

            <!-- price -->
            <template v-else-if="form.type === 'price'">
              <a-form-model-item label="标的代码" prop="symbols">
                <a-select
                  v-model="form.symbols"
                  mode="tags"
                  placeholder="输入代码后回车，可多个，如 600519"
                  :token-separators="[',', ' ']"
                  style="width: 100%"
                />
                <div class="field-hint">条件扫描按标的分桶，标的越多扫描开销越大（设计 §13.2#5）</div>
              </a-form-model-item>
              <a-form-model-item label="行情字段">
                <a-select v-model="form.metric" style="width: 200px">
                  <a-select-option v-for="m in metricChoices" :key="m.value" :value="m.value">{{ m.label }}</a-select-option>
                </a-select>
              </a-form-model-item>
              <a-form-model-item label="比较">
                <a-select v-model="form.op" style="width: 160px">
                  <a-select-option v-for="o in opChoices" :key="o.value" :value="o.value">{{ o.label }}</a-select-option>
                </a-select>
                <a-input-number v-model="form.value" style="width: 160px; margin-left: 8px" placeholder="阈值" />
              </a-form-model-item>
              <a-form-model-item label="周期/时段">
                <a-select v-model="form.timeframe" style="width: 120px">
                  <a-select-option value="1m">1m</a-select-option>
                  <a-select-option value="1d">1d</a-select-option>
                </a-select>
                <a-radio-group v-model="form.session" style="margin-left: 12px">
                  <a-radio value="trading">仅交易时段</a-radio>
                  <a-radio value="any">任意时段</a-radio>
                </a-radio-group>
              </a-form-model-item>
            </template>

            <!-- indicator -->
            <template v-else-if="form.type === 'indicator'">
              <a-form-model-item label="标的代码" prop="symbols">
                <a-select
                  v-model="form.symbols"
                  mode="tags"
                  placeholder="输入代码后回车，可多个，如 600519"
                  :token-separators="[',', ' ']"
                  style="width: 100%"
                />
              </a-form-model-item>
              <a-form-model-item label="形态表达式" prop="expr">
                <expression-editor
                  v-model="form.expr"
                  placeholder="如：MA(CLOSE,5) CROSSUP MA(CLOSE,20)"
                  :rows="2"
                />
                <div class="field-hint">形态算子按定型 bar 语义求值（CROSSUP 上穿 / CROSSDOWN 下穿）</div>
              </a-form-model-item>
              <a-form-model-item label="周期/时段">
                <a-select v-model="form.timeframe" style="width: 120px">
                  <a-select-option value="1m">1m</a-select-option>
                  <a-select-option value="1d">1d</a-select-option>
                </a-select>
                <a-radio-group v-model="form.session" style="margin-left: 12px">
                  <a-radio value="trading">仅交易时段</a-radio>
                  <a-radio value="any">任意时段</a-radio>
                </a-radio-group>
              </a-form-model-item>
            </template>

            <!-- event -->
            <template v-else-if="form.type === 'event'">
              <a-form-model-item label="事件名" prop="event">
                <a-auto-complete
                  v-model="form.event"
                  :data-source="knownEvents"
                  placeholder="如：lhb（龙虎榜落库）"
                  style="width: 100%"
                  option-filter-prop="children"
                />
                <div class="field-hint">
                  已知事件（mark_event 总线）：
                  <a v-for="e in knownEvents" :key="e" @click="form.event = e">{{ e }}</a>
                </div>
              </a-form-model-item>
            </template>

            <!-- agent -->
            <template v-else-if="form.type === 'agent'">
              <a-form-model-item label="结论过滤" prop="agentConclusion">
                <a-auto-complete
                  v-model="form.agentConclusion"
                  :data-source="['看多', '看空', '中性']"
                  placeholder="Agent 结论包含此关键词时触发"
                  style="width: 100%"
                />
              </a-form-model-item>
              <a-form-model-item label="最低置信度">
                <a-input-number v-model="form.agentMinConfidence" :min="0" :max="1" :step="0.05" style="width: 160px" />
                <div class="field-hint">0~1，只接受置信度 ≥ 该值的分析结论；agent 型带防回环限制（设计 §13.1#3）</div>
              </a-form-model-item>
            </template>

            <!-- 通用：复合条件 -->
            <a-divider orientation="left">附加复合条件（可选）</a-divider>
            <a-form-model-item label="条件表达式" prop="condition">
              <expression-editor
                v-model="form.condition"
                placeholder="如：price <= 1650 and not ST（留空则只按触发形态）"
                :rows="2"
              />
              <div class="field-hint">触发进入条件求值后的复合判定；求值三态 True/False/Undecidable，数据不足≠不满足</div>
            </a-form-model-item>
          </a-form-model>

          <!-- 条件历史回放 -->
          <a-divider orientation="left">条件回放（dry-run）</a-divider>
          <dry-run-panel
            :spec="previewSpec"
            :condition="form.condition"
            :days="30"
          />
        </div>

        <!-- ═══ Step 3：动作配置 ═══ -->
        <div v-show="currentStep === 2">
          <div class="section-title">选择动作（可多选，按顺序执行）</div>
          <a-checkbox-group v-model="form.actionTypes" class="action-checks">
            <a-checkbox value="alert"><a-icon type="alert" /> 告警推送 alert</a-checkbox>
            <a-checkbox value="agent_prompt"><a-icon type="robot" /> Agent 分析 agent_prompt</a-checkbox>
            <a-checkbox value="function"><a-icon type="code" /> 函数调用 function</a-checkbox>
            <a-checkbox value="trade"><a-icon type="stock" /> 交易指令 trade</a-checkbox>
          </a-checkbox-group>

          <a-alert
            v-if="form.actionTypes.includes('function')"
            type="warning"
            show-icon
            message="function 动作是代码执行原语（指向后端函数路径）"
            description="谁能建、函数路径白名单必须由管理员裁定（设计方案 §12.2）；多用户/公网部署时这是 RCE 边界，请谨慎授权。"
            style="margin: 12px 0"
          />

          <a-form-model
            ref="actionForm"
            :model="form"
            :label-col="{ span: 5 }"
            :wrapper-col="{ span: 18 }"
          >
            <!-- alert -->
            <template v-if="form.actionTypes.includes('alert')">
              <a-form-model-item label="告警渠道">
                <a-select v-model="form.alertChannel" style="width: 220px">
                  <a-select-option value="app">站内消息</a-select-option>
                  <a-select-option value="push">设备推送</a-select-option>
                  <a-select-option value="webhook">Webhook</a-select-option>
                </a-select>
                <div class="field-hint">渠道矩阵与降噪策略见设计方案 §12.3（以现有推送实现为准）</div>
              </a-form-model-item>
            </template>

            <!-- agent_prompt -->
            <template v-if="form.actionTypes.includes('agent_prompt')">
              <a-form-model-item label="Agent 提示词">
                <a-textarea
                  v-model="form.agentPrompt"
                  :rows="3"
                  placeholder="如：检查当前持仓与行情，给出是否加仓的简要建议"
                />
                <div class="field-hint">触发时以该提示词调用 Agent 分析（消耗 LLM 额度，注意 max_fires_per_day）</div>
              </a-form-model-item>
            </template>

            <!-- function -->
            <template v-if="form.actionTypes.includes('function')">
              <a-form-model-item label="函数路径">
                <a-input
                  v-model="form.functionPath"
                  placeholder="app.agent.chain.evaluator.auto_evaluate"
                />
                <div class="field-hint">后端可调用函数路径（动态加载，resolve_function_path 口径）</div>
              </a-form-model-item>
            </template>

            <!-- trade -->
            <template v-if="form.actionTypes.includes('trade')">
              <a-divider orientation="left">交易指令（必经风控闸）</a-divider>
              <a-form-model-item label="方向">
                <a-radio-group v-model="form.tradeSide">
                  <a-radio value="buy">买入</a-radio>
                  <a-radio value="sell">卖出</a-radio>
                </a-radio-group>
              </a-form-model-item>
              <a-form-model-item label="模式">
                <a-radio-group v-model="form.tradeMode">
                  <a-radio value="paper">模拟盘 paper（默认）</a-radio>
                  <a-radio value="live"><span class="live-radio">实盘 live</span></a-radio>
                </a-radio-group>
              </a-form-model-item>
              <a-form-model-item label="金额">
                <a-select v-model="form.tradeAmountKind" style="width: 180px">
                  <a-select-option value="fixed_cash">固定金额（元）</a-select-option>
                  <a-select-option value="percent_position">仓位占比（%）</a-select-option>
                </a-select>
                <a-input-number
                  v-model="form.tradeAmountValue"
                  :min="0"
                  style="width: 160px; margin-left: 8px"
                />
              </a-form-model-item>

              <a-alert
                v-if="form.tradeMode === 'live'"
                type="error"
                show-icon
                class="live-warn"
                message="⚠ 实盘交易：真实资金、真实下单"
                description="触发即下单，且行情型条件可能在盘中反复命中。风控闸（频率/仓位/状态/熔断）会前置拦截，但仍可能产生真实亏损。请再三确认。"
              />
              <a-checkbox
                v-if="form.tradeMode === 'live'"
                v-model="liveAck1"
                class="live-ack"
              >
                我已知晓实盘交易的真实资金风险
              </a-checkbox>
            </template>
          </a-form-model>
        </div>

        <!-- ═══ Step 4：风控参数 ═══ -->
        <div v-show="currentStep === 3">
          <a-form-model
            :model="form"
            :label-col="{ span: 6 }"
            :wrapper-col="{ span: 17 }"
            class="risk-form"
          >
            <a-form-model-item label="每日最大触发次数">
              <a-input-number v-model="form.maxFiresPerDay" :min="1" :max="10000" style="width: 160px" />
              <div class="field-hint">max_fires_per_day：单任务每日触发上限，超出即拒绝并留痕（防触发风暴）</div>
            </a-form-model-item>
            <a-form-model-item label="触发冷却">
              <a-input-number v-model="form.cooldownSec" :min="0" :max="86400" style="width: 160px" />
              <span class="field-unit">秒</span>
              <div class="field-hint">cooldown_sec：两次触发的最小间隔，抑制条件抖动反复触发（不替代确认语义）</div>
            </a-form-model-item>
            <a-form-model-item label="优先级">
              <a-input-number v-model="form.priority" :min="1" :max="9" style="width: 160px" />
              <div class="field-hint">priority：1 最高 ~ 9 最低；风暴降载时按此保高优先级任务（设计 §13.2#7）</div>
            </a-form-model-item>
            <a-form-model-item label="触发语义">
              <a-radio-group v-model="form.triggerMode">
                <a-radio value="edge">edge 边沿</a-radio>
                <a-radio value="level">level 持续</a-radio>
              </a-radio-group>
              <div class="field-hint">
                edge：命中后需条件先复位（不再满足）才能再次触发；
                level：持续满足时按提醒间隔重复提醒
              </div>
              <template v-if="form.triggerMode === 'level'">
                <a-input-number v-model="form.remindIntervalSec" :min="60" :max="86400" style="width: 160px; margin-top: 6px" />
                <span class="field-unit">秒重复提醒一次</span>
              </template>
            </a-form-model-item>
            <a-form-model-item label="信号确认">
              <a-radio-group v-model="form.confirm">
                <a-radio value="bar_close">bar_close 收盘确认（默认）</a-radio>
                <a-radio value="realtime">realtime 实时</a-radio>
              </a-radio-group>
              <div class="field-hint">
                confirm：bar_close 下盘中命中只算预警态（仅放行 alert 动作），bar 定型确认后才放行 trade；
                realtime 则立即放行——盘中指标"重画"风险自担（设计 §4）
              </div>
            </a-form-model-item>
            <a-form-model-item label="一次性任务">
              <a-switch v-model="form.oneShot" />
              <div class="field-hint">one_shot：命中并执行一次后自动停用（适合"到价提醒"类）</div>
            </a-form-model-item>
            <a-form-model-item label="熔断保护">
              <a-switch v-model="form.circuitBreaker" />
              <div class="field-hint">circuit_breaker：连亏 N 次或当日亏损超阈值时自动停用 live 任务并告警（设计 §7）</div>
            </a-form-model-item>
          </a-form-model>

          <a-divider orientation="left">trigger_spec 预览（契约 §B，schema_version=1）</a-divider>
          <pre class="spec-preview">{{ payloadPreview }}</pre>
        </div>
      </div>

      <!-- 底部按钮 -->
      <div class="wizard-footer">
        <a-button @click="$emit('cancel')">取消</a-button>
        <a-button
          v-if="currentStep > 0"
          style="margin-left: 8px"
          @click="currentStep--"
        >
          上一步
        </a-button>
        <a-button
          v-if="currentStep < 3"
          type="primary"
          style="margin-left: 8px"
          @click="nextStep"
        >
          下一步
        </a-button>
        <a-button
          v-else
          type="primary"
          :loading="submitting"
          style="margin-left: 8px"
          @click="handleSubmit"
        >
          {{ isEdit ? '保存修改' : '创建任务' }}
        </a-button>
      </div>
    </div>

    <!-- live 双确认弹窗（第 2 重确认） -->
    <a-modal
      :visible="liveConfirmVisible"
      title="实盘交易二次确认"
      ok-text="确认开启实盘"
      ok-type="danger"
      cancel-text="再想想"
      :confirm-loading="submitting"
      @ok="doSubmit"
      @cancel="liveConfirmVisible = false"
    >
      <a-alert
        type="error"
        show-icon
        message="该任务包含 live 实盘交易动作"
        description="触发即用真实资金下单。后端另有 QD_ALLOW_LIVE_TRADING 环境开关与管理员白名单双重闸（契约 §H），此确认仅是前端防线之一。"
      />
      <a-checkbox v-model="liveAck2" style="margin-top: 12px">
        我确认开启实盘交易，愿承担真实盈亏
      </a-checkbox>
    </a-modal>
  </a-modal>
</template>

<script>
import moment from 'moment'
import ExpressionEditor from './ExpressionEditor.vue'
import DryRunPanel from './DryRunPanel.vue'
import {
  TASK_TYPES,
  KNOWN_EVENTS,
  OP_CHOICES,
  METRIC_CHOICES,
  validateCronExpr,
  nextCronFires,
  fmtDateLocal,
  fmtDur,
  buildJobPayload,
  jobToForm
} from '../taskCenter'

function emptyForm () {
  return {
    name: '',
    type: 'cron',
    cron: '0 18 * * 1-5',
    intervalSec: 300,
    at: null,
    symbols: [],
    timeframe: '1m',
    session: 'trading',
    expr: '',
    metric: 'price',
    op: '<=',
    value: null,
    event: '',
    agentConclusion: '',
    agentMinConfidence: 0.7,
    condition: '',
    actionTypes: ['alert'],
    alertChannel: 'app',
    agentPrompt: '',
    functionPath: '',
    tradeSide: 'buy',
    tradeMode: 'paper',
    tradeAmountKind: 'fixed_cash',
    tradeAmountValue: 10000,
    maxFiresPerDay: 3,
    cooldownSec: 600,
    priority: 5,
    triggerMode: 'edge',
    remindIntervalSec: 1800,
    confirm: 'bar_close',
    oneShot: false,
    circuitBreaker: true
  }
}

export default {
  name: 'TaskWizard',
  components: { ExpressionEditor, DryRunPanel },
  props: {
    visible: { type: Boolean, default: false },
    editJob: { type: Object, default: null },
    submitting: { type: Boolean, default: false }
  },
  data () {
    return {
      currentStep: 0,
      form: emptyForm(),
      liveAck1: false,
      liveAck2: false,
      liveConfirmVisible: false,
      nameRules: {
        name: [{ required: true, message: '请输入任务名称', trigger: 'blur' }]
      },
      taskTypes: TASK_TYPES,
      knownEvents: KNOWN_EVENTS,
      opChoices: OP_CHOICES,
      metricChoices: METRIC_CHOICES
    }
  },
  computed: {
    isEdit () {
      return !!(this.editJob && this.editJob.id)
    },
    intervalHuman () {
      return fmtDur(this.form.intervalSec)
    },
    cronPreview () {
      if (this.form.type !== 'cron') return []
      return nextCronFires(this.form.cron, new Date(), 3).map(d => fmtDateLocal(d))
    },
    /** 步骤②校验规则（按形态动态） */
    stepRules () {
      const rules = {}
      if (this.form.type === 'cron') {
        rules.cron = [{ validator: this.validateCronField, trigger: 'blur' }]
      }
      if (this.form.type === 'interval') {
        rules.intervalSec = [{ required: true, type: 'number', min: 5, message: '间隔秒数 ≥ 5', trigger: 'change' }]
      }
      if (this.form.type === 'once') {
        rules.at = [{ validator: this.validateAt, trigger: 'change' }]
      }
      if (this.form.type === 'price') {
        rules.symbols = [{ validator: this.validateSymbols, trigger: 'change' }]
        rules.value = [{ required: true, message: '请输入比较阈值', trigger: 'blur' }]
      }
      if (this.form.type === 'indicator') {
        rules.symbols = [{ validator: this.validateSymbols, trigger: 'change' }]
        rules.expr = [{ required: true, message: '请输入形态表达式', trigger: 'blur' }]
      }
      if (this.form.type === 'event') {
        rules.event = [{ required: true, message: '请输入或选择事件名', trigger: 'blur' }]
      }
      if (this.form.type === 'agent') {
        rules.agentConclusion = [{ required: true, message: '请输入结论过滤词', trigger: 'blur' }]
      }
      return rules
    },
    /** 步骤② dry-run 用的 trigger_spec 预览（不带 name/actions） */
    previewSpec () {
      try {
        return buildJobPayload(this.form).trigger_spec
      } catch (e) {
        return null
      }
    },
    payloadPreview () {
      try {
        return JSON.stringify(buildJobPayload(this.form), null, 2)
      } catch (e) {
        return '（表单未完成，暂无法生成）'
      }
    }
  },
  watch: {
    visible (v) {
      if (v) this.reset()
    }
  },
  methods: {
    reset () {
      this.currentStep = 0
      this.liveAck1 = false
      this.liveAck2 = false
      this.liveConfirmVisible = false
      this.form = this.isEdit ? jobToForm(this.editJob) : emptyForm()
    },

    validateCronField (rule, value, callback) {
      const v = validateCronExpr(value)
      if (!v.ok) {
        callback(new Error(v.error))
      } else {
        callback()
      }
    },

    validateAt (rule, value, callback) {
      if (!value) {
        callback(new Error('请选择触发时刻'))
        return
      }
      const m = moment.isMoment(value) ? value : moment(value)
      if (!m.isValid()) {
        callback(new Error('时刻格式非法'))
        return
      }
      if (!m.isAfter(moment())) {
        callback(new Error('触发时刻必须严格在未来'))
        return
      }
      if (m.isAfter(moment().add(365, 'days'))) {
        callback(new Error('触发时刻距今不能超过 365 天'))
        return
      }
      callback()
    },

    validateSymbols (rule, value, callback) {
      if (!value || !value.length) {
        callback(new Error('请至少输入一个标的代码'))
      } else {
        callback()
      }
    },

    nextStep () {
      if (this.currentStep === 0) {
        this.$refs.nameForm.validate((ok) => {
          if (ok) this.currentStep++
        })
        return
      }
      if (this.currentStep === 1) {
        this.$refs.triggerForm.validate((ok) => {
          if (ok) this.currentStep++
        })
        return
      }
      if (this.currentStep === 2) {
        if (!this.form.actionTypes.length) {
          this.$message.warning('请至少选择一个动作')
          return
        }
        if (this.form.actionTypes.includes('agent_prompt') && !this.form.agentPrompt.trim()) {
          this.$message.warning('请填写 Agent 提示词')
          return
        }
        if (this.form.actionTypes.includes('function') && !this.form.functionPath.trim()) {
          this.$message.warning('请填写函数路径')
          return
        }
        if (this.form.tradeMode === 'live' && this.form.actionTypes.includes('trade') && !this.liveAck1) {
          this.$message.warning('请先勾选实盘风险确认')
          return
        }
      }
      this.currentStep++
    },

    handleSubmit () {
      // 名称兜底校验（步骤①没走 form rules）
      if (!this.form.name.trim()) {
        this.currentStep = 0
        this.$message.warning('请填写任务名称')
        return
      }
      const hasLive = this.form.actionTypes.includes('trade') && this.form.tradeMode === 'live'
      if (hasLive) {
        this.liveAck2 = false
        this.liveConfirmVisible = true
        return
      }
      this.doSubmit()
    },

    doSubmit () {
      if (this.liveConfirmVisible && !this.liveAck2) {
        this.$message.warning('请勾选确认后再提交')
        return
      }
      this.liveConfirmVisible = false
      const payload = buildJobPayload(this.form)
      this.$emit('submit', payload, { isLive: this.form.actionTypes.includes('trade') && this.form.tradeMode === 'live' })
    }
  }
}
</script>

<style scoped>
.wizard-title {
  font-size: 17px;
  font-weight: 600;
  margin-bottom: 12px;
}

.wizard-steps {
  margin-bottom: 20px;
}

.wizard-content {
  min-height: 320px;
  max-height: 56vh;
  overflow-y: auto;
  padding-right: 8px;
}

.name-item {
  margin-bottom: 12px;
}

.type-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px;
}

.type-card {
  position: relative;
  border: 1px solid #e8e8e8;
  border-radius: 6px;
  padding: 14px 12px;
  cursor: pointer;
  transition: all 0.2s;
}

.type-card:hover {
  border-color: #1890ff;
  box-shadow: 0 2px 8px rgba(24, 144, 255, 0.15);
}

.type-card.active {
  border-color: #1890ff;
  background: #e6f7ff;
}

.type-icon {
  width: 36px;
  height: 36px;
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  margin-bottom: 8px;
}

.type-name {
  font-weight: 600;
  font-size: 14px;
  margin-bottom: 4px;
}

.type-desc {
  color: #999;
  font-size: 12px;
  line-height: 1.5;
}

.type-check {
  position: absolute;
  top: 8px;
  right: 8px;
  color: #1890ff;
  font-size: 16px;
}

.field-hint {
  color: #999;
  font-size: 12px;
  line-height: 1.8;
}

.field-hint a {
  margin-left: 8px;
}

.preview-time {
  color: #1890ff;
  margin-right: 10px;
  font-family: Consolas, Menlo, monospace;
}

.field-unit {
  margin-left: 8px;
  color: #666;
  font-size: 12px;
}

.section-title {
  font-weight: 600;
  margin-bottom: 12px;
}

.action-checks {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.live-radio {
  color: #ff4d4f;
  font-weight: 600;
}

.live-warn {
  margin: 8px 0;
}

.live-ack {
  color: #ff4d4f;
  font-weight: 600;
}

.spec-preview {
  background: #f5f5f5;
  border: 1px solid #e8e8e8;
  border-radius: 4px;
  padding: 12px;
  font-size: 12px;
  max-height: 260px;
  overflow: auto;
  font-family: Consolas, Menlo, monospace;
}

.wizard-footer {
  margin-top: 16px;
  text-align: right;
  border-top: 1px solid #f0f0f0;
  padding-top: 12px;
}
</style>
