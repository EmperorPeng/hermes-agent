import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { AdeleRun, AdeleRunHistory as HistoryPage } from '../../../electron/adele-fleet-status'
import { AdeleRunCancel } from './adele-run-cancel'

const words = {
  en: { history: 'Browse earlier runs', earlier: 'Earlier', later: 'Later', back: 'Back to latest run',
    failed: 'Could not confirm this history page.', empty: 'No earlier runs on this page.', absent: 'Card no longer found.', changed: 'The Windows target changed. Look up the card again.',
    choose: 'Select a run', started: 'Started', ended: 'Ended', heartbeat: 'Last heartbeat' },
  ko: { history: '과거 실행 조회', earlier: '이전 실행', later: '최근 실행', back: '최근 실행으로 돌아가기',
    failed: '이 페이지의 실행 기록을 확인하지 못했습니다.', empty: '이 페이지에 이전 실행이 없습니다.', absent: '카드를 찾을 수 없습니다.', changed: 'Windows 대상이 변경됐습니다. 카드를 다시 조회하세요.',
    choose: '실행 선택', started: '시작', ended: '종료', heartbeat: '마지막 활동 보고' }
}

interface Props {
  fleet: string; scope: string; board: string; taskId: string; latest: AdeleRun; count: number
  operatorControls: boolean
  busy: boolean; onBusy: (value: boolean) => void; stateLabel: (state: AdeleRun['workState']) => string
}

export function AdeleRunHistory({ fleet, scope, board, taskId, latest, count, busy, onBusy, stateLabel, operatorControls }: Props) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const read = window.hermesDesktop?.readAdeleRunHistory
  const [page, setPage] = useState<Extract<HistoryPage, { state: 'available' }> | null>(null)
  const [cursors, setCursors] = useState<string[]>([])
  const [selected, setSelected] = useState<AdeleRun | null>(null)
  const [error, setError] = useState<'absent' | 'failed' | 'changed' | null>(null)
  const stamp = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  async function load(next: string[]) {
    if (!read || busy) { return }
    onBusy(true)
    setError(null)
    try {
      const result = await read(fleet, board, taskId, next[next.length - 1], scope)
      if (result.state !== 'available') {
        if (result.state === 'not_found' || result.state === 'target_changed') {
          setPage(null)
          setSelected(null)
          setCursors([])
          setError(result.state === 'not_found' ? 'absent' : 'changed')
        } else { setError('failed') }
        return
      }
      setPage(result)
      setCursors(next)
      setSelected(null)
    } catch { setError('failed') }
    finally { onBusy(false) }
  }
  if (error === 'absent' || error === 'changed') { return <p role="status">{copy[error]}</p> }
  const entries = page?.runs.filter(run => run.id < latest.id) || []
  const target = page ? selected : latest
  return <div className="grid gap-2">
    {read && count > 1 && !page && <Button type="button" size="sm" variant="text" disabled={busy}
      onClick={() => void load(['start'])}>{copy.history}</Button>}
    {page && <fieldset disabled={busy} className="grid gap-2">
      <legend>{copy.choose}</legend>
      {entries.length ? <ul>{entries.map(item => <li key={item.id}>
        <Button type="button" size="sm" variant={selected?.id === item.id ? 'textStrong' : 'text'}
          aria-pressed={selected?.id === item.id} onClick={() => setSelected(item)}>
          #{item.id} · {stateLabel(item.workState)} · {stamp(item.startedAt)}
        </Button>
      </li>)}</ul> : <p>{copy.empty}</p>}
      <div className="flex flex-wrap gap-2">
        {cursors.length > 1 && <Button type="button" size="sm" variant="text"
          onClick={() => void load(cursors.slice(0, -1))}>{copy.later}</Button>}
        {page.next && <Button type="button" size="sm" variant="text"
          onClick={() => { if (page.next) { void load([...cursors, page.next]) } }}>{copy.earlier}</Button>}
        <Button type="button" size="sm" variant="text" onClick={() => {
          setPage(null); setSelected(null); setCursors([]); setError(null)
        }}>{copy.back}</Button>
      </div>
    </fieldset>}
    {error && <p role="status">{copy[error]}</p>}
    {selected && <dl className="grid grid-cols-[auto_1fr] gap-x-3">
      <dt>#{selected.id}</dt><dd>{stateLabel(selected.workState)}</dd>
      <dt>{copy.started}</dt><dd>{stamp(selected.startedAt)}</dd>
      {selected.endedAt !== null && <><dt>{copy.ended}</dt><dd>{stamp(selected.endedAt)}</dd></>}
      {selected.lastHeartbeatAt !== null && <><dt>{copy.heartbeat}</dt><dd>{stamp(selected.lastHeartbeatAt)}</dd></>}
    </dl>}
    {operatorControls && target && <AdeleRunCancel key={target.id} fleet={fleet} scope={scope} board={board} taskId={taskId} runId={target.id}
      active={!page && latest.current && latest.workState === 'in_progress' && latest.endedAt === null}
      busy={busy} onBusy={onBusy} />}
  </div>
}
