import { defineEventHandler, getQuery, createError } from 'h3'
import { getKbSearchService } from '~/server/services/kb-search-service'
import { coerceKbQuery } from '~/server/utils/kb-payload'

/**
 * GET /api/kb/search?query=xxx&top_k=10 — cross-KB keyword search.
 *
 * RAG-03 scope semantics: a supplied unknown `kb_id` returns a structured
 * 404 (`KB_NOT_FOUND`) instead of an empty hit list; the response echoes a
 * `scope` receipt `{ kb_id, resolved }` so callers can tell an empty result
 * from a rejected/nonexistent scope.
 */
export default defineEventHandler(async (event) => {
  const query = coerceKbQuery(getQuery(event))
  const q = (query.query as string || '').trim()
  const topK = Number(query.top_k) || 10
  const kbId = (query.kb_id as string || '').trim()

  if (!q) {
    throw createError({ statusCode: 400, statusMessage: 'query is required' })
  }

  const service = getKbSearchService()
  const scope = await service.resolveKbScope(kbId)

  if (kbId && !scope.resolved) {
    throw createError({
      statusCode: 404,
      statusMessage: 'knowledge base not found',
      data: { success: false, error: 'KB_NOT_FOUND', kb_id: kbId },
    })
  }

  const hits = await service.searchAll(q, topK, kbId || undefined)
  return {
    success: true,
    query: q,
    kb_id: kbId || null,
    scope: { kb_id: kbId || null, resolved: scope.resolved },
    count: hits.length,
    hits,
  }
})
