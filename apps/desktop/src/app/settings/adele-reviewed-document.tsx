import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import type { DocumentAction, DocumentSelection, DocumentResult } from '../../../electron/adele-document-publication'

const words = {
  ko: {
    openAction: 'Windows 기본 문서 앱에서 원본 열기', windowsPath: '확인한 Windows 파일',
    opening: { handed_off: '승인본과 해시가 일치하는 원본을 Windows 기본 문서 앱에 전달했습니다.',
      unmapped: '이 저장 위치를 지원되는 로컬 Windows 경로에 대응시킬 수 없습니다.',
      changed: 'Windows에서 다시 읽은 파일이 승인본과 달라 열기를 중단했습니다.',
      unavailable: 'Windows에서 파일이나 상위 폴더를 잠그고 검증할 수 없습니다.',
      failed: 'Windows가 이 파일의 기본 문서 앱을 시작하지 못했습니다.', unconfirmed: 'Windows의 열기 요청 결과를 확인할 수 없습니다.' },
    title: '검수한 DOCX', publish: '서명 승인본 저장', inspect: '저장본·인용 업무 상태 확인',
    sources: '승인 문서가 인용한 개인 업무', checked: '확인 시각', noAccess: 'Gateway에서 인용 업무 상태를 제공하지 않았습니다.',
    unreadable: '인용 업무 기록을 확인할 수 없습니다.', noSources: '이 승인 버전에 연결된 개인 업무 인용이 없습니다.',
    counts: ['승인 버전과 일치', '변경됨', '확인 불가'], revisit: '작성 근거가 달라졌습니다. 이 문서에 반영할 변경이 있는지 검토하세요.',
    earliest: '확인된 미완료 원업무 중 가장 이른 현재 기한', overdue: '기한 지남', soon: '24시간 이내',
    not_saved: '이 서명 위치의 저장 영수증이 없습니다.', match: '저장본을 다시 열어 승인 문서와 일치함을 확인했습니다.',
    changed: '저장본 내용이 승인 문서와 다릅니다.', missing: '저장 당시 위치에 파일이 없습니다.',
    unavailable: '저장본을 열어 확인할 수 없습니다.', canceled: '취소했습니다.',
    denied: '현재 키로 이 프로필과 테넌트의 문서를 확인할 수 없습니다.', invalid_file: '선택한 카드의 서명 완료 승인 파일을 선택하세요.',
    target_changed: '플릿 대상이 바뀌었습니다. 카드를 다시 조회하세요.',
    unconfirmed: 'Gateway 결과를 확인할 수 없습니다. 같은 서명 파일로 저장 영수증을 조회하세요.',
    events: '검수 / 승인 이벤트', receipt: '저장 영수증', uri: '승인된 저장 위치', hash: '승인된 DOCX SHA-256'
  },
  en: {
    openAction: 'Open original in the default Windows document app', windowsPath: 'Checked Windows file',
    opening: { handed_off: 'The original file matched the approved hash and was handed to the default Windows document app.',
      unmapped: 'This destination cannot be mapped to a supported local Windows path.',
      changed: 'The Windows copy differed from the approval when checked again. Opening was stopped.',
      unavailable: 'Windows could not lock and verify the file and its parent directories.',
      failed: 'Windows could not start the default document app for this file.', unconfirmed: 'Could not confirm the result of the Windows open request.' },
    title: 'Reviewed DOCX', publish: 'Save signed approval copy', inspect: 'Check saved copy and cited work',
    sources: 'Personal work cited by this approved version', checked: 'Checked', noAccess: 'The Gateway did not provide cited work status.',
    unreadable: 'Could not inspect cited work records.', noSources: 'No personal work citations are linked to this approved version.',
    counts: ['Match the approved version', 'Changed', 'Unavailable'], revisit: 'The underlying work changed. Review this document for updates.',
    earliest: 'Earliest current deadline among verified open work items', overdue: 'Overdue', soon: 'Within 24 hours',
    not_saved: 'No save receipt exists for this approved destination.', match: 'The saved file reopened and matches the approved DOCX.',
    changed: 'The saved file differs from the approved DOCX.', missing: 'The file is missing from the recorded location.',
    unavailable: 'The saved copy could not be reopened.', canceled: 'Canceled.',
    denied: 'This key cannot access the document in this profile and tenant.', invalid_file: 'Choose the signed completion approval for the selected card.',
    target_changed: 'The fleet target changed. Look up the card again.',
    unconfirmed: 'The Gateway result is unconfirmed. Check the save receipt using the same signed file.',
    events: 'Review / approval events', receipt: 'Save receipt', uri: 'Approved destination', hash: 'Approved DOCX SHA-256'
  }
}

