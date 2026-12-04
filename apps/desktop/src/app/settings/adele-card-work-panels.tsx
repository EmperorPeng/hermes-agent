import { useId, useState, type ReactNode } from 'react'

import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { AdeleTaskStatus } from '../../../electron/adele-fleet-status'
import { AdeleCardApprovalHistory } from './adele-card-approval-history'
import { AdeleCardMeetingCandidates } from './adele-card-meeting-candidates'
import { AdeleCardProjectRecords } from './adele-card-project-records'
import { AdeleReviewedDocument } from './adele-reviewed-document'

const words = {
  en: { title: 'Card details', approvals: 'Approval history', project: 'Project records', document: 'Reviewed document',
    meeting: 'Meeting candidates', close: (label: string) => `Close ${label.toLowerCase()}` },
  ko: { title: '카드 상세', approvals: '승인 이력', project: '프로젝트 기록', document: '검토 문서',
    meeting: '회의 후보', close: (label: string) => `${label} 닫기` }
}

type Panel = 'approvals' | 'project' | 'document' | 'meeting'

export function AdeleCardWorkPanels({ card, profile, scope, busy, onBusy }: {
  card: Extract<AdeleTaskStatus, { state: 'available' }>
  profile: string
  scope: string
  busy: boolean
  onBusy: (value: boolean) => void
}) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const regionId = useId()
  const bridge = window.hermesDesktop
  const selection = { fleet: card.fleet, board: card.board, task: card.taskId, profile, scope }
  const panels: { id: Panel; content: ReactNode }[] = []
  if (card.approvalHistoryProfile === profile && bridge?.cardApprovalHistory) {
    panels.push({ id: 'approvals', content: <AdeleCardApprovalHistory selection={selection} busy={busy} onBusy={onBusy} /> })
  }
  if (card.recordsProfile === profile && bridge?.cardProjectRecords) {
    panels.push({ id: 'project', content: <AdeleCardProjectRecords selection={selection} busy={busy} onBusy={onBusy} /> })
  }
  if (card.documentProfile === profile && card.approvalEvent && bridge?.reviewedAdeleDocument) {
    panels.push({ id: 'document', content: <AdeleReviewedDocument
      selection={{ fleet: card.fleet, board: card.board, taskId: card.taskId, profile, scope, approval: card.approvalEvent }}
      busy={busy} onBusy={onBusy} /> })
  }
  if (card.meetingProfile === profile && bridge?.cardMeetingCandidates) {
    panels.push({ id: 'meeting', content: <AdeleCardMeetingCandidates selection={selection} busy={busy} onBusy={onBusy} /> })
  }
  const [selected, setSelected] = useState<Panel | null>(() =>
    panels.length === 1 && card.workState !== 'completed' && card.workState !== 'archived' ? panels[0]!.id : null)
  const active = panels.find(panel => panel.id === selected)
  if (!panels.length) { return null }
  return <div className="grid gap-2">
    <fieldset disabled={busy} className="flex flex-wrap gap-2">
      <legend>{copy.title}</legend>
      {panels.map(({ id }) => {
        const expanded = id === active?.id
        return <Button type="button" key={id} size="sm" variant={expanded ? 'textStrong' : 'text'}
          aria-expanded={expanded} aria-controls={expanded ? regionId : undefined}
          onClick={() => setSelected(expanded ? null : id)}>{expanded ? copy.close(copy[id]) : copy[id]}</Button>
      })}
    </fieldset>
    {active && <section id={regionId} aria-label={copy[active.id]}>{active.content}</section>}
  </div>
}
