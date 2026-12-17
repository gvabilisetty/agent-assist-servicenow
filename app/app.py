"""ServiceNow OpenFrame + Google Companion Agent Multi-Tab Context BFF.

Runs as a Backend-for-Frontend (BFF) hosting Google's official
<agent-assist-companion-agent> UI Module inside ServiceNow OpenFrame while
keeping all Google Cloud credentials strictly server-side behind /uim-proxy
and carrying live ServiceNow workspace tab context into Dialogflow via
Conversations.IngestContextReferences.

TODO(security): This prototype issues ephemeral HMAC-signed session tokens for
testing inside a ServiceNow Personal Developer Instance (PDI) and uses a shared
SERVICENOW_BRIDGE_TOKEN header for ServiceNow Script Include pushes. Before any
production deployment, replace anonymous session issuance with enterprise SSO /
OIDC JWT validation, authenticate ServiceNow server-to-server calls via OAuth 2.0
or mTLS, and bind conversations strictly to the authenticated agent identity.
"""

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

# Strict server-side allowlist of selectable conversation profiles (prevents IDOR/SSRF).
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
RATE_LIMIT_MAX_REQUESTS = 240
RATE_LIMIT_WINDOW_SECONDS = 60
TAB_CONTEXT_TTL_SECONDS = 1800
MAX_TABS_PER_AGENT = 12
MAX_TURNS_PER_CALL = 50
MAX_TRACKED_AGENTS = 100
MAX_CONTEXT_CONTENT_CHARS = 4000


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

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024  # 256 KB max request body

_gcp_credentials = None
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
_tab_lock = threading.Lock()
# Maps agent_user -> {"seq": int, "tabs": OrderedDict[tab_key, dict]}
_agent_tab_store: OrderedDict[str, dict] = OrderedDict()
# Maps agent_user -> active conversation dict (with bounded turn history)
# so full browser refreshes (F5) re-attach cleanly without losing state.
# TODO(security): Move _agent_tab_store and _active_call_store to shared
# encrypted state (Redis/Firestore/Spanner) keyed by SSO-verified agent identity
# before scaling beyond 1 prototype instance.
_active_call_store: OrderedDict[str, dict] = OrderedDict()


def _get_gcp_headers() -> dict[str, str]:
  """Returns server-side GCP Bearer auth headers without exposing tokens."""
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


def _format_tab_content(tab: dict) -> str:
  parts = [f"ServiceNow Tab [{tab['tabType']}]"]
  if tab.get("recordId"):
    parts.append(f"Record={tab['recordId']}")
  if tab.get("summary"):
    parts.append(tab["summary"])
  fields = tab.get("fields") or {}
  for k, v in fields.items():
    if v:
      parts.append(f"{k}={v}")
  joined = " | ".join(parts)
  return joined[:MAX_CONTEXT_CONTENT_CHARS]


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


def _set_active_call(agent_user: str, call_record: dict) -> None:
  with _tab_lock:
    if agent_user not in _active_call_store and len(_active_call_store) >= MAX_TRACKED_AGENTS:
      _active_call_store.popitem(last=False)
    _active_call_store[agent_user] = call_record
    _active_call_store.move_to_end(agent_user)


def _get_active_call(agent_user: str) -> dict | None:
  now = int(time.time())
  with _tab_lock:
    rec = _active_call_store.get(agent_user)
    if not rec:
      return None
    if now - int(rec.get("updatedAt", rec.get("startedAt", 0))) > TAB_CONTEXT_TTL_SECONDS:
      _active_call_store.pop(agent_user, None)
      return None
    return {
        "conversationName": rec["conversationName"],
        "profileKey": rec["profileKey"],
        "conversationProfileName": rec["conversationProfileName"],
        "endUserParticipant": rec["endUserParticipant"],
        "humanAgentParticipant": rec["humanAgentParticipant"],
        "startedAt": rec["startedAt"],
        "turns": list(rec["turns"]),
    }


def _append_active_call_turn(participant: str, text: str, response_obj: dict) -> None:
  now = int(time.time())
  with _tab_lock:
    for rec in _active_call_store.values():
      if participant in (rec.get("endUserParticipant"), rec.get("humanAgentParticipant")):
        role = "END_USER" if participant == rec.get("endUserParticipant") else "HUMAN_AGENT"
        rec["turns"].append({
            "role": role,
            "participant": participant,
            "text": text,
            "response": response_obj,
        })
        if len(rec["turns"]) > MAX_TURNS_PER_CALL:
          rec["turns"] = rec["turns"][-MAX_TURNS_PER_CALL:]
        rec["updatedAt"] = now
        return


