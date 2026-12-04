import { lazy, Suspense, useEffect, useState } from 'react'
import { LOCAL_CONNECTION_ID } from '@hermes/shared'
import { useStore } from '@nanostores/react'

import { composerPanelCard } from '@/components/chat/composer-dock'
import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { Kbd } from '@/components/ui/kbd'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { browserBootstrap } from '@/lib/browser-transport'
import type { BrowserHostGlobals } from '@/lib/platform'
import { Activity, Clipboard, FileText, FolderOpen, Globe, type IconComponent, ImageIcon, Link, MessageSquareText } from '@/lib/icons'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'
import { isMainWindow } from '@/store/windows'
import { $activeConnectionId } from '@/store/connections'

import { useComposerAttachmentProviders } from './contrib'
import { GHOST_ICON_BTN } from './controls'
import type { ChatBarState } from './types'

const SNIPPET_KEYS = ['codeReview', 'implementationPlan', 'explainThis']
const MobileLocationDialog = lazy(() => import('./mobile-location-dialog'))
const MobileWorkBrief = lazy(() => import('./mobile-work-brief'))
const AdeleFleetControls = lazy(() => import('@/app/settings/adele-fleet-controls')
  .then(module => ({ default: module.AdeleFleetControls })))
const AdeleChatTaskPanel = lazy(() => import('@/app/settings/adele-task-status-row')
  .then(module => ({ default: module.AdeleChatTaskPanel })))

export function ContextMenu({
  state,
  onInsertText,
  onOpenUrlDialog,
  onPasteClipboardImage,
  onPickFiles,
  onPickFolders,
  onPickImages,
  onReturnToDraft,
  sessionId,
  ownerConnection,
  ownerProfile
}: ContextMenuProps) {
  const { t, locale } = useI18n()
  const c = t.composer
  // Prompt snippets used to be a Radix submenu. That submenu didn't open
  // reliably when the parent menu was positioned at the bottom of the
  // window (composer "+" anchor), so we promoted it to a real Dialog —
  // easier to grow with search / descriptions, and no positioning math.
  const [snippetsOpen, setSnippetsOpen] = useState(false)
  const [tasksOpen, setTasksOpen] = useState(false)
  const [fleetOpen, setFleetOpen] = useState(false)
  const [locationFor, setLocationFor] = useState<string | null>(null)
  const [briefFor, setBriefFor] = useState<string | null>(null)
  const touchBrowser = useStore($touchPointer)
  const locationScope = touchBrowser && window.top === window && ownerConnection && ownerProfile && sessionId
    ? JSON.stringify([ownerConnection, ownerProfile, sessionId]) : null
  const briefScope = locationScope && ownerConnection === LOCAL_CONNECTION_ID && browserBootstrap()?.authRequired &&
    (window as Window & BrowserHostGlobals).__HERMES_UI_SURFACE__ === 'webapp' ? locationScope : null
  useEffect(() => {
    if (locationFor && locationFor !== locationScope) { setLocationFor(null) }
  }, [locationFor, locationScope])
  useEffect(() => {
    if (briefFor && briefFor !== briefScope) { setBriefFor(null) }
  }, [briefFor, briefScope])
  const activeConnection = useStore($activeConnectionId)
  const showFleet = (ownerConnection ?? activeConnection) === LOCAL_CONNECTION_ID && isMainWindow() &&
    Boolean(window.hermesDesktop?.submitAdeleEmergencyStop)
  const showTasks = Boolean(window.hermesDesktop?.readAdeleTaskStatus) && isMainWindow()
  const korean = locale.startsWith('ko')
  const tasksTitle = korean ? '아델 작업 상태' : 'Adele task status'
  const fleetTitle = korean ? '플릿 긴급 중지 및 상태' : 'Fleet emergency stop and status'
  // `composer.attachments` contributions — plugin/core-registered rows that
  // extend this menu through the same registry as every other surface.
  const attachmentProviders = useComposerAttachmentProviders()

  return (
    <>
      <DropdownMenu>
        <Tip label={state.tools.label} placement="control">
          <DropdownMenuTrigger asChild>
            <Button
              aria-label={state.tools.label}
              className={cn(
                GHOST_ICON_BTN,
                'data-[state=open]:bg-(--chrome-action-hover) data-[state=open]:text-foreground'
              )}
              disabled={!state.tools.enabled}
              size="icon"
              type="button"
              variant="ghost"
            >
              <Codicon name="add" size="0.875rem" />
            </Button>
          </DropdownMenuTrigger>
        </Tip>
        <DropdownMenuContent align="start" className={cn('w-60', composerPanelCard)} side="top" sideOffset={6}>
          <DropdownMenuLabel className="px-2 pb-0.5 pt-0.5 text-[0.625rem] font-semibold uppercase tracking-wider text-(--ui-text-tertiary)">
            {c.attachLabel}
          </DropdownMenuLabel>
          <ContextMenuItem disabled={!onPickFiles} icon={FileText} onSelect={onPickFiles}>
            {c.files}
          </ContextMenuItem>
          <ContextMenuItem disabled={!onPickFolders} icon={FolderOpen} onSelect={onPickFolders}>
            {c.folder}
          </ContextMenuItem>
          <ContextMenuItem disabled={!onPickImages} icon={ImageIcon} onSelect={onPickImages}>
            {c.images}
          </ContextMenuItem>
          <ContextMenuItem
            disabled={!onPasteClipboardImage}
            icon={Clipboard}
            onSelect={onPasteClipboardImage ? () => void onPasteClipboardImage() : undefined}
          >
            {c.pasteImage}
          </ContextMenuItem>
          <ContextMenuItem icon={Link} onSelect={onOpenUrlDialog}>
            {c.url}
          </ContextMenuItem>
          {locationScope && <ContextMenuItem icon={Globe} onSelect={() => setLocationFor(locationScope)}>
            {korean ? '이번 요청에 위치 추가' : 'Add location to this request'}
          </ContextMenuItem>}

          <DropdownMenuSeparator />

          <ContextMenuItem icon={MessageSquareText} onSelect={() => setSnippetsOpen(true)}>
            {c.promptSnippets}
          </ContextMenuItem>
          {showTasks && <ContextMenuItem icon={Activity} onSelect={() => setTasksOpen(true)}>{tasksTitle}</ContextMenuItem>}
          {briefScope && <ContextMenuItem icon={Activity} onSelect={() => setBriefFor(briefScope)}>
            {korean ? '개인 업무 브리핑' : 'Personal work briefing'}
          </ContextMenuItem>}
          {showFleet && <ContextMenuItem icon={Activity} onSelect={() => setFleetOpen(true)}>{fleetTitle}</ContextMenuItem>}

          {attachmentProviders.length > 0 && <DropdownMenuSeparator />}
          {attachmentProviders.map(provider => (
            <DropdownMenuItem
              className="text-[length:var(--conversation-tool-font-size)] focus:bg-(--ui-bg-tertiary)"
              key={provider.key}
              onSelect={() => void provider.run({ insertText: onInsertText })}
            >
              <Codicon name={provider.icon ?? 'plug'} size="0.875rem" />
              <span>{provider.label}</span>
            </DropdownMenuItem>
          ))}

          <DropdownMenuSeparator />

          <div className="px-2 py-1 text-[0.7rem] text-muted-foreground/80">
            {c.tipPre}
            <Kbd size="sm">@</Kbd>
            {c.tipPost}
          </div>
        </DropdownMenuContent>
      </DropdownMenu>

      <PromptSnippetsDialog onInsertText={onInsertText} onOpenChange={setSnippetsOpen} open={snippetsOpen} />
      {briefScope && briefFor === briefScope && ownerProfile && sessionId && <Suspense fallback={null}>
        <MobileWorkBrief key={briefScope} profile={ownerProfile} sessionId={sessionId} onClose={() => setBriefFor(null)} />
      </Suspense>}
      {locationScope && locationFor === locationScope && <Suspense fallback={null}>
        <MobileLocationDialog key={locationScope} onClose={() => setLocationFor(null)}
          onReturnToDraft={onReturnToDraft} onInsertText={onInsertText} />
      </Suspense>}
      {showFleet && fleetOpen && <Dialog open onOpenChange={setFleetOpen}>
        <DialogContent blurBackdrop={false} className="sm:max-w-2xl" onCloseAutoFocus={event => {
          if (onReturnToDraft) { event.preventDefault(); onReturnToDraft() }
        }}>
          <DialogHeader>
            <DialogTitle>{fleetTitle}</DialogTitle>
            <DialogDescription>{korean ? '이 PC에 설정된 WSL 플릿의 모든 프로필에 적용됩니다.' :
              'Fleet-wide controls apply to every profile in the WSL fleet configured on this PC.'}</DialogDescription>
          </DialogHeader>
          <Suspense fallback={<p role="status">{t.common.loading}</p>}><AdeleFleetControls /></Suspense>
        </DialogContent>
      </Dialog>}
      {showTasks && tasksOpen && <Dialog open onOpenChange={setTasksOpen}>
        <DialogContent blurBackdrop={false} className="sm:max-w-2xl" onCloseAutoFocus={event => {
          if (onReturnToDraft) { event.preventDefault(); onReturnToDraft() }
        }}>
          <DialogHeader>
            <DialogTitle>{tasksTitle}</DialogTitle>
            <DialogDescription>{korean ? '이 PC에 설정한 아델 플릿에서 조회합니다. 카드 조회에는 보드와 작업 ID가 필요합니다.' :
              'Look up information from the Adele fleet configured on this PC. For a card, enter the board and task ID.'}</DialogDescription>
          </DialogHeader>
          <Suspense fallback={<p role="status">{t.common.loading}</p>}>
            <AdeleChatTaskPanel sessionId={sessionId} ownerConnection={ownerConnection} ownerProfile={ownerProfile} />
          </Suspense>
        </DialogContent>
      </Dialog>}
    </>
  )
}

