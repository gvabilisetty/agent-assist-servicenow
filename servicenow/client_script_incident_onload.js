// ServiceNow Client Script: Sync Incident Tab to Companion Agent
// Table: Incident [incident] (or Interaction [interaction])
// UI Type: All (required to run inside Service Operations Workspace / Next Experience)
// Type: onLoad | Isolate script: true (uses only official Workspace-safe APIs)

function onLoad() {
  var sysId = g_form.getUniqueValue();
  if (!sysId || g_form.isNewRecord()) {
    return;
  }
  var ga = new GlideAjax('global.CompanionTabBridge');
  ga.addParam('sysparm_name', 'pushRecordContext');
  ga.addParam('sysparm_table', g_form.getTableName());
  ga.addParam('sysparm_sys_id', sysId);
  ga.getXMLAnswer(function() {
    // Context pushed asynchronously to Companion Agent BFF.
  });
}
