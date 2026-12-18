(function () {
  'use strict';

  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition || null;

  const state = {
    sessionToken: '',
    agentUser: 'admin',
    callActive: false,
    callRefId: '',
    startedAt: 0,
    busy: false,
    recognition: null,
    listening: false,
    lastTurnSeq: 0,
  };

  const els = {
    callDot: document.getElementById('call-dot'),
    callSubtitle: document.getElementById('call-subtitle'),
    callRefPill: document.getElementById('call-ref-pill'),
    callTimer: document.getElementById('call-timer'),
    status: document.getElementById('cx-status'),
    profileSelect: document.getElementById('profile-select'),
    omniQueue: document.getElementById('omni-queue'),
    employerGroup: document.getElementById('employer-group'),
    pindropRisk: document.getElementById('pindrop-risk'),
    ivrAuth: document.getElementById('ivr-auth'),
    highAuth: document.getElementById('high-auth'),
    ivrSummary: document.getElementById('ivr-summary'),
    answerBtn: document.getElementById('answer-btn'),
    endBtn: document.getElementById('end-btn'),
    speakerRole: document.getElementById('speaker-role'),
    micBtn: document.getElementById('mic-btn'),
    interimBox: document.getElementById('interim-box'),
    utteranceForm: document.getElementById('utterance-form'),
    utteranceInput: document.getElementById('utterance-input'),
    sendUtteranceBtn: document.getElementById('send-utterance-btn'),
    transcript: document.getElementById('cx-transcript'),
  };

  function setStatus(text, isError) {
    els.status.textContent = text;
    els.status.classList.toggle('error', Boolean(isError));
  }

  function updateTimer() {
    if (!state.callActive || !state.startedAt) {
      return;
    }
    const elapsed = Math.max(0, Math.floor(Date.now() / 1000) - state.startedAt);
    const mins = String(Math.floor(elapsed / 60)).padStart(2, '0');
    const secs = String(elapsed % 60).padStart(2, '0');
    els.callTimer.textContent = mins + ':' + secs;
  }

  function appendLine(role, text) {
    const row = document.createElement('div');
    row.className = 'cx-row';

    const label = document.createElement('span');
    if (role === 'END_USER') {
      label.className = 'cx-role customer';
      label.textContent = 'Customer:';
    } else if (role === 'HUMAN_AGENT') {
      label.className = 'cx-role agent';
      label.textContent = 'Advocate:';
    } else {
      label.className = 'cx-role system';
      label.textContent = 'CXone:';
    }

    const body = document.createElement('span');
    body.textContent = text;

    row.appendChild(label);
    row.appendChild(body);
    els.transcript.appendChild(row);
    els.transcript.scrollTop = els.transcript.scrollHeight;
  }

  function setCallUiState(active, callRefId, metaText) {
    state.callActive = active;
    state.callRefId = callRefId || '';
    els.callDot.classList.remove('live', 'ended');
    els.callRefPill.classList.remove('live');

    if (active) {
      els.callDot.classList.add('live');
      els.callRefPill.classList.add('live');
      els.callRefPill.textContent = callRefId;
      els.callSubtitle.textContent = metaText || 'Live call connected to ServiceNow OpenFrame';
      els.answerBtn.disabled = true;
      els.endBtn.disabled = false;
      els.utteranceInput.disabled = false;
      els.sendUtteranceBtn.disabled = false;
      els.micBtn.disabled = !SpeechRec;
      if (!SpeechRec) {
        els.micBtn.textContent = 'Mic N/A (Use Text)';
      }
    } else {
      stopMic();
      if (callRefId) {
        els.callDot.classList.add('ended');
        els.callRefPill.textContent = callRefId + ' (Ended)';
        els.callSubtitle.textContent = 'Call ended — Ready for next call';
      } else {
        els.callRefPill.textContent = 'No Call';
        els.callSubtitle.textContent = 'Idle — Ready for incoming call';
        els.callTimer.textContent = '00:00';
      }
      els.answerBtn.disabled = false;
      els.endBtn.disabled = true;
      els.utteranceInput.disabled = true;
      els.sendUtteranceBtn.disabled = true;
      els.micBtn.disabled = true;
    }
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

  async function sendUtterance(role, text) {
    const trimmed = text.trim();
    if (!trimmed || !state.callActive) {
      return;
    }
    appendLine(role, trimmed);
    setStatus('Streaming utterance to Dialogflow & ServiceNow OpenFrame...', false);
    try {
      const res = await apiRequest('POST', '/api/cxone/calls/utterance', {
        agentUser: state.agentUser,
        role: role,
        text: trimmed,
      });
      state.lastTurnSeq = Math.max(state.lastTurnSeq, res.turnSeq || 0);
      setStatus('Live guidance pushed to ServiceNow OpenFrame (' + state.callRefId + ')', false);
    } catch (err) {
      setStatus('Utterance failed: ' + err.message, true);
    }
  }

  function stopMic() {
    state.listening = false;
    if (state.recognition) {
      try {
        state.recognition.onend = null;
        state.recognition.stop();
      } catch (_) {}
      state.recognition = null;
    }
    els.micBtn.classList.remove('listening');
    if (SpeechRec) {
      els.micBtn.textContent = 'Start Microphone';
    }
    els.interimBox.classList.remove('active');
    if (state.callActive) {
      els.interimBox.textContent = 'Microphone paused. Click Start Microphone or type a spoken line below.';
    }
  }

  function startMic() {
    if (!SpeechRec || !state.callActive) {
      return;
    }
    const rec = new SpeechRec();
    rec.lang = 'en-US';
    rec.continuous = true;
    rec.interimResults = true;

    rec.onstart = function () {
      state.listening = true;
      els.micBtn.classList.add('listening');
      els.micBtn.textContent = 'Stop Microphone';
      els.interimBox.classList.add('active');
      els.interimBox.textContent = 'Listening (' + (els.speakerRole.value === 'END_USER' ? 'Customer' : 'Advocate') + ')... speak clearly.';
    };

    rec.onresult = function (evt) {
      let interim = '';
      for (let i = evt.resultIndex; i < evt.results.length; i += 1) {
        const transcript = evt.results[i][0].transcript;
        if (evt.results[i].isFinal) {
          sendUtterance(els.speakerRole.value, transcript);
        } else {
          interim += transcript;
        }
      }
      if (interim) {
        els.interimBox.textContent = 'Hearing: "' + interim.trim() + '"';
      }
    };

    rec.onerror = function (evt) {
      setStatus('Microphone error: ' + (evt.error || 'unavailable') + ' (you can still type turns below)', true);
      stopMic();
    };

    rec.onend = function () {
      if (state.listening && state.callActive) {
        try {
          rec.start();
        } catch (_) {
          stopMic();
        }
      }
    };

    state.recognition = rec;
    try {
      rec.start();
    } catch (err) {
      setStatus('Could not start microphone: ' + err.message, true);
      stopMic();
    }
  }

  async function answerCall() {
    if (state.busy) {
      return;
    }
    state.busy = true;
    els.answerBtn.disabled = true;
    setStatus('Answering CXone call and creating correlated Dialogflow conversation...', false);

    try {
      els.transcript.replaceChildren();
      const res = await apiRequest('POST', '/api/cxone/calls/answer', {
        agentUser: state.agentUser,
        profileKey: els.profileSelect.value,
        omniQueue: els.omniQueue.value,
        employerGroup: els.employerGroup.value,
        pindropRisk: els.pindropRisk.value,
        ivrAuthStatus: els.ivrAuth.value,
        highAuthStatus: els.highAuth.value,
        ivrSummary: els.ivrSummary.value,
      });

      state.startedAt = res.startedAt || Math.floor(Date.now() / 1000);
      state.lastTurnSeq = 0;
      updateTimer();
      setCallUiState(
        true,
        res.callRefId,
        'Queue: ' + res.cxoneMeta.omniQueue + ' \u2022 Pindrop: ' + res.cxoneMeta.pindropRisk
      );
      appendLine(
        'SYSTEM',
        'Call answered (' + res.callRefId + '). Pre-call IVR context ingested (' + (res.ingestedKeys || []).length + ' keys). OpenFrame will attach automatically.'
      );
      els.interimBox.textContent = 'Call live! Click Start Microphone to speak (or type a turn below). Switch ServiceNow tabs anytime.';
      setStatus('Connected (' + res.callRefId + ') — ServiceNow OpenFrame is now synced!', false);
    } catch (err) {
      setStatus('Answer failed: ' + err.message, true);
      els.answerBtn.disabled = false;
    } finally {
      state.busy = false;
    }
  }

  async function endCall() {
    if (state.busy || !state.callActive) {
      return;
    }
    state.busy = true;
    els.endBtn.disabled = true;
    stopMic();
    setStatus('Ending CXone call and completing Dialogflow conversation...', false);

    try {
      const ref = state.callRefId;
      const res = await apiRequest('POST', '/api/cxone/calls/end', {
        agentUser: state.agentUser,
      });
      setCallUiState(false, ref);
      appendLine('SYSTEM', 'Call ended (' + ref + '). Guidance remains visible in ServiceNow OpenFrame for wrap-up.');
      if (res.summaryText) {
        appendLine('SYSTEM', 'Summary: ' + res.summaryText);
      }
      setStatus('Call ended cleanly. Click Answer Incoming Call for a new call.', false);
    } catch (err) {
      setStatus('End call error: ' + err.message, true);
      els.endBtn.disabled = false;
    } finally {
      state.busy = false;
    }
  }

  async function bootstrap() {
    window.setInterval(updateTimer, 1000);

    els.answerBtn.addEventListener('click', answerCall);
    els.endBtn.addEventListener('click', endCall);

    els.micBtn.addEventListener('click', function () {
      if (state.listening) {
        stopMic();
      } else {
        startMic();
      }
    });

    els.utteranceForm.addEventListener('submit', function (evt) {
      evt.preventDefault();
      const text = els.utteranceInput.value;
      els.utteranceInput.value = '';
      sendUtterance(els.speakerRole.value, text);
    });

    try {
      const session = await apiRequest('POST', '/api/session', {});
      state.sessionToken = session.token;
      if (session.defaultProfileKey) {
        els.profileSelect.value = session.defaultProfileKey;
      }

      const active = await apiRequest(
        'GET',
        '/api/conversations/active?agentUser=' + encodeURIComponent(state.agentUser)
      );
      if (active && active.active && active.source === 'cxone' && active.callStatus === 'IN_PROGRESS') {
        state.startedAt = active.startedAt || Math.floor(Date.now() / 1000);
        state.lastTurnSeq = active.turnSeq || 0;
        if (active.profileKey) {
          els.profileSelect.value = active.profileKey;
        }
        const meta = active.cxoneMeta || {};
        setCallUiState(
          true,
          active.callRefId,
          'Queue: ' + (meta.omniQueue || 'Employer') + ' \u2022 Pindrop: ' + (meta.pindropRisk || 'Low')
        );
        updateTimer();
        (active.turns || []).forEach(function (t) {
          appendLine(t.role, t.text);
        });
        setStatus('Reconnected to live CXone call (' + active.callRefId + ')', false);
      } else {
        setStatus('Ready — Open ServiceNow OpenFrame alongside this window, then click Answer Incoming Call.', false);
      }
    } catch (err) {
      setStatus('Initialization failed: ' + err.message, true);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootstrap);
  } else {
    bootstrap();
  }
})();
