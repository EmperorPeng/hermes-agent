import { randomUUID } from 'node:crypto'
import { invokeAdeleControl, selectedTarget, signedDigest, targetName, targetScope } from './adele-fleet-status'

export interface PassageSearch {
  profile: string; customer: string; project: string; query: string; cursor: string; scope?: string
}
interface Passage { file: string; paragraph: number; role: 'output' | 'source' | 'template'; excerpt: string | null }
interface Citation { task: string; approval: number; review: number; passages: Passage[]; more: boolean }
export type PassageResult = { state: 'unavailable' | 'target_changed' } |
  { state: 'available'; fleet: string; board: string; profile: string; tenant: string | null; customer: string; project: string;
    cards: Citation[]; skipped: number; scope: string; next: string | null }

const cursor = (v: unknown): v is string => typeof v === 'string' && /^(?:start|[1-9][0-9]{0,18}\.[0-9a-f]{64})$/.test(v)
const label = (v: unknown, limit: number): v is string => typeof v === 'string' && !!v && v.trim() === v &&
  [...v].length <= limit && !/[\p{C}\p{Zl}\p{Zp}]/u.test(v)
const event = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v > 0

export async function searchDocumentPassages(userData: string, s: PassageSearch): Promise<PassageResult> {
  if (!s || !label(s.profile, 256) || !label(s.customer, 128) || !label(s.project, 128) ||
      !label(s.query, 512) || !cursor(s.cursor) || (s.cursor !== 'start' && !s.scope)) { return { state: 'unavailable' } }
  const target = await selectedTarget(userData)
  if ('state' in target) { return { state: 'unavailable' } }
  const scope = targetScope(target)
  if (s.scope !== undefined && scope !== s.scope) { return { state: 'target_changed' } }
  const body = { fleet_id: target.fleet_id, request_id: randomUUID(), profile: s.profile, customer: s.customer,
    project: s.project, query: s.query, cursor: s.cursor }
  try {
    const { code, envelope } = await invokeAdeleControl(target, 'document-passages', [], body.request_id, JSON.stringify(body))
    const r = envelope.result
    if (code !== 0 || envelope.outcome !== 'available' || r?.state !== 'available' || r.request_id !== body.request_id ||
        r.fleet_id !== body.fleet_id || r.profile !== body.profile || r.response_to !== signedDigest(body) ||
        typeof r.board !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(r.board) ||
        !(r.tenant === null || r.tenant === '' || label(r.tenant, 256)) || !Number.isSafeInteger(r.skipped) || r.skipped < 0 ||
        !Array.isArray(r.cards) || r.cards.length > 5 || !(r.next === null || (cursor(r.next) && r.next !== 'start' && r.cards.length === 5))) {
      return { state: 'unavailable' }
    }
    const cards: Citation[] = []
    let before = s.cursor === 'start' ? Infinity : Number(s.cursor.split('.')[0])
    for (const card of r.cards) {
      if (!targetName(card?.task) || !event(card.approval) || card.approval >= before || !event(card.review) ||
          card.review >= card.approval || typeof card.more !== 'boolean' || !Array.isArray(card.passages) ||
          card.passages.length < 1 || card.passages.length > 3) { return { state: 'unavailable' } }
      before = card.approval
      const passages: Passage[] = []
      for (const hit of card.passages) {
        if (!label(hit?.file, 255) || /[/\\]/.test(hit.file) || !/\.docx$/i.test(hit.file) ||
            !event(hit.paragraph) || !['source', 'template', 'output'].includes(hit.role) ||
            !(hit.excerpt === null || label(hit.excerpt, 121))) { return { state: 'unavailable' } }
        passages.push({ file: hit.file, paragraph: hit.paragraph, role: hit.role, excerpt: hit.excerpt })
      }
      cards.push({ task: card.task, approval: card.approval, review: card.review, more: card.more, passages })
    }
    if (r.next !== null && !r.next.startsWith(String(before) + '.')) { return { state: 'unavailable' } }
    const current = await selectedTarget(userData)
    if ('state' in current || targetScope(current) !== scope) { return { state: 'target_changed' } }
    return { state: 'available', fleet: target.fleet_id, board: r.board, profile: s.profile, tenant: r.tenant,
      customer: s.customer, project: s.project, cards, skipped: r.skipped, scope, next: r.next }
  } catch { return { state: 'unavailable' } }
}
