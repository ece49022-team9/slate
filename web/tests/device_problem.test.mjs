import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { ApiError } from '../src/api.ts'
import { deviceProblem } from '../src/deviceProblem.ts'

test('only a 404 says the Slate is not on the account', () => {
  const gone = deviceProblem(new ApiError(404, 'No such Slate'))
  assert.equal(gone.missing, true)
  assert.equal(gone.heading, 'This Slate isn’t on your account')
})

test('a 500 says the page could not load, never that the Slate is gone', () => {
  const broken = deviceProblem(new ApiError(500, 'Internal Server Error'))
  assert.equal(broken.missing, false)
  assert.equal(broken.heading, 'Couldn’t load this Slate')
  assert.match(broken.message, /\(500\)/)
  assert.doesNotMatch(broken.message, /Internal Server Error/)
})

test('every status other than 404 is a load problem with a message to show', () => {
  fc.assert(fc.property(fc.integer({ min: 400, max: 599 }), fc.string(), (status, said) => {
    fc.pre(status !== 404)
    const problem = deviceProblem(new ApiError(status, said))
    assert.equal(problem.missing, false)
    assert.doesNotMatch(problem.heading, /isn’t on your account/)
    assert.ok(problem.message.trim().length > 0)
    if (status < 500 && said.trim()) assert.equal(problem.message, said.trim())
  }))
})

test('a failure that is not from the service still reads as a load problem', () => {
  const odd = deviceProblem(new TypeError(''))
  assert.equal(odd.missing, false)
  assert.match(odd.message, /Try again/)
})
