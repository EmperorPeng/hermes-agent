/** Decode the owner's prompt receipt or the legacy queue's resolved count. */
export function approvalReceiptStatus(reply: unknown, requestId?: string | null): 'resolved' | 'already_resolved' {
  if (reply && typeof reply === 'object') {
    if ('status' in reply) {
      if ('prompt_id' in reply && reply.prompt_id === requestId &&
          (reply.status === 'resolved' || reply.status === 'already_resolved')) {
        return reply.status
      }
    } else if ('resolved' in reply && typeof reply.resolved === 'number' &&
               Number.isSafeInteger(reply.resolved) && reply.resolved >= 0) {
      return reply.resolved === 0 ? 'already_resolved' : 'resolved'
    }
  }
  throw new Error('Gateway did not confirm the approval decision for this prompt')
}
