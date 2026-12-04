import { execFile } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { open } from 'node:fs/promises'
import path from 'node:path'

type Remaining = 'work_remaining' | 'no_work_observed' | 'not_applicable' | 'unconfirmed'

export type AdeleFleetStatus =
  | { state: 'unconfigured'; configPath: string }
  | { state: 'unconfirmed'; code: 'invalid_target' | 'gateway_unconfirmed' }
  | { state: 'available'; fleet: string; distro: string; checkedAt: number; generation: number | null;
      latched: boolean; remaining: Remaining; validUntil: number | null; authority: string | null; observationsDigest: string | null }

export type AdeleStopReceipt =
  | { state: 'canceled' }
  | { state: 'unconfigured'; configPath: string }
  | { state: 'unconfirmed'; code: 'invalid_target' | 'gateway_unconfirmed' | 'invalid_stop_file' |
      'stop_not_observed' | 'stop_receipt_mismatch' | 'review_key_unavailable' }
  | { state: 'available'; fleet: string; stopRequestId: string; generation: number; recordedAt: number }

export interface Target {
  fleet_id: string
  distro: string
  user: string
  python: string
  gateway_home: string
}

interface TaskIdentity {
  fleet: string
  board: string
  taskId: string
  checkedAt: number
  targetScope?: string
}

const cardStates = ['planned', 'in_progress', 'waiting', 'awaiting_approval', 'completed', 'archived', 'unknown'] as const
type CardState = typeof cardStates[number]
interface DependencyGroup {
  total: number
  open: number
  items: { id: string; work_state: CardState }[]
}
type Dependencies = { state: 'unsupported' | 'unconfirmed' } | {
  state: 'available'; parents: DependencyGroup; children: DependencyGroup
}

function dependencyGroup(value: any): value is DependencyGroup {
  return value && Number.isSafeInteger(value.total) && value.total >= 0 &&
    Number.isSafeInteger(value.open) && value.open >= 0 && value.open <= value.total &&
    Array.isArray(value.items) && value.items.length === Math.min(8, value.total) &&
    value.items.every((item: { id?: unknown; work_state?: unknown } | null) =>
      item && targetName(item.id) && cardStates.some(state => state === item.work_state))
}

function taskDependencies(value: any): Dependencies {
  if (value === undefined || value?.state === 'unsupported') { return { state: 'unsupported' } }
  if (value?.state !== 'available' || !dependencyGroup(value.parents) || !dependencyGroup(value.children)) {
    return { state: 'unconfirmed' }
  }
  // Only the two approved fields cross into the renderer from each related card.
  const group = (v: DependencyGroup): DependencyGroup => ({ total: v.total, open: v.open,
    items: v.items.map(({ id, work_state }) => ({ id, work_state })) })
  return { state: 'available', parents: group(value.parents), children: group(value.children) }
}
type AttemptState = 'in_progress' | 'waiting' | 'completed' | 'failed' | 'stopped' | 'unknown'
export interface AdeleRun {
  id: number; current: boolean; workState: AttemptState
  startedAt: number; endedAt: number | null; lastHeartbeatAt: number | null
}
type RunProgress = { state: 'unsupported' | 'unconfirmed' } |
  { state: 'available'; count: number; run: AdeleRun | null }
export type AdeleRunHistory = { state: 'unconfirmed' | 'not_found' | 'target_changed' } |
  { state: 'available'; runs: AdeleRun[]; next: string | null }

export function instant(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= 8_640_000_000_000
}

function runProgress(wire: any): RunProgress {
  if (wire === undefined || wire?.state === 'unsupported') { return { state: 'unsupported' } }
  if (wire?.state !== 'available' || !Number.isSafeInteger(wire.count) || wire.count < 0) { return { state: 'unconfirmed' } }
  const run = wire.run
  if (!wire.count && run === null) { return { state: 'available', count: 0, run: null } }
  const parsed = parseRun(run)
  return parsed && wire.count ? { state: 'available', count: wire.count, run: parsed } : { state: 'unconfirmed' }
}

