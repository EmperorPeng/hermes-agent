import { randomUUID } from 'node:crypto'
import { writeFile } from 'node:fs/promises'
import { app, dialog, type BrowserWindow } from 'electron'

import { instant, invokeAdeleControl, readSignedFields, selectedTarget, signedDigest, targetName, targetScope } from './adele-fleet-status'

export type RunAction = 'prepare' | 'prepare-inspection' | 'submit' | 'check'
export interface RunSelection {
  fleet: string
  scope: string
  board: string
  taskId: string
  runId: number
  keyId: string
  requestId: string
  dialogLanguage?: 'en' | 'ko'
}
export type RunControlResult =
  | { state: 'canceled' }
  | { state: 'failed'; code: 'invalid_selection' | 'target_changed' | 'invalid_file' | 'unconfirmed' |
      'denied' | 'conflict' | 'save_failed' | 'no_receipt' }
  | { state: 'prepared'; requestId: string }
  | { state: 'receipt'; requestId: string; acceptedAt: number; returnedAt: number | null }

const signedFields = ['board', 'fleet_id', 'key_id', 'request_id', 'run_id', 'signature', 'task_id']
const verb = { 'task-cancel-prepare': 'adele-kanban-run-cancel', 'task-stop-prepare': 'adele-kanban-run-stop-inspect' }
const jsonFilter = [{ name: 'JSON', extensions: ['json'] }]

function valid(selection: RunSelection, action: RunAction) {
  return selection && targetName(selection.fleet) && typeof selection.board === 'string' &&
    (selection.dialogLanguage === undefined || selection.dialogLanguage === 'ko' || selection.dialogLanguage === 'en') &&
    /^[a-z0-9][a-z0-9_-]{0,63}$/.test(selection.board) && targetName(selection.taskId) && targetName(selection.keyId) &&
    !/[\p{C}\p{Z}]/u.test((selection.taskId + selection.keyId).replaceAll(' ', '')) &&
    Number.isSafeInteger(selection.runId) && selection.runId > 0 && typeof selection.requestId === 'string' &&
    ((action === 'prepare' && selection.requestId === '') || (/^[A-Za-z0-9._-]{1,128}$/.test(selection.requestId) &&
      selection.requestId.startsWith(selection.board + '.') && selection.requestId.length > selection.board.length + 1))
}

