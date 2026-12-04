import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { FleetStopResult } from '../../../electron/adele-emergency-stop'
import { AdeleFleetStatusRow, AdeleStopReceiptRow } from './adele-fleet-status-row'
import { AdeleFleetRecovery } from './adele-fleet-recovery'
import { ListRow } from './primitives'

const words = {
  ko: {
    title: '플릿 전체 긴급 중지', choose: '서명된 중지 요청 선택…', busy: '요청 확인 중…',
    help: '운영자가 서명한 JSON을 선택한 뒤 Windows 확인 창에서 플릿과 요청 ID를 확인하세요.',
    canceled: '제출을 취소했습니다.', invalid_target: '로컬 WSL 플릿 설정을 확인하세요.', target_changed: '선택 중에 플릿 대상이 바뀌었습니다. 대상을 확인하고 다시 선택하세요.',
    invalid_file: '선택한 요청의 형식·서명·대상을 확인하세요.', denied: '이 서명 키에는 해당 플릿의 긴급 중지 권한이 없습니다.',
    conflict: '같은 요청 ID로 다른 내용이 기록되어 있습니다.', unconfirmed: '접수 여부를 확인할 수 없습니다. 원래 서명 파일로 긴급 중지 접수 기록을 조회하세요.',
    setup: '로컬 WSL 대상 설정 파일', accepted: '긴급 중지가 원장에 접수되었습니다.', replayed: '이미 접수한 요청의 원래 영수증입니다.',
    generation: '중지 세대', recorded: '잠금 기록 시각', status: '현재 잠금과 남은 작업은 플릿 상태에서 조회하세요.'
  },
  en: {
    title: 'Fleet-wide emergency stop', choose: 'Choose signed stop request…', busy: 'Checking request…',
    help: 'Select the operator-signed JSON, then confirm the fleet and request ID in the Windows dialog.',
    canceled: 'Submission canceled.', invalid_target: 'Check the local WSL fleet configuration.', target_changed: 'The fleet target changed during selection. Verify it and select the request again.',
    invalid_file: 'Check the request format, signature and fleet.', denied: 'This signing key cannot stop the selected fleet.',
    conflict: 'A different transaction is recorded under this request ID.', unconfirmed: 'Receipt unconfirmed. Look up the emergency stop receipt with the original signed file.',
    setup: 'Local WSL target configuration', accepted: 'The fleet stop was recorded.', replayed: 'This receipt is from the original submission of this request.',
    generation: 'Stop generation', recorded: 'Latch recorded', status: 'Check fleet status for the current latch and remaining work.'
  }
}

export function AdeleFleetControls() {
  const { locale } = useI18n()
  const language = locale.startsWith('ko') ? 'ko' : 'en'
  const c = words[language]
  const submit = window.hermesDesktop?.submitAdeleEmergencyStop
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<FleetStopResult | null>(null)
  const [observation, setObservation] = useState(0)
  async function choose() {
    if (!submit || busy) { return }
    setBusy(true)
    setResult(null)
    try {
      const reply = await submit(language)
      setResult(reply)
      if (reply.state === 'accepted' || reply.state === 'unconfirmed') { setObservation(previous => previous + 1) }
    } catch {
      setResult({ state: 'unconfirmed' })
      setObservation(previous => previous + 1)
    } finally { setBusy(false) }
  }
  return <>
    {submit && <ListRow title={c.title} description={c.help}
      action={<Button type="button" size="sm" variant="textStrong" disabled={busy} onClick={() => void choose()}>{busy ? c.busy : c.choose}</Button>}
      below={result && <div role="status" className="break-words">{result.state === 'accepted' ? <>
        <p>{result.replayed ? c.replayed : c.accepted}</p><p>{result.fleet} · {result.request} · {c.generation} {result.generation}</p>
        <p>{c.recorded} · {new Date(result.recorded).toLocaleString(locale)}</p><p>{c.status}</p>
      </> : result.state === 'unconfigured' ? <p>{c.setup} · {result.configPath}</p> : <p>{c[result.state]}</p>}</div>} />}
    <AdeleFleetStatusRow key={observation} />
    <AdeleStopReceiptRow />
    <AdeleFleetRecovery busy={busy} onBusy={setBusy} invalidate={() => setObservation(previous => previous + 1)} />
  </>
}
