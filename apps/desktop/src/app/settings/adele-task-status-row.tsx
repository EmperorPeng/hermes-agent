import { LOCAL_CONNECTION_ID } from '@hermes/shared'
import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState, type FormEvent } from 'react'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import { $activeConnectionId } from '@/store/connections'
import { $activeGatewayProfile } from '@/store/profile'
import type { AdeleTaskStatus } from '../../../electron/adele-fleet-status'
import { AdeleRunHistory } from './adele-run-history'
import { AdeleCardApprovalHistory } from './adele-card-approval-history'
import { AdeleReviewedDocument } from './adele-reviewed-document'
import { AdeleCardProjectRecords } from './adele-card-project-records'
import { AdeleCardMeetingCandidates } from './adele-card-meeting-candidates'
import { AdelePresencePanel } from './adele-presence-panel'
import { AdeleWorkDocumentBrief } from './adele-work-document-brief'
import { AdeleWorkMeasurements } from './adele-work-measurements'
import { AdeleDocumentPassages } from './adele-document-passages'
import { ListRow } from './primitives'

const words = {
  en: {
    title: 'Adele task status', board: 'Board slug', task: 'Task ID', read: 'Look up task', loading: 'Checking…',
    recent: 'Recently checked in this chat', target_changed: 'The Windows fleet target changed. Enter the board and task again.',
    lane: { triage: 'Triage', todo: 'To do', ready: 'Ready', running: 'Running', review: 'In review', blocked: 'Blocked',
      scheduled: 'Scheduled', done: 'Done', archived: 'Archived' },
    setup: 'Configure the WSL target in', invalid_target: 'The WSL target is invalid.',
    invalid_task_target: 'Enter a valid board slug and a separate task ID.',
    gateway_unconfirmed: 'The Gateway could not be reached or identified.',
    task_status_unavailable: 'The selected board or task state could not be verified.',
    compare: 'Compare signed approval', matched: 'Matches the selected signed decision',
    invalid_approval_file: 'Select the signed approval for this fleet, board and task.',
    task_receipt_unavailable: 'The card completion receipt is unavailable.',
    approval_not_observed: 'No completion approval is recorded for this card.',
    approval_receipt_mismatch: 'The recorded approval differs from the selected decision.',
    absent: 'No matching card on this board', required: 'Signed closure required', ordinary: 'Ordinary closure',
    recorded: 'Signed completion recorded', not_recorded: 'No completion receipt recorded',
    unsupported: 'Gateway does not report completion receipts', checked: 'Checked',
    planned: 'Planned', in_progress: 'In progress', waiting: 'Waiting', awaiting_approval: 'Awaiting approval',
    completed: 'Completed', archived: 'Archived', unknown: 'Unknown work state',
    progress: 'Execution records', attempts: 'Attempts', currentRun: 'Assigned run', latestRun: 'Last recorded run',
    started: 'Started', ended: 'Ended', heartbeat: 'Last heartbeat', failed: 'Failed', stopped: 'Stopped',
    unsupportedRun: 'The Gateway does not provide run details.', unknownRun: 'Run details could not be confirmed.',
    links: 'Direct dependencies in this tenant', parents: 'Prerequisites', children: 'Dependent cards',
    open: 'open', shown: 'shown', unsupportedLinks: 'This Gateway does not report dependencies.',
    unknownLinks: 'Dependencies could not be confirmed.'
  },
  ko: {
    title: '아델 작업 카드 상태', board: '보드 식별자', task: '작업 ID', read: '카드 조회', loading: '조회 중…',
    recent: '이 대화에서 최근 조회한 카드', target_changed: 'Windows 플릿 대상이 바뀌었습니다. 보드와 작업 ID를 다시 입력하세요.',
    lane: { triage: '분류 대기', todo: '할 일', ready: '실행 준비', running: '실행 중', review: '검토 중', blocked: '진행 보류',
      scheduled: '예약됨', done: '완료', archived: '보관됨' },
    setup: 'WSL 대상 설정 파일', invalid_target: 'WSL 대상 설정을 확인해 주세요.',
    invalid_task_target: '올바른 보드 식별자와 작업 ID를 각각 입력해 주세요.',
    gateway_unconfirmed: 'Gateway 연결 또는 대상을 확인할 수 없습니다.',
    task_status_unavailable: '지정한 보드 또는 카드 상태를 확인할 수 없습니다.',
    compare: '서명 승인 파일 대조', matched: '선택한 서명 결정과 일치함',
    invalid_approval_file: '이 플릿·보드·카드의 서명 완료 승인 파일을 선택해 주세요.',
    task_receipt_unavailable: '이 카드의 완료 승인 영수증을 조회할 수 없습니다.',
    approval_not_observed: '이 카드에는 아직 완료 승인이 기록되지 않았습니다.',
    approval_receipt_mismatch: '기록된 완료 승인과 선택한 서명 결정이 다릅니다.',
    absent: '이 보드에 해당 카드 없음', required: '서명 완료 승인 대상', ordinary: '일반 완료 대상',
    recorded: '서명 완료 승인 기록 있음', not_recorded: '완료 승인 영수증 기록 없음',
    unsupported: 'Gateway에서 완료 영수증을 제공하지 않음', checked: '조회 시각',
    planned: '계획됨', in_progress: '진행 중', waiting: '대기 중', awaiting_approval: '승인 대기',
    completed: '완료', archived: '보관됨', unknown: '작업 상태 미상',
    progress: '실행 기록', attempts: '실행 횟수', currentRun: '현재 배정 실행', latestRun: '마지막 기록 실행',
    started: '시작', ended: '종료', heartbeat: '마지막 활동 보고', failed: '실패', stopped: '중지됨',
    unsupportedRun: 'Gateway에서 실행 상세를 제공하지 않습니다.', unknownRun: '실행 상세를 확인할 수 없습니다.',
    links: '같은 테넌트의 직접 의존 관계', parents: '선행 카드', children: '후속 카드',
    open: '미종료', shown: '표시', unsupportedLinks: 'Gateway에서 의존 관계를 제공하지 않습니다.',
    unknownLinks: '의존 관계를 확인할 수 없습니다.'
  }
}

