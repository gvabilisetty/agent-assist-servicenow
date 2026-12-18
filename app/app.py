"""ServiceNow OpenFrame + Google Companion Agent Multi-Platform & CXone Bridge BFF.

Runs as a Backend-for-Frontend (BFF) hosting:
1. `/`       — Google's official <agent-assist-companion-agent> UI Module inside
               ServiceNow OpenFrame with queue call pickup, platform badges
               (WEX / Core FTPS / CYC / DS), live multi-tab context sync, and
               refresh recovery.
2. `/cxone`  — Separate-window softphone simulator (live microphone voice +
               pre-call IVR metadata + Call Ref # correlation + hang-up).
3. `/api/pubsub/dialogflow-events` — Production-ready Cloud Pub/Sub push webhook
               for real SBC SIPREC or CCaaS Agent Assist Hub integrations.

TODO(security): This prototype issues ephemeral HMAC-signed session tokens for
testing inside a ServiceNow Personal Developer Instance (PDI) and uses shared
tokens for ServiceNow Script Include / Pub/Sub webhooks. Before any production
deployment, replace anonymous session issuance with enterprise SSO / OIDC JWT
validation, authenticate ServiceNow & Pub/Sub calls via OAuth 2.0 / OIDC JWTs,
move in-memory state to Redis/Firestore/Spanner, and bind conversations strictly
to the authenticated agent identity.
"""

import base64
from collections import OrderedDict, defaultdict, deque
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import Flask, Response, jsonify, render_template, request
import google.auth
import google.auth.transport.requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("sn_openframe_companion")

GCP_PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "").strip()
if not GCP_PROJECT_ID:
  raise ValueError("GCP_PROJECT_ID environment variable is required")

GCP_LOCATION = os.environ.get("GCP_LOCATION", "global").strip()
DEFAULT_PROFILE_ID = os.environ.get("CONVERSATION_PROFILE_ID", "").strip()
if not DEFAULT_PROFILE_ID:
  raise ValueError("CONVERSATION_PROFILE_ID environment variable is required")

ALT_PROFILE_ID = os.environ.get("ALT_CONVERSATION_PROFILE_ID", "").strip()
DIALOGFLOW_HOST = os.environ.get(
    "DIALOGFLOW_HOST", "staging-dialogflow.sandbox.googleapis.com"
).strip()
UI_MODULES_CHANNEL = os.environ.get("UI_MODULES_CHANNEL", "staging").strip()
if UI_MODULES_CHANNEL not in ("v1", "staging"):
  UI_MODULES_CHANNEL = "staging"

ALLOWED_FRAME_ANCESTOR = os.environ.get("ALLOWED_FRAME_ANCESTOR", "").strip()
if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?", ALLOWED_FRAME_ANCESTOR):
  raise ValueError("ALLOWED_FRAME_ANCESTOR must be a valid https:// origin")

ALLOWED_PROFILES = {
    "multitab": {
        "id": DEFAULT_PROFILE_ID,
        "label": "Multi-Tab Guide",
        "name": (
            f"projects/{GCP_PROJECT_ID}/locations/{GCP_LOCATION}"
            f"/conversationProfiles/{DEFAULT_PROFILE_ID}"
        ),
    },
}
if ALT_PROFILE_ID:
  ALLOWED_PROFILES["secondary"] = {
      "id": ALT_PROFILE_ID,
      "label": "Secondary Workflow",
      "name": (
          f"projects/{GCP_PROJECT_ID}/locations/{GCP_LOCATION}"
          f"/conversationProfiles/{ALT_PROFILE_ID}"
      ),
  }

DEFAULT_PROFILE_KEY = "multitab"
CONVERSATION_PROFILE_NAME = ALLOWED_PROFILES[DEFAULT_PROFILE_KEY]["name"]

SESSION_TTL_SECONDS = 3600
RATE_LIMIT_MAX_REQUESTS = 360
RATE_LIMIT_WINDOW_SECONDS = 60
TAB_CONTEXT_TTL_SECONDS = 1800
MAX_TABS_PER_AGENT = 12
MAX_TURNS_PER_CALL = 50
MAX_TRACKED_AGENTS = 100
MAX_CONTEXT_CONTENT_CHARS = 4000
ALLOWED_PINDROP_RISKS = frozenset({"Low", "Medium", "High"})


def _load_session_secret() -> bytes:
  env_secret = os.environ.get("SESSION_SECRET", "").strip()
  if env_secret:
    return env_secret.encode("utf-8")
  logger.warning(
      "SESSION_SECRET env var not set; generating ephemeral instance-isolated"
      " secret. Set SESSION_SECRET for multi-instance deployments."
  )
  return secrets.token_bytes(32)


SESSION_SECRET = _load_session_secret()
SERVICENOW_BRIDGE_TOKEN = os.environ.get("SERVICENOW_BRIDGE_TOKEN", "").strip()
PUBSUB_VERIFICATION_TOKEN = os.environ.get("PUBSUB_VERIFICATION_TOKEN", "").strip()