function PromptSnippetsDialog({ onInsertText, onOpenChange, open }: PromptSnippetsDialogProps) {
  const { t } = useI18n()
  const c = t.composer

  return (
    <Dialog onOpenChange={onOpenChange} open={open}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{c.snippetsTitle}</DialogTitle>
          <DialogDescription>{c.snippetsDesc}</DialogDescription>
        </DialogHeader>
        <ul className="grid gap-1">
          {SNIPPET_KEYS.map(key => {
            const snippet = c.snippets[key]

            return (
              <li key={key}>
                <button
                  className="group/snippet flex w-full cursor-pointer items-start gap-2.5 rounded-md border border-transparent px-2.5 py-2 text-left transition-colors hover:border-(--ui-stroke-tertiary) hover:bg-(--ui-control-hover-background) focus-visible:border-(--ui-stroke-tertiary) focus-visible:bg-(--ui-control-hover-background) focus-visible:outline-hidden"
                  onClick={() => {
                    onInsertText(snippet.text)
                    onOpenChange(false)
                  }}
                  type="button"
                >
                  <MessageSquareText className="mt-0.5 size-3.5 shrink-0 text-(--ui-text-tertiary) group-hover/snippet:text-foreground" />
                  <span className="grid min-w-0 gap-0.5">
                    <span className="text-sm font-medium text-foreground">{snippet.label}</span>
                    <span className="text-[length:var(--conversation-caption-font-size)] text-(--ui-text-tertiary)">
                      {snippet.description}
                    </span>
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      </DialogContent>
    </Dialog>
  )
}

export function ContextMenuItem({ children, disabled, icon: Icon, onSelect }: ContextMenuItemProps) {
  return (
    // Override font size + highlight to match the / · @ completion rows exactly.
    <DropdownMenuItem
      className="text-[length:var(--conversation-tool-font-size)] focus:bg-(--ui-bg-tertiary)"
      disabled={disabled}
      onSelect={onSelect}
    >
      <Icon />
      <span>{children}</span>
    </DropdownMenuItem>
  )
}

interface ContextMenuItemProps {
  children: string
  disabled?: boolean
  icon: IconComponent
  onSelect?: () => void
}

interface ContextMenuProps {
  onInsertText: (text: string) => void
  onOpenUrlDialog: () => void
  onPasteClipboardImage?: (opts?: { silent?: boolean }) => Promise<boolean> | void
  onPickFiles?: () => void
  onPickFolders?: () => void
  onPickImages?: () => void
  onReturnToDraft?: () => void
  sessionId?: string | null
  ownerConnection?: string | null
  ownerProfile?: string | null
  state: ChatBarState
}

interface PromptSnippetsDialogProps {
  onInsertText: (text: string) => void
  onOpenChange: (open: boolean) => void
  open: boolean
}
