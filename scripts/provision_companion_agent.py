"""Provision the ServiceNow Multi-Tab Workflow, Companion Agent, and Conversation Profile.

Usage:
  export GCP_PROJECT_ID=your-project-id
  export GCP_LOCATION=global
  export DIALOGFLOW_HOST=staging-dialogflow.sandbox.googleapis.com
  python3 scripts/provision_companion_agent.py
"""

import json
import os
from pathlib import Path
import subprocess
import urllib.error
import urllib.request

PROJECT_ID = os.environ["GCP_PROJECT_ID"].strip()
LOCATION = os.environ.get("GCP_LOCATION", "global").strip()
DIALOGFLOW_HOST = os.environ.get(
    "DIALOGFLOW_HOST", "staging-dialogflow.sandbox.googleapis.com"
).strip()

BASE = f"https://{DIALOGFLOW_HOST}/v2beta1"
PARENT = f"projects/{PROJECT_ID}/locations/{LOCATION}"
WF_JSON_PATH = (
    Path(__file__).resolve().parent.parent
    / "workflows"
    / "servicenow_multitab_workflow.json"
)


def get_token() -> str:
  return subprocess.check_output(
      ["gcloud", "auth", "application-default", "print-access-token"],
      text=True,
  ).strip()


def call(token: str, method: str, path: str, body: dict | None = None):
  data = json.dumps(body).encode("utf-8") if body is not None else None
  req = urllib.request.Request(
      f"{BASE}/{path}",
      data=data,
      method=method,
      headers={
          "Authorization": f"Bearer {token}",
          "X-Goog-User-Project": PROJECT_ID,
          "Content-Type": "application/json",
      },
  )
  try:
    with urllib.request.urlopen(req, timeout=30) as resp:
      return resp.status, json.loads(resp.read().decode("utf-8"))
  except urllib.error.HTTPError as err:
    return err.code, err.read().decode("utf-8")


def main() -> None:
  token = get_token()
  with open(WF_JSON_PATH, encoding="utf-8") as f:
    wf_payload = json.load(f)

  wf_display = wf_payload["displayName"]
  _, wf_list = call(token, "GET", f"{PARENT}/companionAgentWorkflows?pageSize=100")
  existing_wf = next(
      (w for w in wf_list.get("companionAgentWorkflows", []) if w.get("displayName") == wf_display),
      None,
  )

  if existing_wf:
    wf_payload["name"] = existing_wf["name"]
    st, r_wf = call(token, "PATCH", existing_wf["name"], wf_payload)
  else:
    st, r_wf = call(token, "POST", f"{PARENT}/companionAgentWorkflows", wf_payload)
  assert st == 200, f"Workflow upsert failed: {st} {r_wf}"
  wf_name = r_wf["name"]

  st_pub, r_pub = call(token, "POST", f"{wf_name}:publish", {})
  assert st_pub == 200, f"Workflow publish failed: {st_pub} {r_pub}"

  agent_display = "ServiceNow Multi-Tab Companion"
  _, ag_list = call(token, "GET", f"{PARENT}/companionAgents?pageSize=100")
  existing_ag = next(
      (a for a in ag_list.get("companionAgents", []) if a.get("displayName") == agent_display),
      None,
  )

  agent_body = {
      "displayName": agent_display,
      "description": (
          "You are a real-time AI Companion Agent embedded inside ServiceNow "
          "Workspace supporting Member Advocates across multiple ServiceNow tabs "
          "(Incidents, Interactions, Accounts/HSA/FSA, DS Account Details, and "
          "Card Status).\n\n"
          "Core Operating Rules:\n"
          "1. Cross-Tab Context Synthesis: Always read ALL ingested ServiceNow "
          "tab context references (e.g., servicenow_tab_*, servicenow_active_tab) "
          "and carry details across tab switches.\n"
          "2. Authorization First: Enforce high-level caller verification before "
          "disclosing account balances, claims, or card statuses. If DS Account "
          "Details is active, require separate division verification.\n"
          "3. Workflow Alignment: Follow the ServiceNow Multi-Tab Context Guide."
      ),
      "companionAgentWorkflowSpecs": [{
          "workflow": wf_name,
          "proactiveEnabled": True,
          "reactiveEnabled": True,
      }],
      "skillConfigs": [{
          "skillTriggeringEvent": "END_OF_UTTERANCE",
          "guidanceSkillConfig": {
              "suggestedReplyConfig": {},
              "guidanceInstructions": [{
                  "displayName": "ServiceNow Active Tab Context Awareness",
                  "displayDetails": (
                      "Actively synthesize details across ALL ingested ServiceNow "
                      "workspace tabs (Incident/Interaction IDs, Caller name, "
                      "Priority/Status, account balances, DS Account flags, and "
                      "Card delivery status). Cite exact values from synced tabs "
                      "in concise bullets and draft a natural reply."
                  ),
                  "condition": (
                      "When ServiceNow tab context is present in ingested context "
                      "references and the customer or advocate references a ticket, "
                      "incident, account, balance, DS account, claim, or card."
                  ),
                  "actions": [
                      {
                          "description": (
                              "List exact key facts carried from all visited "
                              "ServiceNow tabs (record IDs, statuses, balances, "
                              "card tracking)."
                          )
                      },
                      {
                          "description": (
                              "Provide a warm, grounded suggested reply using "
                              "the synced tab context while enforcing authorization."
                          )
                      },
                  ],
              }],
          },
      }],
  }

  if existing_ag:
    agent_body["name"] = existing_ag["name"]
    st_ag, r_ag = call(token, "PATCH", existing_ag["name"], agent_body)
  else:
    st_ag, r_ag = call(token, "POST", f"{PARENT}/companionAgents", agent_body)
  assert st_ag == 200, f"Companion Agent upsert failed: {st_ag} {r_ag}"
  agent_name = r_ag["name"]

  profile_display = "ServiceNow Multi-Tab Test Profile"
  _, pr_list = call(token, "GET", f"{PARENT}/conversationProfiles?pageSize=100")
  existing_pr = next(
      (p for p in pr_list.get("conversationProfiles", []) if p.get("displayName") == profile_display),
      None,
  )

  profile_body = {
      "displayName": profile_display,
      "languageCode": "en-US",
      "humanAgentAssistantConfig": {
          "humanAgentSuggestionConfig": {"companionAgent": agent_name},
          "messageAnalysisConfig": {},
      },
  }
  if existing_pr:
    profile_body["name"] = existing_pr["name"]
    st_pr, r_pr = call(
        token,
        "PATCH",
        f"{existing_pr['name']}?updateMask=human_agent_assistant_config",
        profile_body,
    )
  else:
    st_pr, r_pr = call(token, "POST", f"{PARENT}/conversationProfiles", profile_body)
  assert st_pr == 200, f"Conversation Profile upsert failed: {st_pr} {r_pr}"

  print("Workflow:", wf_name)
  print("Companion Agent:", agent_name)
  print("Conversation Profile:", r_pr["name"])


if __name__ == "__main__":
  main()
