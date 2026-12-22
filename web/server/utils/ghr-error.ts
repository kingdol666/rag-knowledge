/**
 * Structured GHR upstream error classification (RAG-02).
 *
 * Previously a kb-mcp unreachable / timed-out / 5xx condition was surfaced as a
 * generic h3 `createError(502)` with no machine-readable body, and the UI fell
 * through to the "no results" empty state. This module turns the raw $fetch /
 * h3 error into a typed, retryable-aware payload the web layer can judge:
 *
 *   - `GHR_UNAVAILABLE`     kb-mcp connection refused / reset / unreachable
 *   - `UPSTREAM_TIMEOUT`    upstream did not answer in time
 *   - `GHR_UPSTREAM_ERROR`  upstream answered with a 5xx
 *   - `SCOPE_FORBIDDEN`     403 (handled by its own structured branch)
 *
 * A genuine empty result set (HTTP 200, hits=[]) must never be routed here.
 */

export type GhrErrorCode =
  | 'GHR_UNAVAILABLE'
  | 'UPSTREAM_TIMEOUT'
  | 'GHR_UPSTREAM_ERROR'
  | 'SCOPE_FORBIDDEN'
  | 'UNKNOWN'

export interface GhrErrorInfo {
  code: GhrErrorCode
  status: number
  retryable: boolean
  degraded: boolean
  message: string
}

const TIMEOUT_CODES = new Set([
  'ETIMEDOUT',
  'ECONNRESET',
  'UND_ERR_CONNECT_TIMEOUT',
  'UND_ERR_HEADERS_TIMEOUT',
  'UND_ERR_BODY_TIMEOUT',
  'ABORT_ERR',
])

const UNAVAILABLE_CODES = new Set([
  'ECONNREFUSED',
  'ENOTFOUND',
  'EHOSTUNREACH',
  'ENETUNREACH',
  'EAI_AGAIN',
])

function upstreamStatus(error: any): number {
  return Number(
    error?.statusCode || error?.response?.status || error?.status || 0,
  )
}

function isTimeoutError(error: any): boolean {
  const code = String(error?.code || '')
  if (TIMEOUT_CODES.has(code)) return true
  const name = String(error?.name || '')
  return name === 'TimeoutError' || name === 'AbortError'
}

/** Classify a raw fetch/h3 error into a structured GHR error payload. */
export function classifyGhrError(error: any): GhrErrorInfo {
  const status = upstreamStatus(error)
  const upstreamData: any = error?.data && typeof error.data === 'object' ? error.data : null
  const rawMessage = String(
    upstreamData?.detail || upstreamData?.message || error?.message || error || 'GHR search failed',
  ).slice(0, 500)

  if (status === 403 || upstreamData?.error === 'scope_forbidden') {
    return {
      code: 'SCOPE_FORBIDDEN',
      status: 403,
      retryable: false,
      degraded: false,
      message: rawMessage,
    }
  }

  if (status >= 500) {
    return {
      code: 'GHR_UPSTREAM_ERROR',
      status,
      retryable: true,
      degraded: true,
      message: rawMessage,
    }
  }

  if (isTimeoutError(error)) {
    return {
      code: 'UPSTREAM_TIMEOUT',
      status: status || 504,
      retryable: true,
      degraded: true,
      message: rawMessage,
    }
  }

  const code = String(error?.code || '')
  if (UNAVAILABLE_CODES.has(code) || status === 0 || status === 502 || status === 503) {
    return {
      code: 'GHR_UNAVAILABLE',
      status: status || 502,
      retryable: true,
      degraded: true,
      message: rawMessage,
    }
  }

  return {
    code: 'UNKNOWN',
    status: status || 502,
    retryable: true,
    degraded: true,
    message: rawMessage,
  }
}
