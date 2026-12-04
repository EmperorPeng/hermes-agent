import { instant, readControl, selectedTarget, targetName, targetScope } from './adele-fleet-status'

export type MeasurementDays = 7 | 30
interface Sample { median: number | null; samples: number }
interface Timings { elapsed: Sample; estimate: Sample }
interface Repetition extends Timings { title: string; cards: number; latest: string }
const causes = ['dependency', 'needs_input', 'capability', 'transient', 'unspecified'] as const
interface Block { cause: typeof causes[number]; events: number; cards: number; loops: number }
export type MeasurementResult = { state: 'unavailable' } | (Timings & { state: 'available'; days: MeasurementDays;
  fleet: string; profile: string; board: string; tenant: string; since: number; asOf: number; completed: number;
  repeatedCount: number; repeated: Repetition[]; blocks: Block[] })

function count(n: unknown): n is number { return typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 }
function sample(value: any, completed: number): Sample {
  if (!count(value?.samples) || value.samples > completed ||
      (value.samples === 0 ? value.median !== null : !(typeof value.median === 'number' && Number.isFinite(value.median) && value.median >= 0))) {
    throw new Error('Invalid work timing sample')
  }
  return { samples: value.samples, median: value.median }
}

export async function readWorkMeasurements(userData: string, profile: unknown, days: unknown): Promise<MeasurementResult> {
  if (!targetName(profile) || (days !== 7 && days !== 30)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return { state: 'unavailable' } }
  try {
    const { outcome, result: r } = await readControl(target, 'work-measurements', [`--work-profile=${profile}`, `--history-days=${days}`])
    if (outcome !== 'available' || r.profile !== profile || r.days !== days || typeof r.board !== 'string' ||
        !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(r.board) || typeof r.tenant !== 'string' || [...r.tenant].length > 256 ||
        /[\p{C}\p{Zl}\p{Zp}]/u.test(r.tenant) || !instant(r.as_of) || typeof r.since !== 'string' ||
        Date.parse(r.since) !== (r.as_of - days * 86400) * 1000 || !count(r.completed) || !count(r.repeated_count) ||
        r.repeated_count > Math.floor(r.completed / 2) || !Array.isArray(r.repeated) ||
        r.repeated.length !== Math.min(20, r.repeated_count) || !Array.isArray(r.blocks) || r.blocks.length > causes.length) {
      return { state: 'unavailable' }
    }
    const repeated: Repetition[] = []
    const blocks: Block[] = []
    for (const item of r.repeated) {
      if (!item || typeof item.title !== 'string' || [...item.title].length > 160 || /[\p{C}\p{Zl}\p{Zp}]/u.test(item.title) ||
          !targetName(item.latest) || !count(item.cards) || item.cards < 2 || item.cards > r.completed) { return { state: 'unavailable' } }
      repeated.push({ title: item.title, latest: item.latest, cards: item.cards,
        elapsed: sample(item.elapsed_seconds, item.cards), estimate: sample(item.estimate_minutes, item.cards) })
    }
    for (const item of r.blocks) {
      if (!item || !causes.includes(item.cause) || blocks.some(row => row.cause === item.cause) ||
          !count(item.events) || !count(item.distinct_cards) || item.distinct_cards < 1 || item.distinct_cards > item.events ||
          !count(item.loop_escalations) || item.loop_escalations > item.events) { return { state: 'unavailable' } }
      blocks.push({ cause: item.cause, events: item.events, cards: item.distinct_cards, loops: item.loop_escalations })
    }
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== targetScope(target)) { return { state: 'unavailable' } }
    return { state: 'available', days, profile, fleet: target.fleet_id, board: r.board, tenant: r.tenant, since: Date.parse(r.since) / 1000,
      asOf: r.as_of, completed: r.completed, elapsed: sample(r.elapsed_seconds, r.completed), estimate: sample(r.estimate_minutes, r.completed),
      repeatedCount: r.repeated_count, repeated, blocks }
  } catch { return { state: 'unavailable' } }
}