ALLOWED_PROXY_PATH_RE = re.compile(
    r"^v2beta1/projects/"
    + re.escape(GCP_PROJECT_ID)
    + r"/locations/"
    + re.escape(GCP_LOCATION)
    + r"/(conversations|conversationProfiles|answerRecords|generators"
    + r"|companionAgents|companionAgentWorkflows)"
    + r"(/[A-Za-z0-9_.:-]{1,128})*$"
)
ALLOWED_QUERY_KEYS = frozenset(
    {"updateMask", "pageSize", "pageToken", "filter", "view", "alt"}
)
ALLOWED_DIALOGFLOW_HOSTS = frozenset({
    "dialogflow.googleapis.com",
    "staging-dialogflow.sandbox.googleapis.com",
    "us-central1-dialogflow.googleapis.com",
    "europe-west1-dialogflow.googleapis.com",
})
if DIALOGFLOW_HOST not in ALLOWED_DIALOGFLOW_HOSTS:
  raise ValueError(f"Unsupported DIALOGFLOW_HOST: {DIALOGFLOW_HOST}")

PARTICIPANT_NAME_RE = re.compile(
    r"^projects/"
    + re.escape(GCP_PROJECT_ID)
    + r"/locations/"
    + re.escape(GCP_LOCATION)
    + r"/conversations/[A-Za-z0-9_-]{1,128}/participants/[A-Za-z0-9_-]{1,128}$"
)
CONVERSATION_NAME_RE = re.compile(
    r"^projects/"
    + re.escape(GCP_PROJECT_ID)
    + r"/locations/"
    + re.escape(GCP_LOCATION)
    + r"/conversations/[A-Za-z0-9_-]{1,128}$"
)
TAB_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
AGENT_USER_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
CALL_REF_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024

_gcp_credentials = None
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
_tab_lock = threading.Lock()
_agent_tab_store: OrderedDict[str, dict] = OrderedDict()
_active_call_store: OrderedDict[str, dict] = OrderedDict()


def _get_gcp_headers() -> dict[str, str]:
  global _gcp_credentials
  if _gcp_credentials is None:
    _gcp_credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
  if not _gcp_credentials.valid or _gcp_credentials.expired:
    _gcp_credentials.refresh(google.auth.transport.requests.Request())
  headers = {
      "Authorization": f"Bearer {_gcp_credentials.token}",
      "Content-Type": "application/json",
  }
  if getattr(_gcp_credentials, "quota_project_id", None):
    headers["X-Goog-User-Project"] = GCP_PROJECT_ID
  return headers


def _issue_session_token() -> str:
  sid = secrets.token_urlsafe(24)
  exp = str(int(time.time()) + SESSION_TTL_SECONDS)
  payload = f"{sid}.{exp}".encode("utf-8")
  sig = hmac.new(SESSION_SECRET, payload, hashlib.sha256).hexdigest()
  return f"{sid}.{exp}.{sig}"


def _verify_session_token(token: str) -> bool:
  if not token or len(token) > 256:
    return False
  parts = token.split(".")
  if len(parts) != 3:
    return False
  sid, exp_str, sig = parts
  try:
    exp = int(exp_str)
  except ValueError:
    return False
  if exp < int(time.time()):
    return False
  expected = hmac.new(
      SESSION_SECRET, f"{sid}.{exp_str}".encode("utf-8"), hashlib.sha256
  ).hexdigest()
  return hmac.compare_digest(sig, expected)


def _extract_session_token() -> str:
  header = request.headers.get("X-Session-Token", "").strip()
  if header:
    return header
  auth = request.headers.get("Authorization", "").strip()
  if auth.lower().startswith("bearer "):
    return auth[7:].strip()
  return auth


def _verify_sn_bridge_token() -> tuple[bool, int, str]:
  if not SERVICENOW_BRIDGE_TOKEN:
    return False, 503, "ServiceNow bridge token is not configured"
  provided = request.headers.get("X-SN-Bridge-Token", "").strip()
  if not provided or not hmac.compare_digest(provided, SERVICENOW_BRIDGE_TOKEN):
    return False, 401, "Invalid bridge token"
  return True, 200, ""


def _verify_pubsub_token() -> tuple[bool, int, str]:
  if not PUBSUB_VERIFICATION_TOKEN:
    return False, 503, "Pub/Sub verification token is not configured"
  provided = request.headers.get("X-PubSub-Token", "").strip()
  if not provided or not hmac.compare_digest(provided, PUBSUB_VERIFICATION_TOKEN):
    return False, 401, "Invalid Pub/Sub token"
  return True, 200, ""


def _is_rate_limited() -> bool:
  client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown")
  client_ip = client_ip.split(",")[0].strip()
  now = time.monotonic()
  bucket = _rate_buckets[client_ip]
  while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SECONDS:
    bucket.popleft()
  if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
    return True
  bucket.append(now)
  return False


def _call_dialogflow(
    method: str,
    rel_path: str,
    body_bytes: bytes | None = None,
    query_string: str = "",
) -> tuple[int, bytes, str]:
  url = f"https://{DIALOGFLOW_HOST}/{rel_path}"
  if query_string:
    url = f"{url}?{query_string}"
  req = urllib.request.Request(
      url,
      data=body_bytes,
      method=method,
      headers=_get_gcp_headers(),
  )
  try:
    with urllib.request.urlopen(req, timeout=25) as resp:
      return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json")
  except urllib.error.HTTPError as err:
    logger.warning("Dialogflow HTTP %s on %s %s", err.code, method, rel_path)
    return err.code, err.read(), "application/json"
  except Exception:
    logger.exception("Dialogflow request failed on %s %s", method, rel_path)
    return 502, json.dumps({"error": "Upstream service error"}).encode("utf-8"), "application/json"


def _sanitize_text(val: object, max_len: int) -> str:
  text = str(val if val is not None else "").replace("\r", " ").replace("\n", " ").strip()
  return text[:max_len]


