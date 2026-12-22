/**
 * Normalize tool names emitted by the two supported MCP adapters.
 *
 * Claude's SDK keeps the server/tool separator explicit:
 *   mcp__kb-mcp__kb_list
 * OMP flattens server ids into underscore-delimited namespaces. The managed
 * plugin's directory and server are both kb-mcp, so its names look like:
 *   mcp__kb_mcp_kb_mcp_kb_list
 * Older direct-server names also remain supported:
 *   mcp__kb_mcp_kb_list
 *
 * Match the complete kb-mcp server namespace, not a loose `kb` substring, so
 * unrelated MCP servers (for example `mcp__other__kb_list`) never count as KB
 * retrieval. The returned name is canonical for telemetry and guard logic;
 * callers that dispatch tools must retain the original emitted name.
 */
export function normalizeKbMcpToolName(name: unknown): string | null {
  if (typeof name !== 'string') return null

  const claudePrefix = 'mcp__kb-mcp__'
  // OMP 18.12.2's installed source namespaces a plugin MCP server as
  // `${plugin}:${server}` before createMCPToolName sanitizes it and joins the
  // parts with one underscore. With plugin dir `kb-mcp` and server `kb-mcp`,
  // the real server namespace is `kb_mcp_kb_mcp`.
  const ompPluginPrefix = 'mcp__kb_mcp_kb_mcp_'
  const ompLegacyPrefix = 'mcp__kb_mcp_'
  if (name.startsWith(claudePrefix)) {
    return name.length > claudePrefix.length ? name : null
  }

  // Check the plugin namespace first. Its `kb_mcp_` segment is server
  // identity, not part of the real MCP tool name. A legacy tool beginning
  // `kb_mcp_` is inherently ambiguous with the plugin spelling; no current
  // kb-mcp tool has that prefix, so prefer the managed plugin namespace.
  const ompPrefix = name.startsWith(ompPluginPrefix)
    ? ompPluginPrefix
    : name.startsWith(ompLegacyPrefix)
      ? ompLegacyPrefix
      : null
  if (!ompPrefix) return null

  const toolName = name.slice(ompPrefix.length)
  // The family check is deliberately anchored after the exact server
  // namespace. It rejects names from unrelated MCP servers that merely contain
  // `kb`, while allowing the distinct kb/soul/experience tool names exposed by
  // the kb-mcp server.
  if (!/^(?:(?:kb|soul|experience|fs|parse)_[a-z0-9_]+|backend_status)$/.test(toolName)) return null
  return `${claudePrefix}${toolName}`
}

export function isKbMcpTool(name: unknown): boolean {
  return normalizeKbMcpToolName(name) !== null
}

/**
 * OMP 18.12.2 mounts MCP tools as `xd://` virtual devices: the model invokes
 * the native read/write tools with `path: "xd://mcp__kb_mcp_<tool>"` (observed
 * verbatim in rpc toolcall frames), so the frame's tool name is `read`/`write`
 * while the real MCP tool lives in the arguments. Map such calls back to the
 * canonical kb-mcp tool name for tool cards and telemetry; returns null for
 * every other call shape.
 */
export function resolveOmpXdMcpToolName(name: unknown, args: unknown): string | null {
  if (typeof args !== 'object' || args === null) return null
  const path = (args as { path?: unknown }).path
  if (typeof path !== 'string') return null
  const match = /^xd:\/\/(mcp__[A-Za-z0-9_-]+)/.exec(path)
  if (!match) return null
  return normalizeKbMcpToolName(match[1])
}

/**
 * OMP ≥19.8 namespaces MCP servers with more than `mcp.namespaceThreshold`
 * tools (default 12) instead of mounting every tool directly. The model reaches
 * kb-mcp through an eval global or a bash tool command, so the outer tool_use
 * name is `eval`/`bash` while the real tool hides in the arguments (shapes
 * observed verbatim in omp 19.8.4 rpc frames, 2026-12-19):
 *   eval  { code:    "res = await kb_mcp.kb.hier_search(query=..., kb_scope=...)" }
 *   bash  { command: "mcp-kb_mcp kb hier_search -j '{...}'" }
 * The namespace is the sanitized server name; the dotted / blank-separated path
 * after it is the real tool name with its first underscore unfolded
 * (`kb_hier_search` → `kb.hier_search`; underscore-free tools such as
 * `backend_status` stay direct members). Joining the path segments with `_`
 * restores the tool name, which then goes through the same server-namespace
 * check as a direct `mcp__...` name, so other servers can never match.
 */
