export type HintPhase = { name: string; network?: string }

export function offlineHintFor(phase: HintPhase, wifiOnly: boolean): string {
  switch (phase.name) {
    case 'connect':
      return wifiOnly
        ? 'You can still change Wi-Fi over Bluetooth, USB or Slate’s own Wi-Fi.'
        : 'Linking a new Slate needs the internet. Setup continues here once you reconnect.'
    case 'hotspot':
      return 'If your phone is on Slate’s Wi-Fi, that is expected. This page continues once it is back on your usual network.'
    case 'pairing':
    case 'linking':
      return 'Linking needs the internet. Connect again once you reconnect.'
    case 'relink':
      return 'Linking again needs the internet.'
    case 'wifi':
    case 'joining':
      return 'Slate can still join Wi-Fi. This page confirms it once you reconnect.'
    case 'reaching':
      return `Slate is joining ${phase.network}. This page confirms it once you reconnect.`
    case 'unreached':
      return 'Check again once you reconnect.'
    case 'hello':
      return 'Slate’s answer shows here once you reconnect.'
    default:
      return ''
  }
}

export type Way = 'reopen' | 'bridge' | 'bluetooth' | 'serial' | 'hotspot'

export function primaryWay({ reopen, bridge, bluetooth, serial }: { reopen: boolean; bridge: boolean; bluetooth: boolean; serial: boolean }): Way {
  if (reopen) return 'reopen'
  if (bridge) return 'bridge'
  if (bluetooth) return 'bluetooth'
  if (serial) return 'serial'
  return 'hotspot'
}

export function scanIntro(name: string, found: number | undefined, scanning: boolean): string {
  if (scanning) return `${name} is looking for networks nearby…`
  if (found === undefined) return ''
  return found ? `${name} found these networks.` : `${name} didn’t find any networks.`
}

export function serverNameProblem(domain: string, ca: string): string {
  return domain.trim() && !ca
    ? 'Slate checks the server name only together with your school’s CA certificate. Add the certificate under Advanced, or clear the server name.'
    : ''
}
