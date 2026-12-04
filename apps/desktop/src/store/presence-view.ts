/**
 * Which session this window is presenting, and the live connection a submit for it would use.
 *
 * Read-only by construction: it never dials, resumes, creates or binds anything. It resolves the
 * same pair a submit does: `use-prompt-actions/submit.ts` checks the routed stored session against
 * the bound runtime before it sends, and `submission-destination.ts` captures the owner with
 * `knownOwnerForSession`. An exact route owner is sent on directly; any other owner is handed to
 * the window's session dispatcher, which decides the owner again (`sessionRpcOwner`, where the
 * runtime's own events can name another connection), so that decision is the one used here. It
 * answers "nothing in view" wherever the composer would first have to resume or create one.
 */

import { registryBackendScopeKey } from '@hermes/shared'

import { sessionRpcOwner } from '@/app/contrib/session-rpc-dispatcher'

import { $gateway, gatewayRouteState } from './gateway'
import { $primaryGatewayRoute } from './gateway-primary-route'
import { isPrimaryRider } from './gateway-shared-route'
import type { PresenceChannel, PresenceView } from './presence'
import { isSessionOwnerRoute, type SessionOwnerScope, sessionRpcNeedsProfileRoute } from './session-request-router'
import { knownOwnerForSession } from './session-states'
import { boundRuntimeInView, boundVisibleTile, presenceTilePane } from './visible-chat'

/** The open socket a request for this owner would ride, or `undefined` when the backend could not
 *  tell this session from another one: a profile riding the shared primary socket is told apart only
 *  by a `profile` param, which a report does not carry. */
function ownerChannel(owner: SessionOwnerScope): PresenceChannel | null | undefined {
  // An unknown owner is the composer's ambient dispatcher.
  if (!sessionRpcNeedsProfileRoute(owner)) {
    return $gateway.get()
  }

  const connectionId = isSessionOwnerRoute(owner) ? owner.connectionId : null
  const profile = isSessionOwnerRoute(owner) ? owner.profile : String(owner)
  const route = gatewayRouteState(connectionId, profile)
  const primary = { connectionId: $primaryGatewayRoute.get().connectionId, gateway: route.gateway }

  if (isPrimaryRider(registryBackendScopeKey(connectionId, profile), primary)) {
    return undefined
  }

  return route.gateway
}

export function presenceView(): PresenceView {
  const tilePane = presenceTilePane()
  const bound = tilePane ? boundVisibleTile(tilePane) : boundRuntimeInView()

  if (!bound) {
    return { channel: $gateway.get(), kind: 'none' }
  }

  // Captured with the stored id first, exactly as the composer captures its destination; only an
  // exact route skips the dispatcher's own decision.
  const captured = knownOwnerForSession(bound.storedId)
  // A foreground tile can belong to another connection, including one with the same profile name.
  // An unbound or ambiguous tile must never borrow the main conversation's channel.
  if (tilePane && !isSessionOwnerRoute(captured)) { return { kind: 'unroutable' } }
  const owner = isSessionOwnerRoute(captured) ? captured : sessionRpcOwner(bound.storedId, bound.runtimeId)
  const channel = ownerChannel(owner)

  return channel === undefined ? { kind: 'unroutable' } : { channel, kind: 'session', sessionId: bound.runtimeId }
}
