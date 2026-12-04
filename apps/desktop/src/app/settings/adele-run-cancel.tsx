import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import type { RunAction, RunControlResult, RunSelection } from '../../../electron/adele-run-cancel'

const words = {
  en: {
    title: 'Cancellation for run', key: 'Operator key ID', request: 'Cancellation request ID',
    inspect: 'Cancellation receipt for run', prepareInspect: 'Save receipt inspection proposal',
    preparedInspect: 'Sign the inspect envelope and save its params with the Base64 signature as a JSON file.',
    prepare: 'Save signing proposals', submit: 'Choose signed cancellation…', check: 'Check with signed inspection…',
    prepared: 'Sign the cancel and inspect envelopes separately. Save each params object with its Base64 signature as a JSON file.',
    accepted: 'Request accepted', returned: 'Worker turn returned', pending: 'Worker turn return unconfirmed',
    invalid_selection: 'Check the key and request ID. The request ID must begin with the board slug and a dot.',
    target_changed: 'The configured fleet target changed. Look up the card again.',
    invalid_file: 'Select signed parameters matching this fleet, board, card, run, key and request.',
    unconfirmed: 'Could not confirm the result. Check the receipt using the same request ID.',
    denied: 'The signature or operator grant was rejected.', conflict: 'The target run or request conflicts with the board record.',
    save_failed: 'Could not save signing proposals.', no_receipt: 'No cancellation receipt was observed for this request.'
  },
  ko: {
    title: '카드 실행 취소', key: '운영자 키 ID', request: '취소 요청 ID',
    inspect: '실행별 취소 영수증', prepareInspect: '영수증 조회 서명안 저장',
    preparedInspect: 'inspect를 서명하고 params에 Base64 서명을 signature로 추가해 JSON 파일로 저장하세요.',
    prepare: '서명안 저장', submit: '서명한 취소 파일 선택…', check: '서명한 조회 파일로 재조회…',
    prepared: 'cancel과 inspect를 각각 서명한 뒤 각 params에 Base64 서명을 signature로 추가해 JSON 파일로 저장하세요.',
    accepted: '취소 요청 접수', returned: '워커 턴 반환 확인', pending: '워커 턴 반환 미확인',
    invalid_selection: '키와 요청 ID를 확인하세요. 요청 ID는 보드 이름과 점으로 시작합니다.',
    target_changed: '설정된 플릿 대상이 달라졌습니다. 카드를 다시 조회하세요.',
    invalid_file: '이 플릿·보드·카드·실행·키·요청에 해당하는 서명 파일을 선택하세요.',
    unconfirmed: '결과를 확인하지 못했습니다. 같은 요청 ID로 영수증을 조회하세요.',
    denied: '서명 또는 운영자 권한이 거부되었습니다.', conflict: '대상 실행 또는 요청이 현재 보드 기록과 충돌합니다.',
    save_failed: '서명안을 저장할 수 없습니다.', no_receipt: '이 요청의 취소 영수증을 확인하지 못했습니다.'
  }
}

interface Props extends Pick<RunSelection, 'fleet' | 'scope' | 'board' | 'taskId' | 'runId'> {
  active: boolean
  busy: boolean
  onBusy: (value: boolean) => void
}

export function AdeleRunCancel({ fleet, scope, board, taskId, runId, active, busy, onBusy }: Props) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [keyId, setKey] = useState('')
  const [requestId, setRequest] = useState('')
  const [result, setResult] = useState<RunControlResult | null>(null)
  const [receipt, setReceipt] = useState<Extract<RunControlResult, { state: 'receipt' }> | null>(null)
  const operate = window.hermesDesktop?.operateAdeleRun
  if (!operate) { return null }
  async function act(action: RunAction) {
    if (!operate || busy) { return }
    onBusy(true)
    try {
      const next = await operate(action, { fleet, scope, board, taskId, runId, keyId, requestId,
        dialogLanguage: locale.startsWith('ko') ? 'ko' : 'en' })
      if (next.state !== 'canceled') { setResult(next) }
      if (next.state === 'receipt') { setReceipt(next) }
      if (next.state === 'failed' && next.code === 'target_changed') { setReceipt(null) }
      if (next.state === 'prepared') { setRequest(next.requestId) }
    } catch { setResult({ state: 'failed', code: 'unconfirmed' }) }
    finally { onBusy(false) }
  }
  const stamp = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  return <fieldset className="mt-2 grid gap-2" disabled={busy}>
    <legend>{active ? copy.title : copy.inspect} #{runId}</legend>
    <label>{copy.key}<Input value={keyId} onChange={e => { setKey(e.target.value); setResult(null); setReceipt(null) }} /></label>
    <label>{copy.request}<Input placeholder={board + '.…'} value={requestId}
      onChange={e => { setRequest(e.target.value); setResult(null); setReceipt(null) }} /></label>
    <div className="flex flex-wrap gap-2">
      <Button type="button" size="sm" variant="text" disabled={!keyId || (!active && !requestId)}
        onClick={() => void act(active ? 'prepare' : 'prepare-inspection')}>{active ? copy.prepare : copy.prepareInspect}</Button>
      {active && <Button type="button" size="sm" variant="textStrong" disabled={!keyId || !requestId}
        onClick={() => void act('submit')}>{copy.submit}</Button>}
      <Button type="button" size="sm" variant="text" disabled={!keyId || !requestId} onClick={() => void act('check')}>{copy.check}</Button>
    </div>
    <div role="status">
      {receipt && <p>{copy.accepted} {stamp(receipt.acceptedAt)} · {receipt.returnedAt === null ? copy.pending :
        copy.returned + ' ' + stamp(receipt.returnedAt)}</p>}
      {result?.state === 'failed' && <p>{copy[result.code]}</p>}
      {result?.state === 'prepared' && <p>{active ? copy.prepared : copy.preparedInspect}</p>}
    </div>
  </fieldset>
}
