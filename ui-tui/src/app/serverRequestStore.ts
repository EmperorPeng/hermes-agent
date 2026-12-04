import type { ServerRequest } from '@hermes/shared/json-rpc-channel'

// Live server→client requests (clarify, approval, sudo, …) keyed by request
// id. Overlay state keeps only the id; answering resolves the stored request
// so a re-delivered (`open_requests`) request with the same id reuses the
// same card. Module-level, like the overlay store: the gateway client and
// the Ink handlers share one instance per process.
const open = new Map<string, ServerRequest>()

export function rememberServerRequest(request: ServerRequest): void {
  open.set(request.id, request)
}

export function forgetServerRequest(id: string): void {
  open.delete(id)
}

/** Forget a card after sending. A dropped connection leaves the card available for replay. */
export function respondToServerRequest(id: string, result: Record<string, unknown>, onUndelivered?: () => void): boolean {
  const request = open.get(id)

  if (!request) {
    return false
  }

  if (request.respond(result) === false) {
    onUndelivered?.()

    return false
  }

  if (open.get(id) === request) { open.delete(id) }

  return true
}

export function hasOpenServerRequest(id: string): boolean {
  return open.has(id)
}

export function resetServerRequestsForTests(): void {
  open.clear()
}
