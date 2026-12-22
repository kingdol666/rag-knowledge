import { defineEventHandler, readBody, createError, getRequestHeader, setResponseStatus } from 'h3'
import { KB_MCP_BASE_URL } from '../../utils/kb-mcp-config'
import { classifyGhrError } from '../../utils/ghr-error'

/**
 * POST /api/search/hier
 *
 * Web proxy for the one public retrieval policy: GHR v2 (kb_hier_search).
 * Calls the loopback-only /internal/ghr endpoint exposed by the kb-mcp SSE
 * server (port resolved via KB_MCP_HTTP_PORT / RAG_KB_MCP_PORT, default 8000,
 * see web/server/utils/kb-mcp-config.ts), so the UI and MCP callers execute
 * the exact same implementation. No user-supplied URL is accepted. Retired
 * vector / two-stage / hybrid modes are not proxied.
 *
 * GHR v2.4 additions:
 *  - forwards the tenant-ACL / diagnostics knobs (scope_discovery, gate_mode,
 *    rerank, …) when the caller supplies them — defaults stay server-side;
 *  - forwards the caller's credential via `x-kb-auth` (Authorization header
 *    value verbatim, plus `x-kb-token` when that is what the caller used) so
 *    kb-mcp can resolve the real user identity for ACL enforcement. The
 *    credential is never logged;
 *  - surfaces an upstream 403 `scope_forbidden` as a structured 403 payload
 *    (error/detail/scope) instead of the generic upstream-failure message.
 *
 * RAG-02 error semantics: when kb-mcp is unreachable, times out, or answers
 * 5xx, the response carries a machine-readable degraded payload
 * (`degraded:true`, `code`, `retryable`, `message`) instead of a bare h3
 * error. A genuine empty result set (200 + hits=[] + degraded:false) stays
 * distinct from an upstream failure.
 */
export default defineEventHandler(async (event): Promise<unknown> => {
  const body = (await readBody(event)) || {}
  const query = String(body.query ?? '').trim()
  if (!query) {
    throw createError({ statusCode: 400, statusMessage: 'query is required' })
  }
  const payload: Record<string, any> = {
    query,
    kb_scope: String(body.kb_scope ?? body.kb_id ?? '').trim(),
    top_k: Number(body.top_k ?? body.topK ?? 12),
    candidate_cap: Number(body.candidate_cap ?? body.top_k ?? body.topK ?? 12),
    stage1_top_k: Number(body.stage1_top_k ?? 20),
    stage2_top_k: Number(body.stage2_top_k ?? 5),
  }
  // Forward the governed GHR knobs when a caller supplies them. Defaults stay
  // server-side (strict scope, absolute+relative gate, secondary-doc cap).
  for (const key of [
    'score_threshold', 'enable_graph_expansion', 'route_top_docs',
    'escalate_below', 'enable_escalation', 'max_chunk_chars',
    'result_relative_cutoff', 'result_min_score', 'scope_policy',
    'secondary_doc_chunk_cap', 'confidence_threshold',
    // GHR v2.4 tenant-ACL + retrieval-diagnostics knobs
    'scope_discovery', 'discovery_top_k', 'gate_mode',
    'adaptive_k', 'adaptive_z_min', 'answerability_weight',
    'rerank', 'rerank_min_score',
  ]) {
    if (body[key] !== undefined && body[key] !== null && body[key] !== '') {
      payload[key] = body[key]
    }
  }
  // Identity forwarding for tenant ACL: pass the caller's own credential
  // (verbatim) so kb-mcp resolves the real principal. Never logged.
  const authHeader = getRequestHeader(event, 'authorization') || ''
  const kbToken = getRequestHeader(event, 'x-kb-token') || ''
  const forwardHeaders: Record<string, string> = {}
  if (authHeader) forwardHeaders['x-kb-auth'] = authHeader
  if (kbToken) forwardHeaders['x-kb-token'] = kbToken
  try {
    return await $fetch(`${KB_MCP_BASE_URL}/internal/ghr`, {
      method: 'POST',
      body: payload,
      headers: forwardHeaders,
      timeout: 180_000,
    })
  } catch (error: any) {
    const upstreamData: any = error?.data && typeof error.data === 'object' ? error.data : null
    const upstreamStatus = Number(error?.statusCode || error?.response?.status || 0)
    // ACL denial (403 scope_forbidden): answer with the structured payload as
    // the response body (not a thrown h3 error, whose envelope would nest it
    // under `data`) so the UI and HTTP integrators get the documented contract.
    if (upstreamStatus === 403 || upstreamData?.error === 'scope_forbidden') {
      setResponseStatus(event, 403)
      return {
        success: false,
        status: 403,
        error: 'scope_forbidden',
        detail: String(upstreamData?.detail || upstreamData?.message || error?.message || 'requested scope is not allowed for this account').slice(0, 500),
        scope: upstreamData?.scope ?? null,
      }
    }
    // RAG-02: structured degraded payload for unreachable / timeout / 5xx.
    const info = classifyGhrError(error)
    setResponseStatus(event, info.status)
    return {
      success: false,
      degraded: true,
      code: info.code,
      retryable: info.retryable,
      message: info.message,
      status: info.status,
    }
  }
})