// Tool-name families that own underscore members (`kb_*`, `soul_*`, ...).
const OMP_NAMESPACE_FAMILIES = ['kb', 'soul', 'experience', 'fs', 'parse']
// Server namespaces (managed plugin `kb_mcp_kb_mcp`, direct `kb_mcp`) are
// spelled out in both patterns; the longer one is listed first.
const OMP_NAMESPACE_CALL = /\b(kb_mcp_kb_mcp|kb_mcp)((?:\.[a-z][a-z0-9_]*)+)\s*\(/g
const OMP_NAMESPACE_COMMAND = /(?:^|[\s;&|`"'(])mcp-(kb_mcp_kb_mcp|kb_mcp)((?:\s+[a-z][a-z0-9_]*)+)/g

function pushUnique(out: string[], seen: Set<string>, canonical: string | null): void {
  if (canonical && !seen.has(canonical)) {
    seen.add(canonical)
    out.push(canonical)
  }
}

function extractOmpNamespacedKbTools(text: string, out: string[], seen: Set<string>): void {
  for (const m of text.matchAll(OMP_NAMESPACE_CALL)) {
    const path = m[2].split('.').filter(Boolean)
    pushUnique(out, seen, path.length ? normalizeKbMcpToolName(`mcp__${m[1]}_${path.join('_')}`) : null)
  }
  for (const m of text.matchAll(OMP_NAMESPACE_COMMAND)) {
    // `<server> <family> <rest> ...` carries the tool in its first two tokens;
    // anything after the path is a positional argument, never part of the name.
    const tokens = m[2].trim().split(/\s+/)
    const path = tokens.length >= 2 && OMP_NAMESPACE_FAMILIES.includes(tokens[0])
      ? tokens.slice(0, 2)
      : tokens.slice(0, 1)
    pushUnique(out, seen, normalizeKbMcpToolName(`mcp__${m[1]}_${path.join('_')}`))
  }
}

/**
 * OMP can also execute kb-mcp tools through its native bash/eval/read tools,
 * passing the real MCP tool name inside the arguments — either spelled out
 * (`mcp__kb_mcp_kb_hier_search`, 18.x) or folded into the server namespace
 * (`kb_mcp.kb.hier_search(...)`, `mcp-kb_mcp kb hier_search`, 19.8+; see
 * above). The outer tool_use name is then `bash`/`eval`/`read`, which hides
 * the KB call from telemetry and the zero-tool guard. Scan argument strings
 * for kb-mcp tool names and return their canonical forms; unrelated servers
 * stay filtered by normalizeKbMcpToolName.
 */
export function extractKbMcpToolsFromValue(value: unknown, depth = 0): string[] {
  if (value == null || depth > 4) return []
  if (typeof value === 'string') {
    const out: string[] = []
    const seen = new Set<string>()
    const matches = value.matchAll(/mcp__[A-Za-z0-9_-]+/g)
    for (const m of matches) {
      pushUnique(out, seen, normalizeKbMcpToolName(m[0]))
    }
    extractOmpNamespacedKbTools(value, out, seen)
    return out
  }
  if (Array.isArray(value)) {
    return value.flatMap(v => extractKbMcpToolsFromValue(v, depth + 1))
  }
  if (typeof value === 'object') {
    return Object.values(value as Record<string, unknown>)
      .flatMap(v => extractKbMcpToolsFromValue(v, depth + 1))
  }
  return []
}

export function filterKbMcpTools(names: readonly string[]): string[] {
  return names.flatMap((name) => {
    const normalized = normalizeKbMcpToolName(name)
    return normalized ? [normalized] : []
  })
}

/** Apply the chat endpoint's retrieval-success guard and telemetry contract. */
export function evaluateKbRetrieval(
  names: readonly string[],
  answer: string,
  success: boolean,
  retrievalRequired: boolean,
): { success: boolean; code?: 'KB_TOOLS_NOT_READY' | 'KB_NO_RETRIEVAL'; toolCalls: string[]; toolCallCount: number } {
  const toolCalls = filterKbMcpTools(names)
  if (retrievalRequired && !toolCalls.length && success) {
    return {
      success: false,
      code: answer.includes('KB_TOOLS_NOT_READY') ? 'KB_TOOLS_NOT_READY' : 'KB_NO_RETRIEVAL',
      toolCalls,
      toolCallCount: 0,
    }
  }
  return { success, toolCalls, toolCallCount: toolCalls.length }
}

/** Whether a caller's allowlist explicitly asks for a kb-mcp tool. */
export function requestsKbMcp(names: readonly string[]): boolean {
  return names.some(isKbMcpTool)
}
