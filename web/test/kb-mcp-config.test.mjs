import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { stripTypeScriptTypes } from 'node:module'
import test from 'node:test'

const source = readFileSync(new URL('../server/utils/kb-mcp-config.ts', import.meta.url), 'utf8')

async function load(caseTag) {
  const url = `data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(source)).toString('base64')}#${caseTag}`
  return import(url)
}

test('resolves KB_MCP_HTTP_PORT override into loopback base URL', async () => {
  process.env.KB_MCP_HTTP_PORT = '18000'
  process.env.RAG_KB_MCP_PORT = ''
  const runtime = await load('override')
  assert.equal(runtime.KB_MCP_PORT, 18000)
  assert.equal(runtime.KB_MCP_BASE_URL, 'http://127.0.0.1:18000')
})

test('falls back to 8000 when no port env is set', async () => {
  delete process.env.KB_MCP_HTTP_PORT
  delete process.env.RAG_KB_MCP_PORT
  const runtime = await load('default')
  assert.equal(runtime.KB_MCP_PORT, 8000)
  assert.equal(runtime.KB_MCP_BASE_URL, 'http://127.0.0.1:8000')
})

test('invalid port env falls back to 8000', async () => {
  process.env.KB_MCP_HTTP_PORT = 'not-a-port'
  const runtime = await load('invalid')
  assert.equal(runtime.KB_MCP_PORT, 8000)
})
