/**
 * Unified kb-mcp HTTP endpoint configuration.
 *
 * The kb-mcp SSE server (the GHR retrieval lane) used to be referenced by a
 * hard-coded `127.0.0.1:8000` literal in every web/backend caller. Ports now
 * resolve from a single source, in order:
 *   1. RAG_KB_MCP_PORT (explicit RAG override)
 *   2. KB_MCP_HTTP_PORT (matches the kb-mcp server.py --http flag)
 *   3. 8000 (backwards-compatible default)
 *
 * The host stays loopback-only by design: no caller-supplied host entry exists
 * (SSRF guard). Only the port is configurable.
 */

const DEFAULT_KB_MCP_PORT = 8000

function resolvePort(): number {
  const raw = process.env.RAG_KB_MCP_PORT || process.env.KB_MCP_HTTP_PORT || ''
  const parsed = Number(raw)
  if (raw !== '' && Number.isFinite(parsed) && parsed > 0 && parsed < 65536) {
    return parsed
  }
  return DEFAULT_KB_MCP_PORT
}

/** Resolved kb-mcp HTTP/SSE port. */
export const KB_MCP_PORT = resolvePort()

/** Loopback base URL for the kb-mcp process (e.g. http://127.0.0.1:8000). */
export const KB_MCP_BASE_URL = `http://127.0.0.1:${KB_MCP_PORT}`