function parseRun(run: any): AdeleRun | null {
  if (!run || !Number.isSafeInteger(run.id) || run.id < 1 || typeof run.current !== 'boolean' ||
      !['in_progress', 'waiting', 'completed', 'failed', 'stopped', 'unknown'].includes(run.work_state) ||
      !instant(run.started_at) || !(run.ended_at === null || instant(run.ended_at)) ||
      !(run.last_heartbeat_at === null || instant(run.last_heartbeat_at))) { return null }
  return { id: run.id, current: run.current, workState: run.work_state,
    startedAt: run.started_at, endedAt: run.ended_at, lastHeartbeatAt: run.last_heartbeat_at }
}
export type AdeleTaskStatus =
  | { state: 'unconfigured'; configPath: string }
  | { state: 'unconfirmed'; code: 'invalid_target' | 'gateway_unconfirmed' | 'invalid_task_target' | 'task_status_unavailable' |
      'invalid_approval_file' | 'task_receipt_unavailable' | 'approval_not_observed' | 'approval_receipt_mismatch' | 'target_changed' }
  | ({ state: 'not_found' } & TaskIdentity)
  | ({ state: 'available'; status: string; workState: CardState; operatorReview: boolean; progress: RunProgress; dependencies: Dependencies;
       approval: 'recorded' | 'not_recorded' | 'unsupported'; approvalEvent?: number; matchedDecision?: true; documentProfile?: string;
       recordsProfile?: string; meetingProfile?: string; approvalHistoryProfile?: string } & TaskIdentity)

export function targetName(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= 256 &&
    !/[\u0000-\u001f\u007f]/.test(value)
}

function linuxPath(value: unknown): value is string {
  return typeof value === 'string' && value.startsWith('/') && !value.startsWith('//') &&
    !value.split('/').includes('..') && !/[\u0000-\u001f\u007f]/.test(value)
}

function targetFrom(value: Partial<Target>): Target {
  if (!value || !targetName(value.fleet_id) ||
      !targetName(value.distro) || value.distro.startsWith('-') ||
      !targetName(value.user) || value.user.startsWith('-') || value.user === 'root' ||
      !linuxPath(value.python) || !linuxPath(value.gateway_home)) {
    throw new Error('Invalid WSL target')
  }
  return { fleet_id: value.fleet_id, distro: value.distro, user: value.user, python: value.python,
    gateway_home: value.gateway_home }
}

async function readLocalJsonText(file: string, limit: number): Promise<string> {
  const handle = await open(file, 'r')
  try {
    const metadata = await handle.stat()
    if (!metadata.isFile() || metadata.size > limit) { throw new Error('Invalid file size') }
    const data = Buffer.alloc(limit + 1)
    let size = 0
    while (size <= limit) {
      const { bytesRead } = await handle.read(data, size, data.length - size, null)
      if (!bytesRead) { break }
      size += bytesRead
    }
    if (size > limit) { throw new Error('Invalid file size') }
    return new TextDecoder('utf-8', { fatal: true }).decode(data.subarray(0, size))
  } finally {
    await handle.close()
  }
}

export async function selectedTarget(userData: string): Promise<Target | Extract<AdeleFleetStatus, { state: 'unconfigured' | 'unconfirmed' }>> {
  const file = path.join(userData, 'adele-fleet.json')
  try {
    return targetFrom(JSON.parse(await readLocalJsonText(file, 8192)))
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === 'ENOENT'
      ? { state: 'unconfigured', configPath: file } : { state: 'unconfirmed', code: 'invalid_target' }
  }
}

export function targetScope(target: Target) {
  return createHash('sha256').update(JSON.stringify(target)).digest('hex')
}

export async function currentAdeleTaskScope(userData: string): Promise<string | null> {
  const target = await selectedTarget(userData)
  return 'state' in target ? null : targetScope(target)
}

type ReadAction = 'status' | 'stop-receipt' | 'task-status' | 'task-runs' | 'presence-status' | 'work-measurements' | 'card-project-records' | 'card-meeting-candidates'
  | 'card-approval-history'
type ControlAction = ReadAction | 'stop' | 'review' | 'rearm' | 'presence-set' | 'task-cancel-prepare' | 'task-stop-prepare' |
  'task-cancel' | 'task-stop-check' | 'document-inspect' | 'document-publish' | 'work-document-brief' | 'work-document-prepare' | 'document-passages'

