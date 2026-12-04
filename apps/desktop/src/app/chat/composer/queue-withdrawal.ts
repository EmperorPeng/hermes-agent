import type { HermesGateway } from '@/hermes'
import type { Translations } from '@/i18n'
import { notify, notifyError } from '@/store/notifications'
import { knownOwnerForSession, requestForOwnedSession } from '@/store/session-states'

import { cancelQueuedPrompt, discardLostPrompt } from './discard-lost-prompt'

type Copy = Translations['composer']
type Receipt = { admission_id?: string; ref?: { session_id?: string }; status?: string; outcome?: string }
const pendingByGateway = new WeakMap<HermesGateway, Set<string>>()

function withdrawalMessage(raw: unknown, sessionId: string, admissionId: string, copy: Copy) {
  const receipt = raw as Receipt | null
  if (receipt?.admission_id !== admissionId || receipt.ref?.session_id !== sessionId) { return null }
  switch (receipt.status) {
    case 'queued': return copy.queueStillQueued
    case 'started': return copy.queueStillRunning
    case 'unknown': return copy.queueWithdrawalUnknown
    case 'terminal':
      switch (receipt.outcome) {
        case 'cancelled': return copy.queueWithdrawalCancelled
        case 'interrupted': return copy.queueWithdrawalInterrupted
        case 'completed': return copy.queueWithdrawalCompleted
        case 'failed': return copy.queueWithdrawalFailedTurn
        case 'rejected': return copy.queueWithdrawalRejected
        default: return copy.queueWithdrawalEnded
      }
    default: return null
  }
}

/** A lost cancel reply is not a failed cancel. Ask for the same admission's receipt once;
 * never repeat the control or remove the server's queue row on the strength of a click. */
export async function withdrawQueueCard(
  gateway: HermesGateway | null | undefined, queueKey: string, runtimeId: string | null | undefined,
  admissionId: string, lost: boolean, copy: Copy
) {
  if (!gateway) {
    notify({ kind: 'warning', message: copy.queueWithdrawalOffline })
    return
  }
  const sessionId = runtimeId ?? queueKey
  const route = () => JSON.stringify(knownOwnerForSession(queueKey) ?? null)
  const originalRoute = route()
  const key = JSON.stringify([originalRoute, queueKey, sessionId, admissionId])
  const pending = pendingByGateway.get(gateway) ?? new Set<string>()
  if (pending.has(key)) { return }
  pending.add(key)
  pendingByGateway.set(gateway, pending)
  const request = gateway.request.bind(gateway)
  try {
    let reply: unknown
    try {
      const withdraw = lost ? discardLostPrompt : cancelQueuedPrompt
      reply = await withdraw(sessionId, queueKey, admissionId, request)
    } catch (error) {
      const reason = (error as { data?: { reason?: string } } | null)?.data?.reason
      if (reason === 'permission_denied' || reason === 'profile_mismatch' || reason === 'invalid_params') {
        notifyError(error, copy.queueCancelFailed)
        return
      }
    }

    let message = withdrawalMessage(reply, sessionId, admissionId, copy)
    if (!message && route() === originalRoute) {
      try {
        const receipt = await requestForOwnedSession(queueKey, request, 'prompt.receipt', {
          session_id: sessionId, admission_id: admissionId
        })
        if (route() === originalRoute) { message = withdrawalMessage(receipt, sessionId, admissionId, copy) }
      } catch { /* A disconnected owner cannot confirm which state it committed. */ }
    }
    notify({ kind: message ? 'info' : 'warning', message: message ?? copy.queueWithdrawalUnconfirmed })
  } finally {
    pending.delete(key)
  }
}
