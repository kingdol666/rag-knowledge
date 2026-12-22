import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { stripTypeScriptTypes } from 'node:module'
import test from 'node:test'

const source = readFileSync(new URL('../server/utils/ghr-error.ts', import.meta.url), 'utf8')
const runtime = await import(`data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(source)).toString('base64')}`)
const { classifyGhrError } = runtime

test('connection refused is classified GHR_UNAVAILABLE and retryable', () => {
  const info = classifyGhrError({ code: 'ECONNREFUSED', message: 'connect ECONNREFUSED 127.0.0.1:8000' })
  assert.equal(info.code, 'GHR_UNAVAILABLE')
  assert.equal(info.retryable, true)
  assert.equal(info.degraded, true)
  assert.equal(info.status, 502)
  assert.ok(info.message.length > 0)
})

test('timeout errors are classified UPSTREAM_TIMEOUT and retryable', () => {
  const info = classifyGhrError({ code: 'ETIMEDOUT', message: 'request timed out' })
  assert.equal(info.code, 'UPSTREAM_TIMEOUT')
  assert.equal(info.retryable, true)
  assert.equal(info.degraded, true)
  assert.equal(info.status, 504)
})

test('upstream 5xx is classified GHR_UPSTREAM_ERROR and retryable', () => {
  const info = classifyGhrError({ statusCode: 500, message: 'internal server error' })
  assert.equal(info.code, 'GHR_UPSTREAM_ERROR')
  assert.equal(info.retryable, true)
  assert.equal(info.degraded, true)
  assert.equal(info.status, 500)
})

test('403 scope denial is SCOPE_FORBIDDEN and not retryable', () => {
  const viaStatus = classifyGhrError({ statusCode: 403, data: { error: 'scope_forbidden' } })
  assert.equal(viaStatus.code, 'SCOPE_FORBIDDEN')
  assert.equal(viaStatus.retryable, false)
  assert.equal(viaStatus.degraded, false)
  assert.equal(viaStatus.status, 403)

  const viaBody = classifyGhrError({ response: { status: 403 }, data: { error: 'scope_forbidden', detail: 'denied' } })
  assert.equal(viaBody.code, 'SCOPE_FORBIDDEN')
  assert.equal(viaBody.retryable, false)
  assert.equal(viaBody.message, 'denied')
})

test('bare transport failure without status is treated as unavailable', () => {
  const info = classifyGhrError({ message: 'boom' })
  assert.equal(info.code, 'GHR_UNAVAILABLE')
  assert.equal(info.retryable, true)
  assert.equal(info.degraded, true)
})

test('unexpected non-5xx status degrades but stays retryable as UNKNOWN', () => {
  const info = classifyGhrError({ statusCode: 418, message: 'teapot' })
  assert.equal(info.code, 'UNKNOWN')
  assert.equal(info.retryable, true)
  assert.equal(info.degraded, true)
  assert.equal(info.status, 418)
})
