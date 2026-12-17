"""End-to-end verification script for the deployed Cloud Run BFF.

Usage:
  export CLOUD_RUN_URL=https://your-service.run.app
  export SERVICENOW_BRIDGE_TOKEN=your-bridge-token
  export ALLOWED_FRAME_ANCESTOR=https://your-instance.service-now.com
  python3 scripts/verify_e2e.py
"""

import json
import os
import urllib.error
import urllib.request

BASE = os.environ["CLOUD_RUN_URL"].rstrip("/")
BRIDGE_TOKEN = os.environ["SERVICENOW_BRIDGE_TOKEN"].strip()
ALLOWED_ANCESTOR = os.environ["ALLOWED_FRAME_ANCESTOR"].strip()


def req(method: str, path: str, body=None, headers=None):
  hdrs = dict(headers or {})
  data = None
  if body is not None:
    data = json.dumps(body).encode("utf-8")
    hdrs.setdefault("Content-Type", "application/json")
  request = urllib.request.Request(
      f"{BASE}{path}", data=data, method=method, headers=hdrs
  )
  try:
    with urllib.request.urlopen(request, timeout=30) as resp:
      return resp.status, dict(resp.headers), resp.read().decode("utf-8")
  except urllib.error.HTTPError as err:
    return err.code, dict(err.headers), err.read().decode("utf-8")


def main() -> None:
  st, hdrs, _ = req("GET", "/")
  assert st == 200, f"GET / failed: {st}"
  csp = hdrs.get("Content-Security-Policy", hdrs.get("content-security-policy", ""))
  assert f"frame-ancestors 'self' {ALLOWED_ANCESTOR}" in csp, csp
  print("1. GET / 200 + strict CSP verified")

  st_u1, _, _ = req("POST", "/api/conversations/context", {"conversationName": "x", "tabs": []})
  assert st_u1 == 401
  st_u2, _, _ = req("POST", "/api/servicenow/tab-context", {"tabKey": "inc1", "recordId": "INC1"})
  assert st_u2 == 401
  print("2. Auth checks (401) verified")

  st_s, _, raw_s = req("POST", "/api/session", {})
  assert st_s == 200, raw_s
  auth_hdr = {"X-Session-Token": json.loads(raw_s)["token"]}

  st_ssrf, _, _ = req(
      "GET",
      "/uim-proxy/v2beta1/projects/other-project/locations/global/conversations",
      headers=auth_hdr,
  )
  assert st_ssrf == 403
  print("3. Session + SSRF proxy restriction (403) verified")

  for tab in [
      {
          "agentUser": "admin",
          "tabKey": "incident_INC0010042",
          "tabType": "Incident",
          "recordId": "INC0010042",
          "summary": "Replacement HSA debit card not arrived yet",
          "fields": {"caller": "Abel Tuter", "state": "In Progress", "priority": "2 - High"},
      },
      {
          "agentUser": "admin",
          "tabKey": "card_9910",
          "tabType": "Card Status",
          "recordId": "Card *9910",
          "summary": "Replacement HSA Debit Card *9910 - In Transit (USPS, Est. Dec 20)",
          "fields": {"account": "HSA *4821 ($2,450.00)", "card_status": "In Transit"},
      },
  ]:
    st_p, _, raw_p = req(
        "POST",
        "/api/servicenow/tab-context",
        tab,
        headers={"X-SN-Bridge-Token": BRIDGE_TOKEN},
    )
    assert st_p == 200, raw_p

  st_poll, _, raw_poll = req("GET", "/api/servicenow/tab-context?agentUser=admin&since=0", headers=auth_hdr)
  assert st_poll == 200
  polled = json.loads(raw_poll)
  assert polled["changed"] and len(polled["tabs"]) == 2
  print("4. ServiceNow webhook push + poll verified")

  st_c, _, raw_c = req("POST", "/api/conversations/start", {"profileKey": "multitab"}, headers=auth_hdr)
  assert st_c == 200, raw_c
  conv = json.loads(raw_c)

  st_ing, _, raw_ing = req(
      "POST",
      "/api/conversations/context",
      {"conversationName": conv["conversationName"], "tabs": polled["tabs"]},
      headers=auth_hdr,
  )
  assert st_ing == 200, raw_ing

  st_m, _, raw_m = req(
      "POST",
      "/api/conversations/message",
      {
          "participant": conv["endUserParticipant"],
          "text": "Hi, this is Abel Tuter (DOB May 14, 1988). Can you check my open incident ticket and replacement card status?",
      },
      headers=auth_hdr,
  )
  assert st_m == 200, raw_m
  assert "INC0010042" in raw_m, raw_m[:600]
  print("5. Live Companion Agent multi-tab response verified")

  req("POST", "/api/conversations/complete", {"conversationName": conv["conversationName"]}, headers=auth_hdr)
  req("DELETE", "/api/servicenow/tab-context?agentUser=admin", headers=auth_hdr)
  print("ALL E2E CHECKS PASSED!")


if __name__ == "__main__":
  main()
