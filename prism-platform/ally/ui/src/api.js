/**
 * Ally API Client — authenticated session-token client (C1, C2).
 */
const API_BASE = window.location.origin.includes('localhost:5173')
  ? 'http://127.0.0.1:8089'
  : '';

const TOKEN_STORAGE_KEY = 'ally_auth_token';
const ROLE_STORAGE_KEY = 'ally_auth_role';
const UNLOCKED_PATIENTS_KEY = 'ally_unlocked_patients';
const UNLOCKED_TOKENS_KEY = 'ally_unlocked_tokens';
const LAST_USER_EMAIL_KEY = 'ally_last_user_email';

export function getUnlockedPatientIds() {
  try {
    const raw = localStorage.getItem(UNLOCKED_PATIENTS_KEY) || '';
    return raw.split(',').map((s) => s.trim()).filter(Boolean);
  } catch {
    return [];
  }
}

export function getUnlockedPatientTokens() {
  try {
    const raw = localStorage.getItem(UNLOCKED_TOKENS_KEY) || '';
    return raw.split(',').map((s) => s.trim()).filter(Boolean);
  } catch {
    return [];
  }
}

export function rememberUnlockedPatient(patientId, email = '', unlockToken = '') {
  try {
    if (patientId) {
      const existing = new Set(getUnlockedPatientIds());
      existing.add(patientId);
      localStorage.setItem(UNLOCKED_PATIENTS_KEY, Array.from(existing).join(','));
    }
    if (unlockToken) {
      const existingTokens = new Set(getUnlockedPatientTokens());
      existingTokens.add(unlockToken);
      localStorage.setItem(UNLOCKED_TOKENS_KEY, Array.from(existingTokens).join(','));
    }
    if (email) {
      localStorage.setItem(LAST_USER_EMAIL_KEY, email.trim().toLowerCase());
    }
  } catch {
    // ignore storage errors
  }
}

export function getLastUserEmail() {
  try {
    return localStorage.getItem(LAST_USER_EMAIL_KEY) || '';
  } catch {
    return '';
  }
}

export function getAuthToken() {
  try {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

export function getSessionRole() {
  try {
    return sessionStorage.getItem(ROLE_STORAGE_KEY) || 'user';
  } catch {
    return 'user';
  }
}

export const getAuthRole = getSessionRole;

export function setAuthSession(token, role = 'user') {
  try {
    if (token) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
      sessionStorage.setItem(ROLE_STORAGE_KEY, role);
      sessionStorage.setItem('prism_terms_accepted', 'true');
    }
  } catch {
    // ignore storage errors
  }
}

export async function acceptTerms(adminKey = null) {
  const payload = { accepted: true };
  if (adminKey) payload.admin_key = adminKey;
  const res = await fetch(`${API_BASE}/api/v1/auth/accept-terms`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = await res.text();
    throw new Error(`Terms auth failed (${res.status}): ${err}`);
  }
  const data = await res.json();
  if (data.token) {
    setAuthSession(data.token, data.role || 'user');
  }
  return data;
}

export async function elevateAdmin(adminKey) {
  const data = await apiFetch('/api/v1/auth/elevate', {
    method: 'POST',
    body: JSON.stringify({ admin_key: adminKey }),
  });
  if (data.token) {
    setAuthSession(data.token, data.role || 'admin');
  }
  return data;
}

async function ensureAuthToken() {
  const existing = getAuthToken();
  if (existing) return existing;
  // Automatically acquire a valid session token whenever an authenticated UI view makes an API call
  try {
    const auth = await acceptTerms();
    return auth.token || '';
  } catch {
    // ignore
  }
  return '';
}

async function apiFetch(path, options = {}) {
  const token = await ensureAuthToken();
  const unlockedTokens = getUnlockedPatientTokens();
  const headers = {
    'Content-Type': 'application/json',
    ...(token ? { 'X-Ally-Token': token } : {}),
    ...(unlockedTokens.length > 0
      ? {
          'X-Unlocked-Patients': unlockedTokens.join(','),
          'X-Unlocked-Tokens': unlockedTokens.join(','),
        }
      : {}),
    ...(options.headers || {}),
  };

  let res = await fetch(`${API_BASE}${path}`, {
    ...options,
    credentials: 'include',
    headers,
  });

  // Auto-reissue once if server restarted or token expired while browser tab remained open
  if (res.status === 401) {
    try {
      const refreshed = await acceptTerms();
      if (refreshed?.token) {
        res = await fetch(`${API_BASE}${path}`, {
          ...options,
          credentials: 'include',
          headers: { ...headers, 'X-Ally-Token': refreshed.token },
        });
      }
    } catch {
      // fall through to standard error handling
    }
  }

  if (!res.ok) {
    const err = await res.text();
    throw new Error(`API Error ${res.status}: ${err}`);
  }
  return res.json();
}

// ── Patients ────────────────────────────────────────────────────────
export const getPatients = () => apiFetch('/api/v1/patients');
export const getPatient = (id) => apiFetch(`/api/v1/patients/${id}`);
export const createPatient = (data) => apiFetch('/api/v1/patients', {
  method: 'POST', body: JSON.stringify(data),
});
export const deletePatient = (id) => apiFetch(`/api/v1/patients/${id}`, { method: 'DELETE' });

export async function onboardNewUser({ name, email, password, demo_terms_acknowledged }) {
  const data = await apiFetch('/api/v1/patients/onboard', {
    method: 'POST',
    body: JSON.stringify({ name, email, password, demo_terms_acknowledged }),
  });
  if (data?.id) {
    rememberUnlockedPatient(data.id, email, data.unlock_token || '');
  }
  return data;
}

export async function resumeUser({ email, password }) {
  const data = await apiFetch('/api/v1/patients/resume', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  });
  if (data?.id) {
    rememberUnlockedPatient(data.id, email, data.unlock_token || '');
  }
  return data;
}