export function AdeleTaskStatusRow() {
  const { locale } = useI18n()
  if (!window.hermesDesktop?.readAdeleTaskStatus) { return null }
  return <ListRow title={words[locale.startsWith('ko') ? 'ko' : 'en'].title} wide below={<AdeleTaskStatusPanel operatorControls />} />
}

interface RecentCard { chat: string; target: string; board: string; taskId: string }
// Ephemeral to this renderer. Keep only IDs explicitly looked up by the user, never returned neighbors or card text.
let recentCards: RecentCard[] = []
function cardsFor(chat: string, target: string) {
  return recentCards.filter(card => card.chat === chat && card.target === target).slice(0, 5)
}

export function AdeleChatTaskPanel({ sessionId, ownerConnection, ownerProfile }: {
  sessionId?: string | null; ownerConnection?: string | null; ownerProfile?: string | null
}) {
  const activeConnection = useStore($activeConnectionId)
  const activeProfile = useStore($activeGatewayProfile)
  const connection = ownerConnection ?? activeConnection
  const profile = ownerProfile ?? activeProfile
  const identity = JSON.stringify([connection, profile, sessionId])
  return <div key={identity} className="grid gap-3">
    <AdeleTaskStatusPanel chat={connection && profile && sessionId ? identity : undefined}
      localProfile={connection === LOCAL_CONNECTION_ID ? profile : undefined} />
    {connection === LOCAL_CONNECTION_ID && profile && <AdelePresencePanel profile={profile} />}
    {connection === LOCAL_CONNECTION_ID && profile && window.hermesDesktop?.personalWorkDocuments && <AdeleWorkDocumentBrief profile={profile} />}
    {connection === LOCAL_CONNECTION_ID && profile && window.hermesDesktop?.workMeasurements && <AdeleWorkMeasurements profile={profile} />}
    {connection === LOCAL_CONNECTION_ID && profile && window.hermesDesktop?.searchDocumentPassages && <AdeleDocumentPassages profile={profile} />}
  </div>
}

