/**
 * Service-token resolution for Nitro routes that call the backend with raw
 * `fetch` instead of the global `$fetch`.
 *
 * Why this exists (measured live 2026-12-12): the backend-auth Nitro plugin
 * only wraps `$fetch`, so raw-fetch callers sent no Authorization header at
 * all and every guarded backend endpoint answered 401. Because `fetch`
 * resolves on 401 (it does not throw), those cleanup/reindex calls were
 * logged as successes while nothing was cleaned up — e.g. document-delete
 * vector chunks stayed in ChromaDB, and soul distillation failed outright.
 *
 * Token order: the dedicated service token from `.env` first (what the
 * backend's verify_token expects), then the loop-auth user token as a
 * fallback. Each candidate is retried on 401 before giving up.
 */
import { existsSync, readFileSync } from 'fs'
import { getDynamicAuthConfig, resolveMonorepoPath } from './dynamic-config'

export function backendServiceTokens(): string[] {
  const out: string[] = []
  try {
    const t = getDynamicAuthConfig().token
    if (t) out.push(t)
  } catch { /* ignore */ }
  try {
    const p = resolveMonorepoPath('storage/loop-auth.json')
    if (existsSync(p)) {
      const j = JSON.parse(readFileSync(p, 'utf-8'))
      if (j?.token) out.push(String(j.token))
    }
  } catch { /* ignore */ }
  return [...new Set(out.filter(Boolean))]
}

export async function fetchBackendWithAuth(url: string, init?: RequestInit): Promise<Response> {
  const tokens = backendServiceTokens()
  const list = tokens.length ? tokens : ['']
  let last: Response | undefined
  for (const token of list) {
    const headers = new Headers(init?.headers)
    if (token) headers.set('Authorization', `Bearer ${token}`)
    const res = await fetch(url, { ...init, headers })
    if (res.status !== 401) return res
    last = res
  }
  return last as Response
}
