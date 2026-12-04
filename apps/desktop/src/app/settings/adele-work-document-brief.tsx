import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import type { BriefEntry, BriefOutput, WorkDraft } from '../../../electron/adele-work-documents'

const words = {
  ko: {
    read: '내 업무의 문서 제안 조회', more: '다음 제안', empty: '이 브리핑에는 문서 제안이 없습니다.', personal: '기본 테넌트',
    kind: { report: '보고서', proposal: '제안서', minutes: '회의록' },
    states: { suggested: '새 제안', prepared: '이 버전의 계획 있음', source_revised: '이전 계획 작성 후 원본 변경', plan_unavailable: '기록된 계획을 확인할 수 없음' },
    select: '이 업무 선택', prior: '기존 계획 카드', key: '운영자 키 ID', prepare: '문서 계획 서명안 작성',
    signing: '아래 봉투를 서명한 다음 params에 signature를 추가한 JSON 파일을 선택하세요.',
    send: '서명 파일로 계획 준비', ready: '새 문서 계획 카드 준비 완료', existing: '이미 같은 버전으로 준비한 계획 카드',
    unavailable: '결과를 확인할 수 없습니다. 브리핑을 다시 조회해 현재 제안과 기존 계획을 확인하세요.',
    source_changed: '업무 또는 원본이 바뀌었습니다. 다시 조회해 새 제안을 선택하세요.', expired: '서명안이 만료되었습니다. 새 서명안을 작성하세요.',
    invalid_file: '서명 파일이 선택한 업무 버전과 일치하지 않습니다.', denied: '이 범위에 대한 운영자 서명 권한을 확인하세요.',
    canceled: '준비 요청을 취소했습니다.', target_changed: 'Windows 플릿 대상이 바뀌었습니다. 다시 조회하세요.'
  },
  en: {
    read: 'Check document suggestions for my work', more: 'Next suggestions', empty: 'No document suggestions in this briefing.', personal: 'Default tenant',
    kind: { report: 'Report', proposal: 'Proposal', minutes: 'Meeting minutes' },
    states: { suggested: 'New suggestion', prepared: 'Plan exists for this revision', source_revised: 'Source changed since the previous plan', plan_unavailable: 'Recorded plan unavailable' },
    select: 'Select this work', prior: 'Existing plan card', key: 'Operator key ID', prepare: 'Prepare document plan signing request',
    signing: 'Sign the envelope below, then select the JSON containing params with signature added.',
    send: 'Prepare plan with signed file', ready: 'New document plan card prepared', existing: 'Existing plan card for this revision',
    unavailable: 'Result unconfirmed. Refresh the briefing to see current suggestions and existing plans.',
    source_changed: 'The work or its sources changed. Refresh and select the current suggestion.', expired: 'Signing request expired. Prepare a new one.',
    invalid_file: 'The signed file differs from the selected work revision.', denied: 'Check the operator signing permission for this scope.',
    canceled: 'Preparation canceled.', target_changed: 'The Windows fleet target changed. Refresh the briefing.'
  }
}

