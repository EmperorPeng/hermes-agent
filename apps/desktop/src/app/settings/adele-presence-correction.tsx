import { useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import type { AdelePresence } from '../../../electron/adele-fleet-status'
import type { PresenceChange, PresenceDecision } from '../../../electron/adele-presence-change'

const words = {
  ko: {
    title: '서명으로 업무 제안 모드 변경', key: '운영자 키 ID', mode: '새 모드', expiry: '모드 만료 시각 (이 PC의 현지 시각, 선택 사항)',
    modes: { auto: '자동', available: '응답 가능', meeting: '회의 중', focus: '집중 중', away: '부재 중' },
    prepare: '서명 요청 작성', document: '외부 운영자 키로 서명할 JSON', submit: '서명 파일 선택 및 제출',
    ready: '아래 JSON을 운영자 키로 서명한 뒤, params에 signature를 추가한 파일을 선택하세요.',
    invalid: '운영자 키와 미래의 만료 시각을 확인하세요.', invalid_file: '서명 파일이 이 요청과 일치하지 않습니다.',
    target_changed: '플릿 대상이 바뀌었습니다. 모드를 다시 조회하세요.', canceled: '제출을 취소했습니다.',
    denied: 'Gateway가 이 서명 또는 범위의 변경 권한을 거부했습니다.', conflict: '요청이 만료되었거나 설정이 바뀌었습니다. 다시 조회하세요.',
    unconfirmed: '적용 결과를 확인할 수 없습니다. 같은 서명 파일을 다시 제출해 영수증을 확인하세요.',
    dialog_failed: '파일 선택 또는 확인 창을 완료할 수 없습니다.', confirmed: '사용자 제출 확인',
    applied: 'Gateway 적용', replayed: '기존 적용 기록', refresh: '현재 모드는 다시 조회해 확인하세요.'
  },
  en: {
    title: 'Change work suggestion mode with a signature', key: 'Operator key ID', mode: 'New mode', expiry: 'Mode expiry (local time on this PC, optional)',
    modes: { auto: 'Automatic', available: 'Available', meeting: 'In a meeting', focus: 'Focusing', away: 'Away' },
    prepare: 'Prepare signing request', document: 'JSON to sign with the operator key', submit: 'Select signed file and submit',
    ready: 'Sign the JSON with the operator key, then select a file containing params with the signature field added.',
    invalid: 'Check the operator key and choose a future expiry.', invalid_file: 'The signed file does not match this request.',
    target_changed: 'The fleet target changed. Look up the mode again.', canceled: 'Submission canceled.',
    denied: 'The Gateway rejected this signature or permission for this scope.', conflict: 'The request expired or the setting changed. Look up the mode again.',
    unconfirmed: 'Application is unconfirmed. Submit the same signed file again to check its receipt.',
    dialog_failed: 'The file picker or confirmation dialog could not complete.', confirmed: 'Submission confirmed by you',
    applied: 'Applied by Gateway', replayed: 'Previously applied', refresh: 'Look up the current mode again to refresh.'
  }
}
const modes = ['auto', 'available', 'focus', 'meeting', 'away'] as const

export function AdelePresenceCorrection({ snapshot, revision }: {
  snapshot: Extract<AdelePresence, { state: 'available' }>; revision: string
}) {
  const { locale } = useI18n()
  const language = locale.startsWith('ko') ? 'ko' : 'en'
  const copy = words[language]
  const [mode, setMode] = useState<PresenceDecision['mode']>(snapshot.configured)
  const [key, setKey] = useState('')
  const [until, setUntil] = useState('')
  const [draft, setDraft] = useState<PresenceDecision | null>(null)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<PresenceChange | { state: 'invalid' | 'dialog_failed' } | null>(null)
  function reset() { setDraft(null); setOutcome(null) }
  function prepare(event: FormEvent) {
    event.preventDefault()
    reset()
    const now = Math.floor(Date.now() / 1000)
    const expiry = mode === 'auto' || !until ? null : Math.floor(new Date(until).getTime() / 1000)
    if (!key.trim() || /[\p{C}\p{Zl}\p{Zp}]/u.test(key) || (expiry !== null && (!Number.isSafeInteger(expiry) || expiry <= now))) {
      setOutcome({ state: 'invalid' }); return
    }
    setDraft({ fleet_id: snapshot.fleet, profile: snapshot.profile, board: snapshot.board, tenant: snapshot.tenant,
      revision, request_id: snapshot.board + '.' + crypto.randomUUID(), key_id: key.trim(), mode,
      mode_until: expiry === null ? 'none' : String(expiry), issued_at: String(now), valid_until: String(now + 900) })
  }
  async function submit() {
    const send = window.hermesDesktop?.submitAdelePresence
    if (!send || !draft || busy) { return }
    setBusy(true)
    setOutcome(null)
    try { setOutcome(await send(snapshot.targetScope, draft, language)) }
    catch { setOutcome({ state: 'dialog_failed' }) }
    finally { setBusy(false) }
  }
  const stamp = (seconds: number) => new Date(seconds * 1000).toLocaleString(locale)
  return <details>
    <summary>{copy.title}</summary>
    <form onSubmit={prepare} className="mt-2 grid gap-2">
      <fieldset disabled={busy} className="grid gap-2">
        <label>{copy.key}<Input value={key} required maxLength={256} onChange={e => { reset(); setKey(e.target.value) }} /></label>
        <label>{copy.mode} <select value={mode} onChange={e => { reset(); setMode(e.target.value as PresenceDecision['mode']) }}>
          {modes.map(m => <option key={m} value={m}>{copy.modes[m]}</option>)}
        </select></label>
        {mode !== 'auto' && <label>{copy.expiry}<Input type="datetime-local" value={until} onChange={e => { reset(); setUntil(e.target.value) }} /></label>}
        <Button type="submit" size="sm" variant="text">{copy.prepare}</Button>
      </fieldset>
    </form>
    {draft && <div className="mt-2 grid gap-2">
      <p>{copy.ready}</p>
      <textarea readOnly rows={4} aria-label={copy.document} value={JSON.stringify({ protocol: 'adele-stop-v1', verb: 'adele-personal-presence-set', params: draft }, null, 2)} />
      <Button type="button" size="sm" variant="textStrong" disabled={busy || outcome?.state === 'applied'} onClick={() => void submit()}>{copy.submit}</Button>
    </div>}
    {outcome && <div role="status">
      {'confirmedAt' in outcome && <p>{copy.confirmed} · {stamp(outcome.confirmedAt)}</p>}
      {outcome.state === 'applied' ? <p>{outcome.replayed ? copy.replayed : copy.applied} · {stamp(outcome.appliedAt)} · {copy.refresh}</p> :
        <p>{copy[outcome.state]}</p>}
    </div>}
  </details>
}