export async function invokeAdeleControl(target: Target, action: ControlAction, args: string[], requestId: string, signed?: string) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => key.toUpperCase() !== 'WSLENV'))
  const wsl = path.join(process.env.SystemRoot || 'C:\\Windows', process.arch === 'ia32' ? 'Sysnative' : 'System32', 'wsl.exe')
  const argv = ['--distribution', target.distro, '--user', target.user, '--cd', '/', '--exec',
    target.python, '-I', '-m', 'hermes_cli.adele_control', action, `--fleet-id=${target.fleet_id}`,
    `--gateway-home=${target.gateway_home}`, ...(signed === undefined ? [`--request-id=${requestId}`] : []), ...args]
  const { code, output } = await new Promise<{ code: number; output: string }>((resolve, reject) => {
    const timeout = ['document-inspect', 'document-publish', 'work-document-brief', 'work-document-prepare', 'work-measurements',
      'document-passages', 'card-project-records'].includes(action) ? 45_000 : 20_000
    const child = execFile(wsl, argv, { encoding: 'utf8', timeout, maxBuffer: 528384, windowsHide: true, env },
      (error, stdout) => {
        if (error && (error.killed || error.code !== 1)) { reject(new Error('Gateway unavailable')); return }
        resolve({ code: error ? 1 : 0, output: stdout })
      })
    child.stdin?.on('error', () => reject(new Error('Gateway input unavailable')))
    child.stdin?.end(signed)
  })
  const envelope = JSON.parse(output)
  if (envelope?.protocol !== 'adele-control-v1' || envelope.action !== action ||
      envelope.fleet_id !== target.fleet_id || envelope.request_id !== requestId) { throw new Error('Unconfirmed response') }
  return { code, envelope }
}

export async function readControl(target: Target, action: ReadAction, args: string[]) {
  const requestId = randomUUID()
  const { code, envelope } = await invokeAdeleControl(target, action, args, requestId)
  if (envelope.outcome !== (code === 0 ? 'available' : 'unconfirmed')) { throw new Error('Unconfirmed response') }
  if (code === 0 && (envelope.result?.state !== 'available' ||
      envelope.result.fleet_id !== target.fleet_id || envelope.result.request_id !== requestId)) {
    throw new Error('Unconfirmed result')
  }
  return envelope
}

type ManualPresence = 'available' | 'focus' | 'meeting' | 'away'
export type AdelePresence =
  | Extract<AdeleFleetStatus, { state: 'unconfigured' }>
  | { state: 'unconfirmed'; code: 'invalid_target' | 'gateway_unconfirmed' | 'presence_unavailable' }
  | { state: 'available'; fleet: string; profile: string; board: string; tenant: string;
      mode: ManualPresence | 'busy'; source: 'operator' | 'outlook' | 'default'; asOf: number;
      configured: ManualPresence | 'auto'; configuredUntil: number | null; nextChange: number | null;
      correctionRevision: string | null; targetScope: string }