def _detect_platform(summary: str, fields: dict) -> str:
  blob = " ".join([summary] + [str(v) for v in (fields or {}).values()])
  if re.search(r"\bWEX\b", blob, re.IGNORECASE):
    return "WEX"
  if re.search(r"\bFTPS\b|Core\s*\(FTPS\)", blob, re.IGNORECASE):
    return "FTPS"
  if re.search(r"\bCYC\b|ConnectYourCare", blob, re.IGNORECASE):
    return "CYC"
  if re.search(r"\bDS\s+Account\b|\bDS-\d+", blob, re.IGNORECASE):
    return "DS"
  return ""


def _format_tab_content(tab: dict) -> str:
  parts = [f"ServiceNow Tab [{tab['tabType']}]"]
  if tab.get("platform"):
    parts.append(f"Platform={tab['platform']}")
  if tab.get("recordId"):
    parts.append(f"Record={tab['recordId']}")
  if tab.get("summary"):
    parts.append(tab["summary"])
  fields = tab.get("fields") or {}
  for k, v in fields.items():
    if v:
      parts.append(f"{k}={v}")
  return " | ".join(parts)[:MAX_CONTEXT_CONTENT_CHARS]


def _normalize_tab_payload(data: dict) -> tuple[dict | None, str]:
  raw_key = _sanitize_text(data.get("tabKey", ""), 64)
  tab_type = _sanitize_text(data.get("tabType", "Record"), 48) or "Record"
  record_id = _sanitize_text(data.get("recordId", ""), 64)
  summary = _sanitize_text(data.get("summary", ""), 1200)
  source = _sanitize_text(data.get("source", "servicenow"), 32) or "servicenow"

  if not raw_key:
    fallback = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{tab_type}_{record_id or 'tab'}").strip("_")
    raw_key = fallback[:64]
  if not TAB_KEY_RE.fullmatch(raw_key):
    return None, "Invalid tabKey"

  clean_fields: dict[str, str] = {}
  raw_fields = data.get("fields")
  if isinstance(raw_fields, dict):
    for idx, (fk, fv) in enumerate(raw_fields.items()):
      if idx >= 20:
        break
      ck = _sanitize_text(fk, 48)
      cv = _sanitize_text(fv, 400)
      if ck and cv:
        clean_fields[ck] = cv

  if not summary and not clean_fields and not record_id:
    return None, "Tab payload must include recordId, summary, or fields"

  tab_entry = {
      "tabKey": raw_key,
      "tabType": tab_type,
      "platform": _detect_platform(summary, clean_fields),
      "recordId": record_id,
      "summary": summary,
      "fields": clean_fields,
      "source": source,
      "updatedAt": int(time.time()),
  }
  tab_entry["formattedContent"] = _format_tab_content(tab_entry)
  return tab_entry, ""


def _prune_tabs_locked(entry: dict, now: int) -> None:
  expired = [
      k for k, v in entry["tabs"].items()
      if now - int(v.get("updatedAt", 0)) > TAB_CONTEXT_TTL_SECONDS
  ]
  for k in expired:
    entry["tabs"].pop(k, None)


def _record_agent_tab(agent_user: str, tab_entry: dict) -> int:
  now = int(time.time())
  with _tab_lock:
    if agent_user not in _agent_tab_store and len(_agent_tab_store) >= MAX_TRACKED_AGENTS:
      _agent_tab_store.popitem(last=False)
    entry = _agent_tab_store.setdefault(
        agent_user, {"seq": 0, "tabs": OrderedDict()}
    )
    _agent_tab_store.move_to_end(agent_user)
    _prune_tabs_locked(entry, now)
    entry["tabs"].pop(tab_entry["tabKey"], None)
    entry["tabs"][tab_entry["tabKey"]] = tab_entry
    while len(entry["tabs"]) > MAX_TABS_PER_AGENT:
      entry["tabs"].popitem(last=False)
    entry["seq"] += 1
    return entry["seq"]


def _get_agent_tabs_snapshot(agent_user: str) -> list[dict]:
  now = int(time.time())
  with _tab_lock:
    entry = _agent_tab_store.get(agent_user)
    if not entry:
      return []
    _prune_tabs_locked(entry, now)
    return list(entry["tabs"].values())


def _ingest_tabs_to_dialogflow(conv_name: str, tabs: list[dict], extra_refs: dict | None = None) -> tuple[int, list[str]]:
  context_refs: dict[str, dict] = {}
  if extra_refs:
    context_refs.update(extra_refs)
  latest_tab = None
  for tab_entry in tabs:
    ref_key = f"servicenow_tab_{tab_entry['tabKey']}"[:64]
    context_refs[ref_key] = {
        "contextContents": [{
            "content": tab_entry["formattedContent"],
            "contentFormat": "PLAIN_TEXT",
        }],
        "updateMode": "OVERWRITE",
        "languageCode": "en-US",
    }
    latest_tab = tab_entry

  if latest_tab:
    context_refs["servicenow_active_tab"] = {
        "contextContents": [{
            "content": f"Currently focused tab: {latest_tab['formattedContent']}"[:MAX_CONTEXT_CONTENT_CHARS],
            "contentFormat": "PLAIN_TEXT",
        }],
        "updateMode": "OVERWRITE",
        "languageCode": "en-US",
    }

  if not context_refs:
    return 200, []

  status, _, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}:ingestContextReferences",
      json.dumps({"contextReferences": context_refs}).encode("utf-8"),
  )
  return status, sorted(context_refs.keys())


