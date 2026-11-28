<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <!-- 展位确认链路：受理号查询（仅展位编排工作台） -->
    <section v-if="meta.key === 'booth'" class="acceptance-panel">
      <form class="filter-bar" @submit.prevent="queryAcceptance">
        <label class="filter-item">
          <span>受理号</span>
          <input
            v-model="acceptanceNo"
            data-testid="acceptance-input"
            placeholder="输入受理号，如 ACC-0001"
          />
        </label>
        <button class="btn" data-testid="query-acceptance" type="submit">查询确认进度</button>
      </form>
      <div v-if="acceptanceResult" class="acceptance-result" data-testid="acceptance-result">
        <p>
          展位 {{ acceptanceResult.booth_no }}（{{ acceptanceResult.booth_status }}）
          | 受理状态：{{ acceptanceResult.acceptance?.status }}
          | 面积预留：{{ acceptanceResult.reservation_status }}
          <template v-if="acceptanceResult.reservation?.release_reason">
            （{{ acceptanceResult.reservation.release_reason }}）
          </template>
        </p>
        <p v-if="acceptanceResult.design_used">
          当时所用方案：{{ acceptanceResult.design_used['设计风格'] }}
          （{{ acceptanceResult.design_used['登记编号'] }}，当前{{ acceptanceResult.design_used['status'] }}）
        </p>
        <p v-if="acceptanceResult.receipt">
          确认回执：{{ acceptanceResult.receipt['回执编号'] }}
          <span v-if="acceptanceResult.receipt_duplicated" class="text-danger">（重复签发异常）</span>
        </p>
        <p :class="acceptanceResult.entry_qualification.valid ? 'text-success' : 'text-danger'">
          当前进场资格：{{ acceptanceResult.entry_qualification.status }}
          <span v-if="acceptanceResult.entry_qualification.reason">
            — {{ acceptanceResult.entry_qualification.reason }}
          </span>
        </p>
        <p v-if="acceptanceResult.area_reusable_for_reapply" class="text-success">
          该面积已退出占用，可用于补办审核和进场
        </p>
      </div>
      <p v-if="acceptanceError" class="error-text">{{ acceptanceError }}</p>
    </section>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th v-for="column in extraColumns" :key="column">{{ column }}</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td v-for="column in extraColumns" :key="column">{{ row[column] || '—' }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + extraColumns.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="noticeMessage" class="notice-text">{{ noticeMessage }}</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import { fetchAcceptanceStatus } from '@/api/exhibition-client'
import type { AcceptanceStatus } from '@/data/exhibition-types'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const noticeMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

// 展位确认链路在列表上的附加列：受理号/进场资格（展位）、预留状态/使用结果（方案）
const EXTRA_COLUMNS: Record<string, string[]> = {
  booth: ['受理号', '进场资格'],
  design: ['预留状态', '使用结果'],
}
const extraColumns = computed(() => EXTRA_COLUMNS[meta.key] ?? [])

const acceptanceNo = ref('')
const acceptanceResult = ref<AcceptanceStatus | null>(null)
const acceptanceError = ref('')

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function queryAcceptance() {
  acceptanceResult.value = null
  acceptanceError.value = ''
  const no = acceptanceNo.value.trim()
  if (!no) {
    acceptanceError.value = '请输入受理号'
    return
  }
  try {
    acceptanceResult.value = await fetchAcceptanceStatus(no)
  } catch (error) {
    acceptanceError.value = error instanceof Error ? error.message : '受理号查询失败'
  }
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    noticeMessage.value = result.message
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.acceptance-panel {
  margin: 12px 0;
  padding: 12px;
  background: #f8f9fa;
  border-radius: 8px;
}
.acceptance-result {
  margin-top: 8px;
  font-size: 13px;
  line-height: 1.8;
}
.notice-text {
  color: #52c41a;
  margin-left: 12px;
}
.text-success { color: #52c41a; }
.text-danger { color: #f5222d; }
</style>
