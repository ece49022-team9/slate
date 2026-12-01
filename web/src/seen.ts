import type { Device } from './api.ts'

export function seen(device: Device): string {
  if (device.online) return 'Online'
  if (!device.last_seen_at) return 'Not online yet'
  const minutes = Math.round((Date.now() / 1000 - device.last_seen_at) / 60)
  if (minutes < 1) return 'Offline, seen just now'
  if (minutes < 60) return `Offline, seen ${minutes} min ago`
  const hours = Math.round(minutes / 60)
  if (hours < 48) return `Offline, seen ${hours} h ago`
  return `Offline, seen ${Math.round(hours / 24)} days ago`
}
