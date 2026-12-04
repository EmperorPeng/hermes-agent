import { useEffect, useRef, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { useI18n } from '@/i18n'
import { browserBootstrap, endpointUrl } from '@/lib/browser-transport'

import { offlineRequestScope, verifyOfflineIdentity } from './offline-request-slot'

const copy = {
  ko: { title: '개인 업무 브리핑', help: '이 대화에 허용된 개인 업무를 조회합니다.', ordinary: '일반 업무',
    explain: '기한 위험 확인', checked: '현재 확인 시각', original: '브리핑 표시 당시', current: '현재 사유',
    noReason: '해당 사유 없음', noDue: '마감 미지정', effort: '예상 소요시간', mins: '분', remaining: '마감까지 남은 시간',
    late: '마감 경과 시간', stale: '기존 카드 선택을 확인할 수 없습니다. 브리핑을 다시 조회하세요.',
    attention: '긴급·승인 대기', unavailable: '이 계정과 대화에서 업무 브리핑을 열 수 없습니다.',
    error: '업무 브리핑을 조회할 수 없습니다. 연결을 확인한 뒤 다시 시도하세요.', observed: '조회 시각',
    showing: '표시', due: '마감', overdue: '마감 지남', insufficient_time: '예상 소요시간 부족',
    due_soon: '24시간 내 마감', awaiting_approval: '승인 대기', urgent: '긴급' },
  en: { title: 'Personal work briefing', help: 'Look up the personal work permitted for this chat.', ordinary: 'Ordinary work',
    explain: 'Check deadline risk', checked: 'Checked at', original: 'When listed', current: 'Current reasons',
    noReason: 'No matching reason', noDue: 'No deadline set', effort: 'Estimated effort', mins: 'min', remaining: 'Time to deadline',
    late: 'Time overdue', stale: 'This selection is no longer available. Refresh the briefing to select a card.',
    attention: 'Urgent or awaiting approval', unavailable: 'The briefing is unavailable for this account and chat.',
    error: 'Could not read the briefing. Check the connection and try again.', observed: 'As of',
    showing: 'Showing', due: 'Due', overdue: 'Overdue', insufficient_time: 'Insufficient time',
    due_soon: 'Due within 24 hours', awaiting_approval: 'Awaiting approval', urgent: 'Urgent' }
}
type View = 'ordinary' | 'attention'
type Reason = 'urgent' | 'overdue' | 'insufficient_time' | 'due_soon' | 'awaiting_approval'
interface Brief {
  view: View; as_of: string; profile: string; session_id: string; board: string; tenant: string; total: number
  items: { id: string; due_at: string | null; reasons: Reason[]; selection?: string }[]
}
interface Explanation {
  view: View; profile: string; session_id: string; board: string; tenant: string; task_id: string
  observed_at: string; checked_at: number; due_at: string | null; seconds_to_deadline: number | null
  estimate_minutes: number | null; reasons: Reason[]
}

export default function MobileWorkBrief({ profile, sessionId, onClose }: {
  profile: string; sessionId: string; onClose: () => void
}) {
  const { t, locale } = useI18n()
  const c = copy[locale.startsWith('ko') ? 'ko' : 'en']
  const [brief, setBrief] = useState<Brief | null>(null)
  const [detail, setDetail] = useState<Explanation | null>(null)
  const [notice, setNotice] = useState<'unavailable' | 'error' | 'stale' | null>(null)
  const [loading, setLoading] = useState(false)
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => active.current?.abort(), [])

  async function read(view: View, item?: Brief['items'][number]) {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    if (!item) setBrief(null)
    setDetail(null)
    setNotice(null)
    setLoading(true)
    try {
      const host = browserBootstrap()
      const scope = offlineRequestScope(sessionId)
      if (!host?.authRequired || !scope || scope.profile !== profile || !await verifyOfflineIdentity(scope.grant)) {
        if (!controller.signal.aborted) {
          setBrief(null)
          setNotice('unavailable')
        }
        return
      }
      const url = endpointUrl('/api/webapp/personal-work-brief', host.basePath, profile)
      url.searchParams.set('session_id', sessionId)
      url.searchParams.set('view', view)
      const headers = new Headers()
      if (item) {
        if (!brief || !item.selection) throw new Error('Missing briefing selection')
        url.searchParams.set('task_id', item.id)
        url.searchParams.set('observed_at', brief.as_of)
        headers.set('X-Hermes-Briefing-Selection', item.selection)
      }
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers, signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15_000)]) })
      if (!response.ok) {
        if (!controller.signal.aborted) {
          if ([401, 403, 404].includes(response.status)) {
            setBrief(null)
            setNotice('unavailable')
          } else setNotice(response.status === 409 && item ? 'stale' : 'error')
        }
        return
      }
      const result: Brief | Explanation = await response.json()
      if (controller.signal.aborted) return
      if (result.view !== view || result.session_id !== sessionId || result.profile !== profile ||
          offlineRequestScope(sessionId)?.grant !== scope.grant) {
        setBrief(null)
        setNotice('unavailable')
        return
      }
      if (item) {
        if (!brief || !('task_id' in result) || result.task_id !== item.id || result.observed_at !== brief.as_of ||
            result.board !== brief.board || result.tenant !== brief.tenant) throw new Error('Card selection changed')
        setDetail(result)
      } else if ('items' in result) setBrief(result)
    } catch {
      if (!controller.signal.aborted) setNotice('error')
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="max-h-[85dvh] overflow-y-auto">
      <DialogHeader><DialogTitle>{c.title}</DialogTitle><DialogDescription>{c.help}</DialogDescription></DialogHeader>
      <div className="flex flex-wrap gap-2">{(['ordinary', 'attention'] as const).map(view =>
        <Button key={view} variant="secondary" size="sm" onClick={() => void read(view)}>{c[view]}</Button>)}</div>
      {loading && <p role="status">{t.common.loading}</p>}
      {notice && <p role="status">{c[notice]}</p>}
      {brief && <>
        <p role="status">{c[brief.view]} · {brief.profile} / {brief.board} / {brief.tenant}<br />
          {c.observed} {new Date(brief.as_of).toLocaleString(locale)} · {c.showing} {brief.items.length} / {brief.total}</p>
        <ul className="space-y-2">{brief.items.map(item => <li key={item.id} className="break-words rounded border p-2">
          <strong>{item.id}</strong>
          {item.due_at && <div>{c.due} {new Date(item.due_at).toLocaleString(locale)}</div>}
          <div>{c.original} · {item.reasons.map(reason => c[reason]).join(' · ') || c.noReason}</div>
          {item.selection && <Button type="button" size="sm" variant="text" aria-label={`${c.explain} · ${item.id}`}
            onClick={() => void read(brief.view, item)}>{c.explain}</Button>}
          {detail?.task_id === item.id && <div role="status" className="space-y-1 border-t pt-2">
            <p>{c.checked} · {new Date(detail.checked_at * 1000).toLocaleString(locale)}</p>
            <p>{c.current} · {detail.reasons.map(reason => c[reason]).join(' · ') || c.noReason}</p>
            {detail.due_at ? <p>{c.due} · {new Date(detail.due_at).toLocaleString(locale)}</p> : <p>{c.noDue}</p>}
            {detail.seconds_to_deadline !== null && <p>{detail.seconds_to_deadline < 0 ? c.late : c.remaining} · {
              Math.ceil(Math.abs(detail.seconds_to_deadline) / 60)} {c.mins}</p>}
            {detail.estimate_minutes !== null && <p>{c.effort} · {detail.estimate_minutes} {c.mins}</p>}
          </div>}
        </li>)}</ul>
      </>}
    </DialogContent>
  </Dialog>
}