function AdeleTaskStatusPanel({ operatorControls = false, chat, localProfile }: { operatorControls?: boolean; chat?: string; localProfile?: string | null }) {
  const { locale } = useI18n()
  const copy = words[locale.startsWith('ko') ? 'ko' : 'en']
  const read = window.hermesDesktop?.readAdeleTaskStatus
  const compare = operatorControls ? window.hermesDesktop?.compareAdeleTaskApproval : undefined
  const [board, setBoard] = useState('')
  const [taskId, setTaskId] = useState('')
  const [checking, setChecking] = useState(false)
  const [runBusy, setRunBusy] = useState(false)
  const [result, setResult] = useState<AdeleTaskStatus | null>(null)
  const [recent, setRecent] = useState<RecentCard[]>([])
  const queryStarted = useRef(false)
  useEffect(() => {
    if (!chat || !recentCards.some(card => card.chat === chat)) { return }
    let live = true
    void window.hermesDesktop?.currentAdeleTaskScope?.().then(target => {
      if (live && target && !queryStarted.current) { setRecent(cardsFor(chat, target)) }
    }).catch(() => {})
    return () => { live = false }
  }, [chat])
  if (!read) { return null }
  const query = async (checkFile: boolean, candidate?: RecentCard) => {
    if (checking || runBusy) { return }
    queryStarted.current = true
    setChecking(true)
    setResult(null)
    try {
      const next = checkFile && compare ? await compare(board, taskId) :
        await read(candidate?.board ?? board, candidate?.taskId ?? taskId, candidate?.target)
      if (next.state !== 'canceled') { setResult(next) }
      if (chat && (next.state === 'available' || next.state === 'not_found') && next.targetScope) {
        const target = next.targetScope
        recentCards = recentCards.filter(card => !(card.chat === chat && card.target === target &&
          card.board === next.board && card.taskId === next.taskId))
        if (next.state === 'available') {
          const sameTarget = cardsFor(chat, target).slice(0, 4)
          recentCards = [{ chat, target, board: next.board, taskId: next.taskId }, ...sameTarget,
            ...recentCards.filter(card => card.chat !== chat || card.target !== target)].slice(0, 32)
        }
        setRecent(cardsFor(chat, target))
        if (candidate) { setBoard(next.board); setTaskId(next.taskId) }
      } else if (chat) {
        setRecent([])
        if (candidate) { setBoard(''); setTaskId('') }
      }
    } catch {
      setResult({ state: 'unconfirmed', code: 'gateway_unconfirmed' })
    } finally {
      setChecking(false)
    }
  }
  const submit = (event: FormEvent) => { event.preventDefault(); event.stopPropagation(); void query(false) }
  let detail = ''
  const progress = result?.state === 'available' ? result.progress : null
  const links = result?.state === 'available' ? result.dependencies : null
  const run = progress?.state === 'available' ? progress.run : null
  const formatTime = (epoch: number) => new Date(epoch * 1000).toLocaleString(locale)
  if (result?.state === 'unconfigured') {
    detail = `${copy.setup} ${result.configPath}`
  } else if (result?.state === 'unconfirmed') {
    detail = copy[result.code]
  } else if (result) {
    const fields = [result.fleet, `${copy.board} ${result.board}`, `${copy.task} ${result.taskId}`]
    if (result.state === 'not_found') {
      fields.push(copy.absent)
    } else {
      const workState = copy[result.workState]
      const lane = Object.hasOwn(copy.lane, result.status) ? copy.lane[result.status as keyof typeof copy.lane] : null
      fields.push(lane && lane !== workState ? `${workState} (${lane})` : workState, result.operatorReview ? copy.required : copy.ordinary,
        result.approvalEvent ? `${copy.recorded} (#${result.approvalEvent})` : copy[result.approval])
      if (result.matchedDecision) { fields.push(copy.matched) }
    }
    fields.push(`${copy.checked} ${new Date(result.checkedAt).toLocaleString(locale)}`)
    detail = fields.join(' · ')
  }
  return <form className="mt-2 grid gap-2" onSubmit={submit}>
      {recent.length > 0 && <fieldset className="flex flex-wrap gap-2" disabled={checking || runBusy}>
        <legend>{copy.recent}</legend>
        {recent.map(card => <Button type="button" size="sm" variant="text" key={JSON.stringify([card.board, card.taskId])}
          onClick={() => void query(false, card)}>{card.board} / {card.taskId}</Button>)}
      </fieldset>}
      <label>{copy.board}<Input required disabled={checking || runBusy} value={board} placeholder="default"
        onChange={e => { setBoard(e.target.value); setResult(null) }} /></label>
      <label>{copy.task}<Input required disabled={checking || runBusy} value={taskId} placeholder="t_12345678"
        onChange={e => { setTaskId(e.target.value); setResult(null) }} /></label>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" variant="textStrong"
          disabled={checking || runBusy || !board || !taskId}>{checking ? copy.loading : copy.read}</Button>
        {compare && <Button type="button" size="sm" variant="text" disabled={checking || runBusy || !board || !taskId}
          onClick={() => void query(true)}>{copy.compare}</Button>}
      </div>
      <span role="status">{detail}</span>
      {result?.state === 'available' && localProfile && result.approvalHistoryProfile === localProfile &&
        result.targetScope && window.hermesDesktop?.cardApprovalHistory &&
        <AdeleCardApprovalHistory key={JSON.stringify([result.targetScope, localProfile, result.board, result.taskId])}
          selection={{ fleet: result.fleet, profile: localProfile, board: result.board, task: result.taskId, scope: result.targetScope }}
          busy={checking || runBusy} onBusy={setRunBusy} />}
      {result?.state === 'available' && localProfile && result.recordsProfile === localProfile && result.targetScope && window.hermesDesktop?.cardProjectRecords &&
        <AdeleCardProjectRecords key={JSON.stringify([result.targetScope, localProfile, result.board, result.taskId])}
          selection={{ fleet: result.fleet, board: result.board, task: result.taskId, profile: localProfile, scope: result.targetScope }}
          busy={checking || runBusy} onBusy={setRunBusy} />}
      {result?.state === 'available' && localProfile && result.documentProfile === localProfile &&
        result.approvalEvent && result.targetScope && window.hermesDesktop?.reviewedAdeleDocument &&
        <AdeleReviewedDocument key={JSON.stringify([result.targetScope, result.taskId, result.approvalEvent])}
          selection={{ fleet: result.fleet, board: result.board, taskId: result.taskId, profile: localProfile,
            approval: result.approvalEvent, scope: result.targetScope }} busy={checking || runBusy} onBusy={setRunBusy} />}
      {result?.state === 'available' && localProfile && result.meetingProfile === localProfile &&
        result.targetScope && window.hermesDesktop?.cardMeetingCandidates &&
        <AdeleCardMeetingCandidates key={JSON.stringify([result.targetScope, localProfile, result.board, result.taskId])}
          selection={{ fleet: result.fleet, board: result.board, task: result.taskId, profile: localProfile, scope: result.targetScope }}
          busy={checking || runBusy} onBusy={setRunBusy} />}
      {progress && <details>
        <summary>{copy.progress}{progress.state === 'available' ? ` · ${copy.attempts} ${progress.count}` : ''}</summary>
        {progress.state !== 'available' ? <p>{progress.state === 'unsupported' ? copy.unsupportedRun : copy.unknownRun}</p> :
          run && <dl className="grid grid-cols-[auto_1fr] gap-x-3">
            <dt>{run.current ? copy.currentRun : copy.latestRun}</dt><dd>#{run.id} · {copy[run.workState]}</dd>
            <dt>{copy.started}</dt><dd>{formatTime(run.startedAt)}</dd>
            {run.lastHeartbeatAt !== null && <><dt>{copy.heartbeat}</dt><dd>{formatTime(run.lastHeartbeatAt)}</dd></>}
            {run.endedAt !== null && <><dt>{copy.ended}</dt><dd>{formatTime(run.endedAt)}</dd></>}
          </dl>}
        {result?.state === 'available' && progress.state === 'available' && result.targetScope && run && <AdeleRunHistory
          key={JSON.stringify([result.targetScope, result.board, result.taskId, run.id])} scope={result.targetScope} fleet={result.fleet} board={result.board}
          taskId={result.taskId} latest={run} count={progress.count} stateLabel={state => copy[state]} busy={runBusy}
          onBusy={setRunBusy} operatorControls={operatorControls} />}
      </details>}
      {links && <details>
        <summary>{copy.links}</summary>
        {links.state !== 'available' ? <p>{links.state === 'unsupported' ? copy.unsupportedLinks : copy.unknownLinks}</p> :
          (['parents', 'children'] as const).map(kind => {
            const group = links[kind]
            return <div key={kind} className="mt-2">
              <p>{copy[kind]} {group.total} · {copy.open} {group.open}
                {group.items.length < group.total && ` · ${copy.shown} ${group.items.length}/${group.total}`}</p>
              <ul>{group.items.map(item => <li key={item.id}><code>{item.id}</code> · {copy[item.work_state]}</li>)}</ul>
            </div>
          })}
      </details>}
  </form>
}
