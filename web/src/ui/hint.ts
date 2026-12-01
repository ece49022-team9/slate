import { useEffect, useSyncExternalStore } from 'react'
import { currentHint, pushHint, subscribeHint } from '../connection.ts'

export function useOfflineHint(text: string): void {
  useEffect(() => (text ? pushHint(text) : undefined), [text])
}

export function useHint(): string {
  return useSyncExternalStore(subscribeHint, currentHint, currentHint)
}
