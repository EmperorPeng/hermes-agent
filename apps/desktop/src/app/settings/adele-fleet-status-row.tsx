import { useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { AdeleFleetStatus, AdeleStopReceipt } from '../../../electron/adele-fleet-status'
import { ListRow } from './primitives'

const copy = {
  en: {
    title: 'Adele fleet status in local WSL', read: 'Check status', loading: 'Checking…',
    setup: 'Configure the WSL target in', invalid_target: 'The configured WSL target is invalid.',
    gateway_unconfirmed: 'The Gateway status could not be confirmed.',
    latched: 'Stop engaged', released: 'Stop released', unprovisioned: 'No stop recorded',
    work_remaining: 'Work still observed', no_work_observed: 'No work observed',
    unconfirmed: 'Remaining work unconfirmed', generation: 'Generation', checked: 'Checked',
    receiptTitle: 'Emergency stop receipt', selectStop: 'Select signed request', recorded: 'Recorded',
    invalid_stop_file: 'Select the original signed stop JSON for the configured fleet.',
    stop_not_observed: 'No matching stop is recorded for that key and request.',
    stop_receipt_mismatch: 'The recorded transaction differs from the selected request.',
    review_key_unavailable: 'The configured operator key is unavailable.'
  },
  ko: {
    title: '로컬 WSL 아델 플릿 상태', read: '상태 조회', loading: '조회 중…',
    setup: 'WSL 대상 설정 파일', invalid_target: 'WSL 대상 설정을 확인해 주세요.',
    gateway_unconfirmed: 'Gateway 상태를 확인할 수 없습니다.',
    latched: '중지 잠금 설정됨', released: '중지 잠금 해제됨', unprovisioned: '기록된 중지 없음',
    work_remaining: '남은 작업 관측됨', no_work_observed: '관측된 작업 없음',
    unconfirmed: '남은 작업 확인 불가', generation: '세대', checked: '조회 시각',
    receiptTitle: '긴급 중지 접수 기록', selectStop: '서명 요청 파일 선택', recorded: '기록 시각',
    invalid_stop_file: '설정된 플릿의 원래 서명 중지 요청 JSON을 선택해 주세요.',
    stop_not_observed: '해당 키와 요청 ID로 기록된 중지가 없습니다.',
    stop_receipt_mismatch: '선택한 중지 요청과 기록된 거래가 다릅니다.',
    review_key_unavailable: '설정된 운영자 키를 확인할 수 없습니다.'
  }
}

export function AdeleStopReceiptRow() {
  const { locale } = useI18n()
  const labels = copy[locale.startsWith('ko') ? 'ko' : 'en']
  const read = window.hermesDesktop?.readAdeleStopReceipt
  const [reading, setReading] = useState(false)
  const [receipt, setReceipt] = useState<AdeleStopReceipt | null>(null)
  if (!read) { return null }
  const select = async () => {
    setReading(true)
    try {
      const next = await read()
      if (next.state !== 'canceled') { setReceipt(next) }
    } catch {
      setReceipt({ state: 'unconfirmed', code: 'gateway_unconfirmed' })
    } finally {
      setReading(false)
    }
  }
  let description = ''
  if (receipt?.state === 'available') {
    description = [receipt.fleet, receipt.stopRequestId, `${labels.generation} ${receipt.generation}`,
      `${labels.recorded} ${new Date(receipt.recordedAt).toLocaleString(locale)}`].join(' · ')
  } else if (receipt?.state === 'unconfigured') {
    description = `${labels.setup} ${receipt.configPath}`
  } else if (receipt?.state === 'unconfirmed') {
    description = labels[receipt.code]
  }
  return <ListRow title={labels.receiptTitle} description={<span role="status">{description}</span>}
    action={<Button disabled={reading} onClick={() => void select()} size="sm" variant="textStrong">
      {reading ? labels.loading : labels.selectStop}
    </Button>} />
}

export function AdeleFleetStatusRow() {
  const { locale } = useI18n()
  const labels = copy[locale.startsWith('ko') ? 'ko' : 'en']
  const read = window.hermesDesktop?.readAdeleFleetStatus
  const [reading, setReading] = useState(false)
  const [receipt, setReceipt] = useState<AdeleFleetStatus | null>(null)
  const [now, setNow] = useState(Date.now)
  const expiry = receipt?.state === 'available' ? receipt.validUntil : null
  useEffect(() => {
    if (!expiry) { return }
    const update = () => setNow(Date.now())
    const timeout = window.setTimeout(update, Math.max(0, expiry - Date.now()))
    document.addEventListener('visibilitychange', update)
    return () => {
      window.clearTimeout(timeout)
      document.removeEventListener('visibilitychange', update)
    }
  }, [expiry])
  if (!read) { return null }

  const refresh = async () => {
    setReading(true)
    setReceipt(null)
    try {
      setReceipt(await read())
      setNow(Date.now())
    } catch {
      setReceipt({ state: 'unconfirmed', code: 'gateway_unconfirmed' })
    } finally {
      setReading(false)
    }
  }
  let description = ''
  if (receipt?.state === 'unconfigured') {
    description = `${labels.setup} ${receipt.configPath}`
  } else if (receipt?.state === 'unconfirmed') {
    description = labels[receipt.code]
  } else if (receipt?.state === 'available') {
    const latch = receipt.generation === null ? labels.unprovisioned : receipt.latched ? labels.latched : labels.released
    const remaining = expiry && now >= expiry ? 'unconfirmed' : receipt.remaining
    description = [receipt.fleet, receipt.distro, latch,
      receipt.generation !== null && `${labels.generation} ${receipt.generation}`,
      remaining !== 'not_applicable' && labels[remaining],
      `${labels.checked} ${new Date(receipt.checkedAt).toLocaleString(locale)}`].filter(Boolean).join(' · ')
  }
  return <ListRow title={labels.title} description={<span role="status">{description}</span>}
    action={<Button disabled={reading} onClick={() => void refresh()} size="sm" variant="textStrong">
      {reading ? labels.loading : labels.read}
    </Button>} />
}
