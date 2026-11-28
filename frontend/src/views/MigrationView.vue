<template>
  <section class="page" data-testid="migration-console">
    <header class="page-head">
      <div>
        <h2>存量迁移办理</h2>
        <p class="page-desc">
          航次与货物存量从进程记录迁到 SQLite；按办理号取快照、切换、回滚，
          切换后原工作台仍按旧数字编号查看航次详情和挂货结果。
        </p>
      </div>
      <div class="page-actions">
        <span class="lane-chip" data-testid="lane-chip">当前车道：{{ laneLabel(lane) }}</span>
        <button class="btn" data-testid="refresh" type="button" @click="refresh">刷新</button>
      </div>
    </header>

    <form class="filter-bar" @submit.prevent="openBatch">
      <label class="filter-item">
        <span>迁移办理号</span>
        <input v-model="batchNo" data-testid="batch-no" placeholder="如 MB-20261128-01" required />
      </label>
      <label class="filter-item">
        <span>办理说明</span>
        <input v-model="note" data-testid="batch-note" placeholder="选填，记录切换原因" />
      </label>
      <button class="btn primary" data-testid="load-batch" type="submit">调阅办理清单</button>
    </form>

    <p v-if="errorMessage" class="error-text" data-testid="migration-error">{{ errorMessage }}</p>

    <div v-if="summary" class="stat-row">
      <article class="stat-card">
        <span class="stat-label">SQLite 航次存量</span>
        <strong class="stat-value">{{ summary.records.voyage ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">SQLite 货物存量</span>
        <strong class="stat-value">{{ summary.records.cargo ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">未切换进程航次</span>
        <strong class="stat-value">{{ summary.legacy_records.voyage ?? 0 }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">未切换进程货物</span>
        <strong class="stat-value">{{ summary.legacy_records.cargo ?? 0 }}</strong>
      </article>
    </div>

    <div v-if="checklist" class="migration-panel" data-testid="checklist-panel">
      <div class="page-head">
        <div>
          <h3>迁移办理清单 · {{ checklist.batch_no }}</h3>
          <p class="page-desc">
            状态：{{ statusLabel }} ｜ 快照水位 {{ checklist.snapshot_seq }} ｜
            承接 {{ checklist.totals.carryover_voyage }} 个航次、
            {{ checklist.totals.carryover_cargo }} 笔装货 ｜
            待承接补报 {{ checklist.totals.pending_legacy_events }} 条
          </p>
        </div>
        <div class="page-actions">
          <button class="btn" data-testid="snapshot" type="button" @click="run('snapshot')">取快照</button>
          <button class="btn primary" data-testid="switch" type="button" @click="run('switch')">切换存量</button>
          <button class="btn" data-testid="rollback" type="button" @click="run('rollback')">回滚</button>
        </div>
      </div>

      <p v-if="actionMessage" data-testid="action-message" class="action-message">{{ actionMessage }}</p>
      <p v-if="checklist.orphan_cargo.length" class="error-text" data-testid="orphan-warning">
        只有货物引用、没有航次的记录：{{ checklist.orphan_cargo.join('、') }}；切换/回滚会被拒绝。
      </p>

      <table class="data-table" data-testid="step-table">
        <thead>
          <tr><th>#</th><th>办理步骤</th><th>说明</th><th>状态</th></tr>
        </thead>
        <tbody>
          <tr v-for="step in checklist.checklist" :key="step.step" :data-testid="`step-${step.step}`">
            <td>{{ step.step }}</td>
            <td>{{ step.title }}</td>
            <td>{{ step.detail }}</td>
            <td :data-state="step.state">{{ step.state === 'done' ? '已完成' : '待执行' }}</td>
          </tr>
        </tbody>
      </table>

      <h4 class="section-title">切换时必须承接的航次与装货（按原编号）</h4>
      <table class="data-table" data-testid="carryover-table">
        <thead>
          <tr><th>类型</th><th>原编号</th><th>内容</th><th>挂靠航次</th><th>来源进程</th><th>承接说明</th><th>原编号回查</th></tr>
        </thead>
        <tbody>
          <tr
            v-for="row in checklist.carryover"
            :key="`${row.kind}-${row.entity_id}`"
            :data-testid="`carryover-${row.kind}-${row.entity_id}`"
          >
            <td>{{ row.kind_label }}</td>
            <td data-testid="carryover-id">{{ row.entity_id }}</td>
            <td>{{ row.description }}</td>
            <td>{{ row.voyage_id ?? '—' }}</td>
            <td>{{ row.origin_lane }}</td>
            <td>{{ row.reason }}</td>
            <td>
              <button
                class="link"
                type="button"
                :data-testid="`lookup-${row.kind}-${row.entity_id}`"
                @click="lookup(row.kind, row.entity_id)"
              >
                按原编号核对
              </button>
            </td>
          </tr>
          <tr v-if="!checklist.carryover.length">
            <td colspan="7" class="empty-state">快照尚未生成或没有需要承接的记录</td>
          </tr>
        </tbody>
      </table>

      <p v-if="lookupResult" class="action-message" data-testid="lookup-result">{{ lookupResult }}</p>

      <h4 class="section-title">原工作台回查（旧数字编号）</h4>
      <form class="filter-bar" @submit.prevent="openVoyage">
        <label class="filter-item">
          <span>航次编号</span>
          <input v-model="voyageIdInput" data-testid="voyage-id" placeholder="如 5" required />
        </label>
        <label class="filter-item">
          <span>查看车道</span>
          <select v-model="detailLane" data-testid="detail-lane">
            <option value="legacy">未切换进程（原工作台）</option>
            <option value="active">新进程</option>
          </select>
        </label>
        <button class="btn" data-testid="open-voyage" type="submit">打开航次详情</button>
      </form>
      <div v-if="voyageDetail" class="voyage-detail" data-testid="voyage-detail">
        <p>
          航次 #{{ voyageDetail.voyage.id }} ｜ 航线 {{ voyageDetail.voyage['航线编号'] }} ｜
          状态 {{ voyageDetail.voyage.status }} ｜ 车道 {{ laneLabel(voyageDetail.lane) }}
        </p>
        <p data-testid="voyage-cargo-count">
          挂货 {{ voyageDetail.cargo_count }} 笔，合计 {{ voyageDetail.cargo_pieces }} 件
        </p>
        <table class="data-table">
          <thead><tr><th>货物编号</th><th>品名</th><th>件数</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="item in voyageDetail.cargo" :key="String(item.id)">
              <td>{{ item.id }}</td>
              <td>{{ item['货物品名'] }}</td>
              <td>{{ item['件数'] }}</td>
              <td>{{ item.status }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <h4 class="section-title">快照水位之后的补报事件</h4>
      <table class="data-table" data-testid="legacy-event-table">
        <thead><tr><th>序号</th><th>模块</th><th>动作</th><th>原编号</th><th>时间</th></tr></thead>
        <tbody>
          <tr v-for="event in checklist.legacy_events" :key="event.seq">
            <td>{{ event.seq }}</td>
            <td>{{ event.module }}</td>
            <td>{{ event.event }}</td>
            <td>{{ event.entity_id }}</td>
            <td>{{ event.occurred_at }}</td>
          </tr>
          <tr v-if="!checklist.legacy_events.length">
            <td colspan="5" class="empty-state">没有待承接的补报</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="batchHistory.length" class="migration-history">
      <h4 class="section-title">历史办理号</h4>
      <p>
        <button
          v-for="batch in batchHistory"
          :key="batch.batch_no"
          class="link"
          type="button"
          :data-testid="`history-${batch.batch_no}`"
          @click="batchNo = batch.batch_no; openBatch()"
        >
          {{ batch.batch_no }}（{{ batch.status }}）
        </button>
      </p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  loadChecklist,
  loadSummary,
  loadVoyageDetail,
  lookupOriginal,
  rollbackStock,
  switchStock,
  takeSnapshot,
  type MigrationChecklist,
  type MigrationLane,
  type VoyageDetail,
} from '@/api/migration-service'

const batchNo = ref('')
const note = ref('')
const checklist = ref<MigrationChecklist | null>(null)
const summary = ref<Awaited<ReturnType<typeof loadSummary>> | null>(null)
const errorMessage = ref('')
const actionMessage = ref('')
const lookupResult = ref('')
const voyageIdInput = ref('')
const detailLane = ref<MigrationLane>('legacy')
const voyageDetail = ref<VoyageDetail | null>(null)

const lane = computed<MigrationLane>(() => (summary.value?.lane ?? 'legacy') as MigrationLane)
const batchHistory = computed(() => summary.value?.batches ?? [])

const STATUS_LABEL: Record<string, string> = {
  planned: '已立项',
  snapshotting: '正在取快照',
  snapshotted: '快照已取完',
  switching: '正在切换',
  switched: '已切换',
  blocked: '已拦截',
  rolled_back: '已回滚',
}
const statusLabel = computed(() => STATUS_LABEL[checklist.value?.status ?? ''] ?? (checklist.value?.status ?? '—'))

function laneLabel(value: string) {
  return value === 'active' ? '新进程' : '未切换进程'
}

async function refresh() {
  try {
    summary.value = await loadSummary()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '迁移状态读取失败'
  }
}

async function openBatch() {
  errorMessage.value = ''
  actionMessage.value = ''
  lookupResult.value = ''
  if (!batchNo.value.trim()) {
    errorMessage.value = '请先填写迁移办理号'
    return
  }
  try {
    checklist.value = await loadChecklist(batchNo.value.trim())
    await refresh()
  } catch (error) {
    checklist.value = null
    errorMessage.value = error instanceof Error ? error.message : '办理清单读取失败'
  }
}

async function run(kind: 'snapshot' | 'switch' | 'rollback') {
  errorMessage.value = ''
  actionMessage.value = ''
  const id = checklist.value?.batch_no ?? batchNo.value.trim()
  if (!id) {
    errorMessage.value = '请先填写迁移办理号'
    return
  }
  try {
    const call = kind === 'snapshot' ? takeSnapshot : kind === 'switch' ? switchStock : rollbackStock
    const result = await call(id, note.value || undefined)
    if (!result.ok) throw new Error(result.message)
    actionMessage.value = result.message
    if (result.checklist) checklist.value = result.checklist
    else checklist.value = await loadChecklist(id)
    await refresh()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '迁移办理失败'
    if (id) {
      try {
        checklist.value = await loadChecklist(id)
      } catch {
        /* 保留原有错误提示 */
      }
    }
    await refresh()
  }
}

async function lookup(kind: 'voyage' | 'cargo', entityId: number) {
  const laneForCheck: MigrationLane = checklist.value?.lane ?? lane.value
  const result = await lookupOriginal(kind, entityId, laneForCheck)
  lookupResult.value = result.found
    ? `${kind === 'voyage' ? '航次' : '装货'} #${entityId} 在${laneLabel(result.lane)}按原编号查到，状态「${result.entry?.status ?? '—'}」`
    : `${kind === 'voyage' ? '航次' : '装货'} #${entityId} 在${laneLabel(result.lane)}查不到：${result.message ?? ''}`
}

async function openVoyage() {
  errorMessage.value = ''
  voyageDetail.value = null
  const id = Number(voyageIdInput.value)
  if (!Number.isInteger(id) || id <= 0) {
    errorMessage.value = '航次编号必须是原数字编号'
    return
  }
  try {
    voyageDetail.value = await loadVoyageDetail(id, detailLane.value, checklist.value?.batch_no)
    await refresh()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '航次详情读取失败'
  }
}

onMounted(refresh)
</script>
