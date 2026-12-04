import { dialog, type BrowserWindow } from 'electron'

import { instant, invokeAdeleControl, readSignedFields, selectedTarget, signedDigest, targetName, targetScope } from './adele-fleet-status'

export interface PresenceDecision {
  fleet_id: string; key_id: string; request_id: string; board: string; profile: string; tenant: string;
  mode: 'auto' | 'available' | 'focus' | 'meeting' | 'away'; mode_until: string;
  revision: string; issued_at: string; valid_until: string
}
export type PresenceChange =
  | { state: 'canceled' | 'invalid_file' | 'target_changed' }
  | { state: 'unconfirmed' | 'denied' | 'conflict'; confirmedAt: number }
  | { state: 'applied'; confirmedAt: number; appliedAt: number; replayed: boolean }

const fields = ['fleet_id', 'key_id', 'request_id', 'board', 'profile', 'tenant', 'mode', 'mode_until', 'revision', 'issued_at', 'valid_until'] as const
const epoch = (s: unknown): s is string => typeof s === 'string' && /^[1-9][0-9]{0,10}$/.test(s)

function valid(p: PresenceDecision) {
  return p && Object.keys(p).length === fields.length && fields.every(k => typeof p[k] === 'string') &&
    [p.profile, p.fleet_id, p.key_id].every(targetName) && /^[a-z0-9][a-z0-9_-]{0,63}$/.test(p.board) &&
    p.tenant.length <= 256 && !/[\p{C}\p{Zl}\p{Zp}]/u.test(p.tenant + p.profile + p.fleet_id + p.key_id) &&
    /^[A-Za-z0-9._-]{1,128}$/.test(p.request_id) && p.request_id.startsWith(p.board + '.') && p.request_id.length > p.board.length + 1 &&
    /^(?:initial|[a-f0-9]{32})$/.test(p.revision) && ['auto', 'available', 'meeting', 'focus', 'away'].includes(p.mode) &&
    epoch(p.issued_at) && epoch(p.valid_until) && Number(p.valid_until) > Number(p.issued_at) &&
    Number(p.valid_until) - Number(p.issued_at) <= 900 && (p.mode_until === 'none' ||
      (p.mode !== 'auto' && epoch(p.mode_until) && Number(p.mode_until) > Number(p.issued_at)))
}

export async function submitPresence(userData: string, windowFor: () => BrowserWindow, scope: unknown,
  decision: PresenceDecision, language: unknown): Promise<PresenceChange> {
  if (!valid(decision)) { return { state: 'invalid_file' } }
  const target = await selectedTarget(userData)
  if ('state' in target || targetScope(target) !== scope || target.fleet_id !== decision.fleet_id) { return { state: 'target_changed' } }
  const ko = language === 'ko'
  const picker = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: [{ name: 'JSON', extensions: ['json'] }],
    title: ko ? '업무 제안 모드 변경 서명 파일 선택' : 'Select signed work suggestion mode change' })
  if (picker.canceled || picker.filePaths.length !== 1) { return { state: 'canceled' } }
  let signed: Record<string, string>
  try { signed = await readSignedFields(picker.filePaths[0], [...fields, 'signature']) }
  catch { return { state: 'invalid_file' } }
  if (!fields.every(k => signed[k] === decision[k])) { return { state: 'invalid_file' } }
  const showTime = (seconds: string) => new Date(Number(seconds) * 1000).toLocaleString(ko ? 'ko-KR' : 'en-US')
  const response = await dialog.showMessageBox(windowFor(), { type: 'question', defaultId: 0, cancelId: 0,
    buttons: ko ? ['돌아가기', '서명 요청 제출'] : ['Go back', 'Submit signed change'],
    message: ko ? '이 업무 제안 모드 변경을 제출할까요?' : 'Submit this work suggestion mode change?',
    detail: [(ko ? '플릿 / 프로필 / 보드 / 테넌트' : 'Fleet / profile / board / tenant'),
      [decision.fleet_id, decision.profile, decision.board, decision.tenant || (ko ? '(기본)' : '(default)')].join(' / '),
      (ko ? '모드  ' : 'Mode  ') + decision.mode,
      (ko ? '모드 만료  ' : 'Mode expiry  ') + (decision.mode_until === 'none' ? (ko ? '없음' : 'None') : showTime(decision.mode_until)),
      (ko ? '작성 시각  ' : 'Prepared at  ') + showTime(decision.issued_at),
      (ko ? '제출 기한  ' : 'Submit before  ') + showTime(decision.valid_until),
      (ko ? '운영자 키  ' : 'Operator key  ') + decision.key_id, (ko ? '요청 ID  ' : 'Request ID  ') + decision.request_id].join('\n') })
  if (response.response !== 1) { return { state: 'canceled' } }
  const confirmedAt = Math.floor(Date.now() / 1000)
  const current = await selectedTarget(userData)
  if ('state' in current || targetScope(current) !== scope) { return { state: 'target_changed' } }
  windowFor()
  try {
    const { code, envelope } = await invokeAdeleControl(current, 'presence-set', [], decision.request_id, JSON.stringify(signed))
    if (code !== 0 && envelope.outcome === 'rejected') {
      if (envelope.code === 'control_conflict') { return { state: 'conflict', confirmedAt } }
      if (['operator_not_authorized', 'invalid_signed_request'].includes(envelope.code)) { return { state: 'denied', confirmedAt } }
    }
    const receipt = envelope.result
    if (code === 0 && envelope.outcome === 'accepted' && receipt?.status === 'accepted' &&
        receipt.fleet_id === decision.fleet_id && receipt.request_id === decision.request_id &&
        receipt.decision_sha256 === signedDigest(signed) && typeof receipt.replayed === 'boolean' &&
        instant(receipt.applied_at) && Number(decision.issued_at) <= receipt.applied_at && receipt.applied_at < Number(decision.valid_until)) {
      return { state: 'applied', confirmedAt, appliedAt: receipt.applied_at, replayed: receipt.replayed }
    }
  } catch { /* A transport failure can occur after the Gateway commits. */ }
  return { state: 'unconfirmed', confirmedAt }
}
