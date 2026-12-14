import { defineEventHandler, getQuery, createError } from 'h3'
import { getKbSearchService } from '~/server/services/kb-search-service'
import { coerceKbQuery } from '~/server/utils/kb-payload'

/** GET /api/kb/search?query=xxx&top_k=10 — cross-KB keyword search. */
export default defineEventHandler(async (event) => {
  const query = coerceKbQuery(getQuery(event))
  const q = (query.query as string || '').trim()
  const topK = Number(query.top_k) || 10
  const kbId = (query.kb_id as string || '').trim()

  if (!q) {
    throw createError({ statusCode: 400, statusMessage: 'query is required' })
  }

  const service = getKbSearchService()
  const hits = await service.searchAll(q, topK, kbId || undefined)
  return { success: true, query: q, kb_id: kbId || null, count: hits.length, hits }
})
