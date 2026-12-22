import { ref } from 'vue'

/**
 * GHR v2 search result entry (mapped frontend format).
 *
 * The Web UI exposes ONE retrieval policy: GHR v2 (`kb_hier_search`). The
 * vector / two-stage / catalogue lanes are internal implementation details of
 * GHR and are not offered as independent UI modes.
 */
export interface HierSearchHit {
  doc_id: string
  doc_name: string
  kb_id: string
  kb_name: string
  path: string
  score: number
  rrf: number
  sources: string[]
  content_preview?: string
  description?: string
  tags?: string[]
  chunk_index?: number
  /** GHR v2.4 additive fields — all optional for older servers. */
  kb_path?: string
  answerability?: number
  answer_type_match?: boolean | null
  rerank_score?: number | null
  route_prior?: number | null
}

export interface HierSearchMeta {
  route: any | null
  retrieval: any | null
  scope: any | null
  policy: string
  fusion?: string
  confidence?: { level?: string; top_similarity?: number; threshold?: number } | null
  abstain_recommended?: boolean
}

/** GHR v2.4 retrieval diagnostics / tenant-ACL knobs (all optional). */
export interface HierSearchKnobs {
  rerank?: boolean
  gateMode?: 'fixed' | 'adaptive'
  scopeDiscovery?: 'auto' | 'off'
  discoveryTopK?: number
  adaptiveK?: number
  adaptiveZMin?: number
  answerabilityWeight?: number
  rerankMinScore?: number
}

export interface HierSearchResult extends HierSearchMeta {
  hits: HierSearchHit[]
  error?: string
  /** True when the upstream GHR lane was unreachable / timed out / 5xx. */
  degraded?: boolean
  /** True when the failure may be retried (upstream timeout/unavailable). */
  retryable?: boolean
  /** Full exportable GHR trace (v2.4); null when the server did not send one. */
  trace?: any | null
  /** HTTP status when the request failed (e.g. 403 scope_forbidden). */
  status?: number
  /** Structured error code from the server payload (e.g. 'scope_forbidden'). */
  errorCode?: string
  /** Human-readable detail from the server payload. */
  errorDetail?: string
  /** Scope object echoed by an ACL denial. */
  errorScope?: any | null
}

/**
 * KB info cache: kb_id / kb_path → { name, kb_id, path }
 * Avoids re-fetching catalog on every search
 */
let _kbCache: Map<string, { name: string; kb_id: string; path: string }> | null = null

async function _getKbLookup(): Promise<Map<string, { name: string; kb_id: string; path: string }>> {
  if (_kbCache && _kbCache.size > 0) return _kbCache
  _kbCache = new Map()
  try {
    const res = await $fetch<{ knowledgeBases: any[] }>('/api/kb/catalog')
    for (const kb of res.knowledgeBases || []) {
      const entry = { name: kb.name || kb.path, kb_id: kb.kbId, path: kb.path }
      _kbCache.set(kb.kbId, entry)
      if (kb.path) _kbCache.set(kb.path, entry)
    }
  } catch {
    // ignore — search still works without KB names
  }
  return _kbCache
}

/**
 * Document metadata cache: doc_path → { name, description, tags }
 * Cleared via invalidateDocCache() when KB structure changes
 */
let _docCache: Map<string, { name: string; description: string; tags: string[] }> | null = null

async function _getDocLookup(kbId?: string): Promise<Map<string, { name: string; description: string; tags: string[] }>> {
  if (_docCache && _docCache.size > 0) return _docCache
  _docCache = new Map()
  try {
    const lookup = await _getKbLookup()
    const kbs = kbId
      ? [lookup.get(kbId)].filter(Boolean)
      : Array.from(lookup.values())
    const seen = new Set<string>()
    for (const kb of kbs) {
      if (!kb || seen.has(kb.kb_id)) continue
      seen.add(kb.kb_id)
      try {
        const docsRes = await $fetch<{ documents: any[] }>('/api/kb/documents', {
          params: { kb_id: kb.kb_id },
        })
        for (const doc of docsRes.documents || []) {
          const dp = doc.path || ''
          if (dp) {
            _docCache.set(dp, {
              name: doc.name || dp.split(/[\\/]/).pop() || dp,
              description: doc.description || '',
              tags: doc.tags || [],
            })
          }
        }
      } catch {
        // skip KB on error
      }
    }
  } catch {
    // ignore
  }
  return _docCache
}

/**
 * GHR v2 knowledge-base search composable.
 *
 * One retrieval policy only: kb_hier_search (scope + catalogue route + three
 * chunk lanes + guarded escalation + verbatim citation contract).
 */
