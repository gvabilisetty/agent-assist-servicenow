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
    var allowedTables = { incident: 'Incident', interaction: 'Interaction' };
    if (!allowedTables[table] || !sysId) {
      return 'ignored';
    }

    var gr = new GlideRecordSecure(table);
    if (!gr.get(sysId)) {
      return 'not_found';
    }

    var number = gr.getValue('number') || sysId;
    var shortDesc = gr.getValue('short_description') || '';
    var fields = {
      state: gr.getDisplayValue('state') || '',
      priority: gr.getDisplayValue('priority') || '',
      short_description: shortDesc
    };

    if (table === 'incident') {
      fields.caller = gr.getDisplayValue('caller_id') || '';
      fields.assigned_to = gr.getDisplayValue('assigned_to') || '';
      fields.description = (gr.getValue('description') || '').slice(0, 350);
    } else if (table === 'interaction') {
      fields.opened_for = gr.getDisplayValue('opened_for') || '';
      fields.channel = gr.getDisplayValue('type') || '';
    }

    var payload = {
      agentUser: gs.getUserName() || 'admin',
      tabKey: table + '_' + number,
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