export const submitFeedback = ({ rating, comment, email = '', patient_id = '' }) =>
  apiFetch('/api/v1/feedback', {
    method: 'POST',
    body: JSON.stringify({ rating, comment, email, patient_id }),
  });

export const getFeedback = () => apiFetch('/api/v1/feedback');

// ── Clinician Messages & Scribe ─────────────────────────────────────
export const sendClinicianMessage = (patientId, text) =>
  apiFetch(`/api/v1/patients/${patientId}/clinician/messages`, {
    method: 'POST', body: JSON.stringify({ text }),
  });

export const postVisitScribe = (patientId, transcript) =>
  apiFetch(`/api/v1/patients/${patientId}/clinician/post_visit`, {
    method: 'POST', body: JSON.stringify({ transcript }),
  });

export const getLatestHandoff = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/clinician/handoff`);

// ── Conversations ───────────────────────────────────────────────────
export const startConversation = (patientId, label = '') =>
  apiFetch(`/api/v1/patients/${patientId}/conversations`, {
    method: 'POST', body: JSON.stringify({ label }),
  });

export const sendMessage = (patientId, convId, text, sender = null) =>
  apiFetch(`/api/v1/patients/${patientId}/conversations/${convId}/messages`, {
    method: 'POST', body: JSON.stringify({ text, sender }),
  });

export const getConversations = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/conversations`);

export const getConversation = (patientId, convId) =>
  apiFetch(`/api/v1/patients/${patientId}/conversations/${convId}`);

export const endConversation = (patientId, convId) =>
  apiFetch(`/api/v1/patients/${patientId}/conversations/${convId}/end`, { method: 'POST' });

export const abandonConversation = (patientId, convId) => {
  if (!patientId || !convId) return Promise.resolve();
  const token = getAuthToken();
  const unlockedTokens = getUnlockedPatientTokens();
  return fetch(`${API_BASE}/api/v1/patients/${patientId}/conversations/${convId}/abandon`, {
    method: 'POST',
    keepalive: true,
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { 'X-Ally-Token': token } : {}),
      ...(unlockedTokens.length > 0 ? { 'X-Unlocked-Tokens': unlockedTokens.join(',') } : {}),
    },
  }).catch(() => {});
};

// ── Graph, Snapshots, Ingest & Divergences ──────────────────────────
export const getGraph = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph`);

export const getGraphPositions = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/positions`);

export const getGraphSnapshots = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/snapshots`);

export const getSnapshot = (patientId, snapshotId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/snapshots/${snapshotId}`);

export const ingestDocument = (patientId, text, sourceName = 'Clinical Note') =>
  apiFetch(`/api/v1/patients/${patientId}/graph/ingest`, {
    method: 'POST',
    body: JSON.stringify({ text, source_name: sourceName }),
  });

export const getDivergences = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/divergences`);

export const addDivergence = (patientId, topic, claimANodeId, claimBNodeId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/divergences`, {
    method: 'POST',
    body: JSON.stringify({
      topic,
      claim_a_node_id: claimANodeId,
      claim_b_node_id: claimBNodeId,
    }),
  });