def _set_active_call(agent_user: str, call_record: dict) -> None:
  with _tab_lock:
    if agent_user not in _active_call_store and len(_active_call_store) >= MAX_TRACKED_AGENTS:
      _active_call_store.popitem(last=False)
    _active_call_store[agent_user] = call_record
    _active_call_store.move_to_end(agent_user)


def _get_active_call(agent_user: str, since_turn: int = 0) -> dict | None:
  now = int(time.time())
  with _tab_lock:
    rec = _active_call_store.get(agent_user)
    if not rec:
      return None
    if now - int(rec.get("updatedAt", rec.get("startedAt", 0))) > TAB_CONTEXT_TTL_SECONDS:
      _active_call_store.pop(agent_user, None)
      return None
    turns = [t for t in rec["turns"] if t["seq"] > since_turn]
    return {
        "conversationName": rec["conversationName"],
        "profileKey": rec["profileKey"],
        "conversationProfileName": rec["conversationProfileName"],
        "endUserParticipant": rec["endUserParticipant"],
        "humanAgentParticipant": rec["humanAgentParticipant"],
        "startedAt": rec["startedAt"],
        "endedAt": rec.get("endedAt"),
        "source": rec.get("source", "standalone"),
        "callRefId": rec.get("callRefId", ""),
        "callStatus": rec.get("callStatus", "IN_PROGRESS"),
        "cxoneMeta": rec.get("cxoneMeta") or {},
        "summaryText": rec.get("summaryText", ""),
        "turnSeq": rec.get("turnSeq", 0),
        "turns": turns,
    }


def _append_active_call_turn(
    participant: str,
    text: str,
    response_obj: dict,
    role_override: str = "",
    conv_name_hint: str = "",
    hidden: bool = False,
    tab_label: str = "",
) -> int:
  now = int(time.time())
  with _tab_lock:
    for rec in _active_call_store.values():
      matched_participant = participant and participant in (
          rec.get("endUserParticipant"),
          rec.get("humanAgentParticipant"),
      )
      matched_conv = conv_name_hint and rec.get("conversationName") == conv_name_hint
      if matched_participant or matched_conv:
        if role_override in ("END_USER", "HUMAN_AGENT"):
          role = role_override
        else:
          role = "END_USER" if participant == rec.get("endUserParticipant") else "HUMAN_AGENT"
        resolved_participant = participant or (
            rec["endUserParticipant"] if role == "END_USER" else rec["humanAgentParticipant"]
        )
        rec["turnSeq"] = int(rec.get("turnSeq", 0)) + 1
        seq = rec["turnSeq"]
        turn_entry = {
            "seq": seq,
            "role": role,
            "participant": resolved_participant,
            "text": text,
            "response": response_obj,
        }
        if hidden:
          turn_entry["hidden"] = True
        if tab_label:
          turn_entry["tabLabel"] = tab_label
        rec["turns"].append(turn_entry)
        if len(rec["turns"]) > MAX_TURNS_PER_CALL:
          rec["turns"] = rec["turns"][-MAX_TURNS_PER_CALL:]
        rec["updatedAt"] = now
        return seq
  return 0


def _schedule_tab_context_refresh(agent_user: str, tab_entry: dict) -> bool:
  """Silently triggers a Companion Agent refresh in the background when a ServiceNow tab opens mid-call."""
  now = time.time()
  tab_key = tab_entry.get("tabKey", "")
  with _tab_lock:
    rec = _active_call_store.get(agent_user)
    if not rec or rec.get("callStatus") != "IN_PROGRESS":
      return False
    has_real_turn = any(not t.get("hidden") for t in rec.get("turns", []))
    if not has_real_turn:
      return False
    last_key = rec.get("lastAutoRefreshKey", "")
    last_at = float(rec.get("lastAutoRefreshAt", 0.0))
    if last_key == tab_key and (now - last_at) < 12.0:
      return False
    rec["lastAutoRefreshKey"] = tab_key
    rec["lastAutoRefreshAt"] = now
    conv_name = rec["conversationName"]
    ha_participant = rec["humanAgentParticipant"]

  platform = tab_entry.get("platform", "")
  rec_id = tab_entry.get("recordId") or tab_entry.get("tabType") or "Record"
  tab_label = f"[{platform}] {rec_id}" if platform else rec_id
  nudge_text = (
      f"[ServiceNow workspace update: Advocate just opened {tab_entry.get('tabType', 'Record')} "
      f"({rec_id}). Immediately update your guidance and suggested reply with the exact "
      f"balances, transactions, Faro card statuses, or claim denial codes from all synced "
      f"ServiceNow tabs — while still enforcing the mandatory Name + DOB identity gate if "
      f"the caller has not yet explicitly provided their full name and date of birth.]"
  )

  def _worker() -> None:
    try:
      payload = json.dumps({
          "textInput": {
              "text": nudge_text,
              "languageCode": "en-US",
          }
      }).encode("utf-8")
      status, raw, _ = _call_dialogflow(
          "POST", f"v2beta1/{ha_participant}:analyzeContent", payload
      )
      if status >= 400:
        logger.warning("Auto tab-refresh AnalyzeContent returned HTTP %s", status)
        return
      parsed = json.loads(raw.decode("utf-8"))
      _append_active_call_turn(
          ha_participant,
          nudge_text,
          parsed,
          role_override="HUMAN_AGENT",
          conv_name_hint=conv_name,
          hidden=True,
          tab_label=tab_label,
      )
      logger.info("Auto-refreshed Companion Agent guidance for %s", tab_label)
    except Exception:
      logger.exception("Auto tab-refresh failed for %s", tab_label)

  threading.Thread(target=_worker, daemon=True).start()
  return True


