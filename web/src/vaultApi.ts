import { call } from './api.ts'

export type VaultKind = 'login' | 'secret'

export type VaultItem = {
  id: string
  kind: VaultKind
  label: string
  site: string
  username: string
  key_name: string
  notes: string
  masked_preview: string
  created_at: number
  updated_at: number
}

export type VaultList = {
  items: VaultItem[]
}

export type VaultVerifyResult = {
  ok: boolean
  length: number
}

export type CreateVaultItem =
  | {
      kind: 'login'
      label: string
      site: string
      username: string
      secret: string
      notes?: string
    }
  | {
      kind: 'secret'
      label: string
      key_name: string
      secret: string
      notes?: string
    }

export async function listVault(): Promise<VaultItem[]> {
  const data = await call<VaultList>('GET', '/owner/vault')
  return data.items
}

export function createVaultItem(input: CreateVaultItem): Promise<VaultItem> {
  return call<VaultItem>('POST', '/owner/vault', input)
}

export function deleteVaultItem(id: string): Promise<void> {
  return call<void>('DELETE', `/owner/vault/${encodeURIComponent(id)}`)
}

export function verifyVaultItem(id: string): Promise<VaultVerifyResult> {
  return call<VaultVerifyResult>('POST', `/owner/vault/${encodeURIComponent(id)}/verify`)
}
