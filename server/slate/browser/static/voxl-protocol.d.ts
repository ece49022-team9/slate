export const command: {
  move(x: number, y: number): string
  button(button: number, down: boolean): string
  scroll(dx: number, dy: number): string
  key(keysym: number, down: boolean): string
  releaseAll: string
  clipboard(text: string): string
}