export function AdeleReviewedDocument({ selection, busy, onBusy }: {
  selection: DocumentSelection; busy: boolean; onBusy: (value: boolean) => void
}) {
  const { locale } = useI18n()
  const language = locale.startsWith('ko') ? 'ko' : 'en'
  const copy = words[language]
  const [result, setResult] = useState<DocumentResult | null>(null)
  const work = result?.state === 'available' ? result.workSources : undefined
  const time = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  async function run(action: DocumentAction) {
    const control = window.hermesDesktop?.reviewedAdeleDocument
    if (!control || busy) { return }
    const openReceipt = result?.state === 'available' && result.copy === 'match' && result.saved !== null
      ? { event: result.saved, sha256: result.sha256, uri: result.uri } : undefined
    if (action === 'open' && !openReceipt) { return }
    onBusy(true)
    setResult(null)
    try { setResult(await control(action, action === 'open' ? { ...selection, openReceipt } : selection, language)) }
    catch { setResult({ state: 'unconfirmed' }) }
    finally { onBusy(false) }
  }
  return <fieldset disabled={busy} className="grid gap-2">
    <legend>{copy.title}</legend>
    <div className="flex flex-wrap gap-2">
      <Button type="button" size="sm" variant="textStrong" onClick={() => void run('publish')}>{copy.publish}</Button>
      <Button type="button" size="sm" variant="text" onClick={() => void run('inspect')}>{copy.inspect}</Button>
      {result?.state === 'available' && result.copy === 'match' && result.saved !== null &&
        <Button type="button" size="sm" variant="textStrong" onClick={() => void run('open')}>{copy.openAction}</Button>}
    </div>
    {result && <div role="status">{result.state === 'available' ? <>
      <p>{copy[result.copy]}</p>
      {result.open && <p>{copy.opening[result.open]}</p>}
      {result.windowsPath && <p className="break-all">{copy.windowsPath} · {result.windowsPath}</p>}
      <p>{copy.events} · #{result.review} / #{result.approval}</p>
      {result.saved !== null && <p>{copy.receipt} · #{result.saved}</p>}
      <p className="break-all">{copy.uri} · {result.uri}</p>
      <p className="break-all">{copy.hash} · {result.sha256}</p>
      {work !== undefined && <div className="mt-2 grid gap-1">
        <p>{copy.sources}{work && <> · {copy.checked} · {time(work.checked)}</>}</p>
        {work === null ? <p>{copy.noAccess}</p> : work.state === 'unavailable' ? <p>{copy.unreadable}</p> :
          work.match + work.changed + work.unknown === 0 ? <p>{copy.noSources}</p> : <>
            <p>{copy.counts[0]} {work.match} · {copy.counts[1]} {work.changed} · {copy.counts[2]} {work.unknown}</p>
            {work.changed > 0 && <p>{copy.revisit}</p>}
            {work.earliestDue !== null && <p>{copy.earliest} · {time(work.earliestDue)}
              {work.earliestDue < work.checked ? ` · ${copy.overdue}` : work.earliestDue - work.checked <= 86400 ? ` · ${copy.soon}` : ''}</p>}
          </>}
      </div>}
    </> : copy[result.state]}</div>}
  </fieldset>
}
