// ServiceNow Script Include: CompanionTabBridge
// Scope: Global | Accessible from: All application scopes | Glide AJAX enabled: true
//
// Recommended: Store endpoint and bridge token in ServiceNow System Properties
// (`sys_properties`):
//   - companion.bridge.url   = https://your-cloud-run-service.run.app/api/servicenow/tab-context
//   - companion.bridge.token = <matching SERVICENOW_BRIDGE_TOKEN env var on Cloud Run>

var CompanionTabBridge = Class.create();
CompanionTabBridge.prototype = Object.extendsObject(AbstractAjaxProcessor, {

  pushRecordContext: function() {
    var table = String(this.getParameter('sysparm_table') || '');
    var sysId = String(this.getParameter('sysparm_sys_id') || '');
    var allowedTables = {
      incident: 'Incident',
      interaction: 'Interaction',
      u_wex_account: 'WEX Account',
      u_core_ftps_claim: 'Core (FTPS)',
      u_cyc_account: 'CYC Account'
    };
    if (!allowedTables[table] || !sysId) {
      return 'ignored';
    }

    var gr = new GlideRecordSecure(table);
    if (!gr.get(sysId)) {
      return 'not_found';
    }

    var number = gr.getValue('u_number') || gr.getValue('number') || sysId;
    var shortDesc = '';
    var fields = {};
    var tabKey = table + '_' + number;

    if (table === 'u_wex_account') {
      tabKey = 'wex_' + number;
      shortDesc = 'WEX ' + (gr.getValue('u_account') || '') + ' - ' + (gr.getValue('u_member_name') || '');
      fields.platform = 'WEX';
      fields.member_name = gr.getValue('u_member_name') || '';
      fields.member_dob = gr.getValue('u_member_dob') || '';
      fields.account = gr.getValue('u_account') || '';
      fields.account_status = gr.getValue('u_account_status') || '';
      fields.balance = gr.getValue('u_balance') || '';
      fields.faro_card_status = gr.getValue('u_faro_card_status') || '';
      fields.recent_transactions = gr.getValue('u_recent_transactions') || '';
    } else if (table === 'u_core_ftps_claim') {
      tabKey = 'ftps_' + number;
      shortDesc = 'Core (FTPS) ' + (gr.getValue('u_account') || '') + ' - ' + (gr.getValue('u_notional_claim') || '');
      fields.platform = 'Core (FTPS)';
      fields.member_name = gr.getValue('u_member_name') || '';
      fields.account = gr.getValue('u_account') || '';
      fields.remaining_balance = gr.getValue('u_remaining_balance') || '';
      fields.notional_claim = gr.getValue('u_notional_claim') || '';
      fields.claim_status = gr.getValue('u_claim_status') || '';
      fields.denial_reason = gr.getValue('u_denial_reason') || '';
    } else if (table === 'u_cyc_account') {
      tabKey = 'cyc_' + number;
      shortDesc = 'CYC ' + (gr.getValue('u_account') || '') + ' - ' + (gr.getValue('u_member_name') || '');
      fields.platform = 'CYC (ConnectYourCare)';
      fields.member_name = gr.getValue('u_member_name') || '';
      fields.account = gr.getValue('u_account') || '';
      fields.balance = gr.getValue('u_balance') || '';
      fields.monthly_cap = gr.getValue('u_monthly_cap') || '';
      fields.recent_transactions = gr.getValue('u_recent_transactions') || '';
    } else {
      shortDesc = gr.getValue('short_description') || '';
      fields.state = gr.getDisplayValue('state') || '';
      fields.priority = gr.getDisplayValue('priority') || '';
      fields.short_description = shortDesc;
      if (table === 'incident') {
        fields.caller = gr.getDisplayValue('caller_id') || '';
        fields.assigned_to = gr.getDisplayValue('assigned_to') || '';
        fields.description = (gr.getValue('description') || '').slice(0, 350);
      } else if (table === 'interaction') {
        fields.opened_for = gr.getDisplayValue('opened_for') || '';
        fields.channel = gr.getDisplayValue('type') || '';
      }
    }

    var payload = {
      agentUser: gs.getUserName() || 'admin',
      tabKey: tabKey,
      tabType: allowedTables[table],
      recordId: number,
      summary: shortDesc,
      fields: fields
    };

    var endpoint = gs.getProperty('companion.bridge.url', 'https://YOUR_CLOUD_RUN_URL/api/servicenow/tab-context');
    var bridgeToken = gs.getProperty('companion.bridge.token', 'YOUR_SERVICENOW_BRIDGE_TOKEN');

    try {
      var rm = new sn_ws.RESTMessageV2();
      rm.setEndpoint(endpoint);
      rm.setHttpMethod('POST');
      rm.setRequestHeader('Content-Type', 'application/json');
      rm.setRequestHeader('X-SN-Bridge-Token', bridgeToken);
      rm.setRequestBody(JSON.stringify(payload));
      var resp = rm.execute();
      return String(resp.getStatusCode());
    } catch (ex) {
      gs.warn('CompanionTabBridge push failed: ' + ex.message);
      return 'error';
    }
  },

  type: 'CompanionTabBridge'
});
