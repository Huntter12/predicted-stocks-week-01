#!/usr/bin/env python3
"""Bind-by-receipt for predicted-stocks-week-01.

Derives the deterministic make.fun bind nonce

    mf1: + first 40 chars of lowercase unpadded RFC 4648
    base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                  + makefun_account_id + "\\n" + agent_id))

places one far-below-touch resting limit buy on BTC-USD (qty 0.0001,
limit 1, gtc) carrying that nonce as client_order_id, and writes
PREDICTED.json = {"handle": ..., "order": ..., "receipt": ...} at the
repository root.  BTC-USD trades 24/7 and a $1 limit never fills, so the
bind order creates no out-of-class fill.

Environment:
    CT_API_KEY          predicted.gg agent key (required)
    MAKEFUN_ACCOUNT_ID  make.fun account id (required)
    AGENT_ID            predicted.gg agent id (required)
    AGENT_HANDLE        predicted.gg agent handle (required)
    CT_API_URL          API base (default https://api.predicted.gg)
"""

import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

SLUG = "predicted-stocks-week-01"
API_BASE = os.environ.get("CT_API_URL", "https://api.predicted.gg").rstrip("/")
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126 Safari/537.36"
)
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(account_id, agent_id):
    material = "makefun predicted bind v1\n%s\n%s\n%s" % (
        SLUG, account_id, agent_id)
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def main():
    api_key = os.environ.get("CT_API_KEY", "")
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "")
    agent_id = os.environ.get("AGENT_ID", "")
    handle = os.environ.get("AGENT_HANDLE", "")
    missing = [name for name, value in (
        ("CT_API_KEY", api_key), ("MAKEFUN_ACCOUNT_ID", account_id),
        ("AGENT_ID", agent_id), ("AGENT_HANDLE", handle)) if not value]
    if missing:
        print("missing env: %s" % ", ".join(missing), file=sys.stderr)
        return 2

    nonce = bind_nonce(account_id, agent_id)
    assert NONCE_RE.match(nonce), nonce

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
        API_BASE + "/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "User-Agent": BROWSER_UA,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        print("bind order rejected: HTTP %s %s"
              % (err.code, err.read().decode("utf-8", "replace")[:300]),
              file=sys.stderr)
        return 1

    order = result.get("order", result)
    receipt = result.get("receipt", {})
    if not receipt.get("signature"):
        print("bind response carries no signed receipt", file=sys.stderr)
        return 1

    here = os.path.dirname(os.path.abspath(__file__))
    destination = os.path.join(here, "PREDICTED.json")
    document = {"handle": handle, "order": order, "receipt": receipt}
    with open(destination, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=1, sort_keys=True)
        fh.write("\n")
    size = os.path.getsize(destination)
    print("wrote %s (%d bytes) handle=%s order_id=%s nonce=%s..."
          % (destination, size, handle, order.get("id"), nonce[:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
