const chatBox = document.getElementById('chat-box');
const userInput = document.getElementById('user-input');
const sendBtn = document.getElementById('send-btn');
const micBtn = document.getElementById('mic-btn');
const statusSpan = document.getElementById('agent-status');

const SERVER_URL_STORAGE_KEY = 'pixie_server_url';
const API_TOKEN_STORAGE_KEY = 'pixie_api_token';
const UNLOCK_TOKEN_STORAGE_KEY = 'pixie_unlock_token';

const isTauriEnv =
    window.location.protocol === 'tauri:' ||
    window.location.hostname === 'tauri.localhost' ||
    window.location.hostname.endsWith('.tauri.localhost') ||
    Boolean(window.__TAURI__);

const isAndroidClient = /Android/i.test(navigator.userAgent || '');

function normalizeServerUrl(rawUrl) {
    if (!rawUrl || typeof rawUrl !== 'string') return '';
    const trimmed = rawUrl.trim().replace(/\/+$/, '');
    if (!trimmed) return '';
    try {
        const parsed = new URL(trimmed);
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
            return '';
        }
        return parsed.origin;
    } catch (e) {
        return '';
    }
}

function getStoredServerUrl() {
    try {
        return normalizeServerUrl(localStorage.getItem(SERVER_URL_STORAGE_KEY) || '');
    } catch (e) {
        return '';
    }
}

function setStoredServerUrl(url) {
    try {
        const normalized = normalizeServerUrl(url);
        if (normalized) {
            localStorage.setItem(SERVER_URL_STORAGE_KEY, normalized);
        } else {
            localStorage.removeItem(SERVER_URL_STORAGE_KEY);
        }
        return normalized;
    } catch (e) {
        return '';
    }
}

let serverPromptDismissed = false;
let pendingServerPrompt = null;
let authPromptDismissed = false;
let pendingAuthPrompt = null;

function resolveInitialApiBase() {
    const stored = getStoredServerUrl();
    if (stored) {
        return stored;
    }

    const isDesktopLoopback =
        window.location.protocol === 'tauri:' ||
        window.location.hostname === '127.0.0.1' ||
        window.location.hostname === 'localhost';

    if (isDesktopLoopback) {
        return 'http://127.0.0.1:8000';
    }

    if (!isTauriEnv && window.location.protocol.startsWith('http') && window.location.port !== '8081') {
        return window.location.origin;
    }

    return 'http://127.0.0.1:8000';
}

let API_BASE = resolveInitialApiBase();

function getStoredApiToken() {
    try {
        return (localStorage.getItem(API_TOKEN_STORAGE_KEY) || '').trim();
    } catch (e) {
        return '';
    }
}

function setStoredApiToken(token) {
    try {
        if (token) {
            localStorage.setItem(API_TOKEN_STORAGE_KEY, token.trim());
        } else {
            localStorage.removeItem(API_TOKEN_STORAGE_KEY);
        }
    } catch (e) {
        // Ignore storage errors
    }
    updateConnectionUI();
}

function getStoredUnlockToken() {
    try {
        return (sessionStorage.getItem(UNLOCK_TOKEN_STORAGE_KEY) || '').trim();
    } catch (e) {
        return '';
    }
}

function setStoredUnlockToken(token) {
    try {
        if (token && typeof token === 'string' && token.trim()) {
            sessionStorage.setItem(UNLOCK_TOKEN_STORAGE_KEY, token.trim());
        } else {
            sessionStorage.removeItem(UNLOCK_TOKEN_STORAGE_KEY);
        }
    } catch (e) {
        // Ignore storage errors
    }
}

let passcodeRequired = false;

function isPasscodeOverlayVisible() {
    const overlay = document.getElementById('passcode-lock-overlay');
    return Boolean(overlay && !overlay.classList.contains('hidden'));
}

function showPasscodeOverlay(errorMsg = '') {
    const overlay = document.getElementById('passcode-lock-overlay');
    const inputEl = document.getElementById('passcode-input');
    const errorEl = document.getElementById('passcode-error');
    if (!overlay) return;

    if ('speechSynthesis' in window) {
        window.speechSynthesis.cancel();
    }
    if (typeof dashboardInterval !== 'undefined' && dashboardInterval) {
        clearInterval(dashboardInterval);
        dashboardInterval = null;
    }

    if (errorEl) {
        if (errorMsg) {
            errorEl.textContent = errorMsg;
            errorEl.classList.remove('hidden');
        } else {
            errorEl.textContent = '';
            errorEl.classList.add('hidden');
        }
    }

    overlay.classList.remove('hidden');
    if (inputEl) {
        inputEl.value = '';
        setTimeout(() => {
            inputEl.focus();
        }, 20);
    }
}

function hidePasscodeOverlay() {
    const overlay = document.getElementById('passcode-lock-overlay');
    const inputEl = document.getElementById('passcode-input');
    const errorEl = document.getElementById('passcode-error');
    if (overlay) {
        overlay.classList.add('hidden');
    }
    if (inputEl) {
        inputEl.value = '';
    }
    if (errorEl) {
        errorEl.textContent = '';
        errorEl.classList.add('hidden');
    }
}

async function checkPasscodeStatus() {
    try {
        const res = await apiFetch(`${API_BASE}/health`, {}, false);
        if (!res.ok) return false;
        const data = await res.json();
        passcodeRequired = Boolean(data && data.passcode_required === true);
        return passcodeRequired;
    } catch (e) {
        return false;
    }
}

function updateConnectionUI() {
    const targetElem = document.getElementById('connection-target');
    const tokenElem = document.getElementById('token-status-label');
    if (targetElem) {
        targetElem.textContent = API_BASE;
    }
    if (tokenElem) {
        tokenElem.textContent = getStoredApiToken() ? 'SET' : 'NOT SET';
    }
}

function rewriteUrlBase(url, nextBase) {
    if (!nextBase) return url;
    if (/^https?:\/\//i.test(url)) {
        return url.replace(/^https?:\/\/[^/]+/i, nextBase);
    }
    return `${nextBase}${url.startsWith('/') ? '' : '/'}${url}`;
}

let activeBannerMode = null;
let activeBannerResolve = null;

