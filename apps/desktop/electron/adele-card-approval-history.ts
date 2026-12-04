import { instant, readControl, selectedTarget, targetName, targetScope } from './adele-fleet-status'

export interface ApprovalCard { fleet: string; profile: string; board: string; task: string; scope: string }
const exact = ['pending', 'approved', 'expired', 'denied', 'cancelled', 'refused', 'dispatching', 'used'] as const
const staged = ['staging', 'pending', 'awaiting_decision', 'expired', 'applying', 'applied', 'refused', 'denied'] as const
interface Entry {
  id: string; lane: 'terminal' | 'plugin' | 'memory' | 'skills'; status: typeof exact[number] | typeof staged[number];
  updated: number; expires: number | null; proposal: string | null; receipt: string | null;
  dispatch: 'dispatching' | 'returned' | 'outcome_unknown' | null; effect: 'applied' | 'no_effect' | null
}
export type ApprovalHistory = { state: 'unavailable' | 'target_changed' } |
  { state: 'available'; tenant: string; checked: number; entries: Entry[]; next: string | null }

const cursor = (v: unknown): v is string => typeof v === 'string' && /^(?:start|[1-9][0-9]{0,18}\.[a-f0-9]{64})$/.test(v)
const date = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 8_640_000_000_000
const receiptId = (v: unknown): v is string => typeof v === 'string' && /^[a-f0-9]{32}$/.test(v)

function validNext(before: string, next: unknown, count: number) {
  if (next === null) { return true }
  if (count !== 20 || !cursor(next) || next === 'start') { return false }
  const [anchor, scope] = next.split('.')
  if (before === 'start') { return true }
  const [previous, originalScope] = before.split('.')
  return scope === originalScope && BigInt(anchor) < BigInt(previous)
}

export async function readCardApprovalHistory(userData: string, card: ApprovalCard, before: string): Promise<ApprovalHistory> {
  if (!card || ![card.fleet, card.task, card.profile].every(targetName) || typeof card.board !== 'string' ||
      !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(card.board) || !cursor(before)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target || targetScope(target) !== card.scope || target.fleet_id !== card.fleet) { return { state: 'target_changed' } }
  try {
    const { outcome, result: r } = await readControl(target, 'card-approval-history', [`--work-profile=${card.profile}`,
      `--board=${card.board}`, `--task-id=${card.task}`, `--cursor=${before}`])
    if (outcome !== 'available' || r.profile !== card.profile || r.board !== card.board || r.task_id !== card.task ||
        r.cursor !== before || !targetName(r.tenant) || r.coverage !== 'indexed_tool_approvals' || !instant(r.checked_at) ||
        !Array.isArray(r.entries) || r.entries.length > 20 || !validNext(before, r.next, r.entries.length)) { return { state: 'unavailable' } }
    const entries: Entry[] = []
    for (const row of r.entries) {
      if (!row || typeof row.approval_id !== 'string' || !/^[a-f0-9]{64}$/.test(row.approval_id) || !date(row.updated_at) ||
          !(row.receipt_id === null ? row.dispatch_state === null && row.reviewed_effect === null :
            receiptId(row.receipt_id) && ['returned', 'dispatching', 'outcome_unknown'].includes(row.dispatch_state) &&
            [null, 'applied', 'no_effect'].includes(row.reviewed_effect))) { return { state: 'unavailable' } }
      if (row.lane === 'memory' || row.lane === 'skills') {
        if (!staged.includes(row.status) || !receiptId(row.proposal_id) || !(row.expires_at === null || date(row.expires_at))) {
          return { state: 'unavailable' }
        }
      } else if (!['terminal', 'plugin'].includes(row.lane) || !exact.includes(row.status) || row.proposal_id !== null || !date(row.expires_at)) {
        return { state: 'unavailable' }
      }
      entries.push({ id: row.approval_id, lane: row.lane, status: row.status, updated: row.updated_at, expires: row.expires_at,
        proposal: row.proposal_id, receipt: row.receipt_id, dispatch: row.dispatch_state, effect: row.reviewed_effect })
    }
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== card.scope) { return { state: 'target_changed' } }
    return { state: 'available', tenant: r.tenant, checked: r.checked_at, next: r.next, entries }
  } catch { return { state: 'unavailable' } }
}