export function AdeleWorkDocumentBrief({ profile }: { profile: string }) {
  const { locale } = useI18n()
  const lang = locale.startsWith('ko') ? 'ko' : 'en'
  const c = words[lang]
  const [page, setPage] = useState<Extract<BriefOutput, { state: 'page' }> | null>(null)
  const [selected, setSelected] = useState<BriefEntry | null>(null)
  const [key, setKey] = useState('')
  const [draft, setDraft] = useState<WorkDraft | null>(null)
  const [outcome, setOutcome] = useState<Exclude<BriefOutput, { state: 'page' }> | null>(null)
  const [busy, setBusy] = useState(false)
  async function read(next = false) {
    const bridge = window.hermesDesktop?.personalWorkDocuments
    if (!bridge || busy || (next && !page?.next)) { return }
    setBusy(true); setOutcome(null); setSelected(null); setDraft(null); setPage(null)
    try {
      const result = await bridge({ action: 'read', profile, cursor: next && page?.next ? page.next : 'start', scope: next ? page?.scope : undefined })
      if (result.state === 'page') { setPage(result) } else { setOutcome(result) }
    } catch { setOutcome({ state: 'unavailable' }) }
    finally { setBusy(false) }
  }
  function choose(entry: BriefEntry) { setSelected(entry); setDraft(null); setOutcome(null) }
  function prepare() {
    if (!page?.canPrepare || !selected || !key.trim()) { return }
    setOutcome(null)
    setDraft({ profile, fleet_id: page.fleet, board: page.board, tenant: page.tenant, key_id: key.trim(),
      task_id: selected.task, request_id: selected.proposal, valid_until: String(Math.floor(Date.now() / 1000) + 900) })
  }
  async function send() {
    const bridge = window.hermesDesktop?.personalWorkDocuments
    if (!bridge || busy || !page || !draft) { return }
    setBusy(true); setOutcome(null)
    try {
      const result = await bridge({ action: 'prepare', decision: draft, scope: page.scope, language: lang })
      if (result.state === 'page') { setOutcome({ state: 'unavailable' }); return }
      setOutcome(result)
      if (result.state === 'ready') {
        setPage({ ...page, entries: page.entries.map(e => e.proposal === draft.request_id ? { ...e, state: 'prepared', priorPlan: result.plan } : e) })
        setDraft(null); setSelected(null)
      } else if (result.state === 'source_changed' || result.state === 'target_changed') {
        setPage(null); setDraft(null); setSelected(null)
      } else if (result.state === 'expired') { setDraft(null) }
    } catch { setOutcome({ state: 'unavailable' }) }
    finally { setBusy(false) }
  }
  return <section className="grid gap-2 border-t pt-2 text-sm">
    <Button type="button" variant="text" size="sm" className="justify-self-start" disabled={busy} onClick={() => void read()}>{c.read}</Button>
    {page && <>
      <p>{page.fleet} / {page.profile} / {page.board} / {page.tenant || c.personal} · {new Date(page.asOf).toLocaleString(locale)}</p>
      {page.entries.length === 0 && <p>{c.empty}</p>}
      <ul className="grid gap-2">{page.entries.map(e => <li key={e.proposal}>
        <p>{e.title} · {c.kind[e.kind]} · {c.states[e.state]}</p>
        <code>{e.task}</code>{e.priorPlan && <> · {c.prior} <code>{e.priorPlan}</code></>}
        {page.canPrepare && (e.state === 'suggested' || e.state === 'source_revised') &&
          <Button type="button" size="sm" variant="text" aria-pressed={selected?.proposal === e.proposal} disabled={busy}
            onClick={() => choose(e)}>{c.select}</Button>}
      </li>)}</ul>
      {page.next && <Button type="button" size="sm" variant="text" disabled={busy} onClick={() => void read(true)}>{c.more}</Button>}
    </>}
    {selected && <fieldset className="grid gap-2" disabled={busy}>
      <legend>{selected.title} · {selected.task}</legend>
      <label>{c.key}<Input value={key} maxLength={256} onChange={e => { setKey(e.target.value); setDraft(null) }} /></label>
      <Button type="button" size="sm" variant="text" disabled={!key.trim()} onClick={prepare}>{c.prepare}</Button>
      {draft && <><label>{c.signing}<textarea className="w-full" rows={4} readOnly value={JSON.stringify({
        protocol: 'adele-stop-v1', verb: 'adele-work-document-prepare', params: draft
      }, null, 2)} /></label>
        <Button type="button" size="sm" variant="textStrong" onClick={() => void send()}>{c.send}</Button></>}
    </fieldset>}
    {outcome && <p role="status">{outcome.state === 'ready' ? <>{outcome.existing ? c.existing : c.ready} · <code>{outcome.plan}</code></> : c[outcome.state]}</p>}
  </section>
}
