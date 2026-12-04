import { promises as fs, renameSync } from 'node:fs'
import path from 'node:path'

import { SCREENSHOT_REQUEST_TTL_MS } from './command-screenshot-capture'

const gestureId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const pendingName = /^gesture-([0-9a-f-]{36})\.pending$/

/** Only a live gesture may promote its private staging file to a draft attachment. */
export function createScreenshotDrafts(directory: string) {
  type Draft = { id: string; file: string; expires: number; timer: NodeJS.Timeout; owned: boolean; ready: boolean }
  const stagingDir = path.join(directory, '.pending-gestures')
  const drafts = new Map<number, Draft>()
  const discardFile = (file: string) => fs.rm(file, { force: true }).catch(() => undefined)

  const discard = (owner: number, id?: string) => {
    const draft = drafts.get(owner)
    if (!draft || (id !== undefined && draft.id !== id)) return
    drafts.delete(owner)
    clearTimeout(draft.timer)
    if (draft.owned) void discardFile(draft.file)
  }

  // Recover a staging file left by an interrupted process. Accepted attachments
  // have a .png suffix. Active gestures have a maximum lifetime of five seconds.
  const recovery = setTimeout(async () => {
    for (const name of await fs.readdir(stagingDir).catch(() => [] as string[])) {
      const id = pendingName.exec(name)?.[1]
      if (!id || !gestureId.test(id)) continue
      const file = path.join(stagingDir, name)
      const stat = await fs.lstat(file).catch(() => undefined)
      if (stat?.isFile() && stat.mtimeMs <= Date.now() - SCREENSHOT_REQUEST_TTL_MS) await discardFile(file)
    }
  }, SCREENSHOT_REQUEST_TTL_MS + 1000)
  recovery.unref()

  return {
    discard,
    clear() {
      for (const owner of drafts.keys()) discard(owner)
    },
    async stage(owner: number, id: string, png: Uint8Array, expires: number) {
      discard(owner)
      if (!gestureId.test(id) || expires <= Date.now()) throw new Error('Expired gesture')
      const file = path.join(stagingDir, `gesture-${id}.pending`)
      const draft: Draft = { id, file, expires, owned: false, ready: false,
        timer: setTimeout(() => discard(owner, id), expires - Date.now()) }
      drafts.set(owner, draft)
      try {
        await fs.mkdir(stagingDir, { recursive: true, mode: 0o700 })
        if (drafts.get(owner) !== draft || expires <= Date.now()) throw new Error('Expired gesture')
        const handle = await fs.open(file, 'wx', 0o600)
        draft.owned = true
        try {
          if (drafts.get(owner) !== draft || expires <= Date.now()) throw new Error('Expired gesture')
          await handle.writeFile(png)
        } finally {
          await handle.close()
        }
        if (drafts.get(owner) !== draft || expires <= Date.now()) throw new Error('Expired gesture')
        draft.ready = true
      } catch (error) {
        discard(owner, id)
        // A cancellation may have arrived during mkdir/write, before the file existed.
        if (draft.owned) await discardFile(file)
        throw error
      }
    },
    accept(owner: number, id: string) {
      const draft = drafts.get(owner)
      if (!draft || draft.id !== id || !draft.ready || draft.expires <= Date.now()) {
        discard(owner, id)
        return ''
      }
      const destination = path.join(directory, `gesture-${id}.png`)
      try {
        // The renderer can now add the chip in the same turn as its final guard.
        // Encoding and writing pixels already ran asynchronously.
        renameSync(draft.file, destination)
        clearTimeout(draft.timer)
        drafts.delete(owner)
        return destination
      } catch {
        discard(owner, id)
        return ''
      }
    }
  }
}
