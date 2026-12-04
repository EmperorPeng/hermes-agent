import { appViewForPath, isOverlayView, routeSessionId } from '@/app/routes'
import { findGroupOfPane } from '@/components/pane-shell/tree/model'
import { $layoutTree, $paneVisible, isPaneVisible } from '@/components/pane-shell/tree/store'

import { $activeSessionId, $selectedStoredSessionId } from './session'
import { $focusedTreePaneId, TILE_PANE_PREFIX } from './session-focus'
import { $sessionStates, $sessionTiles } from './session-states'

const MAIN_CHAT_PANE = 'workspace'

/** The runtime bound to the routed conversation; another page or a stale binding proves nothing. */
export function boundRuntimeInView(): null | { runtimeId: string; storedId: string } {
  const storedId = routeSessionId(window.location.hash.replace(/^#/, ''))
  const runtimeId = $activeSessionId.get()
  if (!storedId || !runtimeId || $selectedStoredSessionId.get() !== storedId) { return null }
  return $sessionStates.get()[runtimeId]?.storedSessionId === storedId ? { runtimeId, storedId } : null
}

/** With no layout group assigned to the main chat, no other pane covers it. */
export function mainChatShowing(): boolean {
  const tree = $layoutTree.get()
  return !tree || !findGroupOfPane(tree, MAIN_CHAT_PANE) || isPaneVisible(MAIN_CHAT_PANE)
}

export const mainChatShowingStores = () => [$layoutTree, $paneVisible(MAIN_CHAT_PANE)] as const

/** A tile must still show the transcript bound to its stored id before a second device may defer an alert. */
export function boundVisibleTile(pane: string): null | { runtimeId: string; storedId: string } {
  if (!pane.startsWith(TILE_PANE_PREFIX) || !isPaneVisible(pane) ||
      isOverlayView(appViewForPath(window.location.hash.replace(/^#/, '')))) { return null }
  const storedId = pane.slice(TILE_PANE_PREFIX.length)
  const runtimeId = $sessionTiles.get().find(tile => tile.storedSessionId === storedId)?.runtimeId
  return runtimeId && $sessionStates.get()[runtimeId]?.storedSessionId === storedId ? { runtimeId, storedId } : null
}

export function presenceTilePane(): string | null {
  const pane = $focusedTreePaneId.get()
  return pane?.startsWith(TILE_PANE_PREFIX) ? pane : null
}

/** Suppress an OS prompt only if this window is displaying that conversation. */
export function sessionInVisibleChat(runtimeId: string): boolean {
  if (isOverlayView(appViewForPath(window.location.hash.replace(/^#/, '')))) { return false }
  if (boundRuntimeInView()?.runtimeId === runtimeId && mainChatShowing()) { return true }
  return $sessionTiles.get().some(tile => tile.runtimeId === runtimeId &&
    isPaneVisible(`${TILE_PANE_PREFIX}${tile.storedSessionId}`))
}