function hideConnectionBanner(resolvedValue = null) {
    const banner = document.getElementById('connection-banner');
    const errorEl = document.getElementById('connection-banner-error');
    const inputEl = document.getElementById('connection-banner-input');
    if (banner) {
        banner.classList.add('hidden');
    }
    if (errorEl) {
        errorEl.textContent = '';
        errorEl.classList.add('hidden');
    }
    if (inputEl) {
        inputEl.value = '';
    }
    const resolver = activeBannerResolve;
    activeBannerMode = null;
    activeBannerResolve = null;
    if (resolver) {
        resolver(resolvedValue);
    }
}

function requestViaConnectionBanner(mode, message) {
    const banner = document.getElementById('connection-banner');
    const msgEl = document.getElementById('connection-banner-message');
    const inputEl = document.getElementById('connection-banner-input');
    const errorEl = document.getElementById('connection-banner-error');
    if (!banner || !msgEl || !inputEl) {
        return Promise.resolve(null);
    }

    if (activeBannerResolve) {
        const prevResolve = activeBannerResolve;
        activeBannerResolve = null;
        prevResolve(null);
    }

    activeBannerMode = mode;
    msgEl.textContent = message;
    if (errorEl) {
        errorEl.textContent = '';
        errorEl.classList.add('hidden');
    }

    if (mode === 'server') {
        inputEl.type = 'text';
        inputEl.placeholder = 'http://100.x.x.x:8000';
        inputEl.value = getStoredServerUrl() || (isAndroidClient ? 'http://100.' : API_BASE);
    } else {
        inputEl.type = 'password';
        inputEl.placeholder = 'Enter PIXIE_API_TOKEN';
        inputEl.value = '';
    }

    banner.classList.remove('hidden');
    setTimeout(() => {
        inputEl.focus();
        if (mode === 'server' && typeof inputEl.select === 'function') {
            inputEl.select();
        }
    }, 20);

    return new Promise((resolve) => {
        activeBannerResolve = resolve;
    });
}

function promptForServerUrl(message = 'Enter Mac Tailscale URL (e.g. http://100.x.x.x:8000):') {
    if (!pendingServerPrompt) {
        pendingServerPrompt = requestViaConnectionBanner('server', message).finally(() => {
            pendingServerPrompt = null;
        });
    }
    return pendingServerPrompt;
}

function promptForApiToken(message = 'P.I.X.I.E. API token required:') {
    if (!pendingAuthPrompt) {
        pendingAuthPrompt = requestViaConnectionBanner('token', message).finally(() => {
            pendingAuthPrompt = null;
        });
    }
    return pendingAuthPrompt;
}

async function apiFetch(url, options = {}, allowPrompt = true) {
    const headers = new Headers(options.headers || {});
    const token = getStoredApiToken();
    if (token && !headers.has('Authorization')) {
        headers.set('Authorization', `Bearer ${token}`);
    }
    const unlockToken = getStoredUnlockToken();
    if (unlockToken && !headers.has('X-Pixie-Unlock')) {
        headers.set('X-Pixie-Unlock', unlockToken);
    }

    let activeUrl = url;
    let response;
    try {
        response = await fetch(activeUrl, { ...options, headers });
    } catch (networkErr) {
        if (!allowPrompt || serverPromptDismissed) {
            throw networkErr;
        }
        const nextBase = await promptForServerUrl(
            'Cannot reach P.I.X.I.E. server. Enter Mac Tailscale URL (e.g. http://100.x.x.x:8000):'
        );
        if (!nextBase) {
            throw networkErr;
        }
        activeUrl = rewriteUrlBase(activeUrl, nextBase);
        response = await fetch(activeUrl, { ...options, headers });
    }

    if (response.status === 401) {
        const wwwAuth = (response.headers.get('www-authenticate') || '').toLowerCase();
        const isPasscodeChallenge = wwwAuth.includes('pixie-unlock');
        if (isPasscodeChallenge) {
            if (!activeUrl.endsWith('/api/auth/unlock')) {
                passcodeRequired = true;
                setStoredUnlockToken('');
                showPasscodeOverlay();
            }
            return response;
        }
        if (allowPrompt && !authPromptDismissed) {
            if (token) {
                setStoredApiToken('');
            }
            const newToken = await promptForApiToken('P.I.X.I.E. API token required:');
            if (newToken) {
                const retryHeaders = new Headers(options.headers || {});
                retryHeaders.set('Authorization', `Bearer ${newToken}`);
                const latestUnlock = getStoredUnlockToken();
                if (latestUnlock && !retryHeaders.has('X-Pixie-Unlock')) {
                    retryHeaders.set('X-Pixie-Unlock', latestUnlock);
                }
                return await fetch(activeUrl, { ...options, headers: retryHeaders });
            }
        }
    }
    return response;
}

const VOICE_CONFIG = {
    lang: 'en-US',
    pitch: 1.0,
    rate: 0.95, // Slightly slower for natural conversational feel
    preferredVoices: ['Samantha', 'Google US English', 'Microsoft Zira', 'Alex']
};

let selectedVoice = null;

function loadVoices() {
    const voices = window.speechSynthesis.getVoices();
    if (!voices.length) return;

    // Try to find a preferred voice
    for (const name of VOICE_CONFIG.preferredVoices) {
        const voice = voices.find(v => v.name.includes(name) && v.lang.startsWith('en'));
        if (voice) {
            selectedVoice = voice;
            return;
        }
    }

    // Fallback to first available English voice
    selectedVoice = voices.find(v => v.lang.startsWith('en')) || voices[0];
}

if ('speechSynthesis' in window) {
    loadVoices();
    window.speechSynthesis.onvoiceschanged = loadVoices;
}

let currentState = 'IDLE';

function setStatus(state) {
    currentState = state;
    statusSpan.textContent = state;
    document.body.setAttribute('data-state', state);

    if (state === 'SPEAKING') {
        sendBtn.setAttribute('aria-label', 'Stop speaking');
    } else {
        sendBtn.setAttribute('aria-label', 'Send message');
    }
}

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let recognition = null;
let isRecording = false;

if (!SpeechRecognition) {
    micBtn.style.display = 'none'; // Hide mic if not supported
    console.warn("Web Speech API not supported in this browser.");
}

