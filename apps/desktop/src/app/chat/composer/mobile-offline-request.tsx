import { useEffect, useRef, useState } from 'react'

import { usePaneVisible } from '@/components/pane-shell/pane-visibility'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import { serverOwnsComposerQueue } from '@/store/composer-queue'
import { ambientRequestFor } from '@/store/session-gone-latch'
import { requestForOwnedSession, storedSessionIdForRuntimeId } from '@/store/session-states'

import { offlineRequestScope, openOfflineSlot, verifyOfflineIdentity } from './offline-request-slot'
import type { ChatBarProps } from './types'

const messages = {
  ko: {
    title: '오프라인 업무 요청', text: '이 대화에 전달할 일반 텍스트', valid: '재연결 후 전달 기한',
    short: '15분', long: '1시간', save: '재연결 시 전달하도록 저장', cancel: '전송 예약 취소',
    help: '이 탭에서 같은 대화를 열면 기한 안에 한 번 전달합니다. 탭을 닫으면 예약이 사라집니다.',
    waiting: '기기에 저장됨', sending: '접수 확인 중', unknown: '접수 여부 미확인', retry: '같은 요청 ID로 다시 확인 및 제출',
    reconnect: '원래 대화와 로그인 상태를 확인한 뒤 다시 시도하세요.', now: '지금 전달', close: '닫기',
    unsupported: '연결된 Gateway가 전달 기한을 지원해야 접수를 진행할 수 있습니다.',
    check: '접수 기록만 조회', noReceipt: '조회한 시점에 이 대화에서 해당 요청의 접수 기록을 찾지 못했습니다.',
    noLookup: '이 Gateway는 제출 ID로 접수 기록을 조회하는 기능을 지원하지 않습니다.',
    queued: '접수됨 · 실행 대기 중', started: '접수됨 · 실행 중', terminal: '접수됨 · 실행 종료',
    completed: '업무 완료', interrupted: '실행 중단', failed: '실행 실패', rejected: '요청 거부', cancelled: '작업 취소',
    forget: '이 기기의 재시도 기록 지우기', expired: '전달 기한 만료', accepted: 'Gateway 접수 확인',
    lost: 'Gateway가 접수했지만 실행 결과는 확인할 수 없습니다.', error: '이 탭의 저장된 요청을 읽거나 저장할 수 없습니다.'
  },
  en: {
    title: 'Offline work request', text: 'Plain-text request for this chat', valid: 'Delivery window',
    short: '15 minutes', long: '1 hour', save: 'Save for delivery on reconnect', cancel: 'Cancel scheduled delivery',
    help: 'Open this chat in this tab before the deadline to deliver the request. Closing the tab removes the reservation.',
    waiting: 'Saved on this device', sending: 'Checking admission', unknown: 'Admission unconfirmed', retry: 'Check and submit again with the same ID',
    reconnect: 'Reopen the original chat under the same sign-in and try again.', now: 'Deliver now', close: 'Dismiss',
    unsupported: 'The connected gateway needs delivery deadline support to admit this request.',
    check: 'Check receipt only', noReceipt: 'No matching receipt was found in this chat at the time of the lookup.',
    noLookup: 'This gateway does not support receipt lookups by submission ID.',
    queued: 'Admitted · waiting to run', started: 'Admitted · running', terminal: 'Admitted · execution ended',
    completed: 'Work completed', interrupted: 'Execution interrupted', failed: 'Execution failed', rejected: 'Request rejected', cancelled: 'Work cancelled',
    forget: 'Forget the local retry record', expired: 'Delivery window expired', accepted: 'Gateway confirmed admission',
    lost: 'The gateway admitted the request but its execution result is unknown.', error: 'This tab could not read or save the request.'
  }
}

type Slot = Awaited<ReturnType<typeof openOfflineSlot>>
type Row = NonNullable<ReturnType<Slot['read']>>
const inFlight = new Set<string>()
type Notice = 'accepted' | 'lost' | 'error' | 'reconnect' | 'expired' | 'unsupported' | 'noReceipt' | 'noLookup' |
  'queued' | 'started' | 'terminal' | 'completed' | 'interrupted' | 'failed' | 'rejected' | 'cancelled'

function receiptNotice(status?: string, outcome?: string | null): Notice | null {
  if (status === 'queued' || status === 'started') { return status }
  if (status === 'unknown') { return 'lost' }
  if (status !== 'terminal') { return null }
  switch (outcome) {
    case 'completed': case 'interrupted': case 'failed': case 'rejected': case 'cancelled': return outcome
    default: return 'terminal'
  }
}

