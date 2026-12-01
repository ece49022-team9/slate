import { ApiError } from './api.ts'

export type DeviceProblem = { missing: boolean; heading: string; message: string }

export function deviceProblem(failure: unknown): DeviceProblem {
  if (failure instanceof ApiError && failure.status === 404) {
    return { missing: true, heading: 'This Slate isn’t on your account', message: 'It may have been removed. Your other Slates are under Your Slates.' }
  }
  const status = failure instanceof ApiError ? failure.status : 0
  const said = String((failure as Error)?.message ?? '').trim()
  const message = status >= 500 || !said
    ? `Slate’s service ran into a problem${status ? ` (${status})` : ''}. Your Slate is fine. Try again in a moment.`
    : said
  return { missing: false, heading: 'Couldn’t load this Slate', message }
}
