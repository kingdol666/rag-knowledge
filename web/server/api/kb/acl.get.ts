import { defineEventHandler, createError, getRequestHeader } from 'h3'
import { KB_MCP_BASE_URL } from '../../utils/kb-mcp-config'

/**
 * GET /api/kb/acl — admin-only proxy to the kb-mcp tenant-ACL endpoint.
 *
 * Calls the loopback-only /internal/acl endpoint (port resolved via
 * kb-mcp-config, same trust model as /internal/ghr). kb-mcp verifies the forwarded identity itself
 * (role admin or the MCP service identity), so the web layer forwards the
 * caller's own credential verbatim via `x-kb-auth` (plus `x-kb-token` when
 * that is what the caller used) and never logs it. When auth is enabled the
 * middleware has already verified the caller, so non-admin users are rejected
 * here with 403; otherwise kb-mcp remains the enforcement point.
 * Upstream 403 is passed through as 403.
 */
export default defineEventHandler(async (event): Promise<unknown> => {
  const authUser = event.context.authUser as { id: string; username: string; role: string } | undefined
  if (authUser && authUser.role !== 'admin') {
    throw createError({
      statusCode: 403,
      statusMessage: 'Forbidden',
      data: { success: false, error: 'forbidden', message: 'admin role required' },
    })
  }

  const authHeader = getRequestHeader(event, 'authorization') || ''
  const kbToken = getRequestHeader(event, 'x-kb-token') || ''
  const forwardHeaders: Record<string, string> = {}
  if (authHeader) forwardHeaders['x-kb-auth'] = authHeader
  if (kbToken) forwardHeaders['x-kb-token'] = kbToken

  try {
    return await $fetch(`${KB_MCP_BASE_URL}/internal/acl`, {
      method: 'GET',
      headers: forwardHeaders,
      timeout: 30_000,
    })
  } catch (error: any) {
    const upstreamData: any = error?.data && typeof error.data === 'object' ? error.data : null
    const upstreamStatus = Number(error?.statusCode || error?.response?.status || 0)
    if (upstreamStatus === 403) {
      throw createError({
        statusCode: 403,
        statusMessage: 'Forbidden',
        data: {
          success: false,
          status: 403,
          error: String(upstreamData?.error || 'forbidden'),
          message: String(upstreamData?.detail || upstreamData?.message || error?.message || 'admin role required').slice(0, 500),
        },
      })
    }
    throw createError({
      statusCode: Number(upstreamStatus || 502),
      statusMessage: `ACL service unavailable: ${String(error?.message || error).slice(0, 200)}`,
    })
  }
})
