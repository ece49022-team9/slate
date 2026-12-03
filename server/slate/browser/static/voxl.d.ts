export class VoxlClient extends EventTarget {
  constructor(target: HTMLElement, url: string)
  viewOnly: boolean
  canvas: HTMLCanvasElement
  desk: { w: number; h: number; density: number }
  send(text: string): void
  toDesk(event: { clientX: number; clientY: number }): [number, number]
  focus(): void
  blur(): void
  end(): void
}
