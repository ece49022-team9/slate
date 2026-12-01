import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

import httpx

settings = json.loads(Path(sys.argv[1]).read_text())
out = Path(sys.argv[2])
url = settings["url"].rstrip("/")
client = httpx.Client(base_url=url, timeout=60)
invite = client.post(
    "/api/owner/invites", headers={"Authorization": f"Bearer {settings['owner_key']}"}
)
invite.raise_for_status()
code = invite.json()["link"].split("#invite=", 1)[1]
signed = client.post(
    "/api/owner/session", json={"invite": code}, headers={"X-Slate-Request": "1"}
)
signed.raise_for_status()
owner = signed.cookies.get("slate_owner") or client.cookies.get("slate_owner")
changes = {"X-Slate-Request": "1"}
devices = {}

token_a = secrets.token_urlsafe(32)
linked = client.post(
    "/api/devices",
    headers=changes,
    json={
        "verifier": hashlib.sha256(token_a.encode()).hexdigest(),
        "hardware_id": secrets.token_hex(6),
        "name": "Probe Slate A",
    },
)
print("register A", linked.status_code, linked.json())
linked.raise_for_status()
devices["a"] = {"token": token_a, "device_id": linked.json()["id"], "how": "POST /api/devices"}

claim = client.post("/api/devices/claims", headers=changes)
print("claim", claim.status_code)
claim.raise_for_status()
token_b = secrets.token_urlsafe(32)
redeemed = httpx.post(
    url + "/api/devices/claim",
    json={
        "code": claim.json()["code"],
        "verifier": hashlib.sha256(token_b.encode()).hexdigest(),
        "hardware_id": secrets.token_hex(6),
        "name": "Probe Slate B",
    },
    timeout=60,
)
print("redeem B", redeemed.status_code, redeemed.json())
redeemed.raise_for_status()
status = client.get(f"/api/devices/claims/{claim.json()['id']}")
print("claim status", status.json())
devices["b"] = {"token": token_b, "device_id": status.json()["device"]["id"], "how": "claim code"}
listed = client.get("/api/devices")
print("devices", [{k: d[k] for k in ("id", "name", "online")} for d in listed.json()])
old = os.umask(0o077)
out.write_text(json.dumps({"url": url, "owner_cookie": owner, "devices": devices}))
os.umask(old)
