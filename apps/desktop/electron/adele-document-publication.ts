import { dialog, type BrowserWindow } from 'electron'
import { completionDecision, instant, invokeAdeleControl, selectedTarget, targetName, targetScope } from './adele-fleet-status'
import { documentWindowsPath, openSignedDocx, type OpenOutcome } from './adele-document-open'

export interface DocumentSelection {
  fleet: string; board: string; taskId: string; profile: string; approval: number; scope: string
  openReceipt?: { event: number; sha256: string; uri: string }
}
type WorkSourceStatus = { state: 'unavailable'; checked: number } |
  { state: 'available'; checked: number; match: number; changed: number; unknown: number; earliestDue: number | null }

function workSourceStatus(wire: any): WorkSourceStatus | null {
  if (!wire || !instant(wire.checked_at)) { return null }
  if (wire.state === 'unavailable') { return { state: 'unavailable', checked: wire.checked_at } }
  const counts = [wire.match, wire.changed, wire.unavailable]
  if (wire.state !== 'available' || !counts.every(v => Number.isSafeInteger(v) && v >= 0 && v <= 2 ** 31 - 1) ||
      !(wire.earliest_active_due === null || (instant(wire.earliest_active_due) && wire.match + wire.changed > 0))) {
    return null
  }
  return { state: 'available', checked: wire.checked_at, match: wire.match, changed: wire.changed,
    unknown: wire.unavailable, earliestDue: wire.earliest_active_due }
}

export type DocumentResult = { state: 'canceled' | 'unconfirmed' | 'invalid_file' | 'target_changed' | 'denied' } |
  { state: 'available'; uri: string; sha256: string; tenant: string | null; review: number; approval: number; saved: number | null;
    copy: 'not_saved' | 'match' | 'changed' | 'missing' | 'unavailable'; open?: OpenOutcome; windowsPath?: string;
    workSources?: WorkSourceStatus | null }

export type DocumentAction = 'inspect' | 'publish' | 'open'

