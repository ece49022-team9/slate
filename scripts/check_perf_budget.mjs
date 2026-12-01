import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'

const ROOT = join(import.meta.dirname, '..')
const DIST = join(ROOT, 'web/dist')
const ASSETS = join(DIST, 'assets')

export const BUDGETS = {
  entryJsRawBytes: 45_000,
  entryJsBrBytes: 15_000,
  indexHtmlRawBytes: 14_000,
  indexHtmlBrBytes: 3_800,
  criticalFontsBytes: 22_000,
  initialWireBytes: 40_000,
  portalGzBytes: 6_500,
  lighthouseMinScore: 98,
  mobileFcpMs: 750,
  mobileLcpMs: 1_400,
  maxCls: 0.01,
  qemuStepsMs: {
    connect_pair_ms: 600,
    link_total_ms: 250,
    scan_ms: 200,
    reaching_poll_wait_ms: 200,
    first_turn_detect_ms: 200,
    total_e2e_ms: 2_200,
  },
}

const CRITICAL_FONTS = [
  'InterTight-400.woff2',
  'InterTight-500.woff2',
  'FragmentMono-400.woff2',
]

function sizeOf(filePath) {
  return statSync(filePath).size
}

export function checkBuildBudgets(rootDir = ROOT) {
  const dist = join(rootDir, 'web/dist')
  const assets = join(dist, 'assets')
  const failures = []

  const htmlPath = join(dist, 'index.html')
  const htmlBrPath = `${htmlPath}.br`
  const htmlGzPath = `${htmlPath}.gz`
  if (!existsSync(htmlPath)) throw new Error('Missing web/dist/index.html; run npm --prefix web run build')

  const htmlRaw = sizeOf(htmlPath)
  if (!existsSync(htmlBrPath) || !existsSync(htmlGzPath)) {
    failures.push('index.html missing precompressed .br or .gz sidecar')
  }
  const htmlBr = existsSync(htmlBrPath) ? sizeOf(htmlBrPath) : htmlRaw
  if (htmlRaw > BUDGETS.indexHtmlRawBytes) {
    failures.push(`index.html raw ${htmlRaw} B > budget ${BUDGETS.indexHtmlRawBytes} B`)
  }
  if (htmlBr > BUDGETS.indexHtmlBrBytes) {
    failures.push(`index.html.br ${htmlBr} B > budget ${BUDGETS.indexHtmlBrBytes} B`)
  }

  const assetFiles = readdirSync(assets)
  const cssFiles = assetFiles.filter(f => f.endsWith('.css'))
  if (cssFiles.length > 0) {
    failures.push(`Render-blocking stylesheet emitted instead of inlined: ${cssFiles.join(', ')}`)
  }

  const entryJs = assetFiles.find(f => /^index-[^.]+\.js$/.test(f))
  if (!entryJs) {
    failures.push('Missing entry JS bundle web/dist/assets/index-*.js')
  }
  let entryRaw = 0
  let entryBr = 0
  if (entryJs) {
    const full = join(assets, entryJs)
    const br = `${full}.br`
    const gz = `${full}.gz`
    entryRaw = sizeOf(full)
    if (!existsSync(br) || !existsSync(gz)) {
      failures.push(`${entryJs} missing .br or .gz sidecar`)
    }
    entryBr = existsSync(br) ? sizeOf(br) : entryRaw
    if (entryRaw > BUDGETS.entryJsRawBytes) {
      failures.push(`${entryJs} raw ${entryRaw} B > budget ${BUDGETS.entryJsRawBytes} B`)
    }
    if (entryBr > BUDGETS.entryJsBrBytes) {
      failures.push(`${entryJs}.br ${entryBr} B > budget ${BUDGETS.entryJsBrBytes} B`)
    }
  }

  for (const jsFile of assetFiles.filter(f => f.endsWith('.js'))) {
    const full = join(assets, jsFile)
    if (!existsSync(`${full}.br`) || !existsSync(`${full}.gz`)) {
      failures.push(`Chunk ${jsFile} missing precompressed sidecar`)
    }
    const code = readFileSync(full, 'utf8')
    if (/assets\/[^"'`]+\.css/.test(code)) {
      failures.push(`Chunk ${jsFile} references removed CSS asset`)
    }
  }

  let criticalFonts = 0
  for (const font of CRITICAL_FONTS) {
    const full = join(dist, 'fonts', font)
    if (!existsSync(full)) failures.push(`Missing critical font ${font}`)
    else criticalFonts += sizeOf(full)
  }
  if (criticalFonts > BUDGETS.criticalFontsBytes) {
    failures.push(`Critical fonts ${criticalFonts} B > budget ${BUDGETS.criticalFontsBytes} B`)
  }

  const initialWire = htmlBr + entryBr + criticalFonts
  if (initialWire > BUDGETS.initialWireBytes) {
    failures.push(`Initial cold wire payload ${initialWire} B > budget ${BUDGETS.initialWireBytes} B`)
  }

  const swPath = join(dist, 'sw.js')
  const sw = readFileSync(swPath, 'utf8')
  if (!sw.includes('cache.match(SHELL_URL)')) {
    failures.push('sw.js is not serving navigation cache-first from SHELL_URL')
  }
  if (sw.includes('icon-512.png') || sw.includes('icon-maskable-512.png')) {
    failures.push('sw.js precache should skip large 512px icons')
  }

  const portalPath = join(rootDir, 'firmware/main/portal_setup.cpp')
  const portal = readFileSync(portalPath, 'utf8')
  const gzMatch = portal.match(/PORTAL_HTML_GZ\[\]\s*=\s*\{([^}]+)\}/s)
  let portalGz = 0
  if (!gzMatch) {
    failures.push('firmware/main/portal_setup.cpp missing pre-gzipped PORTAL_HTML_GZ')
  } else {
    portalGz = (gzMatch[1].match(/0x[0-9a-fA-F]{2}/g) || []).length
    if (portalGz > BUDGETS.portalGzBytes) {
      failures.push(`PORTAL_HTML_GZ ${portalGz} B > budget ${BUDGETS.portalGzBytes} B`)
    }
  }
  if (!portal.includes('/api/bootstrap')) {
    failures.push('firmware/main/portal_setup.cpp missing /api/bootstrap single-request path')
  }

  return {
    ok: failures.length === 0,
    failures,
    metrics: {
      htmlRaw,
      htmlBr,
      entryRaw,
      entryBr,
      criticalFonts,
      initialWire,
      portalGz,
    },
  }
}