def _clear_active_call_by_name(conv_name: str) -> None:
  with _tab_lock:
    to_remove = [
        user for user, rec in _active_call_store.items()
        if rec.get("conversationName") == conv_name
    ]
    for user in to_remove:
      _active_call_store.pop(user, None)


def _mark_active_call_ended(agent_user: str, conv_name: str, summary_text: str = "") -> None:
  now = int(time.time())
  with _tab_lock:
    rec = _active_call_store.get(agent_user)
    if rec and rec.get("conversationName") == conv_name:
      rec["callStatus"] = "ENDED"
      rec["endedAt"] = now
      rec["updatedAt"] = now
      if summary_text:
        rec["summaryText"] = summary_text


def _create_dialogflow_conversation(profile_key: str) -> tuple[dict | None, int, str]:
  profile_cfg = ALLOWED_PROFILES.get(profile_key)
  if not profile_cfg:
    return None, 400, "Invalid profileKey"
  profile_name = profile_cfg["name"]

  status, raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/projects/{GCP_PROJECT_ID}/locations/{GCP_LOCATION}/conversations",
      json.dumps({"conversationProfile": profile_name}).encode("utf-8"),
  )
  if status >= 400:
    return None, 502, "Failed to create conversation"
  conv = json.loads(raw.decode("utf-8"))
  conv_name = conv.get("name", "")
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return None, 502, "Unexpected conversation resource"

  eu_status, eu_raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}/participants",
      json.dumps({"role": "END_USER"}).encode("utf-8"),
  )
  ha_status, ha_raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}/participants",
      json.dumps({"role": "HUMAN_AGENT"}).encode("utf-8"),
  )
  if eu_status >= 400 or ha_status >= 400:
    return None, 502, "Failed to create participants"

  end_user = json.loads(eu_raw.decode("utf-8"))
  human_agent = json.loads(ha_raw.decode("utf-8"))
  return {
      "conversationName": conv_name,
      "profileKey": profile_key,
      "conversationProfileName": profile_name,
      "endUserParticipant": end_user.get("name", ""),
      "humanAgentParticipant": human_agent.get("name", ""),
  }, 200, ""


@app.after_request
def _apply_security_headers(resp: Response) -> Response:
  is_cxone = request.path == "/cxone"
  frame_ancestors = "'self'" if is_cxone else f"'self' {ALLOWED_FRAME_ANCESTOR}"
  permissions = (
      "camera=(), microphone=(self), geolocation=()"
      if is_cxone
      else "camera=(), microphone=(), geolocation=()"
  )
  # TODO(security): 'unsafe-inline' is required in style-src only because
  # Google's <agent-assist-companion-agent> web component injects shadow-DOM
  # styles at runtime. script-src strictly forbids 'unsafe-inline'/'unsafe-eval'.
  resp.headers["Content-Security-Policy"] = (
      "default-src 'self'; "
      "script-src 'self' https://www.gstatic.com; "
      "style-src 'self' 'unsafe-inline' https://www.gstatic.com https://fonts.googleapis.com; "
      "font-src 'self' https://fonts.gstatic.com https://www.gstatic.com data:; "
      "img-src 'self' https://www.gstatic.com data:; "
      "connect-src 'self'; "
      "object-src 'none'; "
      f"frame-ancestors {frame_ancestors};"
  )
  resp.headers["X-Content-Type-Options"] = "nosniff"
  resp.headers["Referrer-Policy"] = "no-referrer"
  resp.headers["Permissions-Policy"] = permissions
  if request.path.startswith("/api/") or request.path.startswith("/uim-proxy/"):
    resp.headers["Cache-Control"] = "no-store"
  return resp


@app.route("/healthz", methods=["GET"])
def healthz():
  return jsonify({"status": "ok"})


@app.route("/", methods=["GET"])
def index():
  return render_template(
      "index.html",
      ui_modules_channel=UI_MODULES_CHANNEL,
      conversation_profile_name=CONVERSATION_PROFILE_NAME,
      allowed_frame_ancestor=ALLOWED_FRAME_ANCESTOR,
      default_profile_key=DEFAULT_PROFILE_KEY,
      profiles=ALLOWED_PROFILES,
  )


@app.route("/cxone", methods=["GET"])
def cxone_softphone():
  return render_template(
      "cxone.html",
      default_profile_key=DEFAULT_PROFILE_KEY,
      profiles=ALLOWED_PROFILES,
      servicenow_origin=ALLOWED_FRAME_ANCESTOR,
  )


@app.route("/api/session", methods=["POST"])
@app.route("/uim-proxy/register", methods=["POST"])
def register_session():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  token = _issue_session_token()
  return jsonify({
      "token": token,
      "defaultProfileKey": DEFAULT_PROFILE_KEY,
      "conversationProfileName": CONVERSATION_PROFILE_NAME,
      "profiles": {
          k: {"label": v["label"], "name": v["name"]}
          for k, v in ALLOWED_PROFILES.items()
      },
      "allowedParentOrigin": ALLOWED_FRAME_ANCESTOR,
      "uiModulesChannel": UI_MODULES_CHANNEL,
  })


