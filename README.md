# ServiceNow OpenFrame + Google Companion Agent (Multi-Tab Context Bridge)

Embeds Google's official `<agent-assist-companion-agent>` UI Module inside **ServiceNow OpenFrame** (Service Operations Workspace / Configurable Workspace) so the Companion Agent:

1. **Persists without reloading** as advocates switch across ServiceNow Workspace tabs (and survives browser reloads via server-side active conversation replay).
2. **Supports Call-Answer-from-Queue start flow** (`Answer Call` / `End` in OpenFrame, or separate-window `/cxone` softphone + Cloud Pub/Sub push webhook) so pre-call IVR/auth context loads on pickup before the first tab is opened.
3. **Automatically carries live ServiceNow tab context** (e.g., `Incident`, `Interaction`, or custom account/card tabs across **WEX**, **Core (FTPS)**, and **CYC** platforms with color-coded badges) into Dialogflow via `Conversations.IngestContextReferences`, accumulating context across multiple tabs.
4. **Keeps all GCP credentials strictly server-side** behind a hardened Cloud Run Backend-for-Frontend (BFF) and `/uim-proxy`.

---

## Architecture

```text
ServiceNow Workspace (Browser)                  ServiceNow Server
┌──────────────────────────────┐               ┌──────────────────────────────┐
│ Advocate opens Tab 1, Tab 2  │──GlideAjax───►│ Script Include:              │
│ (onLoad Client Script)       │               │ CompanionTabBridge           │
└──────────────────────────────┘               │ (GlideRecordSecure +         │
                                               │  RESTMessageV2)              │
┌──────────────────────────────┐               └──────────────┬───────────────┘
│ OpenFrame Panel (Persistent) │                              │ POST /api/servicenow/tab-context
│ <agent-assist-companion-agent>│                             │ (X-SN-Bridge-Token)
└──────────────┬───────────────┘                              ▼
               │ /uim-proxy + /api/conversations/*     ┌──────────────────────┐
               └──────────────────────────────────────►│ Cloud Run BFF        │
                                                       │ (app/app.py)         │
                                                       └──────────┬───────────┘
                                                                  │ Server-side GCP Auth
                                                                  ▼
                                                       ┌──────────────────────┐
                                                       │ Dialogflow v2beta1   │
                                                       │ IngestContextRefs +  │
                                                       │ Companion Agent      │
                                                       └──────────────────────┘
```

---

## Repository Layout

- `app/` — Flask + Gunicorn Cloud Run BFF (`app.py`), OpenFrame UI (`templates/index.html`, `static/app.js`, `static/styles.css`), separate-window telephony softphone (`/cxone` via `templates/cxone.html`, `static/cxone.js`, `static/cxone.css`), Cloud Pub/Sub event webhook (`/api/pubsub/dialogflow-events`), `Dockerfile`, and `requirements.txt`.
- `servicenow/` — ServiceNow Workspace `onLoad` Client Script (`client_script_incident_onload.js`) and server-side Script Include (`script_include_CompanionTabBridge.js`).
- `workflows/` — `CompanionAgentWorkflow` JSON definition (`servicenow_multitab_workflow.json`).
- `scripts/` — Provisioning script (`provision_companion_agent.py`) and end-to-end verification script (`verify_e2e.py`).
- `.env.example` — Environment variable template for Cloud Run deployment.

---

## Quickstart

### 1. Provision the Companion Agent Workflow & Profile
```bash
export GCP_PROJECT_ID="your-gcp-project-id"
export GCP_LOCATION="global"
export DIALOGFLOW_HOST="staging-dialogflow.sandbox.googleapis.com"
python3 scripts/provision_companion_agent.py
```

### 2. Deploy the Cloud Run BFF
Copy `.env.example` to a gitignored `cloud_run_env.yaml`, fill in your values (including strong random values for `SERVICENOW_BRIDGE_TOKEN` and `SESSION_SECRET`), and deploy:

```bash
gcloud run deploy sn-openframe-companion \
  --source=./app \
  --project="${GCP_PROJECT_ID}" \
  --region=us-central1 \
  --service-account="your-dialogflow-sa@${GCP_PROJECT_ID}.iam.gserviceaccount.com" \
  --allow-unauthenticated \
  --max-instances=1 \
  --env-vars-file=cloud_run_env.yaml
```

### 3. Configure ServiceNow (PDI / Dev Instance)
1. **OpenFrame Configuration (`All → OpenFrame → Configurations`):**
   - Set **URL** to your Cloud Run service URL, **Active** = `true`, and assign the `sn_openframe_user` role to your test user.
2. **System Properties (`sys_properties`):**
   - `companion.bridge.url` = `https://<your-cloud-run-url>/api/servicenow/tab-context`
   - `companion.bridge.token` = `<same SERVICENOW_BRIDGE_TOKEN configured on Cloud Run>`
3. **Script Include (`All → System Definition → Script Includes`):**
   - Name: `CompanionTabBridge`, **Accessible from**: `All application scopes`, **Glide AJAX enabled**: `true` (assign role `sn_openframe_user` or `admin`).
   - Paste `servicenow/script_include_CompanionTabBridge.js`.
4. **Client Script (`All → System Definition → Client Scripts`):**
   - Table: `Incident [incident]`, **UI Type**: `All`, **Type**: `onLoad`, **Active**: `true`.
   - Paste `servicenow/client_script_incident_onload.js`.

### 4. Verify End-to-End
```bash
export CLOUD_RUN_URL="https://<your-cloud-run-url>"
export SERVICENOW_BRIDGE_TOKEN="<your-bridge-token>"
export ALLOWED_FRAME_ANCESTOR="https://<your-instance>.service-now.com"
python3 scripts/verify_e2e.py
```

---

## Security Notes (Prototype vs. Production)

- **Included hardening:** Strict CSP (`frame-ancestors` locked to your ServiceNow origin, no `unsafe-inline` in `script-src`), zero `innerHTML` usage, server-side GCP auth behind `/uim-proxy` with strict resource path/query allowlists, rate limiting, HMAC session tokens, and `hmac.compare_digest` verification on the ServiceNow bridge token.
- **Required before production:** Replace anonymous prototype session issuance with enterprise SSO / OIDC JWT verification, replace the shared bridge token with OAuth 2.0 / mTLS between ServiceNow and the BFF, and bind conversations strictly to the authenticated agent identity.
