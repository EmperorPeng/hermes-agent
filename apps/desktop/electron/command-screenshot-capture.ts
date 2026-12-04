import { randomUUID } from 'node:crypto'

import type { ScreenshotResult, ScreenshotWindow } from './command-screenshot-types'

export const SCREENSHOT_REQUEST_TTL_MS = 5000

interface ScreenshotSource {
  id: string
  thumbnail: { isEmpty(): boolean; toPNG(): Uint8Array }
}

interface CaptureDependencies {
  hasScreenPermission(): boolean
  getSources(options: {
    types: ['window']
    thumbnailSize: { width: number; height: number }
    fetchWindowIcons: false
  }): Promise<ScreenshotSource[]>
}

/** A physical gesture grants one renderer one capture, not an arbitrary capture IPC. */
export function createScreenshotCapture({ getSources, hasScreenPermission }: CaptureDependencies) {
  let pending: { id: string; owner: number; window: ScreenshotWindow; expires: number } | null = null
  let generation = 0
  let active: { id: string; owner: number } | null = null
  let busy = false

  return {
    request(owner: number, window: ScreenshotWindow): string | null {
      if (busy || (pending && pending.expires > Date.now())) {
        return null
      }

      const id = randomUUID()
      pending = { id, owner, window, expires: Date.now() + SCREENSHOT_REQUEST_TTL_MS }

      return id
    },
    cancel(owner: number, id: string) {
      if (pending?.owner === owner && pending.id === id) pending = null
      if (active?.owner === owner && active.id === id) generation += 1
    },
    clear() {
      generation += 1
      pending = null
    },
    async take(
      owner: number,
      id: unknown,
      stage?: (png: Uint8Array, expires: number) => Promise<void>
    ): Promise<ScreenshotResult> {
      if (!pending || pending.id !== id || pending.owner !== owner) {
        return { ok: false, reason: 'expired' }
      }

      if (pending.expires <= Date.now()) {
        pending = null

        return { ok: false, reason: 'expired' }
      }

      const { id: gestureId, window, expires } = pending
      pending = null

      if (!hasScreenPermission()) {
        return { ok: false, reason: 'screen-permission' }
      }

      const capturedGeneration = generation
      active = { id: gestureId, owner }
      busy = true

      try {
        // Retina detail, bounded for very large windows. No display fallback:
        // sharing the desktop would expose content the gesture did not select.
        const scale = Math.min(2, 4096 / Math.max(window.width, window.height))

        const sources = await getSources({
          types: ['window'],
          thumbnailSize: { width: Math.ceil(window.width * scale), height: Math.ceil(window.height * scale) },
          fetchWindowIcons: false
        })

        if (capturedGeneration !== generation || expires <= Date.now()) {
          return { ok: false, reason: 'expired' }
        }

        if (!hasScreenPermission()) {
          return { ok: false, reason: 'screen-permission' }
        }

        const source = sources.find(
          item => item.id.split(':')[0] === 'window' && item.id.split(':')[1] === String(window.windowId)
        )

        if (!source || source.thumbnail.isEmpty()) {
          return { ok: false, reason: 'unavailable' }
        }

        const png = source.thumbnail.toPNG()
        if (stage) {
          await stage(png, expires)
        }
        if (capturedGeneration !== generation || expires <= Date.now()) {
          return { ok: false, reason: 'expired' }
        }

        return hasScreenPermission() ? { ok: true, png } : { ok: false, reason: 'screen-permission' }
      } catch {
        return { ok: false, reason: hasScreenPermission() ? 'unavailable' : 'screen-permission' }
      } finally {
        active = null
        busy = false
      }
    }
  }
}
