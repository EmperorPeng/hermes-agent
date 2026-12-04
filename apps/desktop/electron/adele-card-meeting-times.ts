import { instant, readControl, selectedTarget, targetName, targetScope } from './adele-fleet-status'

export interface MeetingCard { fleet: string; profile: string; board: string; task: string; scope: string }
export type MeetingCandidates =
  | { state: 'unavailable' | 'target_changed' }
  | { state: 'no_shared_review'; tenant: string; asOf: number }
  | { state: 'saved'; tenant: string; asOf: number; checkedAt: number; sharedAt: number | null;
      observed: 'candidates' | 'no_confirmed_candidate'; durationMinutes: number; participants: number;
      upcoming: { start: number; end: number }[]; upcomingCount: number; elapsed: number }

function time(value: unknown): number {
  // Reject local/relative time and arbitrary text. Return milliseconds for presentation in the operator's timezone.
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/.test(value)) {
    throw new Error('Invalid snapshot timestamp')
  }
  const ms = Date.parse(value)
  if (!Number.isFinite(ms)) { throw new Error('Invalid snapshot timestamp') }
  return ms
}

function count(v: unknown): v is number { return typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 }

export async function readCardMeetingTimes(userData: string, card: MeetingCard): Promise<MeetingCandidates> {
  if (!card || ![card.fleet, card.profile, card.task].every(targetName) || typeof card.board !== 'string' ||
      !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(card.board)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target || targetScope(target) !== card.scope || card.fleet !== target.fleet_id) { return { state: 'target_changed' } }
  try {
    const { outcome, result: r } = await readControl(target, 'card-meeting-candidates',
      [`--work-profile=${card.profile}`, `--board=${card.board}`, `--task-id=${card.task}`])
    if (outcome !== 'available' || r.profile !== card.profile || r.board !== card.board || r.task_id !== card.task || !targetName(r.tenant)) {
      return { state: 'unavailable' }
    }
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== card.scope) { return { state: 'target_changed' } }
    const asOf = time(r.as_of)
    if (r.snapshot === 'no_shared_review') { return { state: 'no_shared_review', tenant: r.tenant, asOf } }
    if (r.snapshot !== 'saved_availability_snapshot' || r.calendar_creation !== 'not_recorded' ||
        !['candidates', 'no_confirmed_candidate'].includes(r.observed_status) || !count(r.duration_minutes) || r.duration_minutes < 1 ||
        !count(r.required_participants) || r.required_participants < 1 || !(r.shared_at === null || instant(r.shared_at)) ||
        !count(r.upcoming_count) || !count(r.elapsed) || !Array.isArray(r.upcoming) || r.upcoming.length !== Math.min(10, r.upcoming_count) ||
        ((r.observed_status === 'no_confirmed_candidate') !== (r.elapsed + r.upcoming_count === 0))) { return { state: 'unavailable' } }
    const upcoming: { start: number; end: number }[] = []
    let last = asOf
    for (const slot of r.upcoming) {
      const start = time(slot?.start), end = time(slot?.end)
      if (start < last || end - start !== r.duration_minutes * 60000) { return { state: 'unavailable' } }
      upcoming.push({ start, end }); last = start
    }
    return { state: 'saved', tenant: r.tenant, asOf, checkedAt: time(r.checked_at), sharedAt: r.shared_at === null ? null : r.shared_at * 1000,
      observed: r.observed_status, durationMinutes: r.duration_minutes, participants: r.required_participants,
      upcoming, upcomingCount: r.upcoming_count, elapsed: r.elapsed }
  } catch { return { state: 'unavailable' } }
}