function startListening() {
    if (!SpeechRecognition) return;

    // Force cleanup of any previous instance to release microphone in Safari
    if (recognition) {
        try { recognition.abort(); } catch(e) {}
    }

    recognition = new SpeechRecognition();
    recognition.continuous = false;
    recognition.interimResults = false;
    recognition.lang = 'en-US';

    recognition.onstart = function() {
        isRecording = true;
        setStatus('LISTENING');
        userInput.placeholder = "Listening...";
    };

    recognition.onresult = function(event) {
        const transcript = event.results[0][0].transcript;
        userInput.value = transcript;
        sendMessage(true); // true for voice

        // Explicitly abort to force Safari to release the microphone immediately
        // since we already got our single-turn result
        try { recognition.abort(); } catch(e) {}
    };

    recognition.onerror = function(event) {
        console.error("Speech recognition error", event.error);
        if (event.error !== 'aborted') {
            setStatus('ERROR');
            stopRecording();
            setTimeout(() => { if (currentState === 'ERROR') setStatus('IDLE'); }, 2000);
        } else {
            stopRecording();
            if (currentState === 'LISTENING') setStatus('IDLE');
        }
    };

    recognition.onend = function() {
        stopRecording();
        if (currentState === 'LISTENING') {
            setStatus('IDLE');
        }
    };

    recognition.start();
}

function stopRecording() {
    isRecording = false;
    userInput.placeholder = "Message P.I.X.I.E...";
}

micBtn.addEventListener('click', () => {
    // Interruption support: stop speech if currently speaking
    if (currentState === 'SPEAKING') {
        if ('speechSynthesis' in window) {
            window.speechSynthesis.cancel();
        }
        setStatus('IDLE');
    }

    if (isRecording) {
        // If user manually clicks mic while recording, stop it
        if (recognition) {
            try { recognition.stop(); } catch(e) {}
        }
    } else {
        startListening();
    }
});

function appendMessage(text, sender) {
    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message');
    msgDiv.classList.add(sender === 'user' ? 'user-msg' : 'system-msg');

    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content');
    contentDiv.textContent = text;

    msgDiv.appendChild(contentDiv);

    chatBox.appendChild(msgDiv);
    chatBox.scrollTop = chatBox.scrollHeight;
}

function speakText(text) {
    if ('speechSynthesis' in window) {
        // Cancel any ongoing speech
        window.speechSynthesis.cancel();

        setStatus('SPEAKING');
        const utterance = new SpeechSynthesisUtterance(text);

        if (selectedVoice) {
            utterance.voice = selectedVoice;
        }
        utterance.lang = VOICE_CONFIG.lang;
        utterance.pitch = VOICE_CONFIG.pitch;
        utterance.rate = VOICE_CONFIG.rate;

        utterance.onend = () => {
            if (currentState === 'SPEAKING') {
                setStatus('IDLE');
            }
        };
        utterance.onerror = (e) => {
            if (e.error === 'canceled' || e.error === 'interrupted') return;
            console.error('Speech synthesis error:', e);
            if (currentState === 'SPEAKING') {
                setStatus('ERROR');
                setTimeout(() => {
                    if (currentState === 'ERROR') setStatus('IDLE');
                }, 2000);
            }
        };
        window.speechSynthesis.speak(utterance);
    } else {
        setStatus('IDLE');
    }
}

let currentSessionId = null;

const sidebarToggleBtn = document.getElementById('sidebar-toggle-btn');
const chatHistoryBtn = document.getElementById('chat-history-btn');
const sessionSidebar = document.getElementById('session-sidebar');
const newChatBtn = document.getElementById('new-chat-btn');
const sessionList = document.getElementById('session-list');

// ==========================================
// Session REST API Client & UI (Phase 5.3.2)
// ==========================================

const killSwitchBtn = document.getElementById('kill-switch-btn');
const killSwitchLabel = document.getElementById('kill-switch-label');
let isSystemHalted = false;

function applyKillSwitchState(halted) {
    isSystemHalted = Boolean(halted);
    if (killSwitchBtn) {
        killSwitchBtn.classList.toggle('halted', isSystemHalted);
        killSwitchBtn.setAttribute('aria-pressed', isSystemHalted ? 'true' : 'false');
    }
    if (killSwitchLabel) {
        killSwitchLabel.textContent = isSystemHalted ? 'HALTED' : 'ACTIVE';
    }
}

async function toggleKillSwitch(forceHalt = null) {
    const nextHalt = forceHalt !== null ? Boolean(forceHalt) : !isSystemHalted;
    try {
        authPromptDismissed = false;
        const res = await apiFetch(`${API_BASE}/api/kill-switch`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action: nextHalt ? 'halt' : 'reset' })
        });
        if (res.ok) {
            const data = await res.json();
            applyKillSwitchState(data.system_status === 'HALTED' || Boolean(data.killed));
        }
    } catch (e) {
        console.warn('Failed to toggle kill switch:', e);
    }
}

window.pixieActivateKillSwitch = () => toggleKillSwitch(true);

if (killSwitchBtn) {
    killSwitchBtn.addEventListener('click', () => {
        toggleKillSwitch();
    });
}

async function hideTauriHud() {
    if (!window.__TAURI__) return;
    try {
        if (window.__TAURI__.window && typeof window.__TAURI__.window.getCurrentWindow === 'function') {
            await window.__TAURI__.window.getCurrentWindow().hide();
            return;
        }
    } catch (_) {
        // Fallback to Rust hide_hud command
    }
    try {
        if (window.__TAURI__.core && typeof window.__TAURI__.core.invoke === 'function') {
            await window.__TAURI__.core.invoke('hide_hud');
        }
    } catch (_) {
        // Ignore non-Tauri environments
    }
}

document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (isPasscodeOverlayVisible()) {
            const passcodeEl = document.getElementById('passcode-input');
            if (passcodeEl) {
                passcodeEl.focus();
            }
            return;
        }
        if (userInput) {
            userInput.focus();
            if (typeof userInput.select === 'function') {
                userInput.select();
            }
        }
        return;
    }

    if (e.key === 'Escape' && isTauriEnv) {
        hideTauriHud();
    }
});

window.addEventListener('focus', () => {
    if (!isPasscodeOverlayVisible()) {
        fetchTokenTelemetry();
    }
});