export async function readAdelePresence(userData: string, profile: unknown): Promise<AdelePresence> {
  if (!targetName(profile)) { return { state: 'unconfirmed', code: 'presence_unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return target }
  try {
    const { outcome, code, result } = await readControl(target, 'presence-status', [`--presence-profile=${profile}`])
    if (outcome !== 'available') {
      return { state: 'unconfirmed', code: code === 'presence_unavailable' ? code : 'gateway_unconfirmed' }
    }
    if (result.profile !== profile || typeof result.board !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(result.board) ||
        typeof result.tenant !== 'string' || result.tenant.length > 256 || /[\p{C}\p{Zl}\p{Zp}]/u.test(result.tenant)) {
      throw new Error('Invalid presence scope')
    }
    const { mode, source, as_of: asOf, next_change: nextChange, configured, configured_until: configuredUntil } = result.presence
    if (!instant(asOf) || !(nextChange === null || (instant(nextChange) && nextChange > asOf)) ||
        !(configuredUntil === null || instant(configuredUntil)) || !['auto', 'available', 'focus', 'meeting', 'away'].includes(configured) ||
        (configured === 'auto' && configuredUntil !== null)) { throw new Error('Invalid presence snapshot') }
    const manual = configured !== 'auto' && (configuredUntil === null || configuredUntil > asOf)
    const consistent = manual ? source === 'operator' && mode === configured && nextChange === configuredUntil :
      (source === 'default' && mode === 'available' && nextChange === null) ||
      (source === 'outlook' && ['available', 'busy', 'meeting', 'away'].includes(mode) && nextChange !== null)
    if (!consistent) { throw new Error('Unconfirmed presence') }
    return { state: 'available', fleet: target.fleet_id, profile, board: result.board, tenant: result.tenant,
      mode, source, asOf, nextChange, configured, configuredUntil, targetScope: targetScope(target),
      correctionRevision: typeof result.correction_revision === 'string' && /^(?:initial|[0-9a-f]{32})$/.test(result.correction_revision)
        ? result.correction_revision : null }
  } catch {
    return { state: 'unconfirmed', code: 'gateway_unconfirmed' }
  }
}

export function readSignedFields(file: string, fields: readonly string[]): Promise<Record<string, string>>
export function readSignedFields(file: string, fields: readonly string[], generation: true): Promise<Record<string, string | number> & {
  fleet_id: string; key_id: string; request_id: string; authority_epoch: string; generation: number
}>
export async function readSignedFields(file: string, fields: readonly string[], generation = false) {
  const raw = await readLocalJsonText(file, 16 * 1024)
  const value = JSON.parse(raw)
  // Count string tokens to reject duplicate keys. Recovery also binds one exact JSON integer.
  const quoted = /"(?:[^"\\]|\\.)*"/g
  if (!value || Object.keys(value).length !== fields.length ||
      !fields.every(k => typeof value[k] === (generation && k === 'generation' ? 'number' : 'string')) ||
      raw.match(quoted)?.length !== fields.length * 2 - (generation ? 1 : 0) || !/^[A-Za-z0-9+/]{86}==$/.test(value.signature) ||
      (generation && (!Number.isSafeInteger(value.generation) || value.generation < 1 || value.generation >= Number.MAX_SAFE_INTEGER ||
        !/:\s*[1-9]\d*\s*[,}]/.test(raw.replace(quoted, '""'))))) {
    throw new Error('Invalid signed file')
  }
  return value
}

export async function completionDecision(file: string, fleet: string, board: string, taskId: string) {
  const fields = ['board', 'fleet_id', 'key_id', 'request_id', 'review_digest', 'signature', 'task_id', 'valid_until']
  const decision = await readSignedFields(file, fields)
  if (decision.board !== board || decision.fleet_id !== fleet || decision.task_id !== taskId ||
      !targetName(decision.request_id) || !targetName(decision.key_id) ||
      !/^[a-f0-9]{64}$/.test(decision.review_digest) || !/^[0-9]{1,12}$/.test(decision.valid_until)) {
    throw new Error('Invalid signed approval')
  }
  // Match kanban_operator_review.review_digest: sorted keys, compact ASCII JSON.
  return { signed: decision, requestId: decision.request_id, reviewDigest: decision.review_digest,
    digest: signedDigest(decision) }
}

export function signedDigest(decision: Record<string, string>): string {
  const ascii = JSON.stringify(decision, Object.keys(decision).sort()).replace(/[\u007f-\uffff]/g,
    unit => '\\u' + unit.charCodeAt(0).toString(16).padStart(4, '0'))
  return createHash('sha256').update(ascii, 'ascii').digest('hex')
}