// ── Consolidation ───────────────────────────────────────────────────
export const getConsolidationSteps = (patientId = 'elena-ramirez-001') =>
  apiFetch(`/api/v1/patients/${patientId}/consolidation/steps`);

export const triggerConsolidation = (patientId, conversationId = null) =>
  apiFetch(`/api/v1/patients/${patientId}/consolidation`, {
    method: 'POST', body: JSON.stringify({ conversation_id: conversationId }),
  });

export const sweepConsolidation = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/consolidation/sweep`, { method: 'POST' });

// ── Handoffs & Hypothesis Lifecycle ─────────────────────────────────
export const generateHandoff = (patientId, recipientName, recipientRole, authNotes = '', force = false) =>
  apiFetch(`/api/v1/patients/${patientId}/handoffs`, {
    method: 'POST', body: JSON.stringify({
      recipient_name: recipientName,
      recipient_role: recipientRole,
      authorization_notes: authNotes,
      force,
    }),
  });

export const getHandoffs = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/handoffs`);

export const updateHypothesis = (patientId, handoffId, hypothesisId, status, clinicianName = 'Dr. A. Patel') =>
  apiFetch(`/api/v1/patients/${patientId}/handoffs/${handoffId}/hypotheses/${hypothesisId}`, {
    method: 'PATCH',
    body: JSON.stringify({ status, clinician_name: clinicianName }),
  });

// ── Graph Editing (Admin Protected) ─────────────────────────────────
export const deleteNode = (patientId, nodeId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/nodes/${nodeId}`, { method: 'DELETE' });

export const deleteEdge = (patientId, source, target) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/edges?source=${encodeURIComponent(source)}&target=${encodeURIComponent(target)}`, { method: 'DELETE' });

export const resetPatient = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/graph/reset`, { method: 'POST' });

// ── DDx Debate & Verdicts ───────────────────────────────────────────
export const getDebateStreamUrl = (patientId, topic, forModel, againstModel, judgeModel, maxRounds = 3) => {
  const token = getAuthToken();
  const unlockedTokens = getUnlockedPatientTokens();
  const tokenParam = token ? `&token=${encodeURIComponent(token)}` : '';
  const unlockParam = unlockedTokens.length > 0 ? `&unlock_token=${encodeURIComponent(unlockedTokens.join(','))}` : '';
  return `${API_BASE}/api/v1/patients/${patientId}/debate/stream?topic=${encodeURIComponent(topic)}&for_model=${forModel}&against_model=${againstModel}&judge_model=${judgeModel}&max_rounds=${maxRounds}${tokenParam}${unlockParam}`;
};

export const submitHumanTurn = (patientId, sessionId, role, text, scoreDelta, endDebate, winner) =>
  apiFetch(`/api/v1/patients/${patientId}/debate/human_turn`, {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId, role, text, score_delta: scoreDelta, end_debate: endDebate, winner }),
  });

export const stopDebate = (patientId, sessionId) =>
  apiFetch(`/api/v1/patients/${patientId}/debate/stop?session_id=${sessionId}`, { method: 'POST' });

export const getDebateVerdicts = (patientId) =>
  apiFetch(`/api/v1/patients/${patientId}/debate/verdicts`);

export const recordDebateVerdict = (patientId, payload) =>
  apiFetch(`/api/v1/patients/${patientId}/debate/verdicts`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });

// ── Lightweight Privacy-Safe Funnel Telemetry ───────────────────────
const TELEMETRY_SID_KEY = 'ally_anon_sid';

function getAnonSessionId() {
  try {
    let sid = sessionStorage.getItem(TELEMETRY_SID_KEY);
    if (!sid) {
      sid = `s_${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36).slice(-4)}`;
      sessionStorage.setItem(TELEMETRY_SID_KEY, sid);
    }
    return sid;
  } catch {
    return 's_anon';
  }
}

export function trackEvent(event, meta = {}) {
  try {
    const viewport = typeof window !== 'undefined' && window.innerWidth < 768 ? 'mobile' : 'desktop';
    fetch(`${API_BASE}/api/v1/telemetry`, {
      method: 'POST',
      keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        event,
        session_id: getAnonSessionId(),
        meta: { viewport, ...meta },
      }),
    }).catch(() => {});
  } catch {
    // non-blocking telemetry — never fail UI
  }
}