export async function desktopDocument(userData: string, windowFor: () => BrowserWindow, action: DocumentAction,
  s: DocumentSelection, language: unknown): Promise<DocumentResult> {
  if (!['inspect', 'publish', 'open'].includes(action) || !s || !targetName(s.profile) || !targetName(s.taskId) ||
      !targetName(s.fleet) || typeof s.board !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(s.board) ||
      !Number.isSafeInteger(s.approval) || s.approval <= 0) { return { state: 'invalid_file' } }
  const target = await selectedTarget(userData)
  if ('state' in target || targetScope(target) !== s.scope || target.fleet_id !== s.fleet) { return { state: 'target_changed' } }
  const ko = language === 'ko'
  const picked = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: [{ name: 'JSON', extensions: ['json'] }],
    title: ko ? '검수한 DOCX의 서명 완료 승인 파일 선택' : 'Select the signed completion approval for the reviewed DOCX' })
  if (picked.canceled || picked.filePaths.length !== 1) { return { state: 'canceled' } }
  let decision: Awaited<ReturnType<typeof completionDecision>>
  try { decision = await completionDecision(picked.filePaths[0], s.fleet, s.board, s.taskId) }
  catch { return { state: 'invalid_file' } }
  const body = JSON.stringify({ ...decision.signed, desktop_profile: s.profile, approval_event_id: String(s.approval) })
  async function invoke(kind: 'document-inspect' | 'document-publish'): Promise<DocumentResult> {
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== s.scope) { return { state: 'target_changed' } }
    windowFor()
    const { code, envelope } = await invokeAdeleControl(current, kind, [], decision.requestId, body)
    if (code !== 0) {
      return { state: envelope.outcome === 'rejected' && envelope.code === 'operator_not_authorized' ? 'denied' : 'unconfirmed' }
    }
    const r = envelope.result
    const published = kind === 'document-publish'
    if (envelope.outcome !== (published ? 'accepted' : 'available') || r?.state !== 'available' || r.fleet_id !== s.fleet ||
        r.profile !== s.profile || r.board !== s.board || r.task_id !== s.taskId || r.approval_event_id !== s.approval ||
        r.request_id !== decision.requestId || r.decision_sha256 !== decision.digest || !Number.isSafeInteger(r.review_event_id) ||
        r.review_event_id <= 0 || r.review_event_id >= s.approval || typeof r.uri !== 'string' || r.uri.length > 16384 ||
        !/^file:\/\/\/[!-~]+$/i.test(r.uri) || !/\.docx$/i.test(r.uri) ||
        typeof r.output_sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(r.output_sha256) ||
        !(r.tenant === null || (typeof r.tenant === 'string' && r.tenant.length <= 256 && !/[\p{C}\p{Zl}\p{Zp}]/u.test(r.tenant)))) {
      return { state: 'unconfirmed' }
    }
    if (!(r.copy === 'not_saved' && !published && r.save_event_id === null) &&
        !(['match', 'changed', 'missing', 'unavailable'].includes(r.copy) && Number.isSafeInteger(r.save_event_id) && r.save_event_id > s.approval)) {
      return { state: 'unconfirmed' }
    }
    return { state: 'available', uri: r.uri, sha256: r.output_sha256, tenant: r.tenant, review: r.review_event_id,
      approval: s.approval, saved: r.save_event_id, copy: r.copy,
      ...(!published ? { workSources: workSourceStatus(r.work_sources) } : {}) }
  }
  try {
    const before = await invoke('document-inspect')
    if (action === 'open') {
      if (before.state !== 'available' || before.copy !== 'match' || before.saved === null) { return before }
      const expected = s.openReceipt
      if (!expected || expected.event !== before.saved || expected.sha256 !== before.sha256 || expected.uri !== before.uri) {
        return { state: 'unconfirmed' }
      }
      const native = await documentWindowsPath(target, before.uri)
      if (!native) { return { ...before, open: 'unmapped' } }
      const answer = await dialog.showMessageBox(windowFor(), { type: 'question', defaultId: 0, cancelId: 0,
        buttons: ko ? ['돌아가기', '기본 문서 앱에서 열기'] : ['Go back', 'Open in default document app'],
        message: ko ? '이 프로젝트의 승인 DOCX 원본을 Windows에서 열까요?' : 'Open the approved project DOCX in Windows?',
        detail: [s.fleet, s.profile, s.board, before.tenant ?? (ko ? '(기본 테넌트)' : '(default tenant)'), s.taskId].join(' / ') +
          '\n' + (ko ? '저장 영수증  #' : 'Save receipt  #') + before.saved + '\n' + native + '\nSHA-256  ' + before.sha256 })
      if (answer.response !== 1) { return { state: 'canceled' } }
      const current = await selectedTarget(userData)
      if ('state' in current || targetScope(current) !== s.scope) { return { state: 'target_changed' } }
      // Recheck the same signed receipt and mount mapping after the user-facing dialog.
      const latest = await invoke('document-inspect')
      if (latest.state !== 'available' || latest.copy !== 'match') { return latest }
      if (latest.saved !== before.saved || latest.uri !== before.uri || latest.sha256 !== before.sha256 ||
          latest.tenant !== before.tenant || latest.review !== before.review) { return { state: 'unconfirmed' } }
      if (await documentWindowsPath(current, latest.uri) !== native) { return { ...latest, open: 'unmapped' } }
      const finalTarget = await selectedTarget(userData)
      if ('state' in finalTarget || targetScope(finalTarget) !== s.scope) { return { state: 'target_changed' } }
      windowFor()
      const open = await openSignedDocx(native, latest.sha256)
      return { ...latest, open, windowsPath: native }
    }
    if (action === 'inspect' || before.state !== 'available' || before.saved !== null) { return before }
    const choice = await dialog.showMessageBox(windowFor(), { type: 'question', defaultId: 0, cancelId: 0,
      buttons: ko ? ['돌아가기', '승인된 위치에 저장'] : ['Go back', 'Save to approved destination'],
      message: ko ? '서명 승인한 DOCX를 이 위치에 저장할까요?' : 'Save this signed, reviewed DOCX to this destination?',
      detail: [[s.fleet, s.profile, s.board, before.tenant ?? (ko ? '(기본 테넌트)' : '(default tenant)'), s.taskId].join(' / '),
        (ko ? '검수 / 승인  ' : 'Review / approval  ') + before.review + ' / ' + before.approval,
        before.uri, 'SHA-256  ' + before.sha256].join('\n') })
    if (choice.response !== 1) { return { state: 'canceled' } }
    const saved = await invoke('document-publish')
    if (saved.state === 'available' && (saved.uri !== before.uri || saved.sha256 !== before.sha256 ||
        saved.review !== before.review || saved.tenant !== before.tenant)) { return { state: 'unconfirmed' } }
    return saved
  } catch { return { state: 'unconfirmed' } }
}