export async function readAdeleRunHistory(userData: string, fleet: unknown, board: unknown, taskId: unknown, cursor: unknown, expectedScope: unknown): Promise<AdeleRunHistory> {
  const token = /^[1-9][0-9]{0,18}\.[a-f0-9]{64}$/
  if (typeof board !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(board) || !targetName(taskId) ||
      /[\p{C}\p{Z}]/u.test(taskId.replaceAll(' ', '')) || typeof cursor !== 'string' ||
      !(cursor === 'start' || token.test(cursor))) { return { state: 'unconfirmed' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return { state: 'unconfirmed' } }
  if (target.fleet_id !== fleet || targetScope(target) !== expectedScope) { return { state: 'target_changed' } }
  try {
    const { outcome, result } = await readControl(target, 'task-runs', [`--board=${board}`, `--task-id=${taskId}`, `--cursor=${cursor}`])
    if (outcome !== 'available' || result.board !== board || result.task_id !== taskId || result.cursor !== cursor) {
      return { state: 'unconfirmed' }
    }
    if (result.history === null) { return { state: 'not_found' } }
    const { items, next_cursor: next } = result.history
    if (!Array.isArray(items) || items.length > 8) { return { state: 'unconfirmed' } }
    const runs: AdeleRun[] = []
    let previous = cursor === 'start' ? Infinity : Number(cursor.split('.')[0])
    for (const item of items) {
      const run = parseRun(item)
      if (!run || run.id >= previous) { return { state: 'unconfirmed' } }
      runs.push(run)
      previous = run.id
    }
    if (next !== null && !(runs.length === 8 && typeof next === 'string' && token.test(next) &&
        next.startsWith(previous + '.'))) { return { state: 'unconfirmed' } }
    return { state: 'available', runs, next }
  } catch { return { state: 'unconfirmed' } }
}

export async function readAdeleTaskStatus(userData: string, board: unknown, taskId: unknown, decisionFile?: string,
  expectedScope?: unknown): Promise<AdeleTaskStatus> {
  if (typeof board !== 'string' || board.length > 64 || !/^[a-z0-9]/.test(board) || /[^a-z0-9_-]/.test(board) ||
      typeof taskId !== 'string' || !taskId.trim() || [...taskId].length > 256 ||
      /[\p{C}\p{Z}]/u.test(taskId.replaceAll(' ', ''))) {
    return { state: 'unconfirmed', code: 'invalid_task_target' }
  }
  const target = await selectedTarget(userData)
  if ('state' in target) { return target }
  const scope = targetScope(target)
  if (expectedScope !== undefined && expectedScope !== scope) { return { state: 'unconfirmed', code: 'target_changed' } }
  let decision: Awaited<ReturnType<typeof completionDecision>> | undefined
  if (decisionFile) {
    try {
      decision = await completionDecision(decisionFile, target.fleet_id, board, taskId)
    } catch {
      return { state: 'unconfirmed', code: 'invalid_approval_file' }
    }
  }
  try {
    const { outcome, code, result } = await readControl(target, 'task-status', [`--board=${board}`, `--task-id=${taskId}`])
    if (outcome !== 'available') {
      return { state: 'unconfirmed', code: code === 'task_status_unavailable' ? code : 'gateway_unconfirmed' }
    }
    if (result.board !== board || result.task_id !== taskId) { throw new Error('Task identity mismatch') }
    const identity = { fleet: target.fleet_id, board, taskId, checkedAt: Date.now(), targetScope: scope }
    const task = result.task
    if (task === null) {
      return decision ? { state: 'unconfirmed', code: 'task_receipt_unavailable' } : { state: 'not_found', ...identity }
    }
    if (!targetName(task?.status) || !cardStates.includes(task.work_state) || typeof task.operator_review !== 'boolean' ||
        !(task.last_event_id === null || (Number.isSafeInteger(task.last_event_id) && task.last_event_id > 0))) {
      throw new Error('Unconfirmed task state')
    }
    const base = { ...identity, status: task.status, workState: task.work_state, operatorReview: task.operator_review,
      ...(targetName(task.desktop_project_records_profile) ? { recordsProfile: task.desktop_project_records_profile } : {}),
      ...(targetName(task.desktop_meeting_candidates_profile) ? { meetingProfile: task.desktop_meeting_candidates_profile } : {}),
      ...(targetName(task.desktop_card_approval_history_profile) ? { approvalHistoryProfile: task.desktop_card_approval_history_profile } : {}),
      progress: runProgress(task.run_progress), dependencies: taskDependencies(task.dependencies) }
    if (!Object.hasOwn(task, 'completion_receipt')) {
      return decision ? { state: 'unconfirmed', code: 'task_receipt_unavailable' }
        : { state: 'available', ...base, approval: 'unsupported' }
    }
    const receipt = task.completion_receipt
    if (receipt === null) {
      return decision ? { state: 'unconfirmed', code: 'approval_not_observed' }
        : { state: 'available', ...base, approval: 'not_recorded' }
    }
    if (!task.operator_review || !['done', 'archived'].includes(task.status) || !targetName(receipt?.request_id) ||
        !Number.isSafeInteger(receipt.review_event_id) || !Number.isSafeInteger(receipt.event_id) ||
        receipt.review_event_id < 1 || receipt.event_id <= receipt.review_event_id || receipt.event_id > task.last_event_id ||
        ![receipt.review_digest, receipt.decision_sha256].every(v => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v))) {
      throw new Error('Unconfirmed task receipt')
    }
    if (decision && (receipt.request_id !== decision.requestId || receipt.review_digest !== decision.reviewDigest ||
        receipt.decision_sha256 !== decision.digest)) {
      return { state: 'unconfirmed', code: 'approval_receipt_mismatch' }
    }
    return { state: 'available', ...base, approval: 'recorded', approvalEvent: receipt.event_id,
      ...(targetName(task.desktop_document_profile) ? { documentProfile: task.desktop_document_profile } : {}),
      ...(decision ? { matchedDecision: true as const } : {}) }
  } catch {
    return { state: 'unconfirmed', code: 'task_status_unavailable' }
  }
}