export function checkLighthouseReport(report) {
  const failures = []
  const perf = Math.round((report.categories?.performance?.score ?? 0) * 100)
  const fcp = report.audits?.['first-contentful-paint']?.numericValue ?? Infinity
  const lcp = report.audits?.['largest-contentful-paint']?.numericValue ?? Infinity
  const cls = report.audits?.['cumulative-layout-shift']?.numericValue ?? Infinity
  if (perf < BUDGETS.lighthouseMinScore) failures.push(`Lighthouse perf ${perf} < ${BUDGETS.lighthouseMinScore}`)
  if (fcp > BUDGETS.mobileFcpMs) failures.push(`Lighthouse FCP ${Math.round(fcp)} ms > ${BUDGETS.mobileFcpMs} ms`)
  if (lcp > BUDGETS.mobileLcpMs) failures.push(`Lighthouse LCP ${Math.round(lcp)} ms > ${BUDGETS.mobileLcpMs} ms`)
  if (cls > BUDGETS.maxCls) failures.push(`Lighthouse CLS ${cls} > ${BUDGETS.maxCls}`)
  return { ok: failures.length === 0, failures, metrics: { perf, fcp, lcp, cls } }
}

export function checkQemuStepTimings(timings) {
  const failures = []
  for (const [key, limit] of Object.entries(BUDGETS.qemuStepsMs)) {
    const value = timings[key]
    if (typeof value !== 'number') {
      failures.push(`Missing QEMU metric ${key}`)
    } else if (value > limit) {
      failures.push(`QEMU ${key} ${value} ms > budget ${limit} ms`)
    }
  }
  return { ok: failures.length === 0, failures }
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const args = process.argv.slice(2)
  const build = checkBuildBudgets()
  const failures = [...build.failures]
  const lhIdx = args.indexOf('--lighthouse-json')
  if (lhIdx >= 0 && args[lhIdx + 1]) {
    const lh = checkLighthouseReport(JSON.parse(readFileSync(args[lhIdx + 1], 'utf8')))
    failures.push(...lh.failures)
  }
  const qemuIdx = args.indexOf('--qemu-json')
  if (qemuIdx >= 0 && args[qemuIdx + 1]) {
    const q = checkQemuStepTimings(JSON.parse(readFileSync(args[qemuIdx + 1], 'utf8')))
    failures.push(...q.failures)
  }
  if (failures.length > 0) {
    for (const f of failures) console.error(`perf budget failed: ${f}`)
    process.exit(1)
  }
  const m = build.metrics
  console.log(
    `slate.perf.budget ok: entry=${m.entryRaw}B (${m.entryBr}B br), html=${m.htmlRaw}B (${m.htmlBr}B br), fonts=${m.criticalFonts}B, wire=${m.initialWire}B, portal=${m.portalGz}B gz`,
  )
}
