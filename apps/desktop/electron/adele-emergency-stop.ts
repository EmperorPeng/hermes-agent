import { dialog, type BrowserWindow } from 'electron'
import { invokeAdeleControl, readSignedStop, selectedTarget, targetName, targetScope } from './adele-fleet-status'

export type FleetStopResult =
  | { state: 'unconfigured'; configPath: string }
  | { state: 'canceled' | 'invalid_target' | 'target_changed' | 'invalid_file' | 'denied' | 'conflict' | 'unconfirmed' }
  | { state: 'accepted'; fleet: string; request: string; replayed: boolean; generation: number; recorded: number }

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
  const confirmation = await dialog.showMessageBox(windowFor(), { type: 'warning', defaultId: 0, cancelId: 0,
    buttons: ko ? ['돌아가기', '플릿 긴급 중지 요청 제출'] : ['Go back', 'Submit fleet emergency stop'],
    message: ko ? '이 플릿 전체의 신규 실행을 차단하고 진행 중인 실행의 중지를 요청할까요?' :
      'Block new work and request a stop for running work across this fleet?',
    detail: [`${ko ? '플릿' : 'Fleet'} · ${target.fleet_id}`, `WSL · ${target.distro} / ${target.user}`,
      `Gateway · ${target.gateway_home}`, `${ko ? '요청' : 'Request'} · ${original.request_id}`,
      `${ko ? '서명 키' : 'Signing key'} · ${original.key_id}`, `${ko ? '사유 SHA-256' : 'Reason SHA-256'} · ${stop.digest}`].join('\n') })
  if (confirmation.response !== 1) { return { state: 'canceled' } }
  const pinned = await selectedTarget(userData)
  if ('state' in pinned || targetScope(pinned) !== targetScope(target)) { return { state: 'target_changed' } }
  windowFor()
  try {
    const { code, envelope } = await invokeAdeleControl(pinned, 'stop', [], original.request_id, JSON.stringify(original))
    if (code !== 0) {
      if (envelope.outcome === 'rejected') {
        if (envelope.code === 'operator_not_authorized') { return { state: 'denied' } }
        if (envelope.code === 'invalid_signed_request') { return { state: 'invalid_file' } }
        if (envelope.code === 'control_conflict') { return { state: 'conflict' } }
      }
      return { state: 'unconfirmed' }
    }
    const r = envelope.result, latch = r?.stop, recorded = Date.parse(latch?.engaged_at)
    if (envelope.outcome !== 'accepted' || r?.status !== 'accepted' || r.fleet_id !== target.fleet_id ||
        r.request_id !== original.request_id || typeof r.replayed !== 'boolean' || latch?.latched !== true ||
        !targetName(latch.authority_epoch) || !Number.isSafeInteger(latch.generation) || latch.generation < 1 ||
        !Number.isSafeInteger(latch.state_revision) || latch.state_revision < latch.generation || !Number.isFinite(recorded)) {
      return { state: 'unconfirmed' }
    }
    return { state: 'accepted', fleet: target.fleet_id, request: original.request_id, generation: latch.generation, recorded, replayed: r.replayed }
  } catch { return { state: 'unconfirmed' } }
}
