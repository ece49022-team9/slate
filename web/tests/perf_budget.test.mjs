import assert from 'node:assert/strict'
import test from 'node:test'
import { checkBuildBudgets, checkLighthouseReport, checkQemuStepTimings } from '../../scripts/check_perf_budget.mjs'

test('build perf budgets pass on built dist and portal firmware', () => {
  const result = checkBuildBudgets()
  assert.equal(result.ok, true, result.failures.join('; '))
  assert.ok(result.metrics.entryBr < 15_000)
  assert.ok(result.metrics.initialWire < 40_000)
  assert.ok(result.metrics.portalGz < 6_500)
})

test('lighthouse budget check passes fast reports and fails regressions', () => {
  const good = checkLighthouseReport({
    categories: { performance: { score: 1 } },
    audits: {
      'first-contentful-paint': { numericValue: 220 },
      'largest-contentful-paint': { numericValue: 410 },
      'cumulative-layout-shift': { numericValue: 0 },
    },
  })
  assert.equal(good.ok, true)

  const slow = checkLighthouseReport({
    categories: { performance: { score: 0.93 } },
    audits: {
      'first-contentful-paint': { numericValue: 1692 },
      'largest-contentful-paint': { numericValue: 3098 },
      'cumulative-layout-shift': { numericValue: 0.15 },
    },
  })
  assert.equal(slow.ok, false)
  assert.equal(slow.failures.length, 4)
})

test('qemu step budget check catches slow onboarding regressions', () => {
  const fast = checkQemuStepTimings({
    connect_pair_ms: 280,
    link_total_ms: 110,
    scan_ms: 60,
    reaching_poll_wait_ms: 40,
    first_turn_detect_ms: 30,
    total_e2e_ms: 1500,
  })
  assert.equal(fast.ok, true)

  const slow = checkQemuStepTimings({
    connect_pair_ms: 1850,
    link_total_ms: 92,
    scan_ms: 37,
    reaching_poll_wait_ms: 1110,
    first_turn_detect_ms: 780,
    total_e2e_ms: 5557,
  })
  assert.equal(slow.ok, false)
  assert.ok(slow.failures.length >= 4)
})
