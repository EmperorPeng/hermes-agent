import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { ApprovalCard, ApprovalHistory } from '../../../electron/adele-card-approval-history'

const words = {
  ko: {
    title: '이 업무의 승인 기록', read: '승인 내역 조회', next: '이전 기록 조회', checked: '조회 시각', tenant: '테넌트',
    empty: '이 카드에 연결된 승인 기록이 원장 색인에 없습니다.', coverage: '카드 실행과 연결된 터미널·플러그인 승인과 메모리·스킬 제안을 표시합니다.',
    unavailable: '이 카드의 승인 범위 또는 원장을 확인할 수 없습니다.', target_changed: 'Windows 플릿 대상이 바뀌었습니다. 카드를 다시 조회하세요.',
    plugin: '플러그인 호출', terminal: '터미널 호출', memory: '메모리 변경 제안', skills: '스킬 변경 제안',
    pending: '검토 대기', approved: '승인됨', expired: '승인 기한 만료', denied: '거절됨', cancelled: '취소됨', refused: '처리 거부됨',
    dispatching: '호출 시작 · 반환 미확인', used: '승인 사용·도구 반환 기록됨',
    staging: '제안 생성 중', awaiting_decision: '승인 결정 대기', applying: '적용 시작 · 결과 미확인', applied: '적용됨',
    updated: '승인 상태 갱신', expires: '승인 기한', id: '승인 ID', proposal: '제안 ID', receipt: '호출 영수증',
    creation: '제안 생성 호출 영수증', missing: '연결된 영수증 없음', returned: '반환 또는 사후 확인 기록됨', outcome_unknown: '호출 결과 미확인',
    operator: '운영자가 확인한 호출 결과', creationEffect: '운영자가 확인한 제안 생성 호출 결과',
    no_effect: '대상 변경 없음', noEffectReview: '대상에 미친 효과에 대한 운영자 확인 기록 없음'
  },
  en: {
    title: 'Approval history for this card', read: 'Look up approvals', next: 'Older records', checked: 'Checked', tenant: 'Tenant',
    empty: 'The journal has no indexed approvals linked to this card.', coverage: 'Shows terminal and plugin approvals and staged memory and skill proposals linked to card runs.',
    unavailable: 'Could not verify the approval scope or journal for this card.', target_changed: 'The Windows fleet target changed. Look up the card again.',
    plugin: 'Plugin call', terminal: 'Terminal call', memory: 'Memory change proposal', skills: 'Skill change proposal',
    pending: 'Pending review', approved: 'Approved', expired: 'Approval expired', denied: 'Denied', cancelled: 'Cancelled', refused: 'Refused',
    dispatching: 'Dispatch started · return unconfirmed', used: 'Approval used · tool return recorded',
    staging: 'Staging proposal', awaiting_decision: 'Awaiting approval decision', applying: 'Application started · result unconfirmed', applied: 'Applied',
    updated: 'Approval state updated', expires: 'Approval expiry', id: 'Approval ID', proposal: 'Proposal ID', receipt: 'Dispatch receipt',
    creation: 'Proposal creation dispatch receipt', missing: 'No linked receipt', returned: 'Return or reconciliation recorded', outcome_unknown: 'Dispatch outcome unknown',
    operator: 'Operator-reviewed dispatch effect', creationEffect: 'Operator-reviewed proposal creation effect',
    no_effect: 'No effect', noEffectReview: 'No operator confirmation of the effect on the target'
  }
}

export function AdeleCardApprovalHistory({ selection, busy, onBusy }: {
  selection: ApprovalCard; busy: boolean; onBusy: (busy: boolean) => void
}) {
  const { locale } = useI18n()
  const c = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [page, setPage] = useState<ApprovalHistory | null>(null)
  async function read(cursor = 'start') {
    const query = window.hermesDesktop?.cardApprovalHistory
    if (!query || busy) { return }
    onBusy(true)
    setPage(null)
    try { setPage(await query(selection, cursor)) }
    catch { setPage({ state: 'unavailable' }) }
    finally { onBusy(false) }
  }
  const time = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  return <fieldset className="grid gap-2 text-sm" disabled={busy}>
    <legend>{c.title}</legend>
    <Button type="button" variant="text" size="sm" onClick={() => void read()}>{c.read}</Button>
    {page && (page.state !== 'available' ? <p role="status">{c[page.state]}</p> : <>
      <p role="status">{c.tenant} · {page.tenant} · {c.checked} · {time(page.checked)}</p>
      <p>{c.coverage}</p>
      {!page.entries.length && <p>{c.empty}</p>}
      <ul className="grid gap-2">{page.entries.map(entry => <li key={entry.id}>
        <p>{c[entry.lane]} · {c[entry.status]}</p>
        <p>{c.updated} · {time(entry.updated)}{entry.expires !== null && <> · {c.expires} · {time(entry.expires)}</>}</p>
        <p className="break-all">{c.id} · <code>{entry.id}</code></p>
        {entry.proposal && <p className="break-all">{c.proposal} · <code>{entry.proposal}</code></p>}
        <p className="break-all">{entry.proposal ? c.creation : c.receipt} · {entry.dispatch && entry.receipt
          ? <>{c[entry.dispatch]} · <code>{entry.receipt}</code></> : c.missing}</p>
        {entry.receipt && <p>{entry.effect ? <>{entry.proposal ? c.creationEffect : c.operator} · {c[entry.effect]}</> : c.noEffectReview}</p>}
      </li>)}</ul>
      {page.next && <Button type="button" size="sm" variant="text" onClick={() => void read(page.next!)}>{c.next}</Button>}
    </>)}
  </fieldset>
}
