import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'

const messages = {
  ko: {
    title: '이번 요청에 위치 추가', desc: '사용 목적을 입력하세요. 위치를 한 번 조회하고, 초안에 넣을 대략 좌표를 먼저 확인합니다.',
    purpose: '위치가 필요한 이유', example: '예: 다음 일정까지 이동 시간 확인', locate: '기기 위치 한 번 확인', locating: '기기 위치 확인 중…',
    coarse: '대략 위치 (위도, 경도)', at: '기기 확인 시각', add: '이 대화 초안에 추가', cancel: '닫기',
    denied: '브라우저 또는 기기에서 위치 접근을 허용하지 않았습니다.', timeout: '기기 위치 확인 시간이 초과되었습니다.',
    unavailable: '기기 위치를 확인할 수 없습니다.', insecure: '위치 확인에는 HTTPS 등 보안 연결이 필요합니다.',
    precision: '좌표는 소수점 둘째 자리로 반올림합니다. 초안에 추가한 후 직접 전송할 수 있습니다.'
  },
  en: {
    title: 'Add location to this request', desc: 'Enter the purpose. Check the device location once, then preview the approximate coordinates for your draft.',
    purpose: 'Why is the location needed?', example: 'For example, estimate travel time to my next meeting', locate: 'Check device location once', locating: 'Checking device location…',
    coarse: 'Approximate location (latitude, longitude)', at: 'Device observation time', add: 'Add to this chat draft', cancel: 'Close',
    denied: 'The browser or device did not grant location access.', timeout: 'The device location request timed out.',
    unavailable: 'Device location is unavailable.', insecure: 'Location needs a secure connection such as HTTPS.',
    precision: 'Coordinates are rounded to two decimal places. You can send them after adding them to the draft.'
  }
}

type Problem = 'denied' | 'timeout' | 'unavailable' | 'insecure'
type Location = { latitude: string; longitude: string; observed: number }

export default function MobileLocationDialog({ onClose, onInsertText, onReturnToDraft }: {
  onClose: () => void; onInsertText: (text: string) => void; onReturnToDraft?: () => void
}) {
  const { locale } = useI18n()
  const c = messages[locale.startsWith('ko') ? 'ko' : 'en']
  const [purpose, setPurpose] = useState('')
  const [position, setPosition] = useState<Location | null>(null)
  const [problem, setProblem] = useState<Problem | null>(null)
  const [busy, setBusy] = useState(false)
  const request = useRef(0)
  // A browser one-shot cannot be canceled. Discard callbacks after close, including a change of chat.
  useEffect(() => () => { request.current++ }, [])

  function locate() {
    if (busy || !purpose.trim()) { return }
    setProblem(null)
    setPosition(null)
    if (!window.isSecureContext) { setProblem('insecure'); return }
    if (window.top !== window) { setProblem('unavailable'); return }
    const id = ++request.current
    setBusy(true)
    try {
      const device = navigator.geolocation
      if (!device) { setBusy(false); setProblem('unavailable'); return }
      device.getCurrentPosition(value => {
        if (id !== request.current) { return }
        setBusy(false)
        const { latitude, longitude } = value.coords
        if (!Number.isFinite(latitude) || Math.abs(latitude) > 90 || !Number.isFinite(longitude) || Math.abs(longitude) > 180 ||
            !Number.isFinite(value.timestamp) || !Number.isFinite(new Date(value.timestamp).getTime())) {
          setProblem('unavailable')
          return
        }
        setPosition({ latitude: latitude.toFixed(2), longitude: longitude.toFixed(2), observed: value.timestamp })
      }, error => {
        if (id !== request.current) { return }
        setBusy(false)
        setProblem(error.code === 1 ? 'denied' : error.code === 3 ? 'timeout' : 'unavailable')
      }, { enableHighAccuracy: false, maximumAge: 0, timeout: 15000 })
    } catch {
      setBusy(false)
      setProblem('unavailable')
    }
  }
  const observed = position ? new Date(position.observed).toISOString() : ''
  function add() {
    if (!position || !purpose.trim()) { return }
    onInsertText([`${c.purpose} · ${purpose.trim()}`, `${c.coarse} · ${position.latitude}, ${position.longitude}`, `${c.at} · ${observed}`].join('\n'))
    onClose()
  }
  return <Dialog open onOpenChange={open => { if (!open) { onClose() } }}>
    <DialogContent className="sm:max-w-md" onCloseAutoFocus={event => {
      if (onReturnToDraft) { event.preventDefault(); onReturnToDraft() }
    }}>
      <DialogHeader><DialogTitle>{c.title}</DialogTitle><DialogDescription>{c.desc}</DialogDescription></DialogHeader>
      <label className="grid gap-1 text-sm">{c.purpose}
        <Input maxLength={160} placeholder={c.example} disabled={busy} value={purpose} onChange={e => {
          setPurpose(e.target.value); setPosition(null); setProblem(null)
        }} />
      </label>
      <p className="text-sm">{c.precision}</p>
      {!position && <Button type="button" disabled={busy || !purpose.trim()} onClick={locate}>{busy ? c.locating : c.locate}</Button>}
      {position && <div role="status" className="grid gap-1 text-sm">
        <p>{c.coarse} · {position.latitude}, {position.longitude}</p><p>{c.at} · {observed}</p>
      </div>}
      {problem && <p role="status">{c[problem]}</p>}
      <div className="flex flex-wrap gap-2">
        {position && <Button type="button" onClick={add}>{c.add}</Button>}
        <Button type="button" variant="text" onClick={onClose}>{c.cancel}</Button>
      </div>
    </DialogContent>
  </Dialog>
}