async function fetchTokenTelemetry() {
    const tokenValElem = document.getElementById('header-token-val');
    try {
        const res = await apiFetch(`${API_BASE}/status`, {}, false);
        if (res.ok) {
            const data = await res.json();
            applyKillSwitchState(data.system_status === 'HALTED' || Boolean(data.killed));
            if (tokenValElem) {
                const used = data.tokens_day || 0;
                const limit = data.tpd_limit || 0;
                const formattedUsed = used >= 1000 ? (used / 1000).toFixed(1) + 'K' : used;
                const formattedLimit = limit >= 1000 ? (limit / 1000).toFixed(0) + 'K' : limit;
                tokenValElem.textContent = `${formattedUsed} / ${formattedLimit}`;
            }
        }
    } catch (e) {
        console.warn('Failed to fetch token telemetry:', e);
    }
}

async function fetchSessions(limit = 50) {
    const res = await apiFetch(`${API_BASE}/sessions?limit=${limit}`);
    if (!res.ok) throw new Error(`Fetch sessions failed with status ${res.status}`);
    return await res.json();
}

async function createSession(title = 'New Chat') {
    const res = await apiFetch(`${API_BASE}/sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title })
    });
    if (!res.ok) throw new Error(`Create session failed with status ${res.status}`);
    return await res.json();
}

async function getSession(sessionId) {
    const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}`);
    if (!res.ok) throw new Error(`Get session failed with status ${res.status}`);
    return await res.json();
}

async function deleteSession(sessionId) {
    const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}`, {
        method: 'DELETE'
    });
    if (!res.ok) throw new Error(`Delete session failed with status ${res.status}`);
    return await res.json();
}

async function refreshSessionSidebar() {
    try {
        const sessions = await fetchSessions(50);
        renderSessionList(sessions);
    } catch (err) {
        console.error('Error refreshing session sidebar:', err);
    }
}

function renderSessionList(sessions) {
    if (!sessionList) return;
    sessionList.innerHTML = '';

    if (!sessions || sessions.length === 0) {
        const empty = document.createElement('div');
        empty.style.padding = '0.5rem';
        empty.style.color = 'var(--text-muted)';
        empty.style.fontSize = '0.8rem';
        empty.textContent = 'No active chats.';
        sessionList.appendChild(empty);
        return;
    }

    sessions.forEach(s => {
        const item = document.createElement('div');
        item.className = 'session-item' + (s.id === currentSessionId ? ' active' : '');
        item.setAttribute('role', 'listitem');
        item.setAttribute('tabindex', '0');
        item.setAttribute('aria-label', `Select chat ${s.title || 'Chat'}`);

        const titleSpan = document.createElement('span');
        titleSpan.className = 'session-title';
        titleSpan.textContent = s.title || 'Chat';

        const delBtn = document.createElement('button');
        delBtn.className = 'session-delete-btn';
        delBtn.setAttribute('aria-label', `Delete chat ${s.title || 'Chat'}`);
        delBtn.setAttribute('title', 'Delete Chat');
        delBtn.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>`;

        delBtn.addEventListener('click', async (e) => {
            e.stopPropagation();
            await handleDeleteSession(s.id);
        });

        item.addEventListener('click', () => {
            handleSelectSession(s.id);
        });

        item.addEventListener('keypress', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                handleSelectSession(s.id);
            }
        });

        item.appendChild(titleSpan);
        item.appendChild(delBtn);
        sessionList.appendChild(item);
    });
}

function getGreeting() {
    const hour = new Date().getHours();
    if (hour >= 5 && hour < 12) {
        return "Good morning, Sir.";
    } else if (hour >= 12 && hour < 17) {
        return "Good afternoon, Sir.";
    } else {
        return "Good evening, Sir.";
    }
}

const ACTIVE_SESSION_KEY = 'pixie_active_session_id';

function getPersistedSessionId() {
    try {
        return localStorage.getItem(ACTIVE_SESSION_KEY);
    } catch (e) {
        return null;
    }
}

function setPersistedSessionId(sessionId) {
    try {
        if (sessionId) {
            localStorage.setItem(ACTIVE_SESSION_KEY, sessionId);
        } else {
            localStorage.removeItem(ACTIVE_SESSION_KEY);
        }
    } catch (e) {
        console.warn('Failed to persist session ID to localStorage:', e);
    }
}

