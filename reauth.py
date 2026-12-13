#!/usr/bin/env python3
"""Renew the Gmail login in two quick steps (Google apps in Testing mode lose the login every 7 days).

  1. python reauth.py            prints a Google link. Open it, approve.
  2. The browser then shows "localhost refused to connect": that is expected. Copy the full address from the
     address bar (it starts with http://localhost:8765/?state=...) and run:
        python reauth.py 'http://localhost:8765/?state=...&code=...'

Use the Python that has the Google libraries:  /home/joopjip/application_tracker/.venv/bin/python reauth.py
No server is started, so there is no timeout to race. Same scope and token file as alerts.py --auth.
"""
import json
import os
import sys
import time
from pathlib import Path

os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # the redirect is http://localhost, never leaves this machine
ROOT = Path(__file__).parent.resolve()
PENDING = ROOT / "data" / ".reauth.json"
REDIRECT = "http://localhost:8765/"


def flow():
    from google_auth_oauthlib.flow import Flow
    sys.path.insert(0, str(ROOT))
    from alerts import SCOPES
    return Flow.from_client_secrets_file(str(ROOT / "credentials.json"), scopes=SCOPES, redirect_uri=REDIRECT)


def start():
    f = flow()
    url, state = f.authorization_url(prompt="consent", access_type="offline")
    PENDING.parent.mkdir(exist_ok=True)
    PENDING.write_text(json.dumps({"state": state, "verifier": f.code_verifier, "at": time.time()}))
    PENDING.chmod(0o600)
    print("1) Open this link and approve:\n\n" + url + "\n")
    print("2) The next page says 'refused to connect'. Copy the full address from the address bar and run:\n"
          "   python reauth.py '<that address>'")


def finish(addr):
    try:
        p = json.loads(PENDING.read_text())
    except (OSError, ValueError):
        sys.exit("No login in progress. Run `python reauth.py` first, and use the newest link only.")
    if f"state={p['state']}" not in addr:
        sys.exit("That address belongs to an older link. Run `python reauth.py` again and use the newest link.")
    f = flow()
    f.code_verifier = p["verifier"]
    f.fetch_token(authorization_response=addr)
    from alerts import TOKEN_PATH
    TOKEN_PATH.write_text(f.credentials.to_json())
    TOKEN_PATH.chmod(0o600)
    (ROOT / "data" / "token_issued").write_text(str(int(time.time())))
    PENDING.unlink(missing_ok=True)
    print(f"Saved {TOKEN_PATH}. Gmail login renewed for 7 days.")


if __name__ == "__main__":
    start() if len(sys.argv) < 2 else finish(sys.argv[1])
