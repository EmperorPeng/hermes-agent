import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { FleetRecoveryResult, RecoveryAction } from '../../../electron/adele-emergency-stop'
import { ListRow } from './primitives'

const words = {
  ko: {
    title: '중지 후 플릿 복구', help: '플릿 상태를 조회한 뒤 외부 실행과 영향을 확인한 근거로 복구 검토를 제출하세요. 검토 ID로 별도의 재가동 요청에 서명합니다.',
    review: '서명된 복구 검토 선택…', rearm: '서명된 재가동 요청 선택…', reviewReceipt: '복구 검토 영수증', rearmReceipt: '재가동 영수증',
    reviewed: '검토가 기록되었습니다. 이 거래 시점에는 중지가 유지되었습니다.',
    rearmed: '이 거래로 플릿의 신규 업무 수락이 다시 허용되었습니다.', replay: '같은 요청으로 이미 기록된 영수증입니다.',
    current: '현재 상태는 플릿 상태에서 다시 조회하세요.', authority: '통제 인스턴스', generation: '거래 결과 세대', reviewId: '복구 검토 ID',
    unconfigured: '로컬 WSL 대상 설정 파일', canceled: '제출을 취소했습니다.', invalid_target: 'WSL 대상 설정을 확인하세요.',
    target_changed: '선택 중에 대상이 바뀌었습니다. 대상을 확인하고 다시 선택하세요.', invalid_file: '대상과 명령에 맞는 서명 파일을 선택하세요.',
    denied: '이 서명 키의 명령 권한을 확인하세요.', conflict: 'Gateway가 복구 조건 또는 요청 기록의 불일치로 거절했습니다. 현재 실행 상태와 검토 기록을 확인하세요.',
    unconfirmed: '이 요청의 영수증을 확인할 수 없습니다. 상태를 먼저 조회하세요. 원래 서명 파일을 다시 제출하면 기존 거래는 영수증을 반환하고, 미접수 요청은 새로 처리될 수 있습니다.'
  },
  en: {
    title: 'Recover a stopped fleet', help: 'Check fleet status and review executor and external outcomes before submitting a signed review. Sign a separate rearm request with its review ID.',
    review: 'Choose signed recovery review…', rearm: 'Choose signed rearm request…', reviewReceipt: 'Recovery review receipt', rearmReceipt: 'Rearm receipt',
    reviewed: 'The review was recorded. The fleet remained stopped at this transaction.',
    rearmed: 'This transaction allowed the fleet to admit new work.', replay: 'This receipt is from the original submission.',
    current: 'Check fleet status again for its current state.', authority: 'Authority epoch', generation: 'Resulting generation', reviewId: 'Recovery review ID',
    unconfigured: 'Local WSL target configuration', canceled: 'Submission canceled.', invalid_target: 'Check the WSL target configuration.',
    target_changed: 'The selected target changed. Confirm the target and select the file again.', invalid_file: 'Choose the signed request for this command and fleet.',
    denied: 'Check this signing key’s permission for the selected command.', conflict: 'The Gateway rejected a recovery condition or transaction conflict. Check current work and the review record.',
    unconfirmed: 'Receipt unconfirmed. Check fleet status first. Resubmitting the original signed file returns an existing receipt or may process a request for the first time.'
  }
}

export function AdeleFleetRecovery({ busy, onBusy, invalidate }: {
  busy: boolean; onBusy: (busy: boolean) => void; invalidate: () => void
}) {
  const { locale } = useI18n()
  const language = locale.startsWith('ko') ? 'ko' : 'en'
  const c = words[language]
  const submit = window.hermesDesktop?.submitAdeleFleetRecovery
  const [receipts, setReceipts] = useState<Partial<Record<RecoveryAction, FleetRecoveryResult>>>({})
  if (!submit) { return null }
  async function choose(action: RecoveryAction) {
    if (!submit || busy) { return }
    onBusy(true)
    try {
      const reply = await submit(action, language)
      setReceipts(prior => ({ ...prior, [action]: reply }))
      if (reply.state === 'accepted' || reply.state === 'unconfirmed' || reply.state === 'conflict') { invalidate() }
    } catch {
      setReceipts(prior => ({ ...prior, [action]: { state: 'unconfirmed' } }))
      invalidate()
    } finally { onBusy(false) }
  }
  return <ListRow wide title={c.title} description={c.help} below={<div className="grid gap-2 text-sm">
    {(['review', 'rearm'] as const).map(action => {
      const receipt = receipts[action]
      return <div key={action}>
        <Button type="button" size="sm" variant="textStrong" disabled={busy} onClick={() => void choose(action)}>{c[action]}</Button>
        {receipt && <div role="status" className="break-all">{receipt.state === 'accepted' ? <>
          <p>{action === 'review' ? c.reviewReceipt : c.rearmReceipt} · {receipt.fleet} · {receipt.request}</p>
          <p>{action === 'review' ? c.reviewed : c.rearmed} {receipt.replayed && c.replay}</p>
          <p>{c.authority} · <code>{receipt.authority}</code> · {c.generation} {receipt.generation}</p>
          <p>{c.reviewId} · <code>{receipt.review}</code></p><p>{c.current}</p>
        </> : receipt.state === 'unconfigured' ? <p>{c.unconfigured} · {receipt.configPath}</p> : <p>{c[receipt.state]}</p>}</div>}
      </div>
    })}
  </div>} />
}
