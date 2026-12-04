import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { MeasurementDays, MeasurementResult } from '../../../electron/adele-work-measurements'

const words = {
  ko: {
    title: '내 업무 기간·병목', week: '최근 7일', month: '최근 30일', loading: '조회 중…', personal: '기본 테넌트',
    unavailable: '선택한 기간의 측정값을 확인할 수 없습니다. Gateway와 개인 측정 조회 범위를 확인하세요.',
    completed: '기간 내 완료 카드', elapsed: '생성부터 완료까지 실제 경과 시간의 중앙값', estimate: '계획 시 예상 소요 시간의 중앙값',
    sample: '표본', none: '자료 없음', repeated: '같은 제목으로 반복 완료된 업무 후보', shown: '표시',
    latest: '최근 완료 카드', blocks: '기간 내 차단 이벤트', noBlocks: '기록된 차단 이벤트 없음',
    noRepeats: '두 번 이상 완료된 같은 제목 없음', events: '이벤트', cards: '카드', loops: '반복 차단 감지',
    causes: { dependency: '선행 작업 대기', needs_input: '입력 대기', capability: '기능 제약', transient: '일시적 문제', unspecified: '원인 미지정' }
  },
  en: {
    title: 'My work duration and bottlenecks', week: 'Last 7 days', month: 'Last 30 days', loading: 'Checking…', personal: 'Default tenant',
    unavailable: 'Measurements are unavailable for this period. Check the Gateway and personal measurement scope.',
    completed: 'Cards completed in this period', elapsed: 'Median elapsed time from creation to completion', estimate: 'Median planning estimate',
    sample: 'sample size', none: 'No data', repeated: 'Repeated work candidates grouped by matching titles', shown: 'shown',
    latest: 'Latest completed card', blocks: 'Block events in this period', noBlocks: 'No block events recorded',
    noRepeats: 'No title repeated across completed cards', events: 'events', cards: 'cards', loops: 'block loops detected',
    causes: { dependency: 'Dependency', needs_input: 'Needs input', capability: 'Capability', transient: 'Transient', unspecified: 'Unspecified' }
  }
}

export function AdeleWorkMeasurements({ profile }: { profile: string }) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [busy, setBusy] = useState<MeasurementDays | null>(null)
  const [result, setResult] = useState<MeasurementResult | null>(null)
  async function read(days: MeasurementDays) {
    const query = window.hermesDesktop?.workMeasurements
    if (!query || busy !== null) { return }
    setBusy(days); setResult(null)
    try { setResult(await query(profile, days)) }
    catch { setResult({ state: 'unavailable' }) }
    finally { setBusy(null) }
  }
  function timing(sample: { samples: number; median: number | null }, input: 'second' | 'minute') {
    let value = copy.none
    if (sample.median !== null) {
      const seconds = input === 'minute' ? sample.median * 60 : sample.median
      const [unit, divisor] = seconds >= 86400 ? ['day', 86400] as const : seconds >= 3600 ? ['hour', 3600] as const :
        seconds >= 60 ? ['minute', 60] as const : ['second', 1] as const
      value = new Intl.NumberFormat(locale, { style: 'unit', unit, maximumFractionDigits: 2 }).format(seconds / divisor)
    }
    return `${value} (${copy.sample} ${sample.samples})`
  }
  const date = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  return <fieldset className="grid gap-2 border-t pt-2 text-sm">
    <legend>{copy.title}</legend>
    <div className="flex flex-wrap gap-2">{([7, 30] as const).map(days =>
      <Button key={days} type="button" size="sm" variant="text" disabled={busy !== null}
        aria-pressed={result?.state === 'available' && result.days === days} onClick={() => void read(days)}>
        {days === 7 ? copy.week : copy.month}{busy === days && ' · ' + copy.loading}
      </Button>)}</div>
    {result?.state === 'unavailable' && <p role="status">{copy.unavailable}</p>}
    {result?.state === 'available' && <>
      <div role="status">
        <p>{result.fleet} / {result.profile} / {result.board} / {result.tenant || copy.personal}</p>
        <p>{date(result.since)} – {date(result.asOf)}</p>
        <p>{copy.completed} · {result.completed}</p>
        <p>{copy.elapsed} · {timing(result.elapsed, 'second')}</p>
        <p>{copy.estimate} · {timing(result.estimate, 'minute')}</p>
      </div>
      <details>
        <summary>{copy.repeated} · {result.repeatedCount}</summary>
        {result.repeated.length === 0 && <p>{copy.noRepeats}</p>}
        {result.repeatedCount > result.repeated.length && <p>{result.repeated.length} / {result.repeatedCount} {copy.shown}</p>}
        <ul className="grid gap-2">{result.repeated.map(row => <li key={row.latest}>
          <p>{row.title} · {copy.cards} {row.cards} · {copy.latest} <code>{row.latest}</code></p>
          <p>{copy.elapsed} · {timing(row.elapsed, 'second')}</p>
          <p>{copy.estimate} · {timing(row.estimate, 'minute')}</p>
        </li>)}</ul>
      </details>
      <details>
        <summary>{copy.blocks} · {result.blocks.reduce((total, row) => total + row.events, 0)}</summary>
        {result.blocks.length === 0 && <p>{copy.noBlocks}</p>}
        <ul>{result.blocks.map(row => <li key={row.cause}>{copy.causes[row.cause]} · {copy.events} {row.events} · {copy.cards} {row.cards} · {copy.loops} {row.loops}</li>)}</ul>
      </details>
    </>}
  </fieldset>
}
