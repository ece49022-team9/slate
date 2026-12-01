import assert from 'node:assert/strict'
import { test } from 'node:test'
import { writeWithRetry } from '../src/setup/transports.ts'

const busy = () => Object.assign(new Error('GATT operation failed for unknown reason.'), { name: 'NotSupportedError' })

test('a write Slate refuses while busy is retried with a growing wait', async () => {
  const waits = []
  let calls = 0
  const characteristic = { writeValueWithResponse: async () => { if (++calls < 3) throw busy() } }
  await writeWithRetry(characteristic, new Uint8Array(4), async ms => { waits.push(ms) })
  assert.equal(calls, 3)
  assert.deepEqual(waits, [150, 300])
})

test('a write still refused after five tries, or failing for another reason, is not retried further', async () => {
  let calls = 0
  await assert.rejects(writeWithRetry({ writeValueWithResponse: async () => { calls++; throw busy() } }, new Uint8Array(1), async () => {}), /unknown reason/)
  assert.equal(calls, 5)
  calls = 0
  const denied = Object.assign(new Error('Authentication failed'), { name: 'SecurityError' })
  await assert.rejects(writeWithRetry({ writeValueWithResponse: async () => { calls++; throw denied } }, new Uint8Array(1), async () => {}), /Authentication/)
  assert.equal(calls, 1)
})
