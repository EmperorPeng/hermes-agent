import { randomUUID } from 'node:crypto'
import { dialog, type BrowserWindow } from 'electron'
import { invokeAdeleControl, readSignedFields, selectedTarget, signedDigest, targetName, targetScope } from './adele-fleet-status'

export type DocumentKind = 'report' | 'proposal' | 'minutes'
export interface BriefEntry {
  task: string; title: string; proposal: string; kind: DocumentKind
  state: 'suggested' | 'prepared' | 'source_revised' | 'plan_unavailable'; priorPlan: string | null
}
export interface WorkDraft {
  fleet_id: string; profile: string; board: string; tenant: string; task_id: string; request_id: string; key_id: string; valid_until: string
}
export type BriefInput = { action: 'read'; profile: string; cursor: string; scope?: string } |
  { action: 'prepare'; decision: WorkDraft; scope: string; language: 'ko' | 'en' }
export type BriefOutput = { state: 'unavailable' | 'invalid_file' | 'canceled' | 'denied' | 'source_changed' | 'expired' | 'target_changed' } |
  { state: 'page'; scope: string; profile: string; board: string; tenant: string; fleet: string; asOf: string;
    entries: BriefEntry[]; canPrepare: boolean; next: string | null } |
  { state: 'ready'; task: string; plan: string; existing: boolean }

const hash = (v: unknown): v is string => typeof v === 'string' && /^[0-9a-f]{64}$/.test(v)
const cursor = (v: unknown): v is string => typeof v === 'string' && /^(?:start|[1-9][0-9]{0,8}\.[0-9a-f]{64})$/.test(v)
const board = (v: unknown): v is string => typeof v === 'string' && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(v)
const text = (v: unknown, limit: number): v is string => typeof v === 'string' && [...v].length <= limit && !/[\p{C}\p{Zl}\p{Zp}]/u.test(v)
const fields = ['fleet_id', 'profile', 'board', 'tenant', 'task_id', 'request_id', 'key_id', 'valid_until'] as const

export async function personalWorkDocuments(userData: string, windowFor: () => BrowserWindow, query: BriefInput): Promise<BriefOutput> {
  if (!query || !['read', 'prepare'].includes(query.action)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return { state: 'unavailable' } }
  const scope = targetScope(target)
  if ((query.action === 'prepare' || query.scope !== undefined) && scope !== query.scope) { return { state: 'target_changed' } }
  try {
    if (query.action === 'read') {
      if (!targetName(query.profile) || !cursor(query.cursor) || (query.cursor !== 'start' && !query.scope)) { return { state: 'unavailable' } }
      const id = randomUUID()
      const { code, envelope } = await invokeAdeleControl(target, 'work-document-brief',
        [`--work-profile=${query.profile}`, `--work-after=${query.cursor}`], id)
      const r = envelope.result
      if (code !== 0 || envelope.outcome !== 'available' || r?.state !== 'available' || r.request_id !== id ||
          r.fleet_id !== target.fleet_id || r.profile !== query.profile || r.after !== query.cursor || !board(r.board) ||
          !text(r.tenant, 256) || typeof r.as_of !== 'string' || !Number.isFinite(Date.parse(r.as_of)) ||
          typeof r.can_prepare !== 'boolean' || !Array.isArray(r.items) || r.items.length > 16 ||
          !(r.next === null || (cursor(r.next) && r.next !== 'start' && r.items.length === 16))) { return { state: 'unavailable' } }
      const entries: BriefEntry[] = []
      for (const i of r.items) {
        if (!i || !targetName(i.task_id) || !text(i.title, 200) || !hash(i.proposal_id) || !['report', 'proposal', 'minutes'].includes(i.kind) ||
            !['suggested', 'prepared', 'source_revised', 'plan_unavailable'].includes(i.state) ||
            (['prepared', 'source_revised'].includes(i.state) ? !targetName(i.prior_plan) : i.prior_plan !== null)) { return { state: 'unavailable' } }
        entries.push({ task: i.task_id, title: i.title, kind: i.kind, proposal: i.proposal_id, state: i.state, priorPlan: i.prior_plan })
      }
      return { state: 'page', entries, profile: query.profile, board: r.board, fleet: target.fleet_id, scope, tenant: r.tenant,
        next: r.next, asOf: r.as_of, canPrepare: r.can_prepare }
    }
    const d = query.decision
    if (!d || Object.keys(d).length !== fields.length || ![d.key_id, d.profile, d.task_id].every(targetName) ||
        !text(d.tenant, 256) || !board(d.board) || !hash(d.request_id) || !/^[1-9][0-9]{0,10}$/.test(d.valid_until) ||
        d.fleet_id !== target.fleet_id) { return { state: 'invalid_file' } }
    const ko = query.language === 'ko'
    const picker = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: [{ name: 'JSON', extensions: ['json'] }],
      title: ko ? '문서 계획 준비 서명 파일 선택' : 'Select signed document plan request' })
    if (picker.canceled || picker.filePaths.length !== 1) { return { state: 'canceled' } }
    let signed: Record<string, string>
    try { signed = await readSignedFields(picker.filePaths[0], [...fields, 'signature']) }
    catch { return { state: 'invalid_file' } }
    if (!fields.every(k => d[k] === signed[k])) { return { state: 'invalid_file' } }
    const confirmation = await dialog.showMessageBox(windowFor(), { type: 'question', defaultId: 0, cancelId: 0,
      message: ko ? '선택한 업무 버전으로 문서 계획을 준비할까요?' : 'Prepare a document plan for this work revision?',
      buttons: ko ? ['돌아가기', '계획 준비'] : ['Go back', 'Prepare plan'],
      detail: [d.fleet_id, d.profile, d.board, d.tenant || (ko ? '(기본 테넌트)' : '(default tenant)'), d.task_id].join(' / ') +
        '\n' + (ko ? '제안 버전  ' : 'Proposal revision  ') + d.request_id })
    if (confirmation.response !== 1) { return { state: 'canceled' } }
    const actual = await selectedTarget(userData)
    if ('state' in actual || targetScope(actual) !== scope) { return { state: 'target_changed' } }
    windowFor()
    const { code, envelope } = await invokeAdeleControl(actual, 'work-document-prepare', [], d.request_id, JSON.stringify(signed))
    if (code !== 0) {
      if (envelope.outcome === 'rejected') {
        if (envelope.code === 'source_changed') { return { state: 'source_changed' } }
        if (envelope.code === 'request_expired') { return { state: 'expired' } }
        if (envelope.code === 'operator_not_authorized') { return { state: 'denied' } }
      }
      return { state: 'unavailable' }
    }
    const r = envelope.result
    if (envelope.outcome !== 'accepted' || r?.status !== 'accepted' || r.fleet_id !== d.fleet_id || r.request_id !== d.request_id ||
        r.proposal_id !== d.request_id || r.task_id !== d.task_id || !targetName(r.plan_task_id) || typeof r.replayed !== 'boolean' ||
        r.decision_sha256 !== signedDigest(signed)) { return { state: 'unavailable' } }
    return { state: 'ready', task: d.task_id, plan: r.plan_task_id, existing: r.replayed }
  } catch { return { state: 'unavailable' } }
}
