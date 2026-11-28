/** 迁移办理的请求封装：车道、快照/切换/回滚、清单、原编号回查。 */
import { request } from './client'

export type MigrationLane = 'legacy' | 'active'

export type CarryoverRow = {
  kind: 'voyage' | 'cargo'
  kind_label: string
  entity_id: number
  voyage_id: number | null
  description: string
  origin_lane: string
  reason: string
  recorded_at: string
}

export type ChecklistStep = {
  step: number
  title: string
  detail: string
  state: 'done' | 'pending'
  blocking?: (number | string)[]
}

export type MigrationChecklist = {
  batch_no: string
  status: string
  lane: MigrationLane
  note: string
  snapshot_seq: number
  snapshot_at: string | null
  switched_at: string | null
  rolled_back_at: string | null
  totals: {
    carryover_voyage: number
    carryover_cargo: number
    pending_legacy_events: number
    snapshot_rows: number
  }
  carryover: CarryoverRow[]
  legacy_events: { seq: number; module: string; event: string; entity_id: number; occurred_at: string }[]
  orphan_cargo: number[]
  missing: string[]
  checklist: ChecklistStep[]
}

export type MigrationResult = {
  ok: boolean
  message: string
  batch_no?: string | null
  status?: string | null
  lane?: string | null
  checklist?: MigrationChecklist | null
}

export type Verification = {
  batch_no: string
  status: string
  lane: MigrationLane
  checks: {
    kind: string
    kind_label: string
    entity_id: number
    voyage_id: number | null
    expected_slot: string
    found: boolean
    status: string | null
    origin: string | null
  }[]
  all_found: boolean
}

export type VoyageDetail = {
  ok: boolean
  voyage: Record<string, string | number | boolean>
  cargo: Record<string, string | number | boolean>[]
  cargo_count: number
  cargo_pieces: number
  lane: MigrationLane
}

function laneHeaders(lane: MigrationLane): Record<string, string> {
  return { 'X-Migration-Lane': lane }
}

async function post(path: string, body: unknown): Promise<MigrationResult> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  return (await response.json()) as MigrationResult
}

export async function takeSnapshot(batchNo: string, note?: string) {
  return post('/api/migration/snapshot', { batch_no: batchNo, note })
}

export async function switchStock(batchNo: string, note?: string) {
  return post('/api/migration/switch', { batch_no: batchNo, note })
}

export async function rollbackStock(batchNo: string, note?: string) {
  return post('/api/migration/rollback', { batch_no: batchNo, note })
}

export async function loadChecklist(batchNo: string): Promise<MigrationChecklist> {
  const response = await request(`/api/migration/batches/${encodeURIComponent(batchNo)}`)
  const payload = (await response.json()) as MigrationResult
  if (!payload.ok || !payload.checklist) throw new Error(payload.message)
  return payload.checklist
}

export async function verifyCarryover(
  batchNo: string,
  kind?: 'voyage' | 'cargo',
  entityId?: number,
): Promise<Verification> {
  const params = new URLSearchParams()
  if (kind) params.set('kind', kind)
  if (entityId != null) params.set('entity_id', String(entityId))
  const query = params.toString()
  const response = await request(`/api/migration/batches/${encodeURIComponent(batchNo)}/verify?${query}`)
  return (await response.json()) as Verification
}

export async function lookupOriginal(
  module: 'voyage' | 'cargo',
  id: number,
  lane?: MigrationLane,
) {
  const query = lane ? `?lane=${lane}` : ''
  const response = await request(`/api/migration/records/${module}/${id}${query}`, {
    headers: lane ? laneHeaders(lane) : {},
  })
  return (await response.json()) as {
    ok: boolean
    found: boolean
    lane: MigrationLane
    entry?: Record<string, string | number | boolean>
    message?: string
  }
}

export async function loadVoyageDetail(
  voyageId: number,
  lane?: MigrationLane,
  batchNo?: string,
): Promise<VoyageDetail> {
  const params = new URLSearchParams()
  if (lane) params.set('lane', lane)
  if (batchNo) params.set('batch_no', batchNo)
  const response = await request(`/api/migration/voyages/${voyageId}/detail?${params.toString()}`, {
    headers: lane ? laneHeaders(lane) : {},
  })
  const payload = (await response.json()) as VoyageDetail
  if (!response.ok) throw new Error('航次详情读取失败')
  return payload
}

export async function loadSummary() {
  const response = await request('/api/migration/summary')
  return (await response.json()) as {
    lane: MigrationLane
    active_batch: string | null
    records: Record<string, number>
    legacy_records: Record<string, number>
    legacy_events: number
    batches: { batch_no: string; status: string; switched_at: string | null }[]
  }
}