export async function readAdeleFleetStatus(userData: string): Promise<AdeleFleetStatus> {
  const target = await selectedTarget(userData)
  if ('state' in target) { return target }
  try {
    const { outcome, result } = await readControl(target, 'status', [])
    if (outcome !== 'available') { throw new Error('Gateway unavailable') }
    const stop = result.stop
    if (stop !== null && (typeof stop?.latched !== 'boolean' || !Number.isSafeInteger(stop.generation) ||
        stop.generation < 1 || typeof stop.authority_epoch !== 'string' || !stop.authority_epoch.trim() ||
        !Number.isSafeInteger(stop.state_revision) || stop.state_revision < stop.generation)) {
      throw new Error('Unconfirmed stop')
    }
    const checkedAt = Date.now()
    const work = result.gateway_work
    const expiry = typeof work?.valid_until === 'string' ? Date.parse(work.valid_until) : NaN
    const fresh = stop?.latched && expiry > checkedAt &&
      (work?.state === 'work_remaining' || work?.state === 'no_work_observed')
    return { state: 'available', fleet: target.fleet_id, distro: target.distro, checkedAt,
      generation: stop?.generation ?? null, latched: stop?.latched ?? false,
      remaining: stop?.latched ? (fresh ? work.state : 'unconfirmed') : 'not_applicable',
      validUntil: fresh ? expiry : null, authority: stop?.authority_epoch ?? null,
      observationsDigest: fresh && work.state === 'no_work_observed' && typeof result.observations_digest === 'string' &&
        /^[a-f0-9]{64}$/.test(result.observations_digest) ? result.observations_digest : null }
  } catch {
    return { state: 'unconfirmed', code: 'gateway_unconfirmed' }
  }
}

export async function readSignedStop(file: string, fleet: string) {
  const original = await readSignedFields(file, ['fleet_id', 'key_id', 'reason', 'request_id', 'signature'])
  if (original.fleet_id !== fleet || ![original.request_id, original.key_id].every(id =>
    targetName(id) && !/[\p{C}\p{Zl}\p{Zp}]/u.test(id)) || [...original.reason].length > 1024) {
    throw new Error('Invalid stop file')
  }
  return { original, digest: createHash('sha256').update(original.reason, 'utf8').digest('hex') }
}

export async function readAdeleStopReceipt(userData: string, file: string): Promise<AdeleStopReceipt> {
  const target = await selectedTarget(userData)
  if ('state' in target) { return target }
  let stopRequestId: string, keyId: string, digest: string
  try {
    const stop = await readSignedStop(file, target.fleet_id)
    stopRequestId = stop.original.request_id
    keyId = stop.original.key_id
    digest = stop.digest
  } catch {
    return { state: 'unconfirmed', code: 'invalid_stop_file' }
  }
  try {
    const { outcome, code, result } = await readControl(target, 'stop-receipt',
      [`--key-id=${keyId}`, `--stop-request-id=${stopRequestId}`, `--reason-sha256=${digest}`])
    if (outcome === 'unconfirmed') {
      if (code === 'stop_not_observed' || code === 'stop_receipt_mismatch' || code === 'review_key_unavailable') {
        return { state: 'unconfirmed', code }
      }
      throw new Error('Gateway unavailable')
    }
    const recorded = result.recorded_stop
    const recordedAt = Date.parse(recorded?.engaged_at)
    if (result.stop_request_id !== stopRequestId || result.key_id !== keyId || result.reason_sha256 !== digest ||
        recorded?.latched !== true || !Number.isSafeInteger(recorded.generation) || recorded.generation < 1 ||
        !Number.isFinite(recordedAt)) { throw new Error('Unconfirmed receipt') }
    return { state: 'available', fleet: target.fleet_id, stopRequestId, generation: recorded.generation, recordedAt }
  } catch {
    return { state: 'unconfirmed', code: 'gateway_unconfirmed' }
  }
}
