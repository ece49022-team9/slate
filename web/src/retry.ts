export const RETRY_FIRST_MS = 2_000
export const RETRY_LONGEST_MS = 30_000

export function retryDelay(attempt: number, random: () => number = Math.random): number {
  const base = Math.min(RETRY_LONGEST_MS, RETRY_FIRST_MS * 2 ** Math.max(0, Math.min(attempt, 16)))
  const spread = 0.8 + 0.4 * Math.min(1, Math.max(0, random()))
  return Math.round(Math.min(RETRY_LONGEST_MS, base * spread))
}

export type Clock = {
  set: (run: () => void, ms: number) => unknown
  clear: (handle: unknown) => void
}

export const realClock: Clock = {
  set: (run, ms) => setTimeout(run, ms),
  clear: handle => clearTimeout(handle as ReturnType<typeof setTimeout>),
}
