(function () {
  'use strict';

  const state = {
    sessionToken: '',
    profileKey: document.body.dataset.profileKey || 'multitab',
    profileName: document.body.dataset.profile || '',
    profiles: {},
    allowedParentOrigin: document.body.dataset.parentOrigin || '',
    agentUser: 'admin',
    conversationName: '',
    endUserParticipant: '',
    humanAgentParticipant: '',
    connector: null,
    connectorInitialized: false,
    busy: false,
    msgCounter: 0,
    startedAt: 0,
    pendingReplayTurns: [],
    replayedConversationName: '',
    lastPollSeq: 0,
    syncedTabs: new Map(),
    activeTabKey: '',
    recentToolRecords: new Map(),
  };

  const els = {
    statusDot: document.getElementById('status-dot'),
    statusBanner: document.getElementById('status-banner'),
    timer: document.getElementById('session-timer'),
    profileSelect: document.getElementById('profile-select'),
    toggleChatBtn: document.getElementById('toggle-chat-btn'),
    newCallBtn: document.getElementById('new-call-btn'),
    tabPills: document.getElementById('tab-pills'),
    clearTabsBtn: document.getElementById('clear-tabs-btn'),
    chatPanel: document.getElementById('chat-panel'),
    transcriptStrip: document.getElementById('transcript-strip'),
    chatForm: document.getElementById('chat-form'),
    speakerRole: document.getElementById('speaker-role'),
    chatInput: document.getElementById('chat-input'),
    sendBtn: document.getElementById('send-btn'),
    companionHost: document.getElementById('companion-host'),
  };

  function setStatus(text, level) {
    els.statusBanner.textContent = text;
    els.statusBanner.classList.toggle('error', level === 'error');
    els.statusDot.classList.remove('ready', 'error');
    if (level === 'ready') {
      els.statusDot.classList.add('ready');
    } else if (level === 'error') {
      els.statusDot.classList.add('error');
    }
  }

  function updateTimerDisplay() {
    const elapsed = state.startedAt
      ? Math.max(0, Math.floor(Date.now() / 1000) - state.startedAt)
      : 0;
    const mins = String(Math.floor(elapsed / 60)).padStart(2, '0');
    const secs = String(elapsed % 60).padStart(2, '0');
    els.timer.textContent = mins + ':' + secs;
  }

  function startSessionTimer() {
    updateTimerDisplay();
    window.setInterval(updateTimerDisplay, 1000);
  }

  function renderSyncedTabs() {
    els.tabPills.replaceChildren();
    if (state.syncedTabs.size === 0) {
      const hint = document.createElement('span');
      hint.className = 'empty-hint';
      hint.textContent = 'Open any Incident/Interaction in ServiceNow to sync context';
      els.tabPills.appendChild(hint);
      return;
    }

    state.syncedTabs.forEach(function (tab, key) {
      const pill = document.createElement('span');
      pill.className = 'tab-pill' + (key === state.activeTabKey ? ' active-tab' : '');
      const label = tab.recordId ? tab.tabType + ': ' + tab.recordId : tab.tabType;
      pill.textContent = '\u2713 ' + label;
      pill.title = tab.summary || label;
      els.tabPills.appendChild(pill);
    });
  }

  function appendTranscriptRow(role, text) {
    const row = document.createElement('div');
    row.className = 'msg-row';

    const label = document.createElement('span');
    label.className = role === 'END_USER' ? 'msg-role customer' : 'msg-role agent';
    label.textContent = role === 'END_USER' ? 'Customer:' : 'Advocate:';

    const body = document.createElement('span');
    body.textContent = text;

    row.appendChild(label);
    row.appendChild(body);
    els.transcriptStrip.appendChild(row);
    els.transcriptStrip.scrollTop = els.transcriptStrip.scrollHeight;
  }

  async function apiRequest(method, path, body) {
    const headers = {};
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }
    if (state.sessionToken) {
      headers['X-Session-Token'] = state.sessionToken;
    }
    const opts = { method: method, headers: headers };
    if (body !== undefined) {
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const payload = await resp.json().catch(function () {
      return {};
    });
    if (!resp.ok) {
      throw new Error(payload.error || 'Request failed (' + resp.status + ')');
    }
    return payload;
  }

  function apiJson(path, body) {
    return apiRequest('POST', path, body || {});
  }

  function dispatchBusEvent(name, detail) {
    if (typeof window.dispatchAgentAssistEvent === 'function') {
      window.dispatchAgentAssistEvent(name, { detail: detail });
    }
  }

  function mountFreshCompanionElement() {
    const fresh = document.createElement('agent-assist-companion-agent');
    fresh.setAttribute('channel', 'chat');
    fresh.setAttribute('reactive-api', 'ANALYZE_CONTENT');
    els.companionHost.replaceChildren(fresh);
  }

  function initConnectorForActiveProfile() {
    if (state.connector && typeof state.connector.disconnect === 'function') {
      try {
        state.connector.disconnect();
      } catch (_) {}
    }
    state.connectorInitialized = false;
    state.connector = new window.UiModulesConnector();
    state.connector.init({
      channel: 'chat',
      agentDesktop: 'Custom',
      conversationProfileName: state.profileName,
      useCustomConversationId: true,
      apiConfig: {
        authToken: state.sessionToken,
        customApiEndpoint: window.location.origin + '/uim-proxy',
      },
    });
  }

  function dispatchTurnEvents(role, participant, text, response) {
    state.msgCounter += 1;
    const msgObj = (response && response.message) || {};
    const msgName =
      msgObj.name || state.conversationName + '/messages/local-' + state.msgCounter;

    dispatchBusEvent('new-message-received', {
      name: msgName,
      content: text,
      languageCode: 'en-US',
      participant: participant,
      participantRole: role,
      createTime: msgObj.createTime || new Date().toISOString(),
      sendTime: msgObj.sendTime || new Date().toISOString(),
    });

    dispatchBusEvent('analyze-content-response-received', {
      conversationName: state.conversationName,
      payload: {
        response: response,
        participant: { name: participant, role: role },
      },
    });
  }

  function replayPendingTurns() {
    if (
      !state.conversationName ||
      !state.pendingReplayTurns.length ||
      state.replayedConversationName === state.conversationName
    ) {
      return;
    }
    state.replayedConversationName = state.conversationName;
    const turns = state.pendingReplayTurns.slice();
    state.pendingReplayTurns = [];
    window.setTimeout(function () {
      turns.forEach(function (t) {
        dispatchTurnEvents(t.role, t.participant, t.text, t.response || {});
      });
      setStatus('Resumed active call after refresh (' + turns.length + ' turns restored)', 'ready');
    }, 150);
  }

  function broadcastActiveConversation() {
    if (!state.conversationName || !state.connectorInitialized) {
      return;
    }
    dispatchBusEvent('conversation-initialized', {
      conversation: {
        name: state.conversationName,
        conversationProfile: state.profileName,
        lifecycleState: 'IN_PROGRESS',
      },
      participants: {
        END_USER: { name: state.endUserParticipant, role: 'END_USER' },
        HUMAN_AGENT: { name: state.humanAgentParticipant, role: 'HUMAN_AGENT' },
      },
      awaitHumanAgentJoin: false,
    });
    dispatchBusEvent('active-conversation-selected', {
      conversationName: state.conversationName,
    });
    replayPendingTurns();
  }

  async function ingestTabsIntoConversation(tabsToIngest) {
    if (!state.conversationName || !tabsToIngest || tabsToIngest.length === 0) {
      return;
    }
    try {
      await apiJson('/api/conversations/context', {
        conversationName: state.conversationName,
        tabs: tabsToIngest,
      });
      const lastTab = tabsToIngest[tabsToIngest.length - 1];
      const tag = lastTab.recordId || lastTab.tabType;
      setStatus('Tab context carried into Companion Agent (' + tag + ')', 'ready');
    } catch (err) {
      setStatus('Context sync warning: ' + err.message, 'error');
    }
  }

  async function addAndSyncTab(tabObj) {
    if (!tabObj || !tabObj.tabKey) {
      return;
    }
    state.syncedTabs.set(tabObj.tabKey, tabObj);
    state.activeTabKey = tabObj.tabKey;
    renderSyncedTabs();
    await ingestTabsIntoConversation([tabObj]);
  }

  async function pollServiceNowTabs() {
    if (!state.sessionToken) {
      return;
    }
    try {
      const url =
        '/api/servicenow/tab-context?agentUser=' +
        encodeURIComponent(state.agentUser) +
        '&since=' +
        encodeURIComponent(String(state.lastPollSeq));
      const data = await apiRequest('GET', url);
      if (data && data.changed) {
        state.lastPollSeq = data.seq || state.lastPollSeq;
        const incoming = Array.isArray(data.tabs) ? data.tabs : [];
        if (incoming.length > 0) {
          incoming.forEach(function (t) {
            state.syncedTabs.set(t.tabKey, t);
            state.activeTabKey = t.tabKey;
          });
          renderSyncedTabs();
          await ingestTabsIntoConversation(incoming);
        }
      }
    } catch (_) {
      // Transient polling errors are non-fatal.
    }
  }

  async function startNewConversation() {
    if (state.busy) {
      return;
    }
    state.busy = true;
    els.sendBtn.disabled = true;
    els.newCallBtn.disabled = true;
    els.profileSelect.disabled = true;

    try {
      if (state.conversationName) {
        await apiJson('/api/conversations/complete', {
          conversationName: state.conversationName,
        }).catch(function () {});
        mountFreshCompanionElement();
      }

      els.transcriptStrip.replaceChildren();
      setStatus('Creating Dialogflow conversation...', 'loading');

      const created = await apiJson('/api/conversations/start', {
        profileKey: state.profileKey,
        agentUser: state.agentUser,
      });
      state.conversationName = created.conversationName;
      state.profileName = created.conversationProfileName || state.profileName;
      state.endUserParticipant = created.endUserParticipant;
      state.humanAgentParticipant = created.humanAgentParticipant;
      state.startedAt = created.startedAt || Math.floor(Date.now() / 1000);
      state.msgCounter = 0;
      state.pendingReplayTurns = [];
      state.replayedConversationName = '';
      updateTimerDisplay();

      broadcastActiveConversation();

      if (state.syncedTabs.size > 0) {
        await ingestTabsIntoConversation(Array.from(state.syncedTabs.values()));
      } else {
        setStatus('Live conversation active — open ServiceNow tabs to sync context', 'ready');
      }
    } catch (err) {
      setStatus('Error starting conversation: ' + err.message, 'error');
    } finally {
      state.busy = false;
      els.sendBtn.disabled = false;
      els.newCallBtn.disabled = false;
      els.profileSelect.disabled = false;
    }
  }

  async function sendTurn(role, text) {
    const trimmed = text.trim();
    if (!trimmed || state.busy || !state.conversationName) {
      return;
    }
    state.busy = true;
    els.sendBtn.disabled = true;
    setStatus('Sending ' + (role === 'END_USER' ? 'Customer' : 'Advocate') + ' turn...', 'loading');

    try {
      const participant =
        role === 'END_USER' ? state.endUserParticipant : state.humanAgentParticipant;
      appendTranscriptRow(role, trimmed);

      const response = await apiJson('/api/conversations/message', {
        participant: participant,
        text: trimmed,
      });

      dispatchTurnEvents(role, participant, trimmed, response);

      setStatus('Guidance updated from Companion Agent', 'ready');
    } catch (err) {
      setStatus('Turn failed: ' + err.message, 'error');
    } finally {
      state.busy = false;
      els.sendBtn.disabled = false;
    }
  }

  function wireAgentAssistListeners() {
    if (typeof window.addAgentAssistEventListener !== 'function') {
      return;
    }

    window.addAgentAssistEventListener('api-connector-initialized', function () {
      state.connectorInitialized = true;
      broadcastActiveConversation();
    });

    function onSuggestedReply(evt) {
      const detail = (evt && evt.detail) || {};
      const text =
        detail.reply ||
        detail.message ||
        (detail.suggestion && detail.suggestion.response) ||
        '';
      if (text) {
        els.speakerRole.value = 'HUMAN_AGENT';
        els.chatInput.value = String(text);
        els.chatInput.focus();
      }
    }

    window.addAgentAssistEventListener('suggested-message-selected', onSuggestedReply);
    window.addAgentAssistEventListener('smart-reply-selected', onSuggestedReply);

    window.addAgentAssistEventListener('tool-action-requested', function (evt) {
      const detail = (evt && evt.detail) || {};
      const recordKey = detail.answerRecord || '';
      const now = Date.now();
      if (recordKey && now - (state.recentToolRecords.get(recordKey) || 0) < 2500) {
        return;
      }
      if (recordKey) {
        state.recentToolRecords.set(recordKey, now);
      }
    });

    window.addAgentAssistEventListener('conversation-summarization-received', function (evt) {
      if (window.parent && window.parent !== window && state.allowedParentOrigin) {
        const detail = (evt && evt.detail) || {};
        window.parent.postMessage(
          {
            source: 'google-companion-agent',
            type: 'SUMMARY_RECEIVED',
            conversationName: state.conversationName,
            summary: detail,
          },
          state.allowedParentOrigin
        );
      }
    });
  }

  function wireParentPostMessage() {
    window.addEventListener('message', function (evt) {
      if (!state.allowedParentOrigin || evt.origin !== state.allowedParentOrigin) {
        return;
      }
      const data = evt.data || {};
      if (data.type === 'NEW_CALL') {
        startNewConversation();
      } else if (data.type === 'SN_TAB_CONTEXT' && data.tabKey) {
        addAndSyncTab({
          tabKey: String(data.tabKey),
          tabType: String(data.tabType || 'Record'),
          recordId: String(data.recordId || ''),
          summary: String(data.summary || ''),
          fields: data.fields && typeof data.fields === 'object' ? data.fields : {},
          source: 'postMessage',
        });
      }
    });
  }

  async function waitForUiModules(maxMs) {
    const start = Date.now();
    while (Date.now() - start < maxMs) {
      if (
        typeof window.UiModulesConnector === 'function' &&
        typeof window.dispatchAgentAssistEvent === 'function'
      ) {
        return true;
      }
      await new Promise(function (resolve) {
        window.setTimeout(resolve, 100);
      });
    }
    return false;
  }

  async function bootstrap() {
    startSessionTimer();
    renderSyncedTabs();

    els.toggleChatBtn.addEventListener('click', function () {
      const collapsed = els.chatPanel.classList.toggle('collapsed');
      els.toggleChatBtn.textContent = collapsed ? 'Chat' : 'Hide';
    });

    els.clearTabsBtn.addEventListener('click', async function () {
      state.syncedTabs.clear();
      state.activeTabKey = '';
      renderSyncedTabs();
      try {
        const res = await apiRequest(
          'DELETE',
          '/api/servicenow/tab-context?agentUser=' + encodeURIComponent(state.agentUser)
        );
        if (res && typeof res.seq === 'number') {
          state.lastPollSeq = res.seq;
        }
      } catch (_) {}
      setStatus('Cleared synced ServiceNow tabs', 'ready');
    });

    els.profileSelect.addEventListener('change', async function () {
      const nextKey = els.profileSelect.value;
      const cfg = state.profiles[nextKey];
      if (!cfg) {
        return;
      }
      state.profileKey = nextKey;
      state.profileName = cfg.name;
      initConnectorForActiveProfile();
      window.setTimeout(function () {
        if (!state.connectorInitialized) {
          state.connectorInitialized = true;
          broadcastActiveConversation();
        }
      }, 600);
      await startNewConversation();
    });

    els.newCallBtn.addEventListener('click', function () {
      startNewConversation();
    });

    els.chatForm.addEventListener('submit', function (evt) {
      evt.preventDefault();
      const role = els.speakerRole.value;
      const text = els.chatInput.value;
      els.chatInput.value = '';
      sendTurn(role, text);
    });

    try {
      setStatus('Establishing secure backend session...', 'loading');
      const session = await apiJson('/api/session', {});
      state.sessionToken = session.token;
      state.profiles = session.profiles || {};
      state.profileKey = session.defaultProfileKey || state.profileKey;
      state.profileName = session.conversationProfileName || state.profileName;
      state.allowedParentOrigin = session.allowedParentOrigin || state.allowedParentOrigin;
      els.profileSelect.value = state.profileKey;

      const active = await apiRequest(
        'GET',
        '/api/conversations/active?agentUser=' + encodeURIComponent(state.agentUser)
      ).catch(function () {
        return { active: false };
      });

      if (active && active.active && active.conversationName) {
        state.profileKey = active.profileKey || state.profileKey;
        state.profileName = active.conversationProfileName || state.profileName;
        els.profileSelect.value = state.profileKey;
        state.conversationName = active.conversationName;
        state.endUserParticipant = active.endUserParticipant;
        state.humanAgentParticipant = active.humanAgentParticipant;
        state.startedAt = active.startedAt || Math.floor(Date.now() / 1000);
        state.pendingReplayTurns = Array.isArray(active.turns) ? active.turns : [];
        state.replayedConversationName = '';
        updateTimerDisplay();
        els.transcriptStrip.replaceChildren();
        state.pendingReplayTurns.forEach(function (t) {
          appendTranscriptRow(t.role, t.text);
        });
      }

      setStatus('Loading Google Agent Assist UI Modules...', 'loading');
      const loaded = await waitForUiModules(10000);
      if (!loaded) {
        throw new Error('Agent Assist UI Module scripts failed to load (check CSP/network)');
      }

      wireAgentAssistListeners();
      wireParentPostMessage();
      initConnectorForActiveProfile();

      window.setTimeout(function () {
        if (!state.connectorInitialized) {
          state.connectorInitialized = true;
          broadcastActiveConversation();
        }
      }, 800);

      if (active && active.active && active.conversationName) {
        broadcastActiveConversation();
        if (!state.pendingReplayTurns.length) {
          setStatus('Resumed active call after refresh', 'ready');
        }
      } else {
        await startNewConversation();
      }
      await pollServiceNowTabs();
      window.setInterval(pollServiceNowTabs, 1500);
    } catch (err) {
      setStatus('Initialization failed: ' + err.message, 'error');
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootstrap);
  } else {
    bootstrap();
  }
})();
