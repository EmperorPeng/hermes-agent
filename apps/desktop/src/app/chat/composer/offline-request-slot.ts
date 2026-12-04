import { LOCAL_CONNECTION_ID, randomUuid } from '@hermes/shared'

import { OFFLINE_SLOT_PREFIX, sweepOfflineRequests } from '@/lib/browser-offline-expiry'
import { browserBootstrap, endpointUrl } from '@/lib/browser-transport'
import type { BrowserHostGlobals } from '@/lib/platform'
import { $connection } from '@/store/session'
import { knownOwnerForSession } from '@/store/session-states'

export function offlineRequestScope(sessionId: string) {
  const host = browserBootstrap()
  const connection = $connection.get()
  const owner = knownOwnerForSession(sessionId)
  const profile = typeof owner === 'string' ? owner : owner?.targetProfile || owner?.profile
  const win = window as Window & BrowserHostGlobals
  const grant = host?.privateSession ? host.token : win.__HERMES_OFFLINE_REQUEST_KEY__
  if (win.__HERMES_UI_SURFACE__ !== 'webapp' || !host || !grant || !window.crypto?.subtle || !profile ||
    !connection || connection.baseUrl !== window.location.origin + host.basePath ||
    (connection.connectionId && connection.connectionId !== LOCAL_CONNECTION_ID) ||
    (typeof owner === 'object' && owner?.connectionId !== LOCAL_CONNECTION_ID)) { return null }

  return { grant, scope: JSON.stringify([window.location.origin, host.basePath, profile, sessionId]), profile }
}

export async function verifyOfflineIdentity(grant: string) {
  const host = browserBootstrap()
  if (!host) { return false }
  if (host.privateSession) { return host.token === grant }
  const url = endpointUrl('/api/auth/me', host.basePath)
  url.searchParams.set('offline_request', '1')
  const response = await fetch(url, {
    cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(10_000)
  })
  return response.ok && (await response.json()).offline_request_key === grant
}

export type OfflineScope = NonNullable<ReturnType<typeof offlineRequestScope>>

interface RequestIdentity {
  id: string
  expires: number
  attempted: boolean
}
type StoredRequest = RequestIdentity & ({ expired: true } | { expired?: false; iv: string; ciphertext: string })

const bytes = new TextEncoder()
const encode = (data: ArrayBuffer) => btoa(String.fromCharCode(...new Uint8Array(data)))
const decode = (data: string) => Uint8Array.from(atob(data), c => c.charCodeAt(0))

export async function openOfflineSlot({ scope, grant }: OfflineScope) {
  // Bind the tab's ciphertext to its authenticated gateway identity, profile and stored chat.
  const material = await crypto.subtle.importKey('raw', bytes.encode(grant), 'HKDF', false, ['deriveKey'])
  const key = await crypto.subtle.deriveKey({
    name: 'HKDF', hash: 'SHA-256', salt: bytes.encode(scope), info: bytes.encode('Hermes offline request v1')
  }, material, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt'])
  const namespace = await crypto.subtle.digest('SHA-256', bytes.encode(JSON.stringify(['hermes.offline-slot.v1', scope, grant])))
  const name = OFFLINE_SLOT_PREFIX + encode(namespace)
  const read = (): StoredRequest | null => {
    const value = JSON.parse(sessionStorage.getItem(name) ?? 'null')
    if (value === null) { return null }
    if (typeof value.id !== 'string' || !value.id || typeof value.attempted !== 'boolean' ||
      !Number.isSafeInteger(value.expires) ||
      (value.expired !== true && (typeof value.iv !== 'string' || typeof value.ciphertext !== 'string'))) {
      throw new Error('Invalid offline request record')
    }
    return value as StoredRequest
  }
  const changed = () => window.dispatchEvent(new Event(name))
  const write = (row: StoredRequest) => {
    sessionStorage.setItem(name, JSON.stringify(row))
    changed()
  }
  const aad = (id: string, expires: number) => bytes.encode(JSON.stringify([scope, id, expires]))
  return {
    name, read,
    async save(text: string, minutes: number) {
      if (!text.trim() || text.length > 4000 || text.trimStart().startsWith('/') || ![15, 60].includes(minutes)) {
        throw new Error('Invalid offline text or delivery window')
      }
      const id = randomUuid()
      const expires = Date.now() + minutes * 60_000
      const iv = crypto.getRandomValues(new Uint8Array(12))
      const encrypted = await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: aad(id, expires) }, key, bytes.encode(text))
      if (read()) { return false }
      write({ id, expires, attempted: false, iv: encode(iv.buffer), ciphertext: encode(encrypted) })
      sweepOfflineRequests()
      return true
    },
    text(row: StoredRequest & { expired?: false }) {
      return crypto.subtle.decrypt({ name: 'AES-GCM', iv: decode(row.iv), additionalData: aad(row.id, row.expires) },
        key, decode(row.ciphertext)).then(plain => new TextDecoder().decode(plain))
    },
    claim(id: string, explicitRetry: boolean) {
      const row = read()
      if (!row || row.id !== id || row.expired || row.expires <= Date.now() || (row.attempted && !explicitRetry)) { return false }
      write({ ...row, attempted: true })
      return true
    },
    forget(id: string) {
      if (read()?.id === id) { sessionStorage.removeItem(name); changed() }
    }
  }
}
