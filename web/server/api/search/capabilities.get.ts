import { defineEventHandler } from 'h3'

/**
 * GET /api/search/capabilities — retrieval policy capability declaration (RAG-03).
 *
 * Advertises the single public retrieval policy (GHR v2), its active lanes and
 * governed features, and the retired lanes that are intentionally not proxied.
 * This is a static declaration; it does not run a search.
 */
export default defineEventHandler(async () => {
  return {
    success: true,
    policy: 'ghr-v2',
    version: '2.3.2',
    lanes: ['keyword', 'bm25', 'vector', 'graph'],
    features: [
      'tenant_acl',
      'strict_scope',
      'scope_discovery',
      'content_gate',
      'guarded_escalation',
      'rerank',
      'answerability',
      'citation_contract',
    ],
    retired: ['vector', 'two-stage', 'hybrid'],
    endpoints: {
      hier: 'POST /api/search/hier',
      keyword: 'GET /api/kb/search',
      reindex: 'POST /api/search/reindex',
      capabilities: 'GET /api/search/capabilities',
    },
  }
})
