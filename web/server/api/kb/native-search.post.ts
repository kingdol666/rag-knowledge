import { defineEventHandler, readBody, getHeader, createError, setResponseStatus, getRequestURL } from 'h3'

/**
 * POST /api/kb/native-search
 *
 * One-shot native HMRS retrieval: the KB system's own agent runs the full
 * ladder (catalogue → shelf → document → source read) and returns a single
 * answer. External hosts (AgentWorkShop rag-bridge) call this instead of
 * orchestrating individual retrieval steps.
 *
 * Request : { query, kb_id?, timeout_ms? }
 * Response: { success: true, answer, tools_used, ... }
 *           { success: false, stage: 'validation'|'engine'|'timeout', error }
 *
 * Implementation reuses /api/kb/agent/chat (same engine, skills and MCP
 * toolset) and maps its `reply` to `answer`. Forwarding the caller's bearer
 * token keeps the web auth middleware in force for the inner call.
 */
export default defineEventHandler(async (event) => {
  const body = (await readBody(event)) || {}
  const query = String(body.query ?? '').trim()
  const kbId = String(body.kb_id ?? '').trim()
  const timeoutMs = Math.min(Math.max(Number(body.timeout_ms) || 170_000, 1_000), 600_000)

  if (!query) {
    setResponseStatus(event, 400)
    return { success: false, stage: 'validation', error: 'query is required' }
  }

  const scopeHint = kbId
    ? `限定知识库范围：kb_id=${kbId}。先用 kb_get_documents 确认该库，再做逐级检索。`
    : '未限定知识库；先用 kb_list 定位相关书架，再做逐级检索。'
  const prompt = [
    '请使用知识库逐级检索流程回答下面的问题。',
    scopeHint,
    '必须读取原文后再作答；找不到证据时如实说明，不要编造。',
    `问题：${query}`,
  ].join('\n')

  const authorization = getHeader(event, 'authorization') || ''
  const origin = getRequestURL(event).origin
  try {
    const reply = await $fetch<Record<string, any>>(`${origin}/api/kb/agent/chat`, {
      method: 'POST',
      headers: authorization ? { authorization } : {},
      body: {
        prompt,
        harness: body.harness || undefined,
        permission: body.permission || undefined,
        mode: 'sync',
        timeout_ms: timeoutMs,
      },
      timeout: timeoutMs + 30_000,
    })

    if (reply?.success === true) {
      const answer = String(reply.reply ?? reply.answer ?? reply.partial_text ?? '').trim()
      if (!answer) {
        return {
          success: false,
          stage: 'engine',
          error: 'agent returned an empty answer',
          tools_used: reply.tools_used || [],
        }
      }
      return {
        success: true,
        answer,
        tools_used: reply.tools_used || [],
        engine: reply.engine,
        session_id: reply.session_id,
        duration_ms: reply.duration_ms,
        num_turns: reply.num_turns,
        stop_reason: reply.stop_reason,
      }
    }
    return {
      success: false,
      stage: reply?.stage === 'timeout' ? 'timeout' : 'engine',
      error: String(reply?.error || 'agent turn failed'),
      partial_text: reply?.partial_text,
      tools_used: reply?.tools_used || [],
    }
  } catch (error: any) {
    const status = Number(error?.statusCode || error?.status || 500)
    if (status === 401 || status === 403) {
      throw createError({ statusCode: status, statusMessage: 'unauthorized' })
    }
    const timedOut = status === 504 || /timeout/i.test(String(error?.message || ''))
    return {
      success: false,
      stage: timedOut ? 'timeout' : 'engine',
      error: String(error?.data?.error || error?.message || error).slice(0, 400),
    }
  }
})
