import { useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import type { PassageResult } from '../../../electron/adele-document-passages'

const words = {
  ko: {
    title: '승인된 프로젝트 DOCX 구절 검색', customer: '고객', project: '프로젝트', query: '찾을 단어 또는 구절',
    search: '구절 검색', searching: '검색 중…', next: '다음 승인 카드', empty: '이 범위에 일치하는 구절이 없습니다.',
    unavailable: '검색 범위 또는 Gateway 응답을 확인할 수 없습니다.', target_changed: 'Windows 플릿 대상이 바뀌었습니다. 다시 검색하세요.',
    untitled: '테넌트 미지정', emptyTenant: '빈 테넌트', review: '검수', approval: '승인', paragraph: '문단',
    roles: { output: '승인 산출물', source: '승인에 포함된 자료', template: '승인에 포함된 양식' }, limited: '이 카드에 추가 구절이 있습니다.',
    skipped: '현재 버전을 확인할 수 없어 제외한 항목', results: '이 페이지의 승인 카드'
  },
  en: {
    title: 'Search approved project DOCX passages', customer: 'Customer', project: 'Project', query: 'Words or phrase',
    search: 'Search passages', searching: 'Searching…', next: 'Next approval cards', empty: 'No matching passages in this scope.',
    unavailable: 'Could not verify the search scope or Gateway response.', target_changed: 'The Windows fleet target changed. Search again.',
    untitled: 'No tenant assigned', emptyTenant: 'Empty tenant', review: 'Review', approval: 'Approval', paragraph: 'Paragraph',
    roles: { output: 'Approved output', source: 'Source bound to approval', template: 'Template bound to approval' }, limited: 'This card contains additional passages.',
    skipped: 'Entries excluded because their current version could not be verified', results: 'Approval cards on this page'
  }
}

export function AdeleDocumentPassages({ profile }: { profile: string }) {
  const { locale } = useI18n()
  const c = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [customer, setCustomer] = useState('')
  const [project, setProject] = useState('')
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<PassageResult | null>(null)
  async function lookup(more = false) {
    const search = window.hermesDesktop?.searchDocumentPassages
    const page = result?.state === 'available' ? result : null
    if (!search || busy || !customer.trim() || !project.trim() || !query.trim() || (more && !page?.next)) { return }
    setBusy(true); setResult(null)
    try {
      setResult(await search({ profile, customer: customer.trim(), project: project.trim(), query: query.trim(),
        cursor: more && page?.next ? page.next : 'start', scope: more ? page?.scope : undefined }))
    } catch { setResult({ state: 'unavailable' }) }
    finally { setBusy(false) }
  }
  function submit(event: FormEvent) { event.preventDefault(); void lookup() }
  return <details className="border-t pt-2 text-sm">
    <summary>{c.title}</summary>
    <form onSubmit={submit} className="mt-2 grid gap-2">
      <fieldset className="grid gap-2" disabled={busy}>
        <label>{c.customer}<Input autoComplete="off" required maxLength={128} value={customer} onChange={e => { setResult(null); setCustomer(e.target.value) }} /></label>
        <label>{c.project}<Input autoComplete="off" required maxLength={128} value={project} onChange={e => { setResult(null); setProject(e.target.value) }} /></label>
        <label>{c.query}<Input autoComplete="off" required maxLength={512} value={query} onChange={e => { setResult(null); setQuery(e.target.value) }} /></label>
        <Button type="submit" size="sm" variant="textStrong" disabled={!customer.trim() || !project.trim() || !query.trim()}>{busy ? c.searching : c.search}</Button>
      </fieldset>
    </form>
    {result && (result.state === 'available' ? <div className="mt-2 grid gap-2">
      <div role="status">
        <p>{result.fleet} / {result.profile} / {result.board} / {result.tenant === null ? c.untitled : result.tenant || c.emptyTenant}</p>
        <p>{result.customer} / {result.project} · {c.results} {result.cards.length}</p>
        {!result.cards.length && <p>{c.empty}</p>}
        {result.skipped > 0 && <p>{c.skipped} · {result.skipped}</p>}
      </div>
      <ul className="grid gap-3">{result.cards.map(card => <li key={card.approval}>
        <p><code>{card.task}</code> · {c.review} #{card.review} · {c.approval} #{card.approval}</p>
        <ul className="grid gap-1">{card.passages.map((hit, index) => <li key={index}>
          <p className="break-all">{hit.file} · {c.paragraph} {hit.paragraph} · {c.roles[hit.role]}</p>
          {hit.excerpt && <blockquote>{hit.excerpt}</blockquote>}
        </li>)}</ul>
        {card.more && <p>{c.limited}</p>}
      </li>)}</ul>
      {result.next && <Button type="button" size="sm" variant="text" disabled={busy} onClick={() => void lookup(true)}>{c.next}</Button>}
    </div> : <p role="status">{c[result.state]}</p>)}
  </details>
}