@app.route("/api/conversations/active", methods=["GET"])
def get_active_conversation():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  agent_user = _sanitize_text(request.args.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400
  try:
    since_turn = max(0, int(request.args.get("sinceTurn", "0")))
  except ValueError:
    since_turn = 0

  active = _get_active_call(agent_user, since_turn=since_turn)
  if not active:
    return jsonify({"active": False})
  return jsonify({"active": True, **active})


@app.route("/api/conversations/start", methods=["POST"])
def start_conversation():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  profile_key = str(data.get("profileKey", DEFAULT_PROFILE_KEY)).strip()
  agent_user = _sanitize_text(data.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  created, status, err = _create_dialogflow_conversation(profile_key)
  if err or not created:
    return jsonify({"error": err}), status

  now = int(time.time())
  call_record = {
      **created,
      "startedAt": now,
      "updatedAt": now,
      "endedAt": None,
      "source": "standalone",
      "callRefId": "",
      "callStatus": "IN_PROGRESS",
      "cxoneMeta": {},
      "summaryText": "",
      "turnSeq": 0,
      "turns": [],
  }
  _set_active_call(agent_user, call_record)
  return jsonify({**created, "startedAt": now})


@app.route("/api/cxone/calls/answer", methods=["POST"])
def cxone_answer_call():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  agent_user = _sanitize_text(data.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  profile_key = str(data.get("profileKey", DEFAULT_PROFILE_KEY)).strip()
  raw_ref = _sanitize_text(data.get("callRefId", ""), 48)
  call_ref_id = raw_ref if (raw_ref and CALL_REF_RE.fullmatch(raw_ref)) else f"CX-{secrets.randbelow(900000) + 100000}"

  pindrop = _sanitize_text(data.get("pindropRisk", "Low"), 16)
  if pindrop not in ALLOWED_PINDROP_RISKS:
    pindrop = "Low"

  cxone_meta = {
      "callRefId": call_ref_id,
      "omniQueue": _sanitize_text(data.get("omniQueue", "Employer-MultiPlatform-Tier1"), 80) or "Employer-MultiPlatform-Tier1",
      "employerGroup": _sanitize_text(data.get("employerGroup", "Apex Health Corp (WEX / FTPS / CYC)"), 120),
      "ivrAuthStatus": _sanitize_text(data.get("ivrAuthStatus", "Partial (ZIP Verified in IVR)"), 80),
      "highAuthStatus": _sanitize_text(data.get("highAuthStatus", "Required before account disclosure"), 100),
      "pindropRisk": pindrop,
      "ivrSummary": _sanitize_text(data.get("ivrSummary", ""), 600),
      "callerPhone": _sanitize_text(data.get("callerPhone", "+1 (555) 014-8821"), 32),
  }

  call_source = str(data.get("source", "cxone")).strip()
  if call_source not in ("cxone", "queue_pickup"):
    call_source = "cxone"
  if bool(data.get("clearTabs", False)):
    with _tab_lock:
      entry = _agent_tab_store.get(agent_user)
      if entry:
        entry["tabs"].clear()
        entry["seq"] += 1

  prev = _get_active_call(agent_user)
  if prev and prev.get("callStatus") == "IN_PROGRESS":
    _call_dialogflow("POST", f"v2beta1/{prev['conversationName']}:complete", b"{}")

  created, status, err = _create_dialogflow_conversation(profile_key)
  if err or not created:
    return jsonify({"error": err}), status

  precall_lines = [
      f"Incoming Call Pre-Call Context | Call Reference Number={call_ref_id}",
      f"OMNI Queue={cxone_meta['omniQueue']}",
      f"Employer Group={cxone_meta['employerGroup']}",
      f"IVR Auth Status={cxone_meta['ivrAuthStatus']}",
      f"High Auth Status={cxone_meta['highAuthStatus']}",
      f"Pindrop Fraud Risk={cxone_meta['pindropRisk']}",
  ]
  if cxone_meta["ivrSummary"]:
    precall_lines.append(f"IVR Conversation Summary={cxone_meta['ivrSummary']}")

  extra_refs = {
      "cxone_precall_context": {
          "contextContents": [{
              "content": " | ".join(precall_lines)[:MAX_CONTEXT_CONTENT_CHARS],
              "contentFormat": "PLAIN_TEXT",
          }],
          "updateMode": "OVERWRITE",
          "languageCode": "en-US",
      }
  }
  open_tabs = _get_agent_tabs_snapshot(agent_user)
  ing_status, ingested_keys = _ingest_tabs_to_dialogflow(
      created["conversationName"], open_tabs, extra_refs=extra_refs
  )
  if ing_status >= 400:
    logger.warning("Pre-call context ingest returned HTTP %s", ing_status)

  now = int(time.time())
  call_record = {
      **created,
      "startedAt": now,
      "updatedAt": now,
      "endedAt": None,
      "source": call_source,
      "callRefId": call_ref_id,
      "callStatus": "IN_PROGRESS",
      "cxoneMeta": cxone_meta,
      "summaryText": "",
      "turnSeq": 0,
      "turns": [],
  }
  _set_active_call(agent_user, call_record)
  logger.info("Answered call source=%s callRefId=%s ingestedKeys=%d", call_source, call_ref_id, len(ingested_keys))
  return jsonify({
      **created,
      "source": call_source,
      "callRefId": call_ref_id,
      "callStatus": "IN_PROGRESS",
      "cxoneMeta": cxone_meta,
      "startedAt": now,
      "ingestedKeys": ingested_keys,
  })


@app.route("/api/cxone/calls/utterance", methods=["POST"])
def cxone_utterance():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  agent_user = _sanitize_text(data.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400
  role = str(data.get("role", "END_USER")).strip()
  if role not in ("END_USER", "HUMAN_AGENT"):
    return jsonify({"error": "Role must be END_USER or HUMAN_AGENT"}), 400
  text = _sanitize_text(data.get("text", ""), 2000)
  if not text:
    return jsonify({"error": "Utterance text is required"}), 400

  active = _get_active_call(agent_user)
  if not active or active.get("callStatus") != "IN_PROGRESS":
    return jsonify({"error": "No active call in progress"}), 409

  participant = (
      active["endUserParticipant"]
      if role == "END_USER"
      else active["humanAgentParticipant"]
  )
  payload = json.dumps({
      "textInput": {
          "text": text,
          "languageCode": "en-US",
      }
  }).encode("utf-8")
  status, raw, _ = _call_dialogflow("POST", f"v2beta1/{participant}:analyzeContent", payload)
  if status >= 400:
    return jsonify({"error": "Failed to analyze utterance"}), status if 400 <= status < 500 else 502

  parsed = json.loads(raw.decode("utf-8"))
  seq = _append_active_call_turn(participant, text, parsed, role_override=role)
  return jsonify({
      "turnSeq": seq,
      "role": role,
      "callRefId": active.get("callRefId", ""),
      "response": parsed,
  })


@app.route("/api/cxone/calls/end", methods=["POST"])
def cxone_end_call():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  agent_user = _sanitize_text(data.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  active = _get_active_call(agent_user)
  if not active:
    return jsonify({"ended": True, "summaryText": ""})

  conv_name = active["conversationName"]
  summary_text = ""
  s_status, s_raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}/suggestions:suggestConversationSummary",
      b"{}",
  )
  if s_status == 200:
    try:
      s_obj = json.loads(s_raw.decode("utf-8"))
      summary_text = (s_obj.get("summary") or {}).get("text", "")
    except Exception:
      summary_text = ""

  _call_dialogflow("POST", f"v2beta1/{conv_name}:complete", b"{}")
  _mark_active_call_ended(agent_user, conv_name, summary_text=summary_text)
  return jsonify({
      "ended": True,
      "callRefId": active.get("callRefId", ""),
      "summaryText": summary_text,
  })


@app.route("/api/pubsub/dialogflow-events", methods=["POST"])
def pubsub_dialogflow_events():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  ok, err_status, err_msg = _verify_pubsub_token()
  if not ok:
    return jsonify({"error": err_msg}), err_status

  envelope = request.get_json(silent=True) or {}
  msg = envelope.get("message")
  if not isinstance(msg, dict) or not msg.get("data"):
    return jsonify({"error": "Invalid Pub/Sub envelope"}), 400

  try:
    decoded = json.loads(base64.b64decode(msg["data"]).decode("utf-8"))
  except Exception:
    return jsonify({"error": "Malformed Pub/Sub message data"}), 400

  conv_name = _sanitize_text(decoded.get("conversation", ""), 256)
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return jsonify({"ignored": True, "reason": "unknown_conversation"}), 200

  new_msg = decoded.get("newMessagePayload") or {}
  suggestion = decoded.get("newSuggestionPayload")
  text = _sanitize_text(new_msg.get("content", ""), 2000)
  role = new_msg.get("participantRole", "END_USER")
  participant = _sanitize_text(new_msg.get("participant", ""), 256)

  response_obj = {}
  if new_msg:
    response_obj["message"] = new_msg
  if suggestion:
    response_obj["humanAgentSuggestionResults"] = [suggestion]

  seq = 0
  if text or suggestion:
    seq = _append_active_call_turn(
        participant,
        text or "[Live voice suggestion]",
        response_obj,
        role_override=role if role in ("END_USER", "HUMAN_AGENT") else "",
        conv_name_hint=conv_name,
    )
  return jsonify({"received": True, "turnSeq": seq})


@app.route("/api/conversations/context", methods=["POST"])
def ingest_conversation_context():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  conv_name = str(data.get("conversationName", "")).strip()
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return jsonify({"error": "Invalid conversation"}), 400

  raw_tabs = data.get("tabs")
  if not isinstance(raw_tabs, list) or not raw_tabs or len(raw_tabs) > MAX_TABS_PER_AGENT:
    return jsonify({"error": "Provide 1 to 12 tab entries"}), 400

  normalized_tabs = []
  for raw_tab in raw_tabs:
    if not isinstance(raw_tab, dict):
      return jsonify({"error": "Invalid tab object"}), 400
    tab_entry, err = _normalize_tab_payload(raw_tab)
    if err or not tab_entry:
      return jsonify({"error": err or "Invalid tab payload"}), 400
    normalized_tabs.append(tab_entry)

  status, keys = _ingest_tabs_to_dialogflow(conv_name, normalized_tabs)
  if status >= 400:
    return jsonify({"error": "Failed to ingest ServiceNow tab context"}), status if 400 <= status < 500 else 502

  logger.info("Ingested %d ServiceNow context keys into conversation", len(keys))
  return jsonify({"ingestedKeys": keys, "count": len(keys)})


@app.route("/api/servicenow/tab-context", methods=["POST"])
def receive_servicenow_tab_context():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  ok, err_status, err_msg = _verify_sn_bridge_token()
  if not ok:
    return jsonify({"error": err_msg}), err_status

  data = request.get_json(silent=True) or {}
  agent_user = _sanitize_text(data.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  tab_entry, err = _normalize_tab_payload(data)
  if err or not tab_entry:
    return jsonify({"error": err or "Invalid tab payload"}), 400

  seq = _record_agent_tab(agent_user, tab_entry)

  ingested_direct = False
  auto_refreshed = False
  active = _get_active_call(agent_user)
  if active and active.get("callStatus") == "IN_PROGRESS":
    st, _ = _ingest_tabs_to_dialogflow(active["conversationName"], [tab_entry])
    ingested_direct = st < 400
    if ingested_direct:
      auto_refreshed = _schedule_tab_context_refresh(agent_user, tab_entry)

  logger.info(
      "Received ServiceNow tab push tabKey=%s seq=%d ingestedDirect=%s autoRefreshed=%s",
      tab_entry["tabKey"],
      seq,
      ingested_direct,
      auto_refreshed,
  )
  return jsonify({
      "accepted": True,
      "seq": seq,
      "tabKey": tab_entry["tabKey"],
      "ingestedDirect": ingested_direct,
      "autoRefreshed": auto_refreshed,
  })


@app.route("/api/servicenow/tab-context", methods=["GET"])
def poll_servicenow_tab_context():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  agent_user = _sanitize_text(request.args.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400
  try:
    since = int(request.args.get("since", "0"))
  except ValueError:
    since = 0

  now = int(time.time())
  with _tab_lock:
    entry = _agent_tab_store.get(agent_user)
    if not entry:
      return jsonify({"seq": 0, "changed": False, "tabs": []})
    _prune_tabs_locked(entry, now)
    seq = entry["seq"]
    if seq <= since:
      return jsonify({"seq": seq, "changed": False, "tabs": []})
    tabs = list(entry["tabs"].values())

  return jsonify({"seq": seq, "changed": True, "tabs": tabs})


@app.route("/api/servicenow/tab-context", methods=["DELETE"])
def clear_servicenow_tab_context():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  agent_user = _sanitize_text(request.args.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  with _tab_lock:
    entry = _agent_tab_store.get(agent_user)
    if entry:
      entry["tabs"].clear()
      entry["seq"] += 1
      seq = entry["seq"]
    else:
      seq = 0
  return jsonify({"cleared": True, "seq": seq})


@app.route("/api/conversations/message", methods=["POST"])
def send_message():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  participant = str(data.get("participant", "")).strip()
  text = str(data.get("text", "")).strip()
  if not PARTICIPANT_NAME_RE.fullmatch(participant):
    return jsonify({"error": "Invalid participant"}), 400
  if not text or len(text) > 2000:
    return jsonify({"error": "Message text must be between 1 and 2000 characters"}), 400

  payload = json.dumps({
      "textInput": {
          "text": text,
          "languageCode": "en-US",
      }
  }).encode("utf-8")
  status, raw, _ = _call_dialogflow("POST", f"v2beta1/{participant}:analyzeContent", payload)
  if status >= 400:
    return jsonify({"error": "Failed to analyze message"}), status if 400 <= status < 500 else 502
  turn_seq = 0
  try:
    turn_seq = _append_active_call_turn(participant, text, json.loads(raw.decode("utf-8")))
  except Exception:
    logger.warning("Could not cache turn for refresh replay")
  resp = Response(raw, status=200, mimetype="application/json")
  if turn_seq:
    resp.headers["X-Turn-Seq"] = str(turn_seq)
  return resp


@app.route("/api/conversations/summarize", methods=["POST"])
def summarize_conversation():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  conv_name = str(data.get("conversationName", "")).strip()
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return jsonify({"error": "Invalid conversation"}), 400

  status, raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}/suggestions:suggestConversationSummary",
      b"{}",
  )
  if status >= 400:
    return jsonify({"error": "Summary generation unavailable on this profile"}), status if 400 <= status < 500 else 502
  return Response(raw, status=200, mimetype="application/json")


@app.route("/api/conversations/complete", methods=["POST"])
def complete_conversation():
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  data = request.get_json(silent=True) or {}
  conv_name = str(data.get("conversationName", "")).strip()
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return jsonify({"error": "Invalid conversation"}), 400

  status, _, _ = _call_dialogflow("POST", f"v2beta1/{conv_name}:complete", b"{}")
  _clear_active_call_by_name(conv_name)
  if status >= 400:
    return jsonify({"error": "Failed to complete conversation"}), 502
  return jsonify({"completed": True})


@app.route("/uim-proxy/<path:subpath>", methods=["GET", "POST", "PATCH"])
def uim_proxy(subpath: str):
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  clean_path = subpath.lstrip("/")
  if clean_path.startswith("v2/"):
    clean_path = "v2beta1/" + clean_path[3:]
  elif clean_path.startswith("projects/"):
    clean_path = "v2beta1/" + clean_path

  if ".." in clean_path or "%" in clean_path or "@" in clean_path or "//" in clean_path:
    return jsonify({"error": "Invalid proxy path"}), 400
  if not ALLOWED_PROXY_PATH_RE.fullmatch(clean_path):
    logger.warning("Blocked disallowed proxy path: %s", clean_path[:120])
    return jsonify({"error": "Disallowed proxy path"}), 403

  filtered_query = []
  for key, val in request.args.items():
    if key in ALLOWED_QUERY_KEYS and len(val) <= 256:
      filtered_query.append((key, val))
  query_str = urllib.parse.urlencode(filtered_query)

  body_bytes = request.get_data() if request.method in ("POST", "PATCH") else None
  status, raw, content_type = _call_dialogflow(
      request.method, clean_path, body_bytes, query_str
  )
  return Response(raw, status=status, content_type=content_type)


if __name__ == "__main__":
  port = int(os.environ.get("PORT", "8080"))
  app.run(host="127.0.0.1", port=port, debug=False)
