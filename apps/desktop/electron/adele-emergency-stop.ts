import { createHash } from 'node:crypto'
import { dialog, type BrowserWindow } from 'electron'
import { invokeAdeleControl, readSignedFields, readSignedStop, selectedTarget, targetName, targetScope, type Target } from './adele-fleet-status'

type FleetError =
  | { state: 'unconfigured'; configPath: string }
  | { state: 'canceled' | 'invalid_target' | 'target_changed' | 'invalid_file' | 'denied' | 'conflict' | 'unconfirmed' }
export type FleetStopResult = FleetError
  | { state: 'accepted'; fleet: string; request: string; replayed: boolean; generation: number; recorded: number }
export type RecoveryAction = 'review' | 'rearm'
export type FleetRecoveryResult = FleetError | { state: 'accepted'; action: RecoveryAction; fleet: string; request: string;
  replayed: boolean; authority: string; generation: number; review: string }

async function confirmAndSend(userData: string, windowFor: () => BrowserWindow, target: Target, action: 'stop' | RecoveryAction,
  original: Record<string, string | number>, ko: boolean, button: string, message: string, details: string[]
): Promise<FleetError | { state: 'receipt'; result: any }> {
  const confirmation = await dialog.showMessageBox(windowFor(), { type: 'warning', defaultId: 0, cancelId: 0,
    buttons: [ko ? '돌아가기' : 'Go back', button], message,
    detail: [`${ko ? '플릿' : 'Fleet'} · ${target.fleet_id}`, `WSL · ${target.distro} / ${target.user}`,
      `Gateway · ${target.gateway_home}`, `${ko ? '요청' : 'Request'} · ${original.request_id}`,
      `${ko ? '서명 키' : 'Signing key'} · ${original.key_id}`, ...details].join('\n') })
  if (confirmation.response !== 1) { return { state: 'canceled' } }
  const pinned = await selectedTarget(userData)
  if ('state' in pinned || targetScope(pinned) !== targetScope(target)) { return { state: 'target_changed' } }
  windowFor()
  try {
    const { code, envelope } = await invokeAdeleControl(pinned, action, [], String(original.request_id), JSON.stringify(original))
    if (code !== 0) {
      if (envelope.outcome === 'rejected') {
        if (envelope.code === 'operator_not_authorized') { return { state: 'denied' } }
        if (envelope.code === 'invalid_signed_request') { return { state: 'invalid_file' } }
        if (envelope.code === 'control_conflict') { return { state: 'conflict' } }
      }
      return { state: 'unconfirmed' }
    }
    const r = envelope.result, latch = r?.stop
    if (envelope.outcome !== 'accepted' || r?.status !== 'accepted' || r.fleet_id !== target.fleet_id ||
        r.request_id !== original.request_id || typeof r.replayed !== 'boolean' || latch?.latched !== (action !== 'rearm') ||
        !targetName(latch.authority_epoch) || !Number.isSafeInteger(latch.generation) || latch.generation < 1 ||
        !Number.isSafeInteger(latch.state_revision) || latch.state_revision < latch.generation) { return { state: 'unconfirmed' } }
    return { state: 'receipt', result: r }
  } catch { return { state: 'unconfirmed' } }
}

export async function submitEmergencyStop(userData: string, windowFor: () => BrowserWindow, language: unknown): Promise<FleetStopResult> {
  const target = await selectedTarget(userData)
  if ('state' in target) { return target.state === 'unconfigured' ? target : { state: 'invalid_target' } }
  const ko = language === 'ko'
  const picked = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: [{ name: 'JSON', extensions: ['json'] }],
    title: ko ? '플릿 전체 긴급 중지에 서명한 요청 파일 선택' : 'Choose the signed fleet emergency stop request' })
  if (picked.canceled || picked.filePaths.length !== 1) { return { state: 'canceled' } }
  let stop: Awaited<ReturnType<typeof readSignedStop>>
  try { stop = await readSignedStop(picked.filePaths[0], target.fleet_id) } catch { return { state: 'invalid_file' } }
  const { original } = stop
  const reply = await confirmAndSend(userData, windowFor, target, 'stop', original, ko,
    ko ? '플릿 긴급 중지 요청 제출' : 'Submit fleet emergency stop',
    ko ? '이 플릿 전체의 신규 실행을 차단하고 진행 중인 실행의 중지를 요청할까요?' :
      'Block new work and request a stop for running work across this fleet?',
    [`${ko ? '사유 SHA-256' : 'Reason SHA-256'} · ${stop.digest}`])
  if (reply.state !== 'receipt') { return reply }
  const r = reply.result, recorded = Date.parse(r.stop.engaged_at)
  if (!Number.isFinite(recorded)) { return { state: 'unconfirmed' } }
  return { state: 'accepted', fleet: target.fleet_id, request: original.request_id, generation: r.stop.generation, recorded, replayed: r.replayed }
}