export const useKbAdvancedSearch = () => {
  const loading = ref(false)
  const error = ref<string | null>(null)

  const hierSearch = async (
    query: string,
    opts: { topK?: number; kbId?: string } & HierSearchKnobs = {}
  ): Promise<HierSearchResult> => {
    loading.value = true
    error.value = null
    const empty: HierSearchResult = {
      hits: [], route: null, retrieval: null, scope: null, policy: 'ghr-v2',
      fusion: undefined, confidence: null, abstain_recommended: false,
      trace: null, errorScope: null,
    }
    // GHR v2.4 knobs — only sent when explicitly set, so server defaults apply.
    const knobs: Record<string, any> = {}
    if (opts.rerank !== undefined) knobs.rerank = opts.rerank
    if (opts.gateMode) knobs.gate_mode = opts.gateMode
    if (opts.scopeDiscovery) knobs.scope_discovery = opts.scopeDiscovery
    if (opts.discoveryTopK !== undefined && opts.discoveryTopK !== null) knobs.discovery_top_k = opts.discoveryTopK
    if (opts.adaptiveK !== undefined && opts.adaptiveK !== null) knobs.adaptive_k = opts.adaptiveK
    if (opts.adaptiveZMin !== undefined && opts.adaptiveZMin !== null) knobs.adaptive_z_min = opts.adaptiveZMin
    if (opts.answerabilityWeight !== undefined && opts.answerabilityWeight !== null) knobs.answerability_weight = opts.answerabilityWeight
    if (opts.rerankMinScore !== undefined && opts.rerankMinScore !== null) knobs.rerank_min_score = opts.rerankMinScore
    try {
      const res = await $fetch<any>('/api/search/hier', {
        method: 'POST',
        body: {
          query,
          kb_scope: opts.kbId || '',
          top_k: opts.topK ?? 12,
          candidate_cap: opts.topK ?? 12,
          stage1_top_k: 20,
          stage2_top_k: 5,
          ...knobs,
        },
      })
      if (res?.success === false) {
        throw Object.assign(new Error(String(res?.error || 'GHR search failed')), {
          statusCode: Number(res?.status || 0),
          data: res,
        })
      }
      const kbLookup = await _getKbLookup()
      const docLookup = await _getDocLookup(opts.kbId || undefined)
      const raw = Array.isArray(res?.results) ? res.results : []
      const hits = raw.map((r: any): HierSearchHit => {
        const dp = String(r.doc_path || r.path || '').replace(/\\/g, '/')
        const kid = r.kb_id || ''
        const kbInfo = kbLookup.get(kid) || (dp ? kbLookup.get(dp.split('/')[0]) : null)
        const docInfo = docLookup.get(dp)
        return {
          doc_id: r.doc_id || '',
          doc_name: docInfo?.name || r.doc_name || (dp ? dp.split('/').pop() || dp : ''),
          kb_id: kid,
          kb_name: kbInfo?.name || r.kb_name || kid,
          path: dp,
          score: Number(r.score || 0),
          rrf: Number(r.rrf || 0),
          sources: Array.isArray(r.sources) ? r.sources : [],
          content_preview: String(r.content || r.content_preview || '').slice(0, 600),
          description: docInfo?.description || r.description || '',
          tags: docInfo?.tags || r.tags || [],
          chunk_index: r.chunk_index,
          // GHR v2.4 additive per-hit evidence (absent on older servers)
          kb_path: r.kb_path ? String(r.kb_path).replace(/\\/g, '/') : undefined,
          answerability: typeof r.answerability === 'number' ? r.answerability : undefined,
          answer_type_match: typeof r.answer_type_match === 'boolean' ? r.answer_type_match
            : (r.answer_type_match === null ? null : undefined),
          rerank_score: r.rerank_score === undefined || r.rerank_score === null ? null : Number(r.rerank_score),
          route_prior: r.route_prior === undefined || r.route_prior === null ? null : Number(r.route_prior),
        }
      })
      return {
        hits,
        route: res?.route || null,
        retrieval: res?.retrieval || null,
        scope: res?.scope || null,
        policy: res?.policy || 'ghr-v2',
        fusion: res?.fusion || res?.retrieval?.fusion || '',
        confidence: res?.confidence || null,
        abstain_recommended: Boolean(res?.abstain_recommended),
        trace: res?.trace || null,
      }
    } catch (err: any) {
      const status = Number(err?.statusCode || err?.response?.status || err?.data?.status || 0)
      const data = err?.data && typeof err.data === 'object' ? err.data : null
      const code = String(
        data?.code || data?.error || (status === 403 ? 'scope_forbidden' : ''),
      )
      const degraded = Boolean(data?.degraded)
      // 403 scope denial is not retryable; upstream unavailable/timeout/5xx are.
      const retryable = data?.retryable === undefined ? status !== 403 : Boolean(data.retryable)
      error.value = String(data?.detail || data?.message || err?.message || 'GHR search failed')
      return {
        ...empty,
        error: error.value || undefined,
        degraded,
        retryable,
        status: status || undefined,
        errorCode: code || undefined,
        errorDetail: data?.detail ? String(data.detail) : undefined,
        errorScope: data?.scope || null,
      }
    } finally {
      loading.value = false
    }
  }

  /** Rebuild vector index + graph. */
  const reindex = async (opts: { kbId?: string; force?: boolean } = {}): Promise<any> => {
    loading.value = true
    error.value = null
    try {
      const res = await $fetch<{ success: boolean; message?: string; stats?: any }>('/api/search/reindex', {
        method: 'POST',
        body: {
          kb_id: opts.kbId || '',
          force: opts.force ?? false,
        },
      })
      _docCache = null
      return res
    } catch (err: any) {
      error.value = err.message || 'Rebuild index failed'
      throw err
    } finally {
      loading.value = false
    }
  }

  /** Search documents by tag (management/metadata lookup, not content retrieval). */
  const searchByTag = async (tag: string, kbId?: string): Promise<any[]> => {
    loading.value = true
    error.value = null
    try {
      const params: Record<string, string> = { tag }
      if (kbId) params.kb_id = kbId
      const res = await $fetch<{ documents?: any[] }>('/api/kb/documents/by-tag', { params })
      return res.documents || []
    } catch (err: any) {
      error.value = err.message || 'Tag search failed'
      return []
    } finally {
      loading.value = false
    }
  }

  /** Fetch all tags. */
  const fetchAllTags = async (): Promise<string[]> => {
    try {
      const res = await $fetch<{ tags?: string[] }>('/api/kb/tags')
      return res.tags || []
    } catch {
      error.value = 'Failed to fetch tags'
      return []
    }
  }

  return {
    loading,
    error,
    hierSearch,
    reindex,
    searchByTag,
    fetchAllTags,
  }
}