export function MobileOfflineRequest({ sessionId, storedId, disconnected, gateway }: {
  sessionId: string | null; storedId: string; disconnected: boolean; gateway: ChatBarProps['gateway']
}) {
  const scope = offlineRequestScope(storedId)
  const paneVisible = usePaneVisible()
  const identity = useRef({ grant: scope?.grant, revision: 0 })
  if (identity.current.grant !== scope?.grant) {
    identity.current = { grant: scope?.grant, revision: identity.current.revision + 1 }
  }
  if (!scope || !paneVisible) { return null }
  return <OfflineRequestForm key={JSON.stringify([scope.scope, identity.current.revision])} sessionId={sessionId}
    storedId={storedId} disconnected={disconnected} gateway={gateway} scope={scope} />
}

function OfflineRequestForm({ sessionId, storedId, disconnected, gateway, scope }: {
  sessionId: string | null; storedId: string; disconnected: boolean; gateway: ChatBarProps['gateway'];
  scope: NonNullable<ReturnType<typeof offlineRequestScope>>
}) {
  const { locale } = useI18n()
  const c = messages[locale.startsWith('ko') ? 'ko' : 'en']
  const { grant, scope: scopeKey, profile } = scope
  const [slot, setSlot] = useState<Slot | null>(null)
  const [row, setRow] = useState<Row | null>(null)
  const [decrypted, setDecrypted] = useState<{ id: string; text: string } | null>(null)
  const preview = row && !row.expired && row.expires > Date.now() && decrypted?.id === row.id ? decrypted.text : ''
  const [draft, setDraft] = useState('')
  const [minutes, setMinutes] = useState(15)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [busy, setBusy] = useState(false)
  const [clock, setClock] = useState(Date.now)
  const current = useRef({ grant, scopeKey, sessionId, disconnected, gateway })
  current.current = { grant, scopeKey, sessionId, disconnected, gateway }
  const mounted = useRef(false)

  useEffect(() => {
    let live = true
    mounted.current = true
    let unsubscribe: (() => void) | undefined
    void openOfflineSlot({ grant, scope: scopeKey, profile }).then(opened => {
      if (!live) { return }
      const refresh = () => {
        try {
          setRow(opened.read())
          setClock(Date.now())
        } catch { setNotice('error') }
      }
      window.addEventListener(opened.name, refresh)
      unsubscribe = () => window.removeEventListener(opened.name, refresh)
      setSlot(opened)
      refresh()
    }).catch(() => { if (live) { setNotice('error') } })
    return () => { live = false; mounted.current = false; unsubscribe?.() }
  }, [grant, scopeKey, profile])

  useEffect(() => {
    let live = true
    if (!row || row.expired || row.expires <= Date.now() || !slot) { setDecrypted(null); return }
    void slot.text(row).then(text => { if (live && row.expires > Date.now()) { setDecrypted({ id: row.id, text }) } })
      .catch(() => { if (live) { setNotice('error') } })
    const expiry = window.setTimeout(() => {
      setClock(Date.now())
      setDecrypted(null)
    }, Math.max(0, row.expires - Date.now()))
    return () => { live = false; window.clearTimeout(expiry) }
  }, [slot, row])

  const contactGateway = async (mode: 'deliver' | 'retry' | 'receipt') => {
    if (!slot || !row || !sessionId || !gateway || disconnected || inFlight.has(row.id)) { return }
    if (mode === 'receipt' ? !row.attempted : row.expires <= Date.now() || !preview) { return }
    inFlight.add(row.id)
    setBusy(true)
    const stillHere = () => mounted.current && current.current.grant === grant && current.current.scopeKey === scopeKey
    let submitted = false
    try {
      if (!await verifyOfflineIdentity(grant)) {
        if (stillHere()) { setNotice('reconnect') }
        return
      }
      const runtimeOwner = offlineRequestScope(sessionId)
      if (!stillHere() || current.current.disconnected || current.current.sessionId !== sessionId ||
        current.current.gateway !== gateway || !runtimeOwner || runtimeOwner.grant !== grant || runtimeOwner.profile !== profile ||
        (storedSessionIdForRuntimeId(sessionId) ?? sessionId) !== storedId ||
        !serverOwnsComposerQueue(sessionId)) {
        if (stillHere()) { setNotice('reconnect') }
        return
      }
      if (mode === 'receipt') {
        if (slot.read()?.id !== row.id) { return }
        const receipt = await requestForOwnedSession<{
          submission_id?: string; admission_id?: string; ref?: { session_id?: string }; status?: string; outcome?: string | null
        }>(sessionId, ambientRequestFor(gateway), 'prompt.receipt', { session_id: sessionId, submission_id: row.id })
        const status = receiptNotice(receipt?.status, receipt?.outcome)
        if (!stillHere() || slot.read()?.id !== row.id) { return }
        if (receipt?.submission_id !== row.id || receipt?.ref?.session_id !== sessionId || !receipt.admission_id || !status) {
          setNotice('reconnect')
          return
        }
        slot.forget(row.id)
        setNotice(status)
        return
      }
      if (!slot.claim(row.id, mode === 'retry')) { return }
      setNotice(null)
      submitted = true
      // The canonical FIFO admits the original immutable text under its submission ID. A retry
      // after a lost reply must never steer a live turn or answer a pending approval.
      const receipt = await requestForOwnedSession<{ admission_id?: string; submission_id?: string; session_id?: string; status?: string }>(
        sessionId, ambientRequestFor(gateway), 'prompt.submit',
        { session_id: sessionId, submission_id: row.id, text: preview, queued: true, admit_before_ms: row.expires }
      )
      if ((receipt?.submission_id ?? receipt?.admission_id) === row.id &&
        (!receipt.session_id || receipt.session_id === sessionId) &&
        ['queued', 'started', 'terminal', 'unknown'].includes(receipt.status ?? '')) {
        slot.forget(row.id)
        if (stillHere()) { setNotice(receipt.status === 'unknown' ? 'lost' : 'accepted') }
      }
    } catch (error) {
      const data = (error as { data?: { reason?: string; fields?: unknown } } | null)?.data
      if (mode === 'receipt' && stillHere()) {
        if (data?.reason === 'not_found') { setNotice('noReceipt') }
        else if (data?.reason === 'invalid_params' || data?.reason === 'unknown_method') { setNotice('noLookup') }
        else { setNotice('reconnect') }
      } else if (submitted && data?.reason === 'admission_expired') {
        // The owner checks for an existing receipt before refusing a new input. This verdict
        // is authoritative even when its clock is ahead of the phone's.
        slot.forget(row.id)
        if (stillHere()) { setNotice('expired') }
      } else if (submitted && data?.reason === 'invalid_params' && Array.isArray(data.fields) &&
        data.fields.includes('admit_before_ms') && stillHere()) {
        setNotice('unsupported')
      } else if (!submitted && stillHere()) { setNotice('reconnect') }
    }
    finally { inFlight.delete(row.id); if (stillHere()) { setBusy(false) } }
  }
  const contactGatewayRef = useRef(contactGateway)
  contactGatewayRef.current = contactGateway
  useEffect(() => {
    if (!disconnected && row && !row.attempted && preview) { void contactGatewayRef.current('deliver') }
  }, [disconnected, row, preview, sessionId, gateway])

  if ((!disconnected && !row && !notice && !draft) || (!slot && !notice)) { return null }
  const expired = Boolean(row && (row.expired || row.expires <= clock))
  return <details className="rounded-md border bg-background px-3 py-1.5 text-sm" open={row || notice ? true : undefined}>
    <summary className="cursor-pointer">{c.title} · {profile}</summary>
    <div className="grid gap-2 py-2">
      {notice && <p role="status">{c[notice]}</p>}
      {notice && !row && <Button type="button" variant="text" onClick={() => setNotice(null)}>{c.close}</Button>}
      {row ? <>
        <p role="status">{busy ? c.sending : row.attempted ? c.unknown : expired ? c.expired : c.waiting} · {new Date(row.expires).toLocaleString(locale)}</p>
        {row.attempted && expired && <p>{c.expired}</p>}
        <p className="max-h-20 overflow-auto whitespace-pre-wrap">{preview}</p>
        {row.attempted && !disconnected &&
          <Button type="button" disabled={busy} onClick={() => void contactGateway('receipt')}>{c.check}</Button>}
        {!expired && !disconnected &&
          <Button type="button" disabled={busy || !preview} onClick={() => void contactGateway('retry')}>{row.attempted ? c.retry : c.now}</Button>}
        <Button type="button" variant="text" disabled={busy} onClick={() => {
          if (!inFlight.has(row.id)) { slot?.forget(row.id); setNotice(null) }
        }}>{row.attempted ? c.forget : c.cancel}</Button>
      </> : (disconnected || draft) && slot && <>
        <p>{c.help}</p>
        <label>{c.text}<textarea className="block w-full rounded border p-1.5" maxLength={4000} value={draft}
          onChange={event => setDraft(event.target.value)} /></label>
        <label>{c.valid} <select value={minutes} onChange={event => setMinutes(Number(event.target.value))}>
          <option value={15}>{c.short}</option><option value={60}>{c.long}</option></select></label>
        <Button type="button" disabled={!draft.trim() || draft.trimStart().startsWith('/')} onClick={() => {
          setNotice(null)
          const savedDraft = draft
          void slot.save(savedDraft.trim(), minutes).then(saved => {
            if (saved) { setDraft(currentDraft => currentDraft === savedDraft ? '' : currentDraft) }
          }).catch(() => setNotice('error'))
        }}>{c.save}</Button>
      </>}
    </div>
  </details>
}