export async function submitFleetRecovery(userData: string, windowFor: () => BrowserWindow, action: RecoveryAction, language: unknown): Promise<FleetRecoveryResult> {
  if (action !== 'review' && action !== 'rearm') { return { state: 'invalid_file' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return target.state === 'unconfigured' ? target : { state: 'invalid_target' } }
  const ko = language === 'ko', reviewing = action === 'review'
  const button = reviewing ? (ko ? '복구 검토 제출' : 'Submit recovery review') : (ko ? '플릿 재가동 제출' : 'Submit fleet rearm')
  const picked = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: [{ name: 'JSON', extensions: ['json'] }], title: button })
  if (picked.canceled || picked.filePaths.length !== 1) { return { state: 'canceled' } }
  const fields = ['fleet_id', 'key_id', 'request_id', 'signature', 'authority_epoch', 'generation',
    ...(reviewing ? ['evidence_ref', 'observations_digest'] : ['review_id'])]
  let original
  try {
    original = await readSignedFields(picked.filePaths[0], fields, true)
    if (original.fleet_id !== target.fleet_id || ![original.request_id, original.key_id, original.authority_epoch,
      reviewing ? original.evidence_ref : original.review_id].every(v => targetName(v) && !/[\p{C}\p{Zl}\p{Zp}]/u.test(v)) ||
      (reviewing && !/^[a-f0-9]{64}$/.test(String(original.observations_digest)))) { return { state: 'invalid_file' } }
  } catch { return { state: 'invalid_file' } }
  const detail = [`${ko ? '통제 인스턴스' : 'Authority epoch'} · ${original.authority_epoch}`,
    `${ko ? '중지 세대' : 'Stop generation'} · ${original.generation}`]
  if (reviewing) {
    detail.push(`${ko ? '관측 해시' : 'Observation digest'} · ${original.observations_digest}`,
      `${ko ? '근거 식별자 SHA-256' : 'Evidence reference SHA-256'} · ${createHash('sha256').update(String(original.evidence_ref)).digest('hex')}`)
  } else { detail.push(`${ko ? '복구 검토 ID' : 'Recovery review ID'} · ${original.review_id}`) }
  const message = reviewing ? (ko ? '외부 실행기와 작업 결과를 확인한 복구 검토를 기록할까요? 잠금은 유지됩니다.' :
    'Record the signed review of executor and external outcomes? The fleet remains stopped.') :
    (ko ? '이 복구 검토로 플릿의 신규 업무 수락을 다시 허용할까요? 중단된 업무는 별도로 처리해야 합니다.' :
      'Allow this fleet to admit new work after the selected review? Interrupted work needs separate handling.')
  const reply = await confirmAndSend(userData, windowFor, target, action, original, ko, button, message, detail)
  if (reply.state !== 'receipt') { return reply }
  const r = reply.result
  if (r.stop.authority_epoch !== original.authority_epoch || r.stop.generation !== original.generation + (reviewing ? 0 : 1) ||
      typeof r.review_id !== 'string' || !/^[a-f0-9]{32}$/.test(r.review_id) || (!reviewing && r.review_id !== original.review_id)) {
    return { state: 'unconfirmed' }
  }
  return { state: 'accepted', action, fleet: target.fleet_id, request: original.request_id, replayed: r.replayed,
    authority: original.authority_epoch, generation: r.stop.generation, review: r.review_id }
}
