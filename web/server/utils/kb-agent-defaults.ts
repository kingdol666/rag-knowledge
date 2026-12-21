/**
 * Defaults for the outward-facing KB agent API (POST /api/kb/agent/chat,
 * GET /api/kb/agent/meta).
 *
 * R9 fix (P-04): the default harness used to be hard-coded to `claude`. On
 * hosts where the Claude Agent SDK proxy (ANTHROPIC_BASE_URL) is not running
 * every default call failed with ECONNREFUSED while the machine-installed
 * `omp` engine worked. The default is now configurable per deployment via
 * `KB_AGENT_DEFAULT_HARNESS` (default `omp`).
 */
export const DEFAULT_KB_AGENT_HARNESS = (process.env.KB_AGENT_DEFAULT_HARNESS || 'omp').trim() || 'omp'
export const DEFAULT_KB_AGENT_PERMISSION = 'bypassPermissions'