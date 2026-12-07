"""Sets up (or updates) the SleeperBuild alerts server on Cloudflare.

Runs inside the GitHub workflow before the alerts are sent. Everything goes
through Cloudflare's API with the CLOUDFLARE_API_TOKEN secret, so nothing has
to be clicked on Cloudflare's site:
  1. finds your Cloudflare account
  2. makes the storage space for alert sign-ups (once)
  3. uploads push/worker.js as the "sleeperbuild-alerts" server (only when it changed)
  4. turns on its free workers.dev web address
  5. turns on its 10-minute timer that starts the site update (needs the
     GH_DISPATCH_TOKEN secret; see README)
  6. turns on profiles (Sign in with Google) when the GOOGLE_CLIENT_ID secret is set
Writes the server's address to push_url.txt for the app and notify.py.
Without the secret, it does nothing.
"""
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

API = "https://api.cloudflare.com/client/v4"
NAME = "sleeperbuild-alerts"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE = os.path.join(ROOT, "push_state.json")      # kept between runs by the workflow cache


def auth_secret(token):
    """The password notify.py uses with the server. Made from the API token, never shown anywhere."""
    return hashlib.sha256(("sleeperbuild-alerts:" + token).encode()).hexdigest()


def call(token, method, path, body=None, raw=None, content_type="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as err:
        text = err.read().decode(errors="replace")[:400]
        raise RuntimeError(f"{method} {path} -> {err.code}: {text}")


def multipart(parts):
    boundary = "----sleeperbuild" + secrets.token_hex(8)
    out = b""
    for name, filename, ctype, content in parts:
        out += f"--{boundary}\r\n".encode()
        disp = f'Content-Disposition: form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out += f"{disp}\r\nContent-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def main():
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not token:
        print("No CLOUDFLARE_API_TOKEN: phone alerts are off. (See README to turn them on.)")
        return
    try:
        state = json.load(open(STATE))
    except Exception:
        state = {}

    # 1. the account
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip() or state.get("account")
    if not account:
        accts = call(token, "GET", "/accounts?per_page=5").get("result") or []
        if not accts:
            raise RuntimeError("the token can't see any Cloudflare account")
        account = accts[0]["id"]
    state["account"] = account

    # 2. storage for sign-ups
    if not state.get("kv"):
        found = None
        for page in range(1, 6):
            res = call(token, "GET", f"/accounts/{account}/storage/kv/namespaces?per_page=100&page={page}").get("result") or []
            found = next((n for n in res if n.get("title") == NAME), None)
            if found or len(res) < 100:
                break
        if not found:
            found = call(token, "POST", f"/accounts/{account}/storage/kv/namespaces", {"title": NAME})["result"]
            print("  made the alerts storage")
        state["kv"] = found["id"]

    # 3. upload the server when it changed (or the token changed)
    code = open(os.path.join(HERE, "worker.js"), "rb").read()
    auth = auth_secret(token)
    gh_token = os.environ.get("GH_DISPATCH_TOKEN", "").strip()
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    google_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()     # turns on Sign in with Google (see README)
    fingerprint = hashlib.sha256(code + auth.encode() + state["kv"].encode()
                                 + gh_token.encode() + gh_repo.encode() + google_id.encode()).hexdigest()
    if state.get("deployed") != fingerprint:
        meta = {
            "main_module": "worker.js",
            "compatibility_date": "2026-01-01",
            "bindings": [
                {"type": "kv_namespace", "name": "KV", "namespace_id": state["kv"]},
                {"type": "secret_text", "name": "AUTH", "text": auth},
            ],
        }
        if gh_token and gh_repo:
            meta["bindings"] += [
                {"type": "secret_text", "name": "GH_TOKEN", "text": gh_token},
                {"type": "plain_text", "name": "GH_REPO", "text": gh_repo},
            ]
        if google_id:
            meta["bindings"] += [{"type": "plain_text", "name": "GOOGLE_CLIENT_ID", "text": google_id}]
        body, ctype = multipart([
            ("metadata", None, "application/json", json.dumps(meta).encode()),
            ("worker.js", "worker.js", "application/javascript+module", code),
        ])
        call(token, "PUT", f"/accounts/{account}/workers/scripts/{NAME}", raw=body, content_type=ctype)
        state["deployed"] = fingerprint
        print("  uploaded the alerts server")

    # 4. its web address: <name>.<your-subdomain>.workers.dev
    if not state.get("url"):
        sub = None
        try:
            sub = (call(token, "GET", f"/accounts/{account}/workers/subdomain").get("result") or {}).get("subdomain")
        except RuntimeError:
            sub = None
        if not sub:
            sub = "sleeperbuild-" + secrets.token_hex(3)
            call(token, "PUT", f"/accounts/{account}/workers/subdomain", {"subdomain": sub})
            print(f"  picked the free web address {sub}.workers.dev")
        call(token, "POST", f"/accounts/{account}/workers/scripts/{NAME}/subdomain", {"enabled": True})
        state["url"] = f"https://{NAME}.{sub}.workers.dev"
        time.sleep(5)                                   # a new address takes a moment to go live

    # 5. the 10-minute timer (the server decides which ticks actually start an update)
    if state.get("timer") != "*/10 * * * *":
        call(token, "PUT", f"/accounts/{account}/workers/scripts/{NAME}/schedules", [{"cron": "*/10 * * * *"}])
        state["timer"] = "*/10 * * * *"
        print("  turned on the 10-minute timer")
    print("  10-minute update timer: " + ("on" if gh_token else "waiting for the GH_DISPATCH_TOKEN secret (see README)"))

    json.dump(state, open(STATE, "w"))
    with open(os.path.join(ROOT, "push_url.txt"), "w") as f:
        f.write(state["url"])
    print(f"  alerts server: {state['url']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:          # never break the site update over alerts
        print(f"  alerts server setup didn't work: {err}")
        sys.exit(0)