def _clear_active_call_by_name(conv_name: str) -> None:
  with _tab_lock:
    to_remove = [
        user for user, rec in _active_call_store.items()
        if rec.get("conversationName") == conv_name
    ]
    for user in to_remove:
      _active_call_store.pop(user, None)


@app.after_request
def _apply_security_headers(resp: Response) -> Response:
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
      f"frame-ancestors 'self' {ALLOWED_FRAME_ANCESTOR};"
  )
  resp.headers["X-Content-Type-Options"] = "nosniff"
  resp.headers["Referrer-Policy"] = "no-referrer"
  resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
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
  """Returns the active conversation & turn history for page-refresh recovery."""
  if _is_rate_limited():
    return jsonify({"error": "Rate limit exceeded"}), 429
  if not _verify_session_token(_extract_session_token()):
    return jsonify({"error": "Unauthorized"}), 401

  agent_user = _sanitize_text(request.args.get("agentUser", "admin"), 64) or "admin"
  if not AGENT_USER_RE.fullmatch(agent_user):
    return jsonify({"error": "Invalid agentUser"}), 400

  active = _get_active_call(agent_user)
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
  profile_cfg = ALLOWED_PROFILES.get(profile_key)
  if not profile_cfg:
    return jsonify({"error": "Invalid profileKey"}), 400
  profile_name = profile_cfg["name"]

  conv_payload = json.dumps({"conversationProfile": profile_name}).encode("utf-8")
  status, raw, _ = _call_dialogflow(
      "POST",
      f"v2beta1/projects/{GCP_PROJECT_ID}/locations/{GCP_LOCATION}/conversations",
      conv_payload,
  )
  if status >= 400:
    return jsonify({"error": "Failed to create conversation"}), 502
  conv = json.loads(raw.decode("utf-8"))
  conv_name = conv.get("name", "")
  if not CONVERSATION_NAME_RE.fullmatch(conv_name):
    return jsonify({"error": "Unexpected conversation resource"}), 502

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
    return jsonify({"error": "Failed to create participants"}), 502

  end_user = json.loads(eu_raw.decode("utf-8"))
  human_agent = json.loads(ha_raw.decode("utf-8"))
  now = int(time.time())
  call_record = {
      "conversationName": conv_name,
      "profileKey": profile_key,
      "conversationProfileName": profile_name,
      "endUserParticipant": end_user.get("name", ""),
      "humanAgentParticipant": human_agent.get("name", ""),
      "startedAt": now,
      "updatedAt": now,
      "turns": [],
  }
  _set_active_call(agent_user, call_record)
  return jsonify({
      "conversationName": conv_name,
      "profileKey": profile_key,
      "conversationProfileName": profile_name,
      "endUserParticipant": call_record["endUserParticipant"],
      "humanAgentParticipant": call_record["humanAgentParticipant"],
      "startedAt": now,
  })


@app.route("/api/conversations/context", methods=["POST"])
def ingest_conversation_context():
  """Ingests one or more ServiceNow tabs into Dialogflow contextReferences."""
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

  context_refs: dict[str, dict] = {}
  latest_tab = None
  for raw_tab in raw_tabs:
    if not isinstance(raw_tab, dict):
      return jsonify({"error": "Invalid tab object"}), 400
    tab_entry, err = _normalize_tab_payload(raw_tab)
    if err or not tab_entry:
      return jsonify({"error": err or "Invalid tab payload"}), 400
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

  status, _, _ = _call_dialogflow(
      "POST",
      f"v2beta1/{conv_name}:ingestContextReferences",
      json.dumps({"contextReferences": context_refs}).encode("utf-8"),
  )
  if status >= 400:
    return jsonify({"error": "Failed to ingest ServiceNow tab context"}), status if 400 <= status < 500 else 502

  logger.info("Ingested %d ServiceNow context keys into conversation", len(context_refs))
  return jsonify({
      "ingestedKeys": sorted(context_refs.keys()),
      "count": len(context_refs),
  })


@app.route("/api/servicenow/tab-context", methods=["POST"])
def receive_servicenow_tab_context():
  """Authenticated server-to-server webhook for ServiceNow Script Include pushes."""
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
  logger.info("Received ServiceNow tab push tabKey=%s seq=%d", tab_entry["tabKey"], seq)
  return jsonify({"accepted": True, "seq": seq, "tabKey": tab_entry["tabKey"]})


@app.route("/api/servicenow/tab-context", methods=["GET"])
def poll_servicenow_tab_context():
  """Returns accumulated ServiceNow tabs pushed for the active agent user."""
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
  """Clears stored ServiceNow tabs for the active agent user."""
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
  try:
    _append_active_call_turn(participant, text, json.loads(raw.decode("utf-8")))
  except Exception:
    logger.warning("Could not cache turn for refresh replay")
  return Response(raw, status=200, mimetype="application/json")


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
