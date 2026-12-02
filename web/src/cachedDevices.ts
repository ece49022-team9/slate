import type { Device } from './api.ts'
import { readCachedDevices, writeCachedDevices } from './pwa.ts'

export function withDevice(devices: Device[], device: Device): Device[] {
  return devices.some(item => item.id === device.id)
    ? devices.map(item => item.id === device.id ? { ...item, ...device } : item)
    : [...devices, device]
}

export function rememberDevice(device: Device): void {
  writeCachedDevices(withDevice(readCachedDevices()?.devices ?? [], device))
}

export function forgetDevice(id: string): void {
  const cached = readCachedDevices()
  if (cached) writeCachedDevices(cached.devices.filter(item => item.id !== id))
}
