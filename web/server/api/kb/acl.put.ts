import { defineEventHandler, readBody, createError, getRequestHeader } from 'h3'
import { KB_MCP_BASE_URL } from '../../utils/kb-mcp-config'

/**
 * PUT /api/kb/acl — admin-only proxy that updates the kb-mcp tenant-ACL
 * configuration (enabled flag, tenants, bindings).
 *
 * Body: `{ enabled?: boolean, tenants?: Record<key, {label, roots: string[]}>,
 * bindings?: Record<principal, string[]> }` — provided sections REPLACE the
 * stored ones upstream (absent sections are left untouched).
 *
 * Same loopback trust model as /internal/ghr: kb-mcp verifies the forwarded
 * identity (via `x-kb-auth` / `x-kb-token`, never logged) and requires role
 * admin or the MCP service identity. Non-admin callers are rejected here with
 * 403 when auth is enabled; upstream 403 is passed through as 403.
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

  const body: any = (await readBody(event)) || {}
  // Whitelist the three mutable sections; only forward what the caller provided.
  const payload: Record<string, any> = {}
  if (body.enabled !== undefined && body.enabled !== null) payload.enabled = Boolean(body.enabled)
  if (body.tenants !== undefined && body.tenants !== null && typeof body.tenants === 'object') {
    payload.tenants = body.tenants
  }
  if (body.bindings !== undefined && body.bindings !== null && typeof body.bindings === 'object') {
    payload.bindings = body.bindings
  }
  if (Object.keys(payload).length === 0) {
    throw createError({ statusCode: 400, statusMessage: 'nothing to update: provide enabled, tenants or bindings' })
  }

  const authHeader = getRequestHeader(event, 'authorization') || ''
  const kbToken = getRequestHeader(event, 'x-kb-token') || ''
  const forwardHeaders: Record<string, string> = {}
  if (authHeader) forwardHeaders['x-kb-auth'] = authHeader
  if (kbToken) forwardHeaders['x-kb-token'] = kbToken

  try {
    return await $fetch(`${KB_MCP_BASE_URL}/internal/acl`, {
      method: 'PUT',
      body: payload,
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