export async function operateAdeleRun(userData: string, windowFor: () => BrowserWindow, action: RunAction,
  selection: RunSelection): Promise<RunControlResult> {
  if (!['prepare', 'prepare-inspection', 'submit', 'check'].includes(action) || !valid(selection, action)) {
    return { state: 'failed', code: 'invalid_selection' }
  }
  const target = await selectedTarget(userData)
  if ('state' in target || target.fleet_id !== selection.fleet || targetScope(target) !== selection.scope) { return { state: 'failed', code: 'target_changed' } }
  const requestId = selection.requestId || selection.board + '.' + randomUUID()
  // Copy stays in the trusted main process. Only the resolved language crosses IPC.
  const ko = (selection.dialogLanguage ?? app.getLocale()).toLowerCase().split(/[-_]/)[0] === 'ko'
  const expected = { board: selection.board, fleet_id: selection.fleet, key_id: selection.keyId, request_id: requestId,
    run_id: String(selection.runId), task_id: selection.taskId }
  const matches = (value: Record<string, unknown> | undefined) =>
    !!value && Object.entries(expected).every(([key, v]) => value[key] === v)
  try {
    if (action === 'prepare' || action === 'prepare-inspection') {
      const args = [`--board=${selection.board}`, `--task-id=${selection.taskId}`, `--key-id=${selection.keyId}`, `--run-id=${selection.runId}`]
      const kinds: (keyof typeof verb)[] = action === 'prepare' ? ['task-cancel-prepare', 'task-stop-prepare'] : ['task-stop-prepare']
      const proposals = await Promise.all(kinds.map(async kind => {
        const { code, envelope } = await invokeAdeleControl(target, kind, args, requestId)
        const sign = envelope.result?.sign
        if (code !== 0 || envelope.outcome !== 'prepared' || sign?.protocol !== 'adele-stop-v1' ||
            sign.verb !== verb[kind] || !matches(sign.params) || Object.keys(sign.params).length !== Object.keys(expected).length) {
          throw new Error('Unconfirmed proposal')
        }
        return { protocol: 'adele-stop-v1', verb: verb[kind], params: expected }
      }))
      const { canceled, filePath } = await dialog.showSaveDialog(windowFor(), {
        title: action === 'prepare' ? (ko ? '카드 취소 및 조회 서명안 저장' : 'Save cancellation and inspection proposals') :
          (ko ? '영수증 조회 서명안 저장' : 'Save receipt inspection proposal'),
        buttonLabel: ko ? '저장' : 'Save',
        defaultPath: (action === 'prepare' ? 'adele-run-' : 'adele-run-inspection-') + requestId + '.json', filters: jsonFilter
      })
      if (canceled || !filePath) { return { state: 'canceled' } }
      windowFor()
      const bundle = action === 'prepare' ? { cancel: proposals[0], inspect: proposals[1] } : { inspect: proposals[0] }
      try { await writeFile(filePath, JSON.stringify(bundle, null, 2) + '\n', 'utf8') }
      catch { return { state: 'failed', code: 'save_failed' } }
      return { state: 'prepared', requestId }
    }
    const picker = await dialog.showOpenDialog(windowFor(), { properties: ['openFile'], filters: jsonFilter,
      buttonLabel: ko ? '파일 선택' : 'Select file',
      title: action === 'submit' ? (ko ? '서명한 카드 취소 파일 선택' : 'Select signed run cancellation') :
        (ko ? '서명한 카드 조회 파일 선택' : 'Select signed run inspection') })
    if (picker.canceled || picker.filePaths.length !== 1) { return { state: 'canceled' } }
    let signed: Record<string, string>
    try { signed = await readSignedFields(picker.filePaths[0], signedFields) }
    catch { return { state: 'failed', code: 'invalid_file' } }
    if (!matches(signed)) { return { state: 'failed', code: 'invalid_file' } }
    if (action === 'submit') {
      const choice = await dialog.showMessageBox(windowFor(), { type: 'question', defaultId: 0, cancelId: 0,
        buttons: ko ? ['돌아가기', '이 실행 취소 요청 제출'] : ['Go back', 'Submit cancellation for this run'],
        message: ko ? '선택한 카드 실행에 취소 요청을 제출할까요?' : 'Submit a cancellation request for this card run?',
        detail: [[ko ? '플릿' : 'Fleet', selection.fleet], [ko ? '보드' : 'Board', selection.board],
          [ko ? '작업 ID' : 'Task ID', selection.taskId], [ko ? '실행' : 'Run', '#' + selection.runId],
          [ko ? '운영자 키' : 'Operator key', selection.keyId], [ko ? '요청 ID' : 'Request ID', requestId]]
          .map(pair => pair.join('  ')).join('\n') })
      if (choice.response !== 1) { return { state: 'canceled' } }
    }
    const current = await selectedTarget(userData)
    if ('state' in current || JSON.stringify(current) !== JSON.stringify(target)) { return { state: 'failed', code: 'target_changed' } }
    windowFor()
    const { code, envelope } = await invokeAdeleControl(target, action === 'submit' ? 'task-cancel' : 'task-stop-check',
      [], requestId, JSON.stringify(signed))
    if (code !== 0) {
      if (envelope.outcome === 'rejected') {
        if (envelope.code === 'control_conflict') { return { state: 'failed', code: 'conflict' } }
        if (envelope.code === 'operator_not_authorized' || envelope.code === 'invalid_signed_request') {
          return { state: 'failed', code: 'denied' }
        }
      }
      return { state: 'failed', code: 'unconfirmed' }
    }
    const result = envelope.result
    if (!matches(result)) { throw new Error('Unconfirmed target') }
    let receipt
    if (action === 'submit') {
      if (envelope.outcome !== 'accepted' || result.status !== 'accepted' || typeof result.replayed !== 'boolean' ||
          result.cancellation?.decision_sha256 !== signedDigest(signed)) { throw new Error('Unconfirmed acceptance') }
      receipt = result.cancellation
    } else {
      if (envelope.outcome !== 'available' || result.state !== 'available' ||
          !['not_found', 'selected_current', 'no_longer_current', 'recorded_ended'].includes(result.observation?.phase)) {
        throw new Error('Unconfirmed observation')
      }
      receipt = result.observation.cancellation
      if (receipt === undefined) { return { state: 'failed', code: 'no_receipt' } }
      if (receipt?.worker_turn_returned_at != null &&
          (result.observation.phase !== 'recorded_ended' || result.observation.work_state !== 'stopped')) {
        throw new Error('Unconfirmed worker return')
      }
    }
    if (receipt?.request_id !== requestId || typeof receipt.decision_sha256 !== 'string' ||
        !/^[a-f0-9]{64}$/.test(receipt.decision_sha256) || !instant(receipt.accepted_at) ||
        !(receipt.worker_turn_returned_at === null || instant(receipt.worker_turn_returned_at))) { throw new Error('Unconfirmed receipt') }
    return { state: 'receipt', requestId, acceptedAt: receipt.accepted_at, returnedAt: receipt.worker_turn_returned_at }
  } catch { return { state: 'failed', code: 'unconfirmed' } }
}
