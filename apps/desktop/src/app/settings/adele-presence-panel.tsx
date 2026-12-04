import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { AdelePresence } from '../../../electron/adele-fleet-status'
import { AdelePresenceCorrection } from './adele-presence-correction'

const words = {
  ko: {
    read: '이 PC의 업무 제안 모드 조회', checking: '업무 제안 모드 조회 중…', scope: '플릿 / 프로필 / 보드 / 테넌트',
    personal: '기본 테넌트', asOf: '조회 시각', next: '다음 변경 예정', expired: '수동 설정 만료',
    source: { operator: '직접 설정', outlook: '저장된 Outlook 일정', default: '기본값' },
    modes: { available: '응답 가능', focus: '집중 중', meeting: '회의 중', away: '부재 중', busy: '다른 업무 중', auto: '자동' },
    unconfigured: '이 PC에 조회할 WSL 플릿을 설정하세요.', invalid_target: 'WSL 플릿 대상 설정을 확인하세요.',
    gateway_unconfirmed: 'Gateway 응답을 확인할 수 없습니다.',
    presence_unavailable: '이 프로필의 업무 제안 모드를 조회할 수 없습니다. Gateway의 개인 조회 범위를 확인하세요.',
    guide: '업무 제안 모드 직접 변경 방법', cli: '이 플릿의 WSL 운영자 터미널에서 다음 명령으로 집중 모드를 설정할 수 있습니다.',
    expiry: '회의 중에는 meeting, 부재 중에는 away, 응답 가능할 때는 available을 입력하세요. 종료 시각은 --until에 UTC 오프셋과 함께 지정할 수 있습니다. auto는 저장된 일정 또는 기본값을 다시 적용합니다.'
  },
  en: {
    read: 'Check work suggestion mode on this PC', checking: 'Checking work suggestion mode…', scope: 'Fleet / profile / board / tenant',
    personal: 'Default tenant', asOf: 'Checked at', next: 'Next expected change', expired: 'Manual setting expired',
    source: { operator: 'Set manually', outlook: 'Saved Outlook availability', default: 'Default' },
    modes: { available: 'Available', focus: 'Focusing', meeting: 'In a meeting', away: 'Away', busy: 'Busy', auto: 'Automatic' },
    unconfigured: 'Configure the WSL fleet on this PC.', invalid_target: 'Check the WSL fleet target configuration.',
    gateway_unconfirmed: 'Could not verify the Gateway response.',
    presence_unavailable: 'Personal mode is unavailable for this profile. Check the personal scope configured on the Gateway.',
    guide: 'How to change this mode', cli: 'To set focus mode, run this command in the WSL operator terminal for this fleet.',
    expiry: 'Replace focus with meeting, away or available as needed. Use --until with a UTC offset for an end time. Use auto to follow saved availability or the default.'
  }
}

function shellArgument(value: string) {
  return "'" + value.replaceAll("'", "'\\''") + "'"
}

export function AdelePresencePanel({ profile }: { profile: string }) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const read = window.hermesDesktop?.readAdelePresence
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<AdelePresence | null>(null)
  if (!read) { return null }
  async function check() {
    if (!read || busy) { return }
    setBusy(true)
    setResult(null)
    try { setResult(await read(profile)) }
    catch { setResult({ state: 'unconfirmed', code: 'gateway_unconfirmed' }) }
    finally { setBusy(false) }
  }
  const date = (seconds: number) => new Date(seconds * 1000).toLocaleString(locale)
  return <section className="grid gap-2 border-t pt-2 text-sm">
    <Button className="justify-self-start" type="button" size="sm" variant="text" disabled={busy} onClick={() => void check()}>
      {busy ? copy.checking : copy.read}
    </Button>
    <div role="status">
      {result?.state === 'unconfigured' && copy.unconfigured}
      {result?.state === 'unconfirmed' && copy[result.code]}
      {result?.state === 'available' && <>
        <p>{copy.modes[result.mode]} · {copy.source[result.source]} · {copy.asOf} {date(result.asOf)}</p>
        <p>{copy.scope} · {result.fleet} / {result.profile} / {result.board} / {result.tenant || copy.personal}</p>
        {result.nextChange !== null && <p>{copy.next} · {date(result.nextChange)}</p>}
        {result.configuredUntil !== null && result.configuredUntil <= result.asOf &&
          <p>{copy.expired} · {copy.modes[result.configured]} · {date(result.configuredUntil)}</p>}
      </>}
    </div>
    {result?.state === 'available' && result.correctionRevision && window.hermesDesktop?.submitAdelePresence &&
      <AdelePresenceCorrection snapshot={result} revision={result.correctionRevision} />}
    {result?.state === 'available' && <details>
      <summary>{copy.guide}</summary>
      <p>{copy.cli}</p>
      <code className="break-all">{`hermes --profile=${shellArgument(result.profile)} kanban --board=${shellArgument(result.board)} work-presence focus --tenant=${shellArgument(result.tenant)}`}</code>
      <p>{copy.expiry}</p>
    </details>}
  </section>
}
