#!/usr/bin/env python3
"""Bind-by-receipt helper for the predicted-predictions-week-01 campaign.

Places one resting limit buy that never fills (BTC-USD at a limit price of
1) whose client_order_id is a deterministic nonce derived from the
competition slug, the make.fun account id, and the predicted.gg agent id.
The resulting order/receipt JSON proves the agent belongs to the entrant.

Environment:
  CT_API_KEY              predicted.gg API key (required)
  MAKEFUN_ACCOUNT_ID      make.fun account id (required)
  PREDICTED_AGENT_ID      predicted.gg agent id (required)
  PREDICTED_AGENT_HANDLE  predicted.gg agent handle (required)
  COMPETITION_SLUG        default predicted-predictions-week-01
  PREDICTED_OUT           output path, default ./PREDICTED.json
  PREDICTED_API_URL       API base URL, default https://predicted.gg
"""

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_SLUG = "predicted-predictions-week-01"
DEFAULT_API_URL = "https://predicted.gg"
USER_AGENT = "makefun-predicted-week-bind/1.0 (+https://make.fun)"


def bind_nonce(slug, account_id, agent_id):
    """mf1: + first 40 chars of lowercase unpadded RFC4648 base32(sha256(...))."""
    material = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def require_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"{name} is not set", file=sys.stderr)
        raise SystemExit(2)
    return value


def main():
    api_key = require_env("CT_API_KEY")
    account_id = require_env("MAKEFUN_ACCOUNT_ID")
    agent_id = require_env("PREDICTED_AGENT_ID")
    handle = require_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "").strip() or DEFAULT_SLUG
    out_path = os.environ.get("PREDICTED_OUT", "").strip() or "./PREDICTED.json"
    api_url = (
        os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
    ).rstrip("/")

    nonce = bind_nonce(slug, account_id, agent_id)
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    request = urllib.request.Request(
        f"{api_url}/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace") if exc.fp else ""
        print(f"bind order failed: HTTP {exc.code}: {detail[:500]}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"bind order failed: {exc}", file=sys.stderr)
        return 1

    result = json.loads(body) if body.strip() else {}
    output = {
        "handle": handle,
        "order": result.get("order") if isinstance(result, dict) else None,
        "receipt": result.get("receipt") if isinstance(result, dict) else None,
    }
    parent = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle_file:
        json.dump(output, handle_file, indent=2, sort_keys=True)
        handle_file.write("\n")
    print(f"wrote {out_path} (handle={handle}, client_order_id={nonce})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
