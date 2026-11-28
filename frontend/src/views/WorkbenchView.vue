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

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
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
            <button
              v-if="meta.key === 'voyage' || meta.key === 'cargo'"
              class="link"
              type="button"
              :data-testid="`detail-${row.id}`"
              @click="openDetail(row)"
            >
              详情/挂货
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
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
        <label v-if="meta.key === 'cargo'" class="create-field">
          <span>迁移办理号（存量切换后继续装载必填）</span>
          <input
            v-model="createValues['迁移办理号']"
            data-testid="create-迁移办理号"
            placeholder="如 MB-20261128-01；装载航次填原数字编号"
          />
        </label>
        <p v-if="migrationLinkResult" class="action-message" data-testid="migration-link-result">
          {{ migrationLinkResult }}
        </p>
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
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>

    <div v-if="detail" class="modal-backdrop" data-testid="detail-modal">
      <div class="modal">
        <h3>
          {{ detail.voyage ? '航次详情' : '装货详情' }} #{{ detail.voyage ? detail.voyage.id : detail.cargo[0]?.id }}
        </h3>
        <p class="page-desc">
          车道：{{ detail.lane === 'active' ? '新进程（SQLite）' : '未切换进程' }}
          ｜ 挂货 {{ detail.cargo_count }} 笔，合计 {{ detail.cargo_pieces }} 件
        </p>
        <dl class="dag-detail">
          <template v-if="detail.voyage">
            <dt>船舶编号</dt><dd>{{ detail.voyage['船舶编号'] ?? '—' }}</dd>
            <dt>航线编号</dt><dd>{{ detail.voyage['航线编号'] ?? '—' }}</dd>
            <dt>计划离港</dt><dd>{{ detail.voyage['计划离港'] ?? '—' }}</dd>
            <dt>当前状态</dt><dd>{{ detail.voyage.status }}</dd>
          </template>
        </dl>
        <table class="data-table">
          <thead><tr><th>货物编号</th><th>品名</th><th>件数</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="item in detail.cargo" :key="String(item.id)">
              <td>{{ item.id }}</td>
              <td>{{ item['货物品名'] }}</td>
              <td>{{ item['件数'] }}</td>
              <td>{{ item.status }}</td>
            </tr>
            <tr v-if="!detail.cargo.length">
              <td colspan="4" class="empty-state">该航次暂无挂货</td>
            </tr>
          </tbody>
        </table>
        <div class="page-actions">
          <button class="btn" type="button" @click="detail = null">关闭</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'
import { loadVoyageDetail, type VoyageDetail } from '@/api/migration-service'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const detail = ref<VoyageDetail | null>(null)
const migrationLinkResult = ref('')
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
  migrationLinkResult.value = ''
  showCreate.value = true
}

async function openDetail(row: EntryRow) {
  errorMessage.value = ''
  const voyageId = meta.key === 'voyage' ? Number(row.id) : Number(row['装载航次'])
  if (!Number.isInteger(voyageId) || voyageId <= 0) {
    errorMessage.value = '该记录没有可用的数字航次编号'
    return
  }
  try {
    detail.value = await loadVoyageDetail(voyageId)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '详情读取失败'
  }
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  migrationLinkResult.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    const link = (result.entry as Record<string, unknown> | undefined)?.migration_link
    if (typeof link === 'string' && link) {
      migrationLinkResult.value = `已关联迁移办理清单：${link}，装载航次按原编号核对通过`
      await reload()
      await nextTick()
      return
    }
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
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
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
