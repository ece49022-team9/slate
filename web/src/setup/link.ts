import { command, caLines, failure, parse, type Hello, type JoinFailure, type JoinRequest, type Network, type Reply, type SavedNetwork } from './protocol.ts'
import type { Transport } from './transports.ts'

export type JoinStep = 'joining' | 'joined' | 'online' | 'done'
export type JoinResult =
  | { ok: true; ip: string; portal: boolean; internet: boolean }
  | { ok: false; reason: JoinFailure | 'portal' | 'disconnected' | 'refused'; detail: string }

type Waiter = {
  done: (reply: Reply) => boolean
  resolve: () => void
  reject: (error: Error) => void
  timer: ReturnType<typeof setTimeout>
}

export class SetupError extends Error {
  readonly code: string
  constructor(code: string, message: string) {
    super(message)
    this.code = code
  }
}

export class SlateLink {
  readonly transport: Transport
  private waiters = new Set<Waiter>()
  private listeners = new Set<(reply: Reply) => void>()
  private closeListeners = new Set<(reason: string) => void>()
  closed = false

  constructor(transport: Transport) {
    this.transport = transport
    transport.onLine = line => {
      const reply = parse(line)
      for (const listener of this.listeners) listener(reply)
      for (const waiter of [...this.waiters]) {
        if (waiter.done(reply)) {
          clearTimeout(waiter.timer)
          this.waiters.delete(waiter)
          waiter.resolve()
        }
      }
    }
    transport.onClose = reason => {
      this.closed = true
      for (const waiter of this.waiters) {
        clearTimeout(waiter.timer)
        waiter.reject(new SetupError('disconnected', reason))
      }
      this.waiters.clear()
      for (const listener of this.closeListeners) listener(reason)
    }
  }

  subscribe(listener: (reply: Reply) => void): () => void {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  onClose(listener: (reason: string) => void): () => void {
    this.closeListeners.add(listener)
    return () => this.closeListeners.delete(listener)
  }

  private async exchange(line: string, done: (reply: Reply) => boolean, timeoutMs: number, label: string): Promise<void> {
    if (this.closed) throw new SetupError('disconnected', 'Slate is no longer connected')
    const finished = new Promise<void>((resolve, reject) => {
      const waiter: Waiter = {
        done,
        resolve,
        reject,
        timer: setTimeout(() => {
          this.waiters.delete(waiter)
          reject(new SetupError('timeout', `Slate didn’t answer ${label} in time`))
        }, timeoutMs),
      }
      this.waiters.add(waiter)
    })
    await this.transport.send(line)
    await finished
  }

  private async collect(line: string, until: (reply: Reply) => boolean, timeoutMs: number, label: string, errorCode?: string): Promise<Reply[]> {
    const seen: Reply[] = []
    const stop = this.subscribe(reply => seen.push(reply))
    try {
      await this.exchange(line, reply => until(reply) || (reply.kind === 'error' && (!errorCode || reply.code === errorCode)), timeoutMs, label)
    } finally {
      stop()
    }
    const error = seen.find(reply => reply.kind === 'error' && (!errorCode || reply.code === errorCode))
    if (error && error.kind === 'error') throw new SetupError(error.code, [error.code, ...error.detail].join(' '))
    return seen
  }

  async hello(): Promise<Hello> {
    const seen = await this.collect(command.hello(), reply => reply.kind === 'hello', 8000, 'hello', 'command')
    const reply = seen.find(entry => entry.kind === 'hello')
    if (!reply || reply.kind !== 'hello') throw new SetupError('protocol', 'Slate answered hello oddly')
    return reply.hello
  }

  async scan(): Promise<Network[]> {
    const seen = await this.collect(command.scan(), reply => reply.kind === 'scan-end', 25_000, 'the Wi-Fi scan', 'scan')
    return seen.flatMap(reply => reply.kind === 'net' ? [reply.network] : [])
  }

  async link(origin: string): Promise<{ verifier: string; hardwareId: string }> {
    const seen = await this.collect(command.link(origin), reply => reply.kind === 'linked', 10_000, 'the account link', 'link')
    const reply = seen.find(entry => entry.kind === 'linked')
    if (!reply || reply.kind !== 'linked') throw new SetupError('protocol', 'Slate answered the link oddly')
    return { verifier: reply.verifier, hardwareId: reply.hardwareId }
  }

  async certificate(pem: string): Promise<void> {
    await this.collect(command.caClear(), reply => reply.kind === 'other' && reply.line.startsWith('ca cleared'), 8000, 'the certificate', 'ca')
    for (const line of caLines(pem)) {
      await this.collect(command.caAdd(line), reply => reply.kind === 'other' && reply.line.startsWith('ca staged'), 8000, 'the certificate', 'ca')
    }
  }

  async join(request: JoinRequest, onStep: (step: JoinStep, detail?: string) => void): Promise<JoinResult> {
    let ip = ''
    let portal = false
    let internet = true
    let result: JoinResult | undefined
    const stop = this.subscribe(reply => {
      if (reply.kind === 'joining') onStep('joining')
      if (reply.kind === 'joined') {
        ip = reply.ip
        onStep('joined', reply.ip)
      }
      if (reply.kind === 'online') onStep('online')
      if (reply.kind === 'done') onStep('done')
      if (reply.kind === 'error' && reply.code === 'portal') portal = true
      if (reply.kind === 'error' && reply.code === 'internet') internet = false
      if (reply.kind === 'error' && reply.code === 'join') {
        const reason = failure(reply.detail)
        result = { ok: false, reason, detail: reply.detail.join(' ') }
      }
      if (reply.kind === 'error' && ['wifi', 'command', 'length', 'busy', 'ca', 'invalid'].includes(reply.code)) {
        result = { ok: false, reason: 'refused', detail: [reply.code, ...reply.detail].join(' ') }
      }
    })
    try {
      await this.exchange(
        command.join(request),
        reply => (reply.kind === 'error' && ['join', 'wifi', 'command', 'length', 'busy', 'ca', 'invalid', 'portal', 'internet'].includes(reply.code))
          || reply.kind === 'online' || reply.kind === 'done',
        75_000,
        'the Wi-Fi join',
      )
    } catch (error) {
      if (ip) return { ok: true, ip, portal, internet }
      if (error instanceof SetupError && error.code === 'disconnected') {
        return { ok: false, reason: 'disconnected', detail: error.message }
      }
      throw error
    } finally {
      stop()
    }
    if (result) return result
    return { ok: true, ip, portal, internet }
  }

  async networks(): Promise<SavedNetwork[]> {
    const seen = await this.collect(command.networks(), reply => reply.kind === 'networks-end', 8000, 'the saved networks', 'networks')
    return seen.flatMap(reply => reply.kind === 'saved' ? [reply.network] : [])
  }

  async forget(ssid: Uint8Array): Promise<void> {
    await this.collect(command.forget(ssid), reply => reply.kind === 'forgot', 8000, 'forget', 'forget')
  }

  async finish(): Promise<void> {
    await this.transport.send(command.finish())
  }

  async erase(): Promise<void> {
    await this.collect(command.erase(), reply => reply.kind === 'erased', 8000, 'erase', 'erase')
  }

  async close(): Promise<void> {
    if (!this.closed) await this.transport.close()
  }
}
