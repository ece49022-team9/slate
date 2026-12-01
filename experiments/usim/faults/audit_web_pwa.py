import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path

import httpx
import websockets

SETTINGS = Path(".local/slate-usim-faults.json")
SHOTS = Path("experiments/usim/faults/screenshots")
OUT = Path("experiments/usim/faults/logs/web_pwa_audit.json")
SESSION = f"{os.environ['AGENT_BROWSER_SESSION']}-usim-faults"


def ab(*args: str, check: bool = True) -> str:
    exe = "/Users/sudarshan/.blob/app.blob.cloud/state/agent-bin/agent-browser"
    if not Path(exe).exists():
        exe = "agent-browser"
    cmd = [exe, "--session", SESSION, "--pin-tab", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if check and res.returncode != 0:
        raise RuntimeError(f"agent-browser {' '.join(args)} failed ({res.returncode}): {res.stderr.strip()} {res.stdout.strip()}")
    return res.stdout.strip()


def inspect_page(tag: str) -> dict:
    shot = SHOTS / f"web_{tag}.png"
    ab("screenshot", str(shot))
    raw = ab(
        "eval",
        """(() => {
          const doc = document.documentElement;
          const body = document.body;
          const headings = [...document.querySelectorAll('h1,h2,h3')].map(e => e.textContent?.trim()).filter(Boolean);
          const errors = [...document.querySelectorAll('[role="alert"], .error, .banner')].map(e => e.textContent?.trim()).filter(Boolean);
          const buttons = [...document.querySelectorAll('button, a')].map(e => ({
            tag: e.tagName,
            text: (e.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
            disabled: Boolean(e.disabled),
            href: e.getAttribute('href') || ''
          })).filter(b => b.text);
          return JSON.stringify({
            url: location.href,
            title: document.title,
            innerWidth: window.innerWidth,
            innerHeight: window.innerHeight,
            scrollWidth: doc.scrollWidth,
            overflowX: doc.scrollWidth > window.innerWidth,
            textSnippet: (body?.innerText || '').trim().slice(0, 900),
            headings,
            alerts: errors,
            buttons,
            capturedErrors: window.__usimErrors || [],
            capturedRejections: window.__usimRejections || []
          });
        })()""",
    )
    try:
        parsed = json.loads(json.loads(raw)) if raw.startswith('"') else json.loads(raw)
    except Exception:
        parsed = {"raw": raw}
    parsed["screenshot"] = str(shot)
    return parsed


def install_error_hooks() -> None:
    ab(
        "eval",
        """(() => {
          if (!window.__usimHooked) {
            window.__usimHooked = true;
            window.__usimErrors = [];
            window.__usimRejections = [];
            window.addEventListener('error', e => window.__usimErrors.push(String(e.message || e.error || e)));
            window.addEventListener('unhandledrejection', e => window.__usimRejections.push(String(e.reason || e)));
          }
        })()""",
        check=False,
    )


def owner_client(settings: dict) -> httpx.Client:
    client = httpx.Client(base_url=settings["url"].rstrip("/"), timeout=60)
    invite = client.post(
        "/api/owner/invites",
        headers={"Authorization": f"Bearer {settings['owner_key']}"},
    )
    invite.raise_for_status()
    code = invite.json()["link"].rsplit("#invite=", 1)[1]
    signed = client.post(
        "/api/owner/session",
        json={"invite": code},
        headers={"X-Slate-Request": "1"},
    )
    signed.raise_for_status()
    return client


def mint_invite(settings: dict) -> str:
    r = httpx.post(
        settings["url"].rstrip("/") + "/api/owner/invites",
        headers={"Authorization": f"Bearer {settings['owner_key']}"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["link"]


def register_device(client: httpx.Client, name: str, hardware_id: str) -> tuple[dict, str]:
    token = secrets.token_urlsafe(32)
    verifier = hashlib.sha256(token.encode()).hexdigest()
    resp = client.post(
        "/api/devices",
        json={"verifier": verifier, "hardware_id": hardware_id, "name": name, "replace": True},
        headers={"X-Slate-Request": "1"},
    )
    resp.raise_for_status()
    return resp.json(), token


async def run_audit() -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    settings = json.loads(SETTINGS.read_text())
    base = settings["url"].rstrip("/")
    ws_base = base.replace("https://", "wss://") + "/api/device/socket"
    report: dict = {"url": base, "checks": {}}
    client = owner_client(settings)

    for existing in client.get("/api/devices").json():
        client.delete(f"/api/devices/{existing['id']}", headers={"X-Slate-Request": "1"})

    ab("set", "offline", "off", check=False)
    ab("network", "unroute", check=False)
    ab("set", "viewport", "1280", "800")

    ab("open", f"{base}/")
    ab("wait", "1500")
    install_error_hooks()
    report["checks"]["desktop_signed_out"] = inspect_page("desktop_signed_out")

    ab("set", "viewport", "390", "844")
    ab("wait", "400")
    report["checks"]["phone_signed_out"] = inspect_page("phone_signed_out")

    ab("set", "viewport", "1280", "800")
    ab("open", f"{base}/#invite=totally-bogus-expired-invite-code-999")
    ab("wait", "2000")
    install_error_hooks()
    report["checks"]["desktop_invalid_invite"] = inspect_page("desktop_invalid_invite")

    invite_link = mint_invite(settings)
    ab("open", invite_link)
    ab("wait", "2500")
    install_error_hooks()
    report["checks"]["desktop_signed_in_empty"] = inspect_page("desktop_signed_in_empty")

    ab("set", "viewport", "390", "844")
    ab("wait", "500")
    report["checks"]["phone_signed_in_empty"] = inspect_page("phone_signed_in_empty")

    dev1, tok1 = register_device(client, "Desk Slate", "aa22bb33cc44")
    dev2, _tok2 = register_device(client, "Kitchen Slate", "aa22bb33cc55")
    hello = json.dumps({"type": "hello", "mcu": "esp32-s3", "rate": 16000, "speaker_rate": 16000, "speaker_buffer_ms": 256, "codec": "pcm"})

    async with websockets.connect(ws_base, additional_headers={"Authorization": f"Bearer {tok1}"}, open_timeout=20, compression=None) as ws1:
        await ws1.send(hello)
        await asyncio.sleep(0.8)

        for mode_name, w, h in [("desktop", "1280", "800"), ("phone", "390", "844")]:
            ab("set", "viewport", w, h)
            ab("open", f"{base}/#/")
            ab("wait", "2000")
            install_error_hooks()
            report["checks"][f"{mode_name}_home_with_devices"] = inspect_page(f"{mode_name}_home_with_devices")

            ab("open", f"{base}/#/setup")
            ab("wait", "1500")
            install_error_hooks()
            report["checks"][f"{mode_name}_setup"] = inspect_page(f"{mode_name}_setup")

            ab("open", f"{base}/#/device/{dev1['id']}")
            ab("wait", "1500")
            install_error_hooks()
            report["checks"][f"{mode_name}_device_page"] = inspect_page(f"{mode_name}_device_page")

            ab("open", f"{base}/#/device/{dev1['id']}/wifi")
            ab("wait", "1500")
            install_error_hooks()
            report["checks"][f"{mode_name}_device_wifi"] = inspect_page(f"{mode_name}_device_wifi")

            ab("open", f"{base}/#/device/nonexistent")
            ab("wait", "1500")
            install_error_hooks()
            report["checks"][f"{mode_name}_device_nonexistent"] = inspect_page(f"{mode_name}_device_nonexistent")

            ab("open", f"{base}/#/dev")
            ab("wait", "1500")
            install_error_hooks()
            report["checks"][f"{mode_name}_dev_hub"] = inspect_page(f"{mode_name}_dev_hub")

            ab("open", f"{base}/#/dev/bench")
            ab("wait", "2000")
            install_error_hooks()
            report["checks"][f"{mode_name}_dev_bench"] = inspect_page(f"{mode_name}_dev_bench")

        ab("set", "viewport", "390", "844")
        ab("open", f"{base}/#/")
        ab("wait", "2000")
        ab("set", "offline", "on")
        ab("wait", "1200")
        report["checks"]["phone_offline_home_before_reload"] = inspect_page("phone_offline_home_before_reload")

        ab("reload", check=False)
        ab("wait", "2500")
        install_error_hooks()
        report["checks"]["phone_offline_home_after_reload"] = inspect_page("phone_offline_home_after_reload")

        ab("open", f"{base}/#/device/{dev1['id']}", check=False)
        ab("wait", "1500")
        report["checks"]["phone_offline_device_page"] = inspect_page("phone_offline_device_page")

        ab("set", "offline", "off")
        ab("wait", "3000")
        report["checks"]["phone_reconnected_device_page"] = inspect_page("phone_reconnected_device_page")

        ab("set", "viewport", "1280", "800")
        ab("open", f"{base}/#/")
        ab("wait", "2000")
        ab("network", "route", "**/api/**", "--abort")
        ab("reload", check=False)
        ab("wait", "2500")
        report["checks"]["desktop_api_unreachable"] = inspect_page("desktop_api_unreachable")
        ab("network", "unroute")
        ab("wait", "3500")
        report["checks"]["desktop_api_recovered"] = inspect_page("desktop_api_recovered")

        ab("open", f"{base}/#/")
        ab("wait", "1500")
        ab(
            "eval",
            """(() => {
              const orig = window.fetch.bind(window);
              window.__origFetch = orig;
              window.fetch = async (input, init) => {
                const u = typeof input === 'string' ? input : input.url;
                if (u.includes('/api/devices/')) {
                  return new Response(JSON.stringify({ detail: 'Internal Server Error' }), {
                    status: 500,
                    headers: { 'Content-Type': 'application/json' }
                  });
                }
                return orig(input, init);
              };
            })()""",
        )
        ab("eval", "location.hash = '#/device/server500test'")
        ab("wait", "1500")
        report["checks"]["desktop_device_http_500"] = inspect_page("desktop_device_http_500")
        ab("eval", "if (window.__origFetch) window.fetch = window.__origFetch")

        ab("open", f"{base}/#/device/{dev1['id']}")
        ab("wait", "1500")
        ab(
            "eval",
            """(() => {
              const orig = window.fetch.bind(window);
              window.__origFetch = orig;
              window.fetch = async (input, init) => {
                await new Promise(r => setTimeout(r, 1800));
                return orig(input, init);
              };
            })()""",
        )
        t_slow = time.monotonic()
        ab("eval", "location.hash = '#/'")
        ab("wait", "600")
        report["checks"]["desktop_slow3g_loading"] = inspect_page("desktop_slow3g_loading")
        ab("wait", "2500")
        report["checks"]["desktop_slow3g_loaded"] = inspect_page("desktop_slow3g_loaded")
        report["checks"]["desktop_slow3g_elapsed_s"] = round(time.monotonic() - t_slow, 2)
        ab("eval", "if (window.__origFetch) window.fetch = window.__origFetch")

        ab("open", f"{base}/#/device/{dev1['id']}")
        ab("wait", "2000")
        report["checks"]["events_before_ws_drop"] = inspect_page("events_before_ws_drop")

    await asyncio.sleep(2.0)
    report["checks"]["events_after_device_offline"] = inspect_page("events_after_device_offline")

    async with websockets.connect(ws_base, additional_headers={"Authorization": f"Bearer {tok1}"}, open_timeout=20, compression=None) as ws1_again:
        await ws1_again.send(hello)
        await asyncio.sleep(2.5)
        report["checks"]["events_after_device_reconnected"] = inspect_page("events_after_device_reconnected")

    client.delete(f"/api/devices/{dev1['id']}", headers={"X-Slate-Request": "1"})
    client.delete(f"/api/devices/{dev2['id']}", headers={"X-Slate-Request": "1"})
    client.close()

    OUT.write_text(json.dumps(report, indent=2))
    print(f"Saved {OUT}")


if __name__ == "__main__":
    asyncio.run(run_audit())
