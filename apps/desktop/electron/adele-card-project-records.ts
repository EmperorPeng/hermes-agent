import { readControl, selectedTarget, targetName, targetScope } from './adele-fleet-status'

export interface ProjectCardScope { fleet: string; profile: string; board: string; task: string; scope: string }
export type RecordMode = 'current' | 'history'
interface ProjectEntry {
  id: number; key: string; kind: 'decision' | 'requirement'; relation: 'direct' | 'successor';
  prior: string | null; successor: string | null; summary: string | null
}
export type ProjectPage = { state: 'unavailable' | 'target_changed' } |
  { state: 'available'; tenant: string; customer: string; project: string; mode: RecordMode; entries: ProjectEntry[]; next: string | null }

const cursor = (v: unknown): v is string => typeof v === 'string' && /^(?:start|[1-9][0-9]{0,18}\.[a-f0-9]{64})$/.test(v)
const label = (v: unknown, max: number): v is string => typeof v === 'string' && !!v.trim() && [...v].length <= max && !/[\p{C}\p{Zl}\p{Zp}]/u.test(v)

export async function readCardProjectRecords(userData: string, s: ProjectCardScope, mode: RecordMode, after: string): Promise<ProjectPage> {
  if (!s || ![s.fleet, s.profile, s.task].every(targetName) || typeof s.board !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(s.board) ||
      !['current', 'history'].includes(mode) || !cursor(after)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target || targetScope(target) !== s.scope || s.fleet !== target.fleet_id) { return { state: 'target_changed' } }
  try {
    const { outcome, result: r } = await readControl(target, 'card-project-records', [`--work-profile=${s.profile}`, `--board=${s.board}`,
      `--task-id=${s.task}`, `--record-mode=${mode}`, `--cursor=${after}`])
    if (outcome !== 'available' || r.profile !== s.profile || r.board !== s.board || r.task_id !== s.task || r.mode !== mode ||
        r.cursor !== after || !label(r.tenant, 128) || !label(r.customer, 128) || !label(r.project, 128) || !Array.isArray(r.entries) ||
        r.entries.length > 30 || !(r.next === null || (cursor(r.next) && r.next !== 'start' && r.entries.length === 30))) {
      return { state: 'unavailable' }
    }
    let previous = after === 'start' ? Infinity : Number(after.split('.')[0])
    const entries: ProjectEntry[] = []
    for (const e of r.entries) {
      if (!e || !Number.isSafeInteger(e.id) || e.id < 1 || e.id >= previous || !label(e.key, 96) ||
          !['decision', 'requirement'].includes(e.kind) || !['direct', 'successor'].includes(e.relation) ||
          !(e.prior === null || label(e.prior, 96)) || !(e.successor === null || label(e.successor, 96)) ||
          !(e.summary === null || label(e.summary, 100)) || (mode === 'current' && e.successor !== null)) {
        return { state: 'unavailable' }
      }
      previous = e.id
      entries.push({ id: e.id, key: e.key, kind: e.kind, relation: e.relation, prior: e.prior, successor: e.successor, summary: e.summary })
    }
    if (r.next !== null && !r.next.startsWith(String(previous) + '.')) { return { state: 'unavailable' } }
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== s.scope) { return { state: 'target_changed' } }
    return { state: 'available', mode, tenant: r.tenant, customer: r.customer, project: r.project, entries, next: r.next }
  } catch { return { state: 'unavailable' } }
}
