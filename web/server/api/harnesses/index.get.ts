/**
 * GET /api/harnesses
 *
 * Unified harness catalog for the chat UI dropdown + harness hub page.
 * Merges two sources:
 *  - Python backend GET /api/v1/meditation/harnesses (authoritative: registry,
 *    probe, credentials, env checklist, version, resolved command)
 *  - Web-layer chat metadata (~/server/utils/harness-catalog.ts: transport,
 *    per-harness REAL permission modes, HITL support)
 *
 * When the backend is unreachable, availability falls back to a local
 * filesystem PATH scan so the dropdown still renders (degraded, flagged).
 *
 * Response: { success, backend_reachable, default, count, harnesses: [...] }
 * Each item: { id, label, description, homepage, installed, available,
 *              version, resolved_command, models, capabilities, requires_env,
 *              credentials, issues, hint, transport, hitl, chat,
 *              permissionModes, defaultMode, historyMode, promptLimitChars, notes }
 */
import { defineEventHandler } from 'h3'
import { getDynamicBackendUrl } from '~/server/utils/dynamic-config'
import {
  HARNESS_CHAT_CATALOG,
  resolveCommandLocal,
} from '~/server/utils/harness-catalog'

interface BackendHarness {
  id: string
  label: string
  description: string
  homepage: string
  process_model: string
  capabilities: Record<string, boolean>
  requires_env: string[]
  notes: string
  models: string[]
  installed: boolean
  available?: boolean
  version?: string
  resolved_command?: string | null
  credentials?: Record<string, any>
  issues?: string[]
  hint?: string
}

// R9 fix (P-10): the Python backend probes every engine CLI (`--version`,
// 2-10s each) on a cold cache. The old 20s timeout aborted before the backend
// answered, so this endpoint reported `backend_reachable:false` on cold/warm
// boundaries. Now: 45s timeout, 60s positive cache (per backend URL), 5s
// negative cache and single-flight de-duplication of concurrent callers.
type BackendPayload = { default?: string; harnesses?: BackendHarness[] }
const BACKEND_TIMEOUT_MS = 45_000
const BACKEND_CACHE_TTL_MS = 60_000
const BACKEND_NEGATIVE_TTL_MS = 5_000
let backendCache: { at: number; url: string; ok: boolean; payload: BackendPayload | null } | null = null
let backendInflight: { url: string; promise: Promise<BackendPayload | null> } | null = null

async function fetchBackendHarnesses(backendUrl: string): Promise<BackendPayload | null> {
  if (backendCache && backendCache.url === backendUrl) {
    const age = Date.now() - backendCache.at
    if (backendCache.ok && age < BACKEND_CACHE_TTL_MS) return backendCache.payload
    if (!backendCache.ok && age < BACKEND_NEGATIVE_TTL_MS) return null
  }
  if (backendInflight && backendInflight.url === backendUrl) return backendInflight.promise
  const promise = (async (): Promise<BackendPayload | null> => {
    try {
      const payload = await $fetch<BackendPayload>(`${backendUrl}/api/v1/meditation/harnesses`, {
        timeout: BACKEND_TIMEOUT_MS,
      })
      backendCache = { at: Date.now(), url: backendUrl, ok: true, payload }
      return payload
    } catch {
      backendCache = { at: Date.now(), url: backendUrl, ok: false, payload: null }
      return null
    } finally {
      if (backendInflight && backendInflight.promise === promise) backendInflight = null
    }
  })()
  backendInflight = { url: backendUrl, promise }
  return promise
}

export default defineEventHandler(async () => {
  const backendUrl = getDynamicBackendUrl()
  const backendPayload = await fetchBackendHarnesses(backendUrl)

  const backendById = new Map<string, BackendHarness>()
  for (const h of backendPayload?.harnesses || []) backendById.set(h.id, h)

  const chatIds = new Set(Object.keys(HARNESS_CHAT_CATALOG))
  const ids: string[] = [...chatIds]
  // Registry entries without a web chat adapter still appear (hub shows them,
  // chat flag=false) — e.g. future registry additions.
  for (const h of backendPayload?.harnesses || []) {
    if (!ids.includes(h.id)) ids.push(h.id)
  }

  const harnesses = ids.map((id) => {
    const b = backendById.get(id)
    const meta = HARNESS_CHAT_CATALOG[id]
    const installed = b ? !!b.installed : !!resolveCommandLocal(meta?.command || '')
    const available = b
      ? (b.available !== undefined ? !!b.available : (!!b.installed && !(b.issues || []).length))
      : installed // degraded: can't see credentials/env when backend is down
    return {
      id,
      label: b?.label || meta?.label || id,
      description: b?.description || meta?.notes || '',
      homepage: b?.homepage || '',
      installed,
      available,
      version: b?.version || '',
      resolved_command: b?.resolved_command || null,
      models: b?.models || [''],
      capabilities: b?.capabilities || {},
      requires_env: b?.requires_env || [],
      credentials: b?.credentials || null,
      issues: b?.issues || [],
      hint: b?.hint || '',
      notes: meta?.notes || b?.notes || '',
      // Registry entries without a web chat adapter (e.g. heuristic) have no
      // chat transport — 'oneshot' would be misleading.
      transport: meta?.transport || 'none',
      hitl: !!meta?.hitl,
      chat: !!meta?.chat,
      permissionModes: meta?.permissionModes || [],
      defaultMode: meta?.defaultMode || 'default',
      historyMode: meta?.historyMode || 'server-replay',
      promptLimitChars: meta?.promptLimitChars || 0,
    }
  })

  return {
    success: true,
    backend_reachable: !!backendPayload,
    default: backendPayload?.default || 'omp',
    count: harnesses.length,
    harnesses,
  }
})