async function loadSessionHistory(sessionId) {
    if (!chatBox) return;
    chatBox.innerHTML = '';
    try {
        const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/messages`);
        if (res.ok) {
            const messages = await res.json();
            if (messages && messages.length > 0) {
                messages.forEach(msg => {
                    if (msg.role !== 'system') {
                        appendMessage(msg.content, msg.role === 'user' ? 'user' : 'system');
                    }
                });
                return;
            }
        }
    } catch (err) {
        console.warn(`Failed to fetch history for session ${sessionId}:`, err);
    }
    const welcomeDiv = document.createElement('div');
    welcomeDiv.classList.add('message', 'system-msg');
    welcomeDiv.innerHTML = `<div class="message-content">${getGreeting()}</div>`;
    chatBox.appendChild(welcomeDiv);
}

async function handleSelectSession(sessionId) {
    if (currentSessionId === sessionId) return;
    currentSessionId = sessionId;
    setPersistedSessionId(currentSessionId);
    await loadSessionHistory(sessionId);
    await refreshSessionSidebar();
}

async function handleCreateNewSession() {
    try {
        const newSession = await createSession('New Chat');
        currentSessionId = newSession.id;
        setPersistedSessionId(currentSessionId);
        await loadSessionHistory(newSession.id);
        await refreshSessionSidebar();
    } catch (err) {
        console.error('Error creating new session:', err);
    }
}

async function handleDeleteSession(targetSessionId) {
    try {
        await deleteSession(targetSessionId);
        const sessions = await fetchSessions(50);

        if (currentSessionId === targetSessionId) {
            if (sessions && sessions.length > 0) {
                currentSessionId = sessions[0].id;
                setPersistedSessionId(currentSessionId);
                await loadSessionHistory(currentSessionId);
            } else {
                const newSession = await createSession('New Chat');
                currentSessionId = newSession.id;
                setPersistedSessionId(currentSessionId);
                await loadSessionHistory(newSession.id);
                const updatedSessions = await fetchSessions(50);
                renderSessionList(updatedSessions);
                return;
            }
        }
        renderSessionList(sessions);
    } catch (err) {
        console.error('Error deleting session:', err);
    }
}

async function initializeSession() {
    const initialGreetingElem = document.getElementById('initial-greeting');
    if (initialGreetingElem) {
        initialGreetingElem.textContent = getGreeting();
    }

    if (passcodeRequired && !getStoredUnlockToken()) {
        showPasscodeOverlay();
        return null;
    }

    let targetSessionId = currentSessionId || getPersistedSessionId();

    if (targetSessionId) {
        try {
            const meta = await getSession(targetSessionId);
            if (meta && meta.id) {
                currentSessionId = meta.id;
                setPersistedSessionId(currentSessionId);
                await loadSessionHistory(currentSessionId);
                await refreshSessionSidebar();
                fetchTokenTelemetry();
                return currentSessionId;
            }
        } catch (err) {
            if (isPasscodeOverlayVisible() || (passcodeRequired && !getStoredUnlockToken())) {
                return null;
            }
            console.warn(`Persisted session ${targetSessionId} invalid or missing:`, err);
            setPersistedSessionId(null);
            currentSessionId = null;
        }
    }

    if (isPasscodeOverlayVisible() || (passcodeRequired && !getStoredUnlockToken())) {
        return null;
    }

    try {
        const sessions = await fetchSessions(50);
        if (sessions && sessions.length > 0) {
            currentSessionId = sessions[0].id;
        } else {
            if (isPasscodeOverlayVisible() || (passcodeRequired && !getStoredUnlockToken())) {
                return null;
            }
            const newSession = await createSession('New Chat');
            currentSessionId = newSession.id;
        }
        setPersistedSessionId(currentSessionId);
        await loadSessionHistory(currentSessionId);
        await refreshSessionSidebar();
        fetchTokenTelemetry();
    } catch (err) {
        if (isPasscodeOverlayVisible() || (passcodeRequired && !getStoredUnlockToken())) {
            return null;
        }
        console.error('Session initialization error:', err);
        try {
            const newSession = await createSession('New Chat');
            currentSessionId = newSession.id;
            setPersistedSessionId(currentSessionId);
            await loadSessionHistory(currentSessionId);
            await refreshSessionSidebar();
            fetchTokenTelemetry();
        } catch (createErr) {
            console.error('Failed to create fallback session:', createErr);
        }
    }
    return currentSessionId;
}

async function bootstrapApp() {
    const initialGreetingElem = document.getElementById('initial-greeting');
    if (initialGreetingElem) {
        initialGreetingElem.textContent = getGreeting();
    }
    const requiresPasscode = await checkPasscodeStatus();
    if (requiresPasscode && !getStoredUnlockToken()) {
        showPasscodeOverlay();
        return;
    }
    hidePasscodeOverlay();
    await initializeSession();
}

async function ensureActiveSession() {
    if (currentSessionId) {
        try {
            const meta = await getSession(currentSessionId);
            if (meta && meta.id) return currentSessionId;
        } catch (err) {
            console.warn(`Active session ${currentSessionId} invalid or missing:`, err);
            currentSessionId = null;
        }
    }
    return await initializeSession();
}

// Event Listeners for Sidebar Controls & Header Controls
const closeSidebarBtn = document.getElementById('close-sidebar-btn');

if (sidebarToggleBtn && sessionSidebar) {
    sidebarToggleBtn.addEventListener('click', () => {
        sessionSidebar.classList.toggle('hidden');
    });
}
if (chatHistoryBtn && sessionSidebar) {
    chatHistoryBtn.addEventListener('click', () => {
        sessionSidebar.classList.toggle('hidden');
    });
}
if (closeSidebarBtn && sessionSidebar) {
    closeSidebarBtn.addEventListener('click', () => {
        sessionSidebar.classList.add('hidden');
    });
}
if (newChatBtn) {
    newChatBtn.addEventListener('click', () => {
        handleCreateNewSession();
    });
}

// Auto-initialize session on script load after checking passcode lock state
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { bootstrapApp(); });
} else {
    bootstrapApp();
}

function appendConfirmationCard(actionRequired) {
    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');

    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content', 'confirmation-card');

    const header = document.createElement('p');
    header.textContent = `P.I.X.I.E. wants to execute: ${actionRequired.tool_name}`;
    header.style.fontWeight = 'bold';

    const params = document.createElement('pre');
    params.textContent = `Parameters:\n${JSON.stringify(actionRequired.arguments, null, 2)}`;
    params.style.background = 'rgba(0,0,0,0.2)';
    params.style.padding = '10px';
    params.style.borderRadius = '5px';
    params.style.marginTop = '10px';
    params.style.whiteSpace = 'pre-wrap';
    params.style.fontFamily = 'monospace';

    const btnContainer = document.createElement('div');
    btnContainer.classList.add('confirmation-buttons');
    btnContainer.style.marginTop = '15px';

    const allowBtn = document.createElement('button');
    allowBtn.textContent = 'Allow';
    allowBtn.classList.add('action-btn');

    const rejectBtn = document.createElement('button');
    rejectBtn.textContent = 'Reject';
    rejectBtn.classList.add('action-btn', 'danger-btn');

    btnContainer.appendChild(allowBtn);
    btnContainer.appendChild(rejectBtn);

    contentDiv.appendChild(header);
    contentDiv.appendChild(params);
    contentDiv.appendChild(btnContainer);
    msgDiv.appendChild(contentDiv);
    chatBox.appendChild(msgDiv);
    chatBox.scrollTop = chatBox.scrollHeight;

    const handleConfirm = async (approved) => {
        allowBtn.disabled = true;
        rejectBtn.disabled = true;
        userInput.disabled = true;
        sendBtn.disabled = true;
        setStatus('PROCESSING');

        try {
            authPromptDismissed = false;
            await ensureActiveSession();
            const response = await apiFetch(`${API_BASE}/confirm`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    confirmation_id: actionRequired.confirmation_id,
                    approved: approved,
                    session_id: currentSessionId
                })
            });

            if (!response.ok) {
                if (response.status === 429) {
                    const data = await response.json();
                    appendMessage(data.response, 'system');
                    const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
                    speakText(textToSpeak);
                    return;
                }
                throw new Error(`HTTP error! status: ${response.status}`);
            }

            const data = await response.json();
            appendMessage(data.response, 'system');

            if (data.action_required) {
                appendConfirmationCard(data.action_required);
            }

            const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
            speakText(textToSpeak);
        } catch (error) {
            console.error('Error in confirmation:', error);
            setStatus('ERROR');
            appendMessage('Error: Confirmation request failed.', 'system');
            setTimeout(() => setStatus('IDLE'), 2000);
        } finally {
            userInput.disabled = false;
            sendBtn.disabled = false;
            userInput.focus();
        }
    };

    allowBtn.addEventListener('click', () => handleConfirm(true));
    rejectBtn.addEventListener('click', () => handleConfirm(false));
}

async function sendMessage(isVoice = false) {
    const text = userInput.value.trim();
    if (!text) return;

    // Interruption support for typed text
    if (currentState === 'SPEAKING') {
        if ('speechSynthesis' in window) {
            window.speechSynthesis.cancel();
        }
    }

    appendMessage(text, 'user');
    userInput.value = '';

    // Disable input while waiting
    userInput.disabled = true;
    sendBtn.disabled = true;

    setStatus('PROCESSING');

    const endpoint = isVoice ? '/voice' : '/chat';

    try {
        authPromptDismissed = false;
        await ensureActiveSession();
        const response = await apiFetch(`${API_BASE}${endpoint}`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                message: text,
                session_id: currentSessionId
            })
        });

        if (!response.ok) {
            if (response.status === 429) {
                const data = await response.json();
                appendMessage(data.response, 'system');
                const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
                speakText(textToSpeak);
                return;
            }
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();
        appendMessage(data.response, 'system');

        if (data.action_required) {
            appendConfirmationCard(data.action_required);
        }

        const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
        speakText(textToSpeak); // This transitions to SPEAKING and then IDLE
    } catch (error) {
        console.error('Error connecting to backend:', error);
        setStatus('ERROR');
        appendMessage('Error: Cannot connect to P.I.X.I.E. core backend.', 'system');
        setTimeout(() => setStatus('IDLE'), 2000);
    } finally {
        // Re-enable input
        userInput.disabled = false;
        sendBtn.disabled = false;
        userInput.focus();
    }
}

sendBtn.addEventListener('click', () => {
    if (currentState === 'SPEAKING') {
        if ('speechSynthesis' in window) {
            window.speechSynthesis.cancel();
        }
        setStatus('IDLE');
        return;
    }
    sendMessage(false);
});
userInput.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') {
        sendMessage(false);
    }
});

// --------------------------------------------------
// Usage Dashboard Logic
// --------------------------------------------------

const usageToggleBtn = document.getElementById('usage-toggle-btn');
const usageDashboard = document.getElementById('usage-dashboard');
const inputContainer = document.querySelector('.input-container');

let dashboardInterval = null;
let isDashboardVisible = false;

usageToggleBtn.addEventListener('click', () => {
    isDashboardVisible = !isDashboardVisible;

    if (isDashboardVisible) {
        chatBox.classList.add('hidden');
        inputContainer.classList.add('hidden');
        usageDashboard.classList.remove('hidden');
        updateDashboard();
        dashboardInterval = setInterval(updateDashboard, 5000);
    } else {
        chatBox.classList.remove('hidden');
        inputContainer.classList.remove('hidden');
        usageDashboard.classList.add('hidden');
        if (dashboardInterval) {
            clearInterval(dashboardInterval);
            dashboardInterval = null;
        }
    }
});

function formatNumber(num) {
    return new Intl.NumberFormat('en-US').format(num);
}

function formatDate(dateStr) {
    const d = new Date(dateStr);
    const today = new Date();

    if (d.getUTCFullYear() === today.getUTCFullYear() &&
        d.getUTCMonth() === today.getUTCMonth() &&
        d.getUTCDate() === today.getUTCDate()) {
        return 'TODAY';
    }

    const options = { month: 'short', day: 'numeric', timeZone: 'UTC' };
    return d.toLocaleDateString('en-US', options).toUpperCase();
}

async function updateDashboard() {
    if (!isDashboardVisible) return;

    try {
        // Fetch live telemetry
        const statusRes = await apiFetch(`${API_BASE}/status`, {}, false);
        if (!statusRes.ok) throw new Error('Status fetch failed');
        const statusData = await statusRes.json();

        // Update model, connection target, and kill-switch state
        updateConnectionUI();
        applyKillSwitchState(statusData.system_status === 'HALTED' || Boolean(statusData.killed));
        document.getElementById('active-model').textContent = statusData.model.toUpperCase();

        // Update LIVE metrics
        document.getElementById('tokens-today').textContent = formatNumber(statusData.tokens_day);

        let percentUsed = 0;
        if (statusData.tpd_limit > 0) {
            percentUsed = (statusData.tokens_day / statusData.tpd_limit) * 100;
        }

        let percentStr = percentUsed.toFixed(2);
        if (percentStr.endsWith('.00')) {
            percentStr = percentUsed.toFixed(0);
        }

        const barLength = 20;
        const filledLength = Math.min(barLength, Math.ceil((percentUsed / 100) * barLength));
        const emptyLength = barLength - filledLength;
        const bar = '[' + '-'.repeat(filledLength) + ' '.repeat(emptyLength) + ']';

        document.getElementById('tokens-percent').innerHTML = `<span style="font-family: monospace; white-space: pre;">${bar}</span> ${percentStr}%`;

        document.getElementById('req-today').textContent = `${formatNumber(statusData.requests_day)} / ${formatNumber(statusData.rpd_limit)}`;
        document.getElementById('tok-today').textContent = `${formatNumber(statusData.tokens_day)} / ${formatNumber(statusData.tpd_limit)}`;

        document.getElementById('req-min').textContent = `${formatNumber(statusData.requests_minute)} / ${formatNumber(statusData.rpm_limit)}`;
        document.getElementById('tok-min').textContent = `${formatNumber(statusData.tokens_minute)} / ${formatNumber(statusData.tpm_limit)}`;

        document.getElementById('rem-req-min').textContent = formatNumber(statusData.rpm_remaining);
        document.getElementById('rem-tok-min').textContent = formatNumber(statusData.tpm_remaining);
        document.getElementById('rem-req-day').textContent = formatNumber(statusData.rpd_remaining);
        document.getElementById('rem-tok-day').textContent = formatNumber(statusData.tpd_remaining);

        // Fetch historical usage
        const historyRes = await apiFetch(`${API_BASE}/usage/history`, {}, false);
        if (!historyRes.ok) throw new Error('History fetch failed');
        const historyData = await historyRes.json();

        const historyList = document.getElementById('history-list');
        historyList.innerHTML = '';

        let totalBlocks = 0;

        if (historyData.days && historyData.days.length > 0) {
            // Header
            const headerItem = document.createElement('div');
            headerItem.className = 'history-header';
            headerItem.innerHTML = `
                <span>DATE</span>
                <span>REQUESTS</span>
                <span>TOKENS</span>
                <span>BLOCKS</span>
            `;
            historyList.appendChild(headerItem);

            historyData.days.slice(0, 7).forEach(day => {
                totalBlocks += day.rate_limit_blocks;

                const item = document.createElement('div');
                item.className = 'history-row';

                item.innerHTML = `
                    <span data-label="DATE">${formatDate(day.date)}</span>
                    <span data-label="REQUESTS">${formatNumber(day.requests)}</span>
                    <span data-label="TOKENS">${formatNumber(day.tokens)}</span>
                    <span data-label="BLOCKS">${formatNumber(day.rate_limit_blocks)}</span>
                `;

                historyList.appendChild(item);
            });
        } else {
            const empty = document.createElement('div');
            empty.className = 'error-state';
            empty.textContent = 'No usage history available yet.';
            historyList.appendChild(empty);
        }

        // Update PROTECTION
        document.getElementById('protection-blocks').textContent = `${formatNumber(totalBlocks)} RATE-LIMIT BLOCKS`;

    } catch (e) {
        console.error('Error updating dashboard:', e);
        const historyList = document.getElementById('history-list');
        if (historyList.children.length === 0 || historyList.querySelector('.error-state')) {
            historyList.innerHTML = '<div class="error-state">USAGE HISTORY UNAVAILABLE</div>';
        }
    }
}

const editServerBtn = document.getElementById('edit-server-btn');
const editTokenBtn = document.getElementById('edit-token-btn');
const resetConnectionBtn = document.getElementById('reset-connection-btn');
const connectionEditor = document.getElementById('connection-editor');
const connectionEditorLabel = document.getElementById('connection-editor-label');
const connectionEditorInput = document.getElementById('connection-editor-input');
const connectionEditorSave = document.getElementById('connection-editor-save');
const connectionEditorCancel = document.getElementById('connection-editor-cancel');
const connectionEditorError = document.getElementById('connection-editor-error');
const connectionBannerInput = document.getElementById('connection-banner-input');
const connectionBannerSave = document.getElementById('connection-banner-save');
const connectionBannerDismiss = document.getElementById('connection-banner-dismiss');
const connectionBannerError = document.getElementById('connection-banner-error');

let activeDrawerEditorMode = null;

function openDrawerEditor(mode) {
    if (!connectionEditor || !connectionEditorLabel || !connectionEditorInput) return;
    activeDrawerEditorMode = mode;
    if (connectionEditorError) {
        connectionEditorError.textContent = '';
        connectionEditorError.classList.add('hidden');
    }
    if (mode === 'server') {
        connectionEditorLabel.textContent = 'MAC SERVER URL';
        connectionEditorInput.type = 'text';
        connectionEditorInput.placeholder = 'http://100.x.x.x:8000';
        connectionEditorInput.value = getStoredServerUrl() || API_BASE;
    } else {
        connectionEditorLabel.textContent = 'DEVICE API TOKEN';
        connectionEditorInput.type = 'password';
        connectionEditorInput.placeholder = 'Paste PIXIE_API_TOKEN (blank to clear)';
        connectionEditorInput.value = '';
    }
    connectionEditor.classList.remove('hidden');
    connectionEditorInput.focus();
    if (mode === 'server' && typeof connectionEditorInput.select === 'function') {
        connectionEditorInput.select();
    }
}

function closeDrawerEditor() {
    activeDrawerEditorMode = null;
    if (connectionEditor) {
        connectionEditor.classList.add('hidden');
    }
    if (connectionEditorError) {
        connectionEditorError.textContent = '';
        connectionEditorError.classList.add('hidden');
    }
    if (connectionEditorInput) {
        connectionEditorInput.value = '';
    }
}

async function saveDrawerEditor() {
    if (!connectionEditorInput || !activeDrawerEditorMode) return;
    const raw = connectionEditorInput.value;
    if (activeDrawerEditorMode === 'server') {
        const normalized = normalizeServerUrl(raw);
        if (!normalized) {
            if (connectionEditorError) {
                connectionEditorError.textContent = 'Enter a valid http:// or https:// URL (e.g. http://100.64.0.5:8000).';
                connectionEditorError.classList.remove('hidden');
            }
            return;
        }
        setStoredServerUrl(normalized);
        API_BASE = normalized;
        serverPromptDismissed = false;
        authPromptDismissed = false;
        closeDrawerEditor();
        hideConnectionBanner(normalized);
        updateConnectionUI();
        await bootstrapApp();
        await updateDashboard();
    } else {
        setStoredApiToken(raw.trim());
        authPromptDismissed = false;
        closeDrawerEditor();
        hideConnectionBanner(raw.trim() || null);
        await bootstrapApp();
        await updateDashboard();
    }
}

async function saveBannerInput() {
    if (!connectionBannerInput || !activeBannerMode) return;
    const raw = connectionBannerInput.value;
    if (activeBannerMode === 'server') {
        const normalized = normalizeServerUrl(raw);
        if (!normalized) {
            if (connectionBannerError) {
                connectionBannerError.textContent = 'Enter a valid http:// or https:// URL (e.g. http://100.64.0.5:8000).';
                connectionBannerError.classList.remove('hidden');
            }
            return;
        }
        setStoredServerUrl(normalized);
        API_BASE = normalized;
        serverPromptDismissed = false;
        updateConnectionUI();
        const hadPendingCall = Boolean(activeBannerResolve);
        hideConnectionBanner(normalized);
        if (!hadPendingCall) {
            await bootstrapApp();
        }
    } else {
        const trimmed = raw.trim();
        if (!trimmed) {
            if (connectionBannerError) {
                connectionBannerError.textContent = 'Enter a valid API token or click dismiss.';
                connectionBannerError.classList.remove('hidden');
            }
            return;
        }
        setStoredApiToken(trimmed);
        authPromptDismissed = false;
        const hadPendingCall = Boolean(activeBannerResolve);
        hideConnectionBanner(trimmed);
        if (!hadPendingCall) {
            await bootstrapApp();
        }
    }
}

if (editServerBtn) {
    editServerBtn.addEventListener('click', () => openDrawerEditor('server'));
}

if (editTokenBtn) {
    editTokenBtn.addEventListener('click', () => openDrawerEditor('token'));
}

if (connectionEditorSave) {
    connectionEditorSave.addEventListener('click', () => saveDrawerEditor());
}

if (connectionEditorCancel) {
    connectionEditorCancel.addEventListener('click', () => closeDrawerEditor());
}

if (connectionEditorInput) {
    connectionEditorInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            saveDrawerEditor();
        } else if (e.key === 'Escape') {
            e.stopPropagation();
            closeDrawerEditor();
        }
    });
}

if (connectionBannerSave) {
    connectionBannerSave.addEventListener('click', () => saveBannerInput());
}

if (connectionBannerDismiss) {
    connectionBannerDismiss.addEventListener('click', () => {
        if (activeBannerMode === 'server') {
            serverPromptDismissed = true;
        } else if (activeBannerMode === 'token') {
            authPromptDismissed = true;
        }
        hideConnectionBanner(null);
    });
}

if (connectionBannerInput) {
    connectionBannerInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            saveBannerInput();
        } else if (e.key === 'Escape') {
            e.stopPropagation();
            if (activeBannerMode === 'server') {
                serverPromptDismissed = true;
            } else if (activeBannerMode === 'token') {
                authPromptDismissed = true;
            }
            hideConnectionBanner(null);
        }
    });
}

if (resetConnectionBtn) {
    resetConnectionBtn.addEventListener('click', async () => {
        setStoredServerUrl('');
        setStoredApiToken('');
        setStoredUnlockToken('');
        serverPromptDismissed = false;
        authPromptDismissed = false;
        closeDrawerEditor();
        hideConnectionBanner(null);
        API_BASE = resolveInitialApiBase();
        updateConnectionUI();
        await bootstrapApp();
        await updateDashboard();
    });
}

const passcodeLockForm = document.getElementById('passcode-lock-form');
const passcodeInput = document.getElementById('passcode-input');
const passcodeUnlockBtn = document.getElementById('passcode-unlock-btn');
const passcodeError = document.getElementById('passcode-error');
const lockSessionBtn = document.getElementById('lock-session-btn');
const lockStatusNote = document.getElementById('lock-status-note');

async function handlePasscodeUnlock(e) {
    e.preventDefault();
    if (!passcodeInput) return;
    const passcode = passcodeInput.value;
    if (!passcode) {
        if (passcodeError) {
            passcodeError.textContent = 'Enter passcode.';
            passcodeError.classList.remove('hidden');
        }
        passcodeInput.focus();
        return;
    }

    if (passcodeUnlockBtn) passcodeUnlockBtn.disabled = true;
    if (passcodeError) {
        passcodeError.textContent = '';
        passcodeError.classList.add('hidden');
    }

    try {
        authPromptDismissed = false;
        const res = await apiFetch(`${API_BASE}/api/auth/unlock`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ passcode })
        });

        let data = null;
        try {
            data = await res.json();
        } catch (_) {
            data = null;
        }

        if (res.status === 400) {
            passcodeRequired = false;
            setStoredUnlockToken('');
            hidePasscodeOverlay();
            await initializeSession();
            return;
        }

        if (!res.ok) {
            const detail = (data && data.detail) || (res.status === 429
                ? 'Too many failed attempts. Please wait a minute.'
                : 'Invalid passcode.');
            showPasscodeOverlay(detail);
            return;
        }

        const unlockToken = (data && data.token) || res.headers.get('X-Pixie-Unlock') || '';
        if (!unlockToken) {
            showPasscodeOverlay('Unlock failed: missing token.');
            return;
        }

        setStoredUnlockToken(unlockToken);
        passcodeRequired = true;
        hidePasscodeOverlay();
        await initializeSession();
        if (isDashboardVisible) {
            await updateDashboard();
        }
        if (userInput && !isDashboardVisible) {
            userInput.focus();
        }
    } catch (err) {
        showPasscodeOverlay('Unable to reach server to verify passcode.');
    } finally {
        if (passcodeUnlockBtn) passcodeUnlockBtn.disabled = false;
    }
}

async function handleManualLock() {
    if (lockStatusNote) {
        lockStatusNote.textContent = '';
        lockStatusNote.classList.add('hidden');
    }
    try {
        await apiFetch(`${API_BASE}/api/auth/lock`, { method: 'POST' }, false);
    } catch (_) {
        // Always clear local unlock token even if network request fails
    }
    setStoredUnlockToken('');
    const requiresPasscode = await checkPasscodeStatus();
    if (!requiresPasscode) {
        if (lockStatusNote) {
            lockStatusNote.textContent = 'Passcode lock is disabled on server (set PIXIE_PASSCODE or PIXIE_PASSCODE_HASH).';
            lockStatusNote.classList.remove('hidden');
        }
        return;
    }
    if (chatBox) {
        chatBox.innerHTML = '';
        chatBox.classList.remove('hidden');
    }
    if (inputContainer) {
        inputContainer.classList.remove('hidden');
    }
    if (usageDashboard) {
        usageDashboard.classList.add('hidden');
    }
    isDashboardVisible = false;
    if (sessionList) {
        sessionList.innerHTML = '';
    }
    if (sessionSidebar) {
        sessionSidebar.classList.add('hidden');
    }
    showPasscodeOverlay();
}

if (passcodeLockForm) {
    passcodeLockForm.addEventListener('submit', handlePasscodeUnlock);
}
if (lockSessionBtn) {
    lockSessionBtn.addEventListener('click', handleManualLock);
}

if ('serviceWorker' in navigator && !isTauriEnv && window.isSecureContext) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
}

updateConnectionUI();

if (
    isAndroidClient &&
    (window.location.hostname === 'tauri.localhost' || window.location.hostname.endsWith('.tauri.localhost')) &&
    !getStoredServerUrl()
) {
    promptForServerUrl('Connect P.I.X.I.E. to your Mac Tailscale URL (e.g. http://100.x.x.x:8000):');
}
