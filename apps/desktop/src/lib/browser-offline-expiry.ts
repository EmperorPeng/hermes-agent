export const OFFLINE_SLOT_PREFIX = 'hermes.offline-request.v1.'
let sweepTimer: number | undefined
let sweepStarted = false

// Session storage survives navigation and reload in the same tab. Clean every expired chat,
// including a chat not mounted now. A suspended browser catches up on its first wake.
export function sweepOfflineRequests() {
  window.clearTimeout(sweepTimer)
  let next = Infinity
  try {
    const now = Date.now()
    for (let i = sessionStorage.length - 1; i >= 0; i--) {
      const name = sessionStorage.key(i)
      if (!name?.startsWith(OFFLINE_SLOT_PREFIX)) { continue }
      let row: { id?: unknown; attempted?: unknown; expires: number; expired?: boolean } | null
      try { row = JSON.parse(sessionStorage.getItem(name) ?? 'null') } catch { continue }
      if (!row || row.expired || typeof row.id !== 'string' || typeof row.attempted !== 'boolean' ||
        !Number.isSafeInteger(row.expires)) { continue }
      if (row.expires > now) {
        next = Math.min(next, row.expires)
        continue
      }
      sessionStorage.setItem(name, JSON.stringify({
        id: row.id, expires: row.expires, attempted: row.attempted, expired: true
      }))
      window.dispatchEvent(new Event(name))
    }
  } catch { /* Storage may be disabled by the browser. */ }
  if (Number.isFinite(next)) {
    sweepTimer = window.setTimeout(sweepOfflineRequests, Math.min(2_147_483_647, Math.max(0, next - Date.now())))
  }
}

export function startOfflineRequestExpiry() {
  if (sweepStarted) { return }
  sweepStarted = true
  window.addEventListener('pageshow', sweepOfflineRequests)
  document.addEventListener('visibilitychange', sweepOfflineRequests)
  sweepOfflineRequests()
}
