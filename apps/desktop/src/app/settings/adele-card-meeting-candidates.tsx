import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { MeetingCard, MeetingCandidates } from '../../../electron/adele-card-meeting-times'

const words = {
  ko: {
    read: '공유된 회의 후보 조회', reading: '회의 후보 조회 중…', unavailable: '이 카드의 회의 후보를 확인할 수 없습니다.',
    target_changed: '플릿 대상이 변경되었습니다. 카드를 다시 조회하세요.', none: '이 카드에 공유된 가용성 확인 기록이 없습니다.',
    tenant: '테넌트', asOf: '후보 분류 기준 시각', checked: '참석자 가용성 확인 시각', shared: '카드에 공유한 시각',
    unknown: '확인할 수 없음', required: '주최자를 제외한 필수 참석자 수', duration: '회의 길이(분)',
    elapsed: '기준 시각까지 시작한 후보 수', upcoming: '기준 시각 이후에 시작할 후보 수', shown: '표시한 후보 수',
    unconfirmed: '당시 필수 참석자 모두가 가능한 시간대를 확인하지 못했습니다.', passed: '저장된 후보는 모두 기준 시각까지 시작했습니다.',
    booking: '공유 당시 확인한 가용성입니다. 이 기록에는 외부 일정 생성 또는 초대 발송 영수증이 없습니다.'
  },
  en: {
    read: 'Check shared meeting times', reading: 'Checking meeting times…', unavailable: 'Shared meeting times are unavailable for this card.',
    target_changed: 'The fleet target changed. Look up the card again.', none: 'No availability review has been shared on this card.',
    tenant: 'Tenant', asOf: 'Times classified as of', checked: 'Attendee availability checked', shared: 'Shared on the card',
    unknown: 'Unknown', required: 'Required attendees excluding the organizer', duration: 'Meeting length (minutes)',
    elapsed: 'Candidates already started as of lookup', upcoming: 'Candidates starting after lookup', shown: 'Candidates shown',
    unconfirmed: 'No time was confirmed free for all required attendees at that check.', passed: 'All saved candidates had started by the lookup time.',
    booking: 'Availability reflects the original check. This record contains no receipt for creating a calendar event or sending invitations.'
  }
}

export function AdeleCardMeetingCandidates({ selection, busy, onBusy }: {
  selection: MeetingCard; busy: boolean; onBusy: (busy: boolean) => void
}) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const [result, setResult] = useState<MeetingCandidates | null>(null)
  const [reading, setReading] = useState(false)
  const clock = new Intl.DateTimeFormat(locale, {
    year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short'
  })
  async function read() {
    const query = window.hermesDesktop?.cardMeetingCandidates
    if (!query || busy || reading) { return }
    setReading(true)
    onBusy(true)
    setResult(null)
    try { setResult(await query(selection)) }
    catch { setResult({ state: 'unavailable' }) }
    finally { setReading(false); onBusy(false) }
  }
  return <div className="grid gap-2 text-sm">
    <Button type="button" size="sm" variant="text" disabled={busy || reading} onClick={() => void read()}>
      {reading ? copy.reading : copy.read}
    </Button>
    <div role="status">
      {(result?.state === 'unavailable' || result?.state === 'target_changed') && <p>{copy[result.state]}</p>}
      {(result?.state === 'no_shared_review' || result?.state === 'saved') && <>
        <p>{copy.tenant} · {result.tenant}</p><p>{copy.asOf} · {clock.format(result.asOf)}</p>
        {result.state === 'no_shared_review' ? <p>{copy.none}</p> : <>
          <dl className="grid grid-cols-[auto_1fr] gap-x-3">
            <dt>{copy.checked}</dt><dd>{clock.format(result.checkedAt)}</dd>
            <dt>{copy.shared}</dt><dd>{result.sharedAt === null ? copy.unknown : clock.format(result.sharedAt)}</dd>
            <dt>{copy.required}</dt><dd>{result.participants}</dd>
            <dt>{copy.duration}</dt><dd>{result.durationMinutes}</dd>
            <dt>{copy.elapsed}</dt><dd>{result.elapsed}</dd>
            <dt>{copy.upcoming}</dt><dd>{result.upcomingCount}</dd>
          </dl>
          {result.observed === 'no_confirmed_candidate' ? <p>{copy.unconfirmed}</p> : result.upcomingCount === 0 && <p>{copy.passed}</p>}
          {result.upcomingCount > result.upcoming.length && <p>{copy.shown} · {result.upcoming.length}</p>}
          {result.upcoming.length > 0 && <ul>{result.upcoming.map(slot =>
            <li key={slot.start}>{clock.format(slot.start)} – {clock.format(slot.end)}</li>)}</ul>}
          <p>{copy.booking}</p>
        </>}
      </>}
    </div>
  </div>
}
