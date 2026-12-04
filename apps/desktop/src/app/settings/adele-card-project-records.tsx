import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { ProjectCardScope, ProjectPage, RecordMode } from '../../../electron/adele-card-project-records'

const words = {
  ko: {
    title: '이 업무의 프로젝트 결정·요구사항', current: '현재 유효한 항목 조회', history: '대체 이력 조회', next: '다음 항목',
    customer: '고객', project: '프로젝트', tenant: '테넌트', empty: '이 카드에 연결된 결정·요구사항이 없습니다.',
    decision: '결정', requirement: '요구사항', issue: '이슈', direct: '카드에 직접 연결', successor: '대체 관계로 연결',
    'pr-evidence': '기록된 PR 근거 조회', prEmpty: '이 카드에 연결된 PR 근거가 없습니다.',
    prUnavailable: '저장된 PR 식별 정보를 확인할 수 없습니다.', pinned: '검토 당시 상태',
    prHead: 'PR 커밋', checkout: '작업 폴더 커밋', same: '두 커밋 일치', different: '두 커밋 다름',
    effective: '현재 유효', replaced: '대체됨', prior: '이 항목이 대체한 기록', newer: '이 항목을 대체한 기록',
    unavailable: '이 카드의 프로젝트 범위 또는 기록을 확인할 수 없습니다.', target_changed: 'Windows 플릿 대상이 바뀌었습니다. 카드를 다시 조회하세요.'
  },
  en: {
    title: 'Project decisions and requirements for this work', current: 'Look up current entries', history: 'View replacement history', next: 'Next entries',
    customer: 'Customer', project: 'Project', tenant: 'Tenant', empty: 'No linked decisions or requirements in this view.',
    decision: 'Decision', requirement: 'Requirement', issue: 'Issue', direct: 'Directly linked to card', successor: 'Linked through replacement',
    'pr-evidence': 'View pinned PR evidence', prEmpty: 'No pinned PR evidence is linked to this card.',
    prUnavailable: 'The saved PR identifiers are unavailable.', pinned: 'State at review',
    prHead: 'PR commit', checkout: 'Checkout commit', same: 'Commits match', different: 'Commits differ',
    effective: 'Current', replaced: 'Superseded', prior: 'Replaces', newer: 'Replaced by',
    unavailable: 'Could not verify this card’s project scope or records.', target_changed: 'The Windows fleet target changed. Look up the card again.'
  }
}

export function AdeleCardProjectRecords({ selection, busy, onBusy }: {
  selection: ProjectCardScope; busy: boolean; onBusy: (busy: boolean) => void
}) {
  const { locale } = useI18n()
  const c = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [page, setPage] = useState<ProjectPage | null>(null)
  async function read(mode: RecordMode, after = 'start') {
    const bridge = window.hermesDesktop?.cardProjectRecords
    if (busy || !bridge) { return }
    onBusy(true); setPage(null)
    try { setPage(await bridge(selection, mode, after)) }
    catch { setPage({ state: 'unavailable' }) }
    finally { onBusy(false) }
  }
  return <fieldset disabled={busy} className="grid gap-2">
    <legend>{c.title}</legend>
    <div className="flex flex-wrap gap-2">
      {(['current', 'history'] as const).map(mode =>
        <Button key={mode} type="button" size="sm" variant="text" aria-pressed={page?.state === 'available' && page.mode === mode}
          onClick={() => void read(mode)}>{c[mode]}</Button>)}
      {page?.state === 'available' && page.canReadPr &&
        <Button type="button" size="sm" variant="text" aria-pressed={page.mode === 'pr-evidence'}
          onClick={() => void read('pr-evidence')}>{c['pr-evidence']}</Button>}
    </div>
    {page && (page.state === 'available' ? <>
      <p role="status">{c.customer} {page.customer} · {c.project} {page.project} · {c.tenant} {page.tenant}</p>
      {!page.entries.length && <p>{page.mode === 'pr-evidence' ? c.prEmpty : c.empty}</p>}
      <ul className="grid gap-2">{page.entries.map(row => <li key={row.id}>
        <p>{c[row.kind]} <code>{row.key}</code> · {row.successor === null ? c.effective : c.replaced} · {c[row.relation]}</p>
        {row.summary && <p>{row.summary}</p>}
        {page.mode === 'pr-evidence' && (row.pr ? <>
          <p><code>{row.pr.repository}#{row.pr.number}</code> · {c.pinned} {row.pr.state}</p>
          <p>{c.prHead} <code className="break-all">{row.pr.pr_head}</code></p>
          <p>{c.checkout} <code className="break-all">{row.pr.checkout_head}</code></p>
          <p>{row.pr.pr_head === row.pr.checkout_head ? c.same : c.different}</p>
        </> : <p>{c.prUnavailable}</p>)}
        {row.prior && <p>{c.prior} · <code>{row.prior}</code></p>}
        {row.successor && <p>{c.newer} · <code>{row.successor}</code></p>}
      </li>)}</ul>
      {page.next && <Button type="button" size="sm" variant="text" onClick={() => void read(page.mode, page.next!)}>{c.next}</Button>}
    </> : <p role="status">{c[page.state]}</p>)}
  </fieldset>
}
