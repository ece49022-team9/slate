import { call } from '../api.ts'

export type TaskStatus = 'pending' | 'successful' | 'failed' | 'unverified'

export type TaskVerification = {
  status: TaskStatus
  result: string
  reason: string | null
  evidence: string | null
}

export type RecentTask = {
  id: string
  title: string
  request: string
  kind: 'background' | 'scheduled'
  status: TaskStatus
  state: string
  summary: string
  has_screen?: boolean
  verification: TaskVerification
  created_at: number
  ended_at: number
}

export type ActiveTask = {
  id: string
  title: string
  request: string
  kind: 'background' | 'scheduled'
  status: 'pending'
  state: string
  created_at: number
  updated_at: number
}

export type TaskHistoryResponse = {
  tasks: RecentTask[]
  active: ActiveTask[]
}

export const taskHistory = {
  list: () => call<TaskHistoryResponse>('GET', '/owner/tasks'),
}

export function taskScreenUrl(taskId: string): string {
  return `/api/owner/tasks/${encodeURIComponent(taskId)}/screen.png`
}

export function statusLabel(status: TaskStatus): string {
  if (status === 'successful') return 'Successful'
  if (status === 'failed') return 'Failed'
  if (status === 'unverified') return 'Unverified'
  return 'Pending'
}

export function statusDot(status: TaskStatus): 'good' | 'bad' | 'warn' | 'working' {
  if (status === 'successful') return 'good'
  if (status === 'failed') return 'bad'
  if (status === 'unverified') return 'warn'
  return 'working'
}

export function relativeTime(epochSeconds: number, nowMs: number = Date.now()): string {
  const diff = Math.max(0, Math.floor(nowMs / 1000 - epochSeconds))
  if (diff < 60) return 'Just now'
  const minutes = Math.floor(diff / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.floor(hours / 24)
  return `${days}d ago`
}
