const chatBox = document.getElementById('chat-box');
const userInput = document.getElementById('user-input');
const sendBtn = document.getElementById('send-btn');
const micBtn = document.getElementById('mic-btn');
const attachFileBtn = document.getElementById('attach-file-btn');
const fileUploadInput = document.getElementById('file-upload-input');
const statusSpan = document.getElementById('agent-status');

const SERVER_URL_STORAGE_KEY = 'pixie_server_url';
const API_TOKEN_STORAGE_KEY = 'pixie_api_token';
const UNLOCK_TOKEN_STORAGE_KEY = 'pixie_storage_unlock_token';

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

function getStoredStorageUnlockToken() {
    try {
        return (sessionStorage.getItem(UNLOCK_TOKEN_STORAGE_KEY) || '').trim();
    } catch (e) {
        return '';
    }
}

function setStoredStorageUnlockToken(token) {
    try {
        if (token && typeof token === 'string' && token.trim()) {
            sessionStorage.setItem(UNLOCK_TOKEN_STORAGE_KEY, token.trim());
        } else {
            sessionStorage.removeItem(UNLOCK_TOKEN_STORAGE_KEY);
        }
    } catch (e) {
        // Ignore storage errors
    }
    updateStorageLockUI();
}

function updateStorageLockUI(unlockedOverride = null) {
    const lockBtn = document.getElementById('lock-storage-btn');
    if (!lockBtn) return;
    const isUnlocked = unlockedOverride !== null
        ? Boolean(unlockedOverride)
        : Boolean(getStoredStorageUnlockToken());
    lockBtn.classList.toggle('hidden', !isUnlocked);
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

const CHAT_REQUEST_TIMEOUT_MS = 90000;

function isTrustedTokenOrigin(targetUrl) {
    if (!targetUrl || typeof targetUrl !== 'string') return false;
    const apiBaseOrigin = normalizeServerUrl(API_BASE);
    const windowOrigin =
        typeof window !== 'undefined' &&
        window.location &&
        typeof window.location.origin === 'string' &&
        window.location.origin !== 'null'
            ? window.location.origin
            : '';
    const baseHref = windowOrigin || apiBaseOrigin || 'http://127.0.0.1:8000';

    let targetOrigin = '';
    if (typeof URL === 'function') {
        try {
            const parsed = new URL(targetUrl, baseHref);
            if (
                parsed.protocol !== 'http:' &&
                parsed.protocol !== 'https:' &&
                parsed.origin !== windowOrigin
            ) {
                return false;
            }
            targetOrigin = parsed.origin;
        } catch (_) {
            return false;
        }
    } else if (!targetUrl.includes('://')) {
        targetOrigin = baseHref;
    } else {
        targetOrigin = normalizeServerUrl(targetUrl);
    }

    if (!targetOrigin) return false;
    const allowedOrigins = new Set();
    if (windowOrigin) allowedOrigins.add(windowOrigin);
    if (apiBaseOrigin) allowedOrigins.add(apiBaseOrigin);
    return allowedOrigins.has(targetOrigin);
}

async function apiFetch(url, options = {}, allowPrompt = true) {
    const { timeoutMs = 0, signal: externalSignal, ...fetchOptions } = options || {};
    const buildHeadersForUrl = (targetUrl, explicitApiToken = null) => {
        const reqHeaders = new Headers(fetchOptions.headers || {});
        if (!isTrustedTokenOrigin(targetUrl)) {
            reqHeaders.delete('Authorization');
            reqHeaders.delete('X-Pixie-Storage-Unlock');
            return reqHeaders;
        }
        const activeToken =
            explicitApiToken !== null ? explicitApiToken : getStoredApiToken();
        if (activeToken && !reqHeaders.has('Authorization')) {
            reqHeaders.set('Authorization', `Bearer ${activeToken}`);
        }
        const storageUnlockToken = getStoredStorageUnlockToken();
        if (storageUnlockToken && !reqHeaders.has('X-Pixie-Storage-Unlock')) {
            reqHeaders.set('X-Pixie-Storage-Unlock', storageUnlockToken);
        }
        return reqHeaders;
    };

    const token = getStoredApiToken();
    const headers = buildHeadersForUrl(url);

    const doTimedFetch = async (targetUrl, reqHeaders) => {
        const hasTimeout = Number(timeoutMs) > 0 && typeof AbortController === 'function';
        const controller = hasTimeout && !externalSignal ? new AbortController() : null;
        let timedOut = false;
        const timerId =
            controller && typeof setTimeout === 'function'
                ? setTimeout(() => {
                      timedOut = true;
                      controller.abort();
                  }, Number(timeoutMs))
                : null;
        try {
            return await fetch(targetUrl, {
                ...fetchOptions,
                headers: reqHeaders,
                signal: externalSignal || (controller ? controller.signal : undefined)
            });
        } catch (err) {
            if (timedOut && err) {
                err.isTimeout = true;
            }
            throw err;
        } finally {
            if (timerId !== null) clearTimeout(timerId);
        }
    };

    let activeUrl = url;
    let response;
    try {
        response = await doTimedFetch(activeUrl, headers);
    } catch (networkErr) {
        if ((networkErr && networkErr.isTimeout) || !allowPrompt || serverPromptDismissed) {
            throw networkErr;
        }
        const nextBase = await promptForServerUrl(
            'Cannot reach P.I.X.I.E. server. Enter Mac Tailscale URL (e.g. http://100.x.x.x:8000):'
        );
        if (!nextBase) {
            throw networkErr;
        }
        activeUrl = rewriteUrlBase(activeUrl, nextBase);
        const retryHeaders = buildHeadersForUrl(activeUrl);
        if (normalizeServerUrl(activeUrl) === normalizeServerUrl(nextBase)) {
            if (token && !retryHeaders.has('Authorization')) {
                retryHeaders.set('Authorization', `Bearer ${token}`);
            }
            const storageUnlockToken = getStoredStorageUnlockToken();
            if (storageUnlockToken && !retryHeaders.has('X-Pixie-Storage-Unlock')) {
                retryHeaders.set('X-Pixie-Storage-Unlock', storageUnlockToken);
            }
        }
        response = await doTimedFetch(activeUrl, retryHeaders);
    }

    if (response.status === 401) {
        if (!isTrustedTokenOrigin(activeUrl)) {
            return response;
        }
        const wwwAuth = (response.headers.get('www-authenticate') || '').toLowerCase();
        if (wwwAuth.includes('pixie-storage-unlock')) {
            return response;
        }
        if (allowPrompt && !authPromptDismissed) {
            if (token) {
                setStoredApiToken('');
            }
            const newToken = await promptForApiToken('P.I.X.I.E. API token required:');
            if (newToken) {
                return await doTimedFetch(
                    activeUrl,
                    buildHeadersForUrl(activeUrl, newToken)
                );
            }
        }
    }
    return response;
}

const VOICE_ENABLED_STORAGE_KEY = 'pixie_voice_enabled';
const VOICE_SPEED_STORAGE_KEY = 'pixie_voice_speed';
const MIN_SPEECH_RATE = 0.85;
const MAX_SPEECH_RATE = 1.25;
const DEFAULT_SPEECH_RATE = 1.0;

function getStoredVoiceEnabled() {
    try {
        return localStorage.getItem(VOICE_ENABLED_STORAGE_KEY) !== 'false';
    } catch (_) {
        return true;
    }
}

function setStoredVoiceEnabled(enabled) {
    try {
        localStorage.setItem(VOICE_ENABLED_STORAGE_KEY, enabled ? 'true' : 'false');
    } catch (_) {
        // Ignore storage errors
    }
}

function clampSpeechRate(rate, fallback = DEFAULT_SPEECH_RATE) {
    const numeric = Number(rate);
    if (!Number.isFinite(numeric) || numeric <= 0) {
        return fallback;
    }
    return Math.round(Math.max(MIN_SPEECH_RATE, Math.min(MAX_SPEECH_RATE, numeric)) * 100) / 100;
}

function speedMultiplierToNeuralRate(speed) {
    const clamped = clampSpeechRate(speed, DEFAULT_SPEECH_RATE);
    const pct = Math.round((clamped - 1.0) * 100);
    return pct >= 0 ? `+${pct}%` : `${pct}%`;
}

function clampNeuralRate(rate, fallback = '+0%') {
    if (typeof rate === 'number' && Number.isFinite(rate) && rate > 0) {
        return speedMultiplierToNeuralRate(rate);
    }
    const raw = typeof rate === 'string' ? rate.trim() : '';
    const match = raw.match(/^([+-]?\d+(?:\.\d+)?)%$/);
    if (match) {
        const minPct = Math.round((MIN_SPEECH_RATE - 1.0) * 100);
        const maxPct = Math.round((MAX_SPEECH_RATE - 1.0) * 100);
        const pct = Math.round(Math.max(minPct, Math.min(maxPct, Number(match[1]))));
        return pct >= 0 ? `+${pct}%` : `${pct}%`;
    }
    if (/^[+-]?\d+(?:\.\d+)?$/.test(raw)) {
        const numeric = Number(raw);
        if (Number.isFinite(numeric) && numeric > 0) {
            return speedMultiplierToNeuralRate(numeric);
        }
    }
    return fallback;
}

function getStoredVoiceSpeed() {
    try {
        const raw = localStorage.getItem(VOICE_SPEED_STORAGE_KEY);
        if (raw === null || raw === '') return DEFAULT_SPEECH_RATE;
        return clampSpeechRate(raw, DEFAULT_SPEECH_RATE);
    } catch (_) {
        return DEFAULT_SPEECH_RATE;
    }
}

function setStoredVoiceSpeed(speed) {
    const clamped = clampSpeechRate(speed, DEFAULT_SPEECH_RATE);
    try {
        localStorage.setItem(
            VOICE_SPEED_STORAGE_KEY,
            clamped === 1 ? '1.0' : String(clamped)
        );
    } catch (_) {
        // Ignore storage errors
    }
    return clamped;
}

const initialSpeechRate = getStoredVoiceSpeed();

const VOICE_CONFIG = {
    enabled: getStoredVoiceEnabled(),
    lang: 'en-GB',
    pitch: 1.0,
    rate: initialSpeechRate,
    neuralVoice: 'en-GB-RyanNeural',
    neuralRate: speedMultiplierToNeuralRate(initialSpeechRate),
    audioPlaybackRate: 1.0,
    ttsTimeoutMs: 8000,
    ttsRetryCount: 1,
    voiceWaitTimeoutMs: 300,
    preferredVoices: [
        'Ryan',
        'Daniel',
        'Google UK English Male',
        'George',
        'Arthur',
        'Google UK English',
        'Sonia',
        'Libby',
        'Google UK English Female',
        'Andrew',
        'Aria',
        'Jenny',
        'Samantha',
        'Victoria',
        'Google US English'
    ],
    qualityKeywords: ['Natural', 'Neural', 'Enhanced', 'Premium']
};

const SUPPORTED_VOICE_FALLBACKS = {
    'en-GB-RyanNeural': ['Ryan', 'Daniel', 'Google UK English Male', 'George', 'Arthur', 'Google UK English'],
    'en-GB-SoniaNeural': ['Sonia', 'Libby', 'Google UK English Female', 'Google UK English'],
    'en-US-AndrewNeural': ['Andrew', 'Guy', 'Alex', 'Google US English'],
    'en-US-AriaNeural': ['Aria', 'Jenny', 'Samantha', 'Victoria', 'Google US English']
};

const VOICE_PROFILE_LABELS = {
    'en-GB-RyanNeural': 'RYAN (UK)',
    'en-GB-SoniaNeural': 'SONIA (UK)',
    'en-US-AndrewNeural': 'ANDREW (US)',
    'en-US-AriaNeural': 'ARIA (US)'
};

let selectedVoice = null;
let cachedSpeechVoiceKey = null;
let sessionTtsMode = null; // 'neural' | 'webspeech'
let audioUnlocked = false;
let unlockedAudioContext = null;
let pendingGreetingText = null;
let greetingSpoken = false;
let userSentMessageInSession = false;
const AUDIO_UNLOCK_EVENTS = ['pointerdown', 'touchstart', 'keydown'];

function normalizeVoiceLang(lang) {
    return String(lang || '').trim().replace(/_/g, '-').toLowerCase();
}

function getVoiceKey(voice) {
    if (!voice) return '';
    return `${voice.voiceURI || ''}::${voice.name || ''}::${normalizeVoiceLang(voice.lang)}`;
}

function isVoiceAvailable(voice, voices) {
    if (!voice || !Array.isArray(voices) || !voices.length) return false;
    const targetKey = getVoiceKey(voice);
    return voices.some(
        v =>
            v === voice ||
            (voice.voiceURI && v.voiceURI && v.voiceURI === voice.voiceURI) ||
            (targetKey && getVoiceKey(v) === targetKey)
    );
}

function pickQualityOrFirst(candidates) {
    if (!candidates || !candidates.length) return null;
    const sorted = [...candidates].sort((a, b) =>
        String(a.name || '').localeCompare(String(b.name || '')) ||
        String(a.voiceURI || '').localeCompare(String(b.voiceURI || ''))
    );
    const enhanced = sorted.find(v =>
        VOICE_CONFIG.qualityKeywords.some(kw =>
            (v.name || '').toLowerCase().includes(kw.toLowerCase())
        )
    );
    return enhanced || sorted[0];
}

function matchPreferredInPool(pool, names) {
    for (const name of names) {
        const needle = name.toLowerCase();
        const matches = pool.filter(v => (v.name || '').toLowerCase().includes(needle));
        if (matches.length) {
            return pickQualityOrFirst(matches);
        }
    }
    return null;
}

function selectPreferredWebSpeechVoice(voices) {
    if (!voices || !voices.length) return null;

    const englishVoices = voices.filter(v => {
        const normLang = normalizeVoiceLang(v.lang);
        return (
            normLang.startsWith('en') ||
            (!normLang &&
                VOICE_CONFIG.preferredVoices.some(name =>
                    (v.name || '').toLowerCase().includes(name.toLowerCase())
                ))
        );
    });
    const pool = englishVoices.length ? englishVoices : voices;

    const lockedId = VOICE_CONFIG.neuralVoice || 'en-GB-RyanNeural';
    const profilePriority = SUPPORTED_VOICE_FALLBACKS[lockedId] || SUPPORTED_VOICE_FALLBACKS['en-GB-RyanNeural'];
    const wantsUsLocale = lockedId.startsWith('en-US-');

    // 1. Deterministic match for the currently locked neural voice profile
    const profileMatch = matchPreferredInPool(pool, profilePriority);
    if (profileMatch) return profileMatch;

    // 2. Locale-matched deterministic fallback (prefer en-GB by default, or en-US if US voice is locked)
    const primaryLocale = wantsUsLocale ? 'en-us' : 'en-gb';
    const secondaryLocale = wantsUsLocale ? 'en-gb' : 'en-us';

    const primaryLocaleVoices = pool.filter(v => {
        const normLang = normalizeVoiceLang(v.lang);
        return normLang === primaryLocale || normLang.startsWith(`${primaryLocale}-`);
    });
    if (primaryLocaleVoices.length) {
        return pickQualityOrFirst(primaryLocaleVoices);
    }

    const secondaryLocaleVoices = pool.filter(v => {
        const normLang = normalizeVoiceLang(v.lang);
        return normLang === secondaryLocale || normLang.startsWith(`${secondaryLocale}-`);
    });
    if (secondaryLocaleVoices.length) {
        return pickQualityOrFirst(secondaryLocaleVoices);
    }

    // 3. Remaining named/natural English voices (sorted deterministically)
    const namedFallback = matchPreferredInPool(pool, VOICE_CONFIG.preferredVoices);
    if (namedFallback) return namedFallback;

    return pickQualityOrFirst(pool);
}

function loadVoices(forceReselect = false) {
    if (!('speechSynthesis' in window)) return null;
    const voices = window.speechSynthesis.getVoices();
    if (!voices || !voices.length) return selectedVoice;
    if (!forceReselect && selectedVoice && isVoiceAvailable(selectedVoice, voices)) {
        return selectedVoice;
    }
    selectedVoice = selectPreferredWebSpeechVoice(voices);
    cachedSpeechVoiceKey = getVoiceKey(selectedVoice);
    return selectedVoice;
}

function waitForVoices(timeoutMs = VOICE_CONFIG.voiceWaitTimeoutMs) {
    if (!('speechSynthesis' in window)) return Promise.resolve(null);
    const existing = loadVoices();
    if (existing) return Promise.resolve(existing);

    const cappedTimeout = Math.min(
        Math.max(0, Number(timeoutMs) || VOICE_CONFIG.voiceWaitTimeoutMs),
        300
    );

    return new Promise((resolve) => {
        let settled = false;
        let timer = null;
        const finish = () => {
            if (settled) return;
            settled = true;
            if (timer !== null) clearTimeout(timer);
            if (typeof window.speechSynthesis.removeEventListener === 'function') {
                window.speechSynthesis.removeEventListener('voiceschanged', onVoicesChanged);
            }
            resolve(loadVoices());
        };
        const onVoicesChanged = () => {
            if (window.speechSynthesis.getVoices().length > 0) {
                finish();
            }
        };
        if (typeof window.speechSynthesis.addEventListener === 'function') {
            window.speechSynthesis.addEventListener('voiceschanged', onVoicesChanged);
        }
        window.speechSynthesis.onvoiceschanged = onVoicesChanged;
        timer = setTimeout(finish, cappedTimeout);
    });
}

if ('speechSynthesis' in window) {
    loadVoices();
    if (typeof window.speechSynthesis.addEventListener === 'function') {
        window.speechSynthesis.addEventListener('voiceschanged', () => loadVoices(false));
    } else {
        window.speechSynthesis.onvoiceschanged = () => loadVoices(false);
    }
}

let currentState = 'IDLE';

let plasmaCanvas = null;
let plasmaCtx = null;
let plasmaAnimId = null;
let plasmaTime = 0;
let plasmaState = 'IDLE';

// Cached dimensions & offscreen radial buffers (never re-created inside rAF loop)
let orbCachedWidth = 220;
let orbCachedHeight = 220;
let orbCachedDpr = 1;
const ORB_SAMPLE_STEPS = 32;
const ORB_POINT_COUNT = ORB_SAMPLE_STEPS + 1;
const orbSpineX = new Float32Array(ORB_POINT_COUNT);
const orbSpineY = new Float32Array(ORB_POINT_COUNT);
const orbSpineW = new Float32Array(ORB_POINT_COUNT);
const orbUpperX = new Float32Array(ORB_POINT_COUNT);
const orbUpperY = new Float32Array(ORB_POINT_COUNT);
const orbLowerX = new Float32Array(ORB_POINT_COUNT);
const orbLowerY = new Float32Array(ORB_POINT_COUNT);

const orbOffscreenCache = {
    size: 0,
    dpr: 0,
    backdropCanvas: null,
    coreCanvas: null,
    haloCanvas: null,
    maskCanvas: null
};

function createCachedOffscreenCanvas(pixelSize, dpr, drawFn) {
    if (typeof document === 'undefined' || typeof document.createElement !== 'function') {
        return null;
    }
    const off = document.createElement('canvas');
    if (!off || typeof off.getContext !== 'function') return null;
    off.width = Math.max(1, Math.round(pixelSize * dpr));
    off.height = Math.max(1, Math.round(pixelSize * dpr));
    const ctx = off.getContext('2d');
    if (!ctx) return null;
    if (typeof ctx.setTransform === 'function') {
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    drawFn(ctx, pixelSize);
    return off;
}

function ensureOrbOffscreenBuffers(logicalSize, dpr) {
    const quantized = Math.max(44, Math.round(logicalSize));
    if (
        orbOffscreenCache.size === quantized &&
        orbOffscreenCache.dpr === dpr &&
        orbOffscreenCache.backdropCanvas &&
        orbOffscreenCache.coreCanvas &&
        orbOffscreenCache.haloCanvas &&
        orbOffscreenCache.maskCanvas
    ) {
        return orbOffscreenCache;
    }

    const half = quantized / 2;
    const sphereR = half * 0.88;

    const backdropCanvas = createCachedOffscreenCanvas(quantized, dpr, (ctx) => {
        const grad = ctx.createRadialGradient(half, half, 0, half, half, sphereR);
        grad.addColorStop(0, '#000000');
        grad.addColorStop(0.72, 'rgba(6, 6, 6, 0.96)');
        grad.addColorStop(1, 'rgba(28, 28, 28, 0.90)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(half, half, sphereR, 0, Math.PI * 2);
        ctx.fill();
    });

    const coreCanvas = createCachedOffscreenCanvas(quantized, dpr, (ctx) => {
        const coreR = sphereR * 0.44;
        const grad = ctx.createRadialGradient(half, half, 0, half, half, coreR);
        grad.addColorStop(0, '#000000');
        grad.addColorStop(0.40, '#000000');
        grad.addColorStop(0.75, 'rgba(0, 0, 0, 0.85)');
        grad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(half, half, coreR, 0, Math.PI * 2);
        ctx.fill();
    });

    const haloCanvas = createCachedOffscreenCanvas(quantized, dpr, (ctx) => {
        const haloR = sphereR * 1.15;
        const grad = ctx.createRadialGradient(half, half, sphereR * 0.94, half, half, haloR);
        grad.addColorStop(0, 'rgba(255, 255, 255, 0.12)');
        grad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(half, half, haloR, 0, Math.PI * 2);
        ctx.fill();
    });

    const maskCanvas = createCachedOffscreenCanvas(quantized, dpr, (ctx) => {
        const maxR = sphereR * 1.15;
        const grad = ctx.createRadialGradient(half, half, 0, half, half, maxR);
        grad.addColorStop(0, 'rgba(0, 0, 0, 1)');
        grad.addColorStop(0.78, 'rgba(0, 0, 0, 1)');
        grad.addColorStop(0.96, 'rgba(0, 0, 0, 0)');
        grad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(half, half, maxR, 0, Math.PI * 2);
        ctx.fill();
    });

    if (!backdropCanvas || !coreCanvas || !haloCanvas || !maskCanvas) {
        return null;
    }

    orbOffscreenCache.size = quantized;
    orbOffscreenCache.dpr = dpr;
    orbOffscreenCache.backdropCanvas = backdropCanvas;
    orbOffscreenCache.coreCanvas = coreCanvas;
    orbOffscreenCache.haloCanvas = haloCanvas;
    orbOffscreenCache.maskCanvas = maskCanvas;
    return orbOffscreenCache;
}

// Smooth dynamics state tracking
let currentOrbSpeed = 0.45;
let currentSwirlSpeed = 0.25;
let currentLuminance = 1.0;
let currentFoldAmp = 0.35;
let currentRippleAmp = 0.0;
let currentPulseAmp = 0.0;

// Real-time audio-reactive amplitude tracking (mic + neural TTS)
let micAudioStream = null;
let micAnalyserNode = null;
let micAnalyserSource = null;
let micFreqData = null;
let ttsAnalyserNode = null;
let ttsAnalyserSource = null;
let ttsFreqData = null;
let smoothedMicAmplitude = 0;
let smoothedTtsAmplitude = 0;

function isReducedMotionPreferred() {
    try {
        return (
            typeof window !== 'undefined' &&
            typeof window.matchMedia === 'function' &&
            window.matchMedia('(prefers-reduced-motion: reduce)').matches
        );
    } catch (_) {
        return false;
    }
}

function ensureAudioContext() {
    const AudioCtx =
        typeof window !== 'undefined' &&
        (window.AudioContext || window.webkitAudioContext);
    if (!AudioCtx) return null;
    try {
        if (!unlockedAudioContext) {
            unlockedAudioContext = new AudioCtx();
        }
        if (
            unlockedAudioContext.state === 'suspended' &&
            typeof unlockedAudioContext.resume === 'function'
        ) {
            unlockedAudioContext.resume().catch(() => {});
        }
        return unlockedAudioContext;
    } catch (_) {
        return null;
    }
}

function sampleAnalyserAmplitude(analyser, buffer) {
    if (!analyser || !buffer || typeof analyser.getByteFrequencyData !== 'function') {
        return 0;
    }
    try {
        analyser.getByteFrequencyData(buffer);
        let sumSq = 0;
        const len = buffer.length || 1;
        for (let i = 0; i < len; i += 1) {
            const norm = buffer[i] / 255;
            sumSq += norm * norm;
        }
        const rms = Math.sqrt(sumSq / len);
        return Math.min(1.0, rms * 2.4);
    } catch (_) {
        return 0;
    }
}

function detachTtsAudioAnalyser() {
    if (ttsAnalyserSource && typeof ttsAnalyserSource.disconnect === 'function') {
        try { ttsAnalyserSource.disconnect(); } catch (_) {}
    }
    if (ttsAnalyserNode && typeof ttsAnalyserNode.disconnect === 'function') {
        try { ttsAnalyserNode.disconnect(); } catch (_) {}
    }
    ttsAnalyserSource = null;
    ttsAnalyserNode = null;
    ttsFreqData = null;
    smoothedTtsAmplitude = 0;
}

function attachTtsAudioAnalyser(audioEl) {
    detachTtsAudioAnalyser();
    if (!audioEl) return false;
    const ctx = ensureAudioContext();
    if (
        !ctx ||
        typeof ctx.createMediaElementSource !== 'function' ||
        typeof ctx.createAnalyser !== 'function'
    ) {
        return false;
    }
    try {
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 128;
        analyser.smoothingTimeConstant = 0.72;
        const source = ctx.createMediaElementSource(audioEl);
        source.connect(analyser);
        analyser.connect(ctx.destination);
        ttsAnalyserSource = source;
        ttsAnalyserNode = analyser;
        ttsFreqData = new Uint8Array(analyser.frequencyBinCount || 64);
        return true;
    } catch (_) {
        detachTtsAudioAnalyser();
        return false;
    }
}

function stopMicAmplitudeMonitor() {
    if (micAnalyserSource && typeof micAnalyserSource.disconnect === 'function') {
        try { micAnalyserSource.disconnect(); } catch (_) {}
    }
    if (micAnalyserNode && typeof micAnalyserNode.disconnect === 'function') {
        try { micAnalyserNode.disconnect(); } catch (_) {}
    }
    if (micAudioStream && typeof micAudioStream.getTracks === 'function') {
        try {
            micAudioStream.getTracks().forEach((track) => {
                if (track && typeof track.stop === 'function') track.stop();
            });
        } catch (_) {}
    }
    micAudioStream = null;
    micAnalyserNode = null;
    micAnalyserSource = null;
    micFreqData = null;
    smoothedMicAmplitude = 0;
}

function startMicAmplitudeMonitor() {
    if (
        typeof navigator === 'undefined' ||
        !navigator.mediaDevices ||
        typeof navigator.mediaDevices.getUserMedia !== 'function'
    ) {
        return;
    }
    const ctx = ensureAudioContext();
    if (
        !ctx ||
        typeof ctx.createMediaStreamSource !== 'function' ||
        typeof ctx.createAnalyser !== 'function'
    ) {
        return;
    }
    stopMicAmplitudeMonitor();
    try {
        navigator.mediaDevices
            .getUserMedia({ audio: true })
            .then((stream) => {
                if (!isRecording || isSystemHalted) {
                    if (stream && typeof stream.getTracks === 'function') {
                        stream.getTracks().forEach((t) => t && t.stop && t.stop());
                    }
                    return;
                }
                try {
                    const activeCtx = ensureAudioContext();
                    if (!activeCtx) {
                        stream.getTracks().forEach((t) => t && t.stop && t.stop());
                        return;
                    }
                    const analyser = activeCtx.createAnalyser();
                    analyser.fftSize = 128;
                    analyser.smoothingTimeConstant = 0.7;
                    const source = activeCtx.createMediaStreamSource(stream);
                    source.connect(analyser);
                    micAudioStream = stream;
                    micAnalyserNode = analyser;
                    micAnalyserSource = source;
                    micFreqData = new Uint8Array(analyser.frequencyBinCount || 64);
                } catch (_) {
                    if (stream && typeof stream.getTracks === 'function') {
                        stream.getTracks().forEach((t) => t && t.stop && t.stop());
                    }
                }
            })
            .catch(() => {
                // Gracefully fall back to synthetic LISTENING ripple when mic is exclusive (e.g. mobile SpeechRecognition)
                stopMicAmplitudeMonitor();
            });
    } catch (_) {
        stopMicAmplitudeMonitor();
    }
}

function updatePlasmaOrbState(state) {
    plasmaState = state;
}

function resizePlasmaCanvas() {
    if (!plasmaCanvas) return;
    const rect = plasmaCanvas.getBoundingClientRect ? plasmaCanvas.getBoundingClientRect() : null;
    const dpr = Math.min((typeof window !== 'undefined' && window.devicePixelRatio) || 1, 2);
    let w = (rect && rect.width > 0 ? rect.width : orbCachedWidth) || 220;
    let h = (rect && rect.height > 0 ? rect.height : orbCachedHeight) || 220;
    if (typeof isOrbDockedLeft !== 'undefined' && isOrbDockedLeft) {
        w = 44;
        h = 44;
    } else if (!rect || rect.width <= 0) {
        w = 220;
        h = 220;
    }
    orbCachedWidth = w;
    orbCachedHeight = h;
    orbCachedDpr = dpr;

    const targetW = Math.round(w * dpr);
    const targetH = Math.round(h * dpr);
    if (plasmaCanvas.width !== targetW || plasmaCanvas.height !== targetH) {
        plasmaCanvas.width = targetW;
        plasmaCanvas.height = targetH;
        if (plasmaCtx && plasmaCtx.setTransform) {
            plasmaCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
        }
    } else if (plasmaCtx && plasmaCtx.setTransform) {
        plasmaCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    ensureOrbOffscreenBuffers(Math.min(w, h), dpr);
}

function initPlasmaOrb() {
    plasmaCanvas = document.getElementById('plasma-orb-canvas');
    if (!plasmaCanvas || typeof plasmaCanvas.getContext !== 'function') {
        return;
    }

    plasmaCtx = plasmaCanvas.getContext('2d');
    if (!plasmaCtx) return;

    resizePlasmaCanvas();
    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('resize', resizePlasmaCanvas);
    }

    let lastTimestamp = 0;

    function renderPlasma(timestamp) {
        if (!lastTimestamp) lastTimestamp = timestamp;
        const dt = Math.min((timestamp - lastTimestamp) / 1000, 0.1);
        lastTimestamp = timestamp;

        if (typeof document !== 'undefined' && document.hidden) {
            lastTimestamp = 0;
            if (typeof requestAnimationFrame === 'function') {
                plasmaAnimId = requestAnimationFrame(renderPlasma);
            }
            return;
        }

        const width = orbCachedWidth || 220;
        const height = orbCachedHeight || 220;
        const reducedMotion = isReducedMotionPreferred();

        // Sample live audio amplitude when active; fall back cleanly otherwise
        if (plasmaState === 'LISTENING' && micAnalyserNode && micFreqData) {
            const rawMic = sampleAnalyserAmplitude(micAnalyserNode, micFreqData);
            smoothedMicAmplitude += (rawMic - smoothedMicAmplitude) * Math.min(1.0, dt * 16.0);
        } else {
            smoothedMicAmplitude *= Math.max(0, 1.0 - dt * 10.0);
        }

        if (plasmaState === 'SPEAKING' && ttsAnalyserNode && ttsFreqData) {
            const rawTts = sampleAnalyserAmplitude(ttsAnalyserNode, ttsFreqData);
            smoothedTtsAmplitude += (rawTts - smoothedTtsAmplitude) * Math.min(1.0, dt * 18.0);
        } else {
            smoothedTtsAmplitude *= Math.max(0, 1.0 - dt * 10.0);
        }

        // Target dynamics across all 6 orb states
        let targetSpeed = 0.45;
        let targetSwirl = 0.25;
        let targetLuminance = 1.0;
        let targetFoldAmp = 0.32;
        let targetRipple = 0.0;
        let targetPulse = 0.0;

        if (plasmaState === 'HALTED' || plasmaState === 'INTERRUPTED') {
            targetSpeed = 0.0;
            targetSwirl = 0.0;
            targetLuminance = 0.25;
            targetFoldAmp = 0.20;
        } else if (plasmaState === 'ERROR') {
            targetSpeed = 0.18;
            targetSwirl = 0.08;
            targetLuminance = 0.72;
            targetFoldAmp = 0.24;
            targetRipple = 4.2;
            targetPulse = Math.sin(plasmaTime * 10.0) * 0.03;
        } else if (plasmaState === 'LISTENING') {
            const micAmp = micAnalyserNode ? smoothedMicAmplitude : 0.32;
            targetSpeed = 0.95 + micAmp * 0.45;
            targetSwirl = 0.45;
            targetLuminance = 1.28 + micAmp * 0.45;
            targetFoldAmp = 0.38 + micAmp * 0.14;
            targetRipple = 2.0 + micAmp * 5.2;
            targetPulse = micAmp * 0.09;
        } else if (plasmaState === 'THINKING') {
            targetSpeed = 2.2;
            targetSwirl = 2.6;
            targetLuminance = 1.45;
            targetFoldAmp = 0.48;
        } else if (plasmaState === 'PROCESSING') {
            // High-energy execution vortex
            targetSpeed = 3.1;
            targetSwirl = 3.8;
            targetLuminance = 1.60;
            targetFoldAmp = 0.56;
            targetRipple = 1.4;
        } else if (plasmaState === 'SPEAKING') {
            const ttsAmp = ttsAnalyserNode
                ? smoothedTtsAmplitude
                : 0.5 + 0.5 * Math.sin(plasmaTime * 6.0);
            targetSpeed = 0.98 + ttsAmp * 0.35;
            targetSwirl = 0.42;
            targetLuminance = 1.25 + ttsAmp * 0.52;
            targetFoldAmp = 0.36 + ttsAmp * 0.15;
            targetPulse = (ttsAmp - 0.35) * 0.18;
        } else {
            // IDLE: slow liquid drift
            targetSpeed = 0.45;
            targetSwirl = 0.25;
            targetLuminance = 1.0;
            targetFoldAmp = 0.32;
            targetPulse = Math.sin(plasmaTime * 1.5) * 0.04;
        }

        if (reducedMotion) {
            targetSpeed = 0.0;
            targetSwirl = 0.0;
            targetRipple = 0.0;
            targetPulse = 0.0;
            currentOrbSpeed = 0.0;
            currentSwirlSpeed = 0.0;
            currentRippleAmp = 0.0;
            currentPulseAmp = 0.0;
            currentLuminance = targetLuminance;
            currentFoldAmp = targetFoldAmp;
        } else {
            // Smooth parameter interpolation (lerp)
            const lerpFactor = Math.min(1.0, dt * 5.0);
            currentOrbSpeed += (targetSpeed - currentOrbSpeed) * lerpFactor;
            currentSwirlSpeed += (targetSwirl - currentSwirlSpeed) * lerpFactor;
            currentLuminance += (targetLuminance - currentLuminance) * lerpFactor;
            currentFoldAmp += (targetFoldAmp - currentFoldAmp) * lerpFactor;
            currentRippleAmp += (targetRipple - currentRippleAmp) * lerpFactor;
            currentPulseAmp += (targetPulse - currentPulseAmp) * lerpFactor;
        }

        if (!reducedMotion && currentOrbSpeed > 0.001) {
            plasmaTime += dt * currentOrbSpeed;
        }

        plasmaCtx.clearRect(0, 0, width, height);

        const cx = width / 2;
        const cy = height / 2;
        const baseRadius = Math.min(width, height) * (0.42 + currentPulseAmp);
        if (baseRadius <= 3) {
            if (typeof requestAnimationFrame === 'function') {
                plasmaAnimId = requestAnimationFrame(renderPlasma);
            }
            return;
        }

        const cachedBuffers = orbOffscreenCache.backdropCanvas
            ? orbOffscreenCache
            : ensureOrbOffscreenBuffers(Math.min(width, height), orbCachedDpr);

        // Compute draw box scaled smoothly from canonical sphereR (0.44 * size) to live baseRadius
        const drawScale = baseRadius / 0.44;
        const drawX = cx - drawScale * 0.5;
        const drawY = cy - drawScale * 0.5;

        // 1. Clean spherical clipping edge
        plasmaCtx.save();
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
        plasmaCtx.clip();

        // 2. Translucent deep sphere backdrop (strict monochrome #000000)
        plasmaCtx.fillStyle = '#000000';
        plasmaCtx.fillRect(0, 0, width, height);

        if (cachedBuffers && cachedBuffers.backdropCanvas) {
            plasmaCtx.drawImage(cachedBuffers.backdropCanvas, drawX, drawY, drawScale, drawScale);
        }

        // 3. Volumetric folded liquid-silk wave ribbons (globalCompositeOperation = 'lighter')
        plasmaCtx.globalCompositeOperation = 'lighter';

        const ribbonCount = 7;
        const fillAlpha = Math.min(0.14, 0.045 * currentLuminance);
        const striationAlpha = 0.11 * currentLuminance;
        const crestAlpha = Math.min(0.75, 0.65 * currentLuminance);
        const fillStyleStr = `rgba(255, 255, 255, ${fillAlpha.toFixed(3)})`;
        const striationStyleStr = `rgba(255, 255, 255, ${striationAlpha.toFixed(3)})`;
        const crestStyleStr = `rgba(255, 255, 255, ${crestAlpha.toFixed(3)})`;

        for (let b = 0; b < ribbonCount; b++) {
            const ribbonProg = b / ribbonCount;
            const rotBase = ribbonProg * Math.PI * 2 + (plasmaTime * currentSwirlSpeed * 0.4);

            for (let s = 0; s < ORB_POINT_COUNT; s++) {
                const u = (s / ORB_SAMPLE_STEPS) * 2 - 1; // -1 to +1
                const ang = u * Math.PI * 0.88 + rotBase;

                // Harmonics simulating folded silk folds
                const harm1 = Math.sin(u * 2.5 + plasmaTime * 1.6 + b * 1.2) * (currentFoldAmp * baseRadius * 0.55);
                const harm2 = Math.cos(u * 3.4 - plasmaTime * 1.1 + b * 0.8) * (baseRadius * 0.15);
                const rip = currentRippleAmp > 0.05 ? Math.sin(u * 14.0 + plasmaTime * 8.0) * currentRippleAmp : 0;

                const r = (0.32 + 0.54 * Math.cos(u * Math.PI * 0.48)) * baseRadius + harm1 + harm2 + rip;
                orbSpineX[s] = cx + Math.cos(ang) * r;
                orbSpineY[s] = cy + Math.sin(ang) * r;

                // Envelope width: tapered at ends, swollen in belly
                const env = (1 - u * u);
                orbSpineW[s] = Math.max(2, env * baseRadius * 0.20 * (0.75 + 0.25 * Math.sin(u * 3.0 + plasmaTime + b)));
            }

            for (let i = 0; i < ORB_POINT_COUNT; i++) {
                const prevIdx = i > 0 ? i - 1 : 0;
                const nextIdx = i < ORB_POINT_COUNT - 1 ? i + 1 : ORB_POINT_COUNT - 1;
                const dx = orbSpineX[nextIdx] - orbSpineX[prevIdx];
                const dy = orbSpineY[nextIdx] - orbSpineY[prevIdx];
                const len = Math.hypot(dx, dy) || 1;
                const nx = -dy / len;
                const ny = dx / len;
                const halfW = orbSpineW[i] * 0.5;

                orbUpperX[i] = orbSpineX[i] + nx * halfW;
                orbUpperY[i] = orbSpineY[i] + ny * halfW;
                orbLowerX[i] = orbSpineX[i] - nx * halfW;
                orbLowerY[i] = orbSpineY[i] - ny * halfW;
            }

            // Draw filled sweeping ribbon volume
            plasmaCtx.beginPath();
            plasmaCtx.moveTo(orbUpperX[0], orbUpperY[0]);
            for (let i = 1; i < ORB_POINT_COUNT; i++) {
                plasmaCtx.lineTo(orbUpperX[i], orbUpperY[i]);
            }
            for (let i = ORB_POINT_COUNT - 1; i >= 0; i--) {
                plasmaCtx.lineTo(orbLowerX[i], orbLowerY[i]);
            }
            plasmaCtx.closePath();
            plasmaCtx.fillStyle = fillStyleStr;
            plasmaCtx.fill();

            // Fine mesh-ribbon striations (center spine + offset silk threads)
            plasmaCtx.strokeStyle = striationStyleStr;
            plasmaCtx.lineWidth = 0.85;
            for (const frac of [0.15, 0.5, 0.85]) {
                plasmaCtx.beginPath();
                for (let i = 0; i < ORB_POINT_COUNT; i++) {
                    const sx = orbLowerX[i] + (orbUpperX[i] - orbLowerX[i]) * frac;
                    const sy = orbLowerY[i] + (orbUpperY[i] - orbLowerY[i]) * frac;
                    if (i === 0) plasmaCtx.moveTo(sx, sy);
                    else plasmaCtx.lineTo(sx, sy);
                }
                plasmaCtx.stroke();
            }

            // Bright specular fold crest highlights
            plasmaCtx.beginPath();
            for (let i = 0; i < ORB_POINT_COUNT; i++) {
                if (i === 0) plasmaCtx.moveTo(orbUpperX[i], orbUpperY[i]);
                else plasmaCtx.lineTo(orbUpperX[i], orbUpperY[i]);
            }
            plasmaCtx.strokeStyle = crestStyleStr;
            plasmaCtx.lineWidth = 1.25;
            plasmaCtx.stroke();
        }

        // 4. Deep hollow black core (#000000) via cached offscreen buffer
        plasmaCtx.globalCompositeOperation = 'source-over';
        if (cachedBuffers && cachedBuffers.coreCanvas) {
            plasmaCtx.drawImage(cachedBuffers.coreCanvas, drawX, drawY, drawScale, drawScale);
        }

        // 5. Restore clipping & Draw subtle outer spherical edge + specular rim highlight
        plasmaCtx.restore();

        // Spherical edge rim
        plasmaCtx.strokeStyle =
            plasmaState === 'ERROR'
                ? 'rgba(255, 255, 255, 0.48)'
                : plasmaState === 'LISTENING' && micAnalyserNode
                ? `rgba(255, 255, 255, ${(0.28 + smoothedMicAmplitude * 0.42).toFixed(3)})`
                : 'rgba(255, 255, 255, 0.24)';
        plasmaCtx.lineWidth = plasmaState === 'LISTENING' && micAnalyserNode ? 1.0 + smoothedMicAmplitude * 1.4 : 1.0;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
        plasmaCtx.stroke();

        if (plasmaState === 'ERROR') {
            plasmaCtx.strokeStyle = 'rgba(255, 255, 255, 0.22)';
            plasmaCtx.lineWidth = 1.0;
            plasmaCtx.beginPath();
            plasmaCtx.arc(cx, cy, baseRadius * 1.08, 0, Math.PI * 2);
            plasmaCtx.stroke();
        }

        // Bright specular rim highlight on top-left quadrant
        plasmaCtx.strokeStyle = 'rgba(255, 255, 255, 0.65)';
        plasmaCtx.lineWidth = 1.5;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, -Math.PI * 0.88, -Math.PI * 0.32);
        plasmaCtx.stroke();

        // Delicate outer luminous halo via cached offscreen buffer
        if (cachedBuffers && cachedBuffers.haloCanvas) {
            plasmaCtx.save();
            plasmaCtx.globalAlpha = Math.min(1.0, (0.07 * currentLuminance) / 0.12);
            plasmaCtx.drawImage(cachedBuffers.haloCanvas, drawX, drawY, drawScale, drawScale);
            plasmaCtx.restore();
        }

        // 6. Smooth radial alpha falloff via cached offscreen mask
        if (cachedBuffers && cachedBuffers.maskCanvas) {
            plasmaCtx.globalCompositeOperation = 'destination-in';
            plasmaCtx.drawImage(cachedBuffers.maskCanvas, drawX, drawY, drawScale, drawScale);
            plasmaCtx.globalCompositeOperation = 'source-over';
        }

        if (typeof requestAnimationFrame === 'function') {
            plasmaAnimId = requestAnimationFrame(renderPlasma);
        }
    }

    if (typeof requestAnimationFrame === 'function') {
        plasmaAnimId = requestAnimationFrame(renderPlasma);
    }
}

function setStatus(state) {
    currentState = state;
    if (statusSpan) {
        statusSpan.textContent = state;
    }
    if (typeof document !== 'undefined' && typeof document.querySelectorAll === 'function') {
        const allStatuses = document.querySelectorAll('#agent-status, .agent-status');
        allStatuses.forEach(el => {
            el.textContent = state;
        });
    }
    if (typeof document !== 'undefined' && document.body && typeof document.body.setAttribute === 'function') {
        document.body.setAttribute('data-state', state);
    }

    if (sendBtn && typeof sendBtn.setAttribute === 'function') {
        if (state === 'SPEAKING') {
            sendBtn.setAttribute('aria-label', 'Stop speaking');
        } else {
            sendBtn.setAttribute('aria-label', 'Send message');
        }
    }

    updatePlasmaOrbState(state);
}

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let recognition = null;
let isRecording = false;

if (!SpeechRecognition) {
    if (micBtn && micBtn.style) {
        micBtn.style.display = 'none'; // Hide mic if not supported
    }
    console.warn("Web Speech API not supported in this browser.");
}

function startListening() {
    if (!SpeechRecognition || isSystemHalted) return;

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
        startMicAmplitudeMonitor();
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
    stopMicAmplitudeMonitor();
    userInput.placeholder = "Message P.I.X.I.E...";
}

micBtn.addEventListener('click', () => {
    if (isSystemHalted) return;
    // Barge-in interruption: stop active audio & queued items, transition via INTERRUPTED -> LISTENING
    if (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0) {
        interruptSpeech({ nextState: 'INTERRUPTED', resumeIdleMs: 0 });
    }

    if (isRecording) {
        // If user manually clicks mic while recording, stop it
        if (recognition) {
            try { recognition.stop(); } catch(e) {}
        }
    } else {
        prepareAssistantTurn('LISTENING');
        startListening();
    }
});

const newMessagePill = document.getElementById('new-message-pill');

function isCoarsePointerDevice() {
    try {
        return (
            typeof window !== 'undefined' &&
            typeof window.matchMedia === 'function' &&
            window.matchMedia('(pointer: coarse)').matches
        );
    } catch (_) {
        return false;
    }
}

function focusComposerIfDesktop() {
    if (!isCoarsePointerDevice() && userInput && typeof userInput.focus === 'function') {
        userInput.focus();
    }
}

function isChatNearBottom(threshold = 120) {
    if (!chatBox) return true;
    const scrollHeight = Number(chatBox.scrollHeight) || 0;
    const scrollTop = Number(chatBox.scrollTop) || 0;
    const clientHeight = Number(chatBox.clientHeight) || 0;
    return scrollHeight - scrollTop - clientHeight < threshold;
}

function setNewMessagePillVisible(visible) {
    if (!newMessagePill || !newMessagePill.classList) return;
    newMessagePill.classList.toggle('hidden', !visible);
}

function scrollChatToBottom(force = false) {
    if (!chatBox) return;
    if (!force && !isChatNearBottom()) {
        setNewMessagePillVisible(true);
        return;
    }
    setNewMessagePillVisible(false);
    chatBox.scrollTop = chatBox.scrollHeight;
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
            if (chatBox && (force || isChatNearBottom())) {
                chatBox.scrollTop = chatBox.scrollHeight;
                setNewMessagePillVisible(false);
            }
        });
    }
}

if (chatBox && typeof chatBox.addEventListener === 'function') {
    chatBox.addEventListener('scroll', () => {
        if (isChatNearBottom()) {
            setNewMessagePillVisible(false);
        }
    });
}

if (newMessagePill && typeof newMessagePill.addEventListener === 'function') {
    newMessagePill.addEventListener('click', () => {
        scrollChatToBottom(true);
    });
}

function parseRawToolPayload(text) {
    if (typeof text !== 'string') return null;
    const trimmed = text.trim();
    if (!trimmed.startsWith('{') || !trimmed.endsWith('}')) return null;
    try {
        const parsed = JSON.parse(trimmed);
        if (
            parsed &&
            typeof parsed === 'object' &&
            !Array.isArray(parsed) &&
            ('status' in parsed ||
                'tool_result' in parsed ||
                'tool_output' in parsed ||
                'error' in parsed)
        ) {
            return parsed;
        }
    } catch (_) {
        return null;
    }
    return null;
}

function stripReasoningBlocks(text) {
    if (typeof text !== 'string') return '';
    return text
        .replace(/<thought\b[^>]*>[\s\S]*?<\/thought>/gi, '')
        .replace(/<thought\b[^>]*>[\s\S]*$/gi, '')
        .replace(/<\|channel>thought\b[\s\S]*?<channel\|>/gi, '')
        .replace(/<\|channel>thought\b[\s\S]*$/gi, '')
        .replace(/<\/thought>|<channel\|>/gi, '')
        .trim();
}

function sanitizeAssistantText(text) {
    if (typeof text !== 'string') return '';
    const hasReasoning =
        /<thought\b/i.test(text) ||
        /<\|channel>thought\b/i.test(text) ||
        /<\/thought>|<channel\|>/i.test(text);
    const baseText = hasReasoning ? stripReasoningBlocks(text) : text;
    const trimmed = baseText.trim();
    if (!trimmed) return '';
    if (trimmed.startsWith('[PENDING_') && trimmed.endsWith(']')) {
        return '';
    }
    const parsedTool = parseRawToolPayload(trimmed);
    if (parsedTool) {
        const errCode = String(parsedTool.error || '').toLowerCase();
        const msg = String(parsedTool.message || '').trim();
        const combined = `${errCode} ${msg}`.toLowerCase();
        if (
            errCode === 'gmail_reauth_required' ||
            combined.includes('invalid_grant') ||
            combined.includes('token has been expired or revoked')
        ) {
            return 'Gmail access expired or was revoked. Please run scripts/refresh_gmail_token.py and update GMAIL_TOKEN_JSON.';
        }
        if (msg && !msg.startsWith('{')) {
            return msg;
        }
        if (parsedTool.status === 'error' || 'error' in parsedTool) {
            return 'I ran into an issue completing that action. Please try again.';
        }
        return '';
    }
    return baseText;
}

function formatAttachmentBytes(sizeBytes) {
    const bytes = Number(sizeBytes) || 0;
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function buildTransferUrl(attachment, inline = false) {
    const rawUrl = String((attachment && attachment.download_url) || '');
    const fullBase = /^https?:\/\//i.test(rawUrl)
        ? rawUrl
        : `${API_BASE}${rawUrl.startsWith('/') ? '' : '/'}${rawUrl}`;
    const params = [];
    if (inline) params.push('inline=1');
    if (attachment && attachment.token) {
        params.push(`token=${encodeURIComponent(attachment.token)}`);
    }
    if (!params.length) return fullBase;
    const sep = fullBase.includes('?') ? '&' : '?';
    return `${fullBase}${sep}${params.join('&')}`;
}

async function triggerAttachmentDownload(attachment, btnEl = null) {
    if (!attachment || !attachment.download_url) return;
    const filename = attachment.filename || 'download';
    const rawUrl = String(attachment.download_url);
    const fullUrl = /^https?:\/\//i.test(rawUrl)
        ? rawUrl
        : `${API_BASE}${rawUrl.startsWith('/') ? '' : '/'}${rawUrl}`;
    const originalLabel = btnEl ? btnEl.textContent : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = 'Downloading...';
    }
    try {
        const res = await apiFetch(fullUrl, { timeoutMs: CHAT_REQUEST_TIMEOUT_MS }, false);
        if (!res.ok) throw new Error(`Download failed (${res.status})`);
        const blob = await res.blob();
        const blobUrl = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = blobUrl;
        anchor.download = filename;
        if (typeof anchor.style === 'object') {
            anchor.style.display = 'none';
        }
        if (document.body && typeof document.body.appendChild === 'function') {
            document.body.appendChild(anchor);
        }
        if (typeof anchor.click === 'function') {
            anchor.click();
        }
        setTimeout(() => {
            if (typeof anchor.remove === 'function') anchor.remove();
            URL.revokeObjectURL(blobUrl);
        }, 1500);
    } catch (_) {
        const fallbackAnchor = document.createElement('a');
        fallbackAnchor.href = buildTransferUrl(attachment, false);
        fallbackAnchor.download = filename;
        fallbackAnchor.target = '_blank';
        if (typeof fallbackAnchor.click === 'function') {
            fallbackAnchor.click();
        }
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.textContent = originalLabel || 'Download / Save to Phone';
        }
    }
}

function buildAttachmentsContainer(attachments) {
    if (!Array.isArray(attachments) || attachments.length === 0) return null;
    const listEl = document.createElement('div');
    listEl.classList.add('attachment-list');

    attachments.forEach(att => {
        if (!att || !att.download_url) return;
        const mime = String(att.mime_type || '').toLowerCase();
        const isImage = mime.startsWith('image/');

        const card = document.createElement('div');
        card.classList.add('attachment-card');

        if (isImage) {
            const frame = document.createElement('div');
            frame.classList.add('attachment-preview-frame');
            const img = document.createElement('img');
            img.classList.add('attachment-preview-img');
            img.alt = att.filename || 'Image attachment';
            img.loading = 'lazy';
            img.src = buildTransferUrl(att, true);
            apiFetch(buildTransferUrl(att, true), {}, false)
                .then(r => (r.ok ? r.blob() : null))
                .then(blob => {
                    if (blob && blob.size > 0) {
                        img.src = URL.createObjectURL(blob);
                    }
                })
                .catch(() => {});
            frame.appendChild(img);
            card.appendChild(frame);
        }

        const metaRow = document.createElement('div');
        metaRow.classList.add('attachment-meta-row');

        const infoDiv = document.createElement('div');
        infoDiv.classList.add('attachment-file-info');

        const nameEl = document.createElement('span');
        nameEl.classList.add('attachment-filename');
        nameEl.textContent = att.filename || 'file';

        const sizeEl = document.createElement('span');
        sizeEl.classList.add('attachment-filesize');
        sizeEl.textContent = formatAttachmentBytes(att.size_bytes);

        infoDiv.appendChild(nameEl);
        infoDiv.appendChild(sizeEl);

        const dlBtn = document.createElement('button');
        dlBtn.type = 'button';
        dlBtn.classList.add('action-btn', 'attachment-download-btn');
        dlBtn.textContent = isImage ? 'Download / Save to Phone' : 'Download';
        dlBtn.addEventListener('click', () => {
            triggerAttachmentDownload(att, dlBtn);
        });

        metaRow.appendChild(infoDiv);
        metaRow.appendChild(dlBtn);
        card.appendChild(metaRow);
        listEl.appendChild(card);
    });

    return listEl.children.length > 0 ? listEl : null;
}

let activeAssistantTurn = null;
let heroHideTimer = null;

function removeFromParent(element) {
    if (!element || !element.parentNode) return;
    if (typeof element.parentNode.removeChild === 'function') {
        element.parentNode.removeChild(element);
    } else if (typeof element.remove === 'function') {
        element.remove();
    }
}

function reparentWithFlip(element, target) {
    if (!element || !target || typeof target.appendChild !== 'function') return;
    const firstRect =
        typeof element.getBoundingClientRect === 'function' ? element.getBoundingClientRect() : null;
    removeFromParent(element);
    target.appendChild(element);
    const lastRect =
        typeof element.getBoundingClientRect === 'function' ? element.getBoundingClientRect() : null;

    if (!element.style || !firstRect || !lastRect || !lastRect.width || !lastRect.height) return;
    const dx = firstRect.left - lastRect.left;
    const dy = firstRect.top - lastRect.top;
    const sx = firstRect.width / lastRect.width;
    const sy = firstRect.height / lastRect.height;
    if (![dx, dy, sx, sy].every(Number.isFinite)) return;

    element.style.transform = `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`;
    const settle = () => {
        if (element.style) element.style.transform = '';
    };
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(settle);
    } else {
        setTimeout(settle, 0);
    }
}

function addAssistantEmblem(turn) {
    if (!turn || turn._assistantOrbEmblem) return;
    const header = turn._assistantHeader || turn.querySelector?.('.assistant-orb-header');
    const emblem = document.createElement('div');
    emblem.classList.add('assistant-orb-emblem');
    emblem.setAttribute('aria-hidden', 'true');
    if (header) {
        if (typeof header.prepend === 'function') {
            header.prepend(emblem);
        } else if (header.firstChild) {
            header.insertBefore(emblem, header.firstChild);
        } else {
            header.appendChild(emblem);
        }
    } else {
        turn.appendChild(emblem);
    }
    turn._assistantOrbEmblem = emblem;
}

function createAssistantTurn(text = '', options = {}) {
    const attachments = Array.isArray(options.attachments) ? options.attachments : [];
    const turn = document.createElement('div');
    turn.classList.add('message', 'system-msg', 'assistant-turn');

    // Keep message-content first in DOM for compatibility with existing history and attachment readers.
    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content', 'assistant-message-body');
    contentDiv.textContent = text || (attachments.length ? 'File ready for download.' : '');
    turn.appendChild(contentDiv);
    turn._assistantContent = contentDiv;

    if (attachments.length) {
        const attachmentEl = buildAttachmentsContainer(attachments);
        if (attachmentEl) contentDiv.appendChild(attachmentEl);
    }

    // Top row container: .assistant-orb-header (contains orb column and status pill)
    const headerRow = document.createElement('div');
    headerRow.classList.add('assistant-orb-header');
    turn.appendChild(headerRow);
    turn._assistantHeader = headerRow;

    if (options.active) {
        turn.classList.add('active-assistant-turn');
        turn.setAttribute('data-live-orb', 'true');

        const orbColumn = document.createElement('div');
        orbColumn.classList.add('assistant-orb-column');
        orbColumn.setAttribute('aria-hidden', 'true');
        headerRow.appendChild(orbColumn);
        turn._assistantOrbColumn = orbColumn;

        const responseSlot = document.createElement('div');
        responseSlot.classList.add('assistant-response-slot');
        headerRow.appendChild(responseSlot);
        turn._assistantStatusSlot = responseSlot;
    } else {
        addAssistantEmblem(turn);
    }

    return turn;
}

function getAssistantContent(turn) {
    if (!turn) return null;
    if (turn._assistantContent) return turn._assistantContent;
    if (typeof turn.querySelector === 'function') return turn.querySelector('.message-content');
    return turn.firstElementChild || null;
}

function demoteAssistantTurn(turn) {
    if (!turn) return;
    turn.classList.remove('active-assistant-turn');
    turn.removeAttribute && turn.removeAttribute('data-live-orb');
    removeFromParent(turn._assistantOrbColumn);
    removeFromParent(turn._assistantStatusSlot);
    turn._assistantOrbColumn = null;
    turn._assistantStatusSlot = null;
    addAssistantEmblem(turn);
}

let isOrbDockedLeft = false;

function ensureActiveTurnSlots(turn) {
    if (!turn) return;
    if (turn.classList) turn.classList.add('active-assistant-turn');
    if (typeof turn.setAttribute === 'function') turn.setAttribute('data-live-orb', 'true');
    if (turn._assistantOrbEmblem) {
        removeFromParent(turn._assistantOrbEmblem);
        turn._assistantOrbEmblem = null;
    }
    let headerRow = turn._assistantHeader || (typeof turn.querySelector === 'function' ? turn.querySelector('.assistant-orb-header') : null);
    if (!headerRow) {
        headerRow = document.createElement('div');
        headerRow.classList.add('assistant-orb-header');
        turn.appendChild(headerRow);
        turn._assistantHeader = headerRow;
    }
    if (!turn._assistantOrbColumn || !turn._assistantOrbColumn.parentNode) {
        const orbColumn = document.createElement('div');
        orbColumn.classList.add('assistant-orb-column');
        orbColumn.setAttribute('aria-hidden', 'true');
        headerRow.appendChild(orbColumn);
        turn._assistantOrbColumn = orbColumn;
    }
    if (!turn._assistantStatusSlot || !turn._assistantStatusSlot.parentNode) {
        const responseSlot = document.createElement('div');
        responseSlot.classList.add('assistant-response-slot');
        headerRow.appendChild(responseSlot);
        turn._assistantStatusSlot = responseSlot;
    }
}

function moveLiveOrbToAssistantTurn(turn) {
    if (!turn) return;
    ensureActiveTurnSlots(turn);
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    const priorTurn = activeAssistantTurn;
    const wasDocked = isOrbDockedLeft;

    if (orb && orb.classList) {
        // Strip intro-anim once docked so subsequent turn transfers never replay opacity:0 intro
        orb.classList.remove('intro-anim');
    }

    const orbNeedsMove = Boolean(orb && turn._assistantOrbColumn && orb.parentNode !== turn._assistantOrbColumn);
    const pillNeedsMove = Boolean(statusPill && turn._assistantStatusSlot && statusPill.parentNode !== turn._assistantStatusSlot);

    if (orbNeedsMove) {
        removeFromParent(orb);
        turn._assistantOrbColumn.appendChild(orb);
        if (orb.style) orb.style.transform = '';
    }
    if (pillNeedsMove) {
        reparentWithFlip(statusPill, turn._assistantStatusSlot);
    }
    if (priorTurn && priorTurn !== turn) demoteAssistantTurn(priorTurn);
    activeAssistantTurn = turn;
    isOrbDockedLeft = true;

    if ((!wasDocked || orbNeedsMove || priorTurn !== turn) && typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
    }
}

function stageOutHero() {
    const heroStage = document.getElementById('hero-stage');
    if (chatBox && chatBox.classList) chatBox.classList.remove('hidden');
    if (!heroStage || !heroStage.classList) return;
    heroStage.classList.remove('hidden');
    heroStage.classList.add('leaving');
    if (heroHideTimer !== null) clearTimeout(heroHideTimer);
    heroHideTimer = setTimeout(() => {
        if (heroStage.classList.contains('leaving')) {
            heroStage.classList.add('hidden');
        }
        heroHideTimer = null;
    }, 280);
}

function hideHeroGreeting() {
    const heroGreeting = document.getElementById('hero-greeting');
    if (!heroGreeting || !heroGreeting.classList) return;
    heroGreeting.classList.remove('fade-in');
    heroGreeting.classList.add('intro-pending');
}

function prepareAssistantTurn(nextState = 'LISTENING') {
    if (!chatBox || isSystemHalted) return null;
    let turn = activeAssistantTurn;
    const activeContent = getAssistantContent(turn);
    const needsNewTurn =
        !turn ||
        !turn.parentNode ||
        Boolean(activeContent && String(activeContent.textContent || '').trim());

    if (!needsNewTurn && isOrbDockedLeft) {
        if (currentState !== nextState) {
            setStatus(nextState);
        }
        return turn;
    }

    if (needsNewTurn) {
        turn = createAssistantTurn('', { active: true });
        chatBox.appendChild(turn);
    }
    moveLiveOrbToAssistantTurn(turn);
    hideHeroGreeting();
    stageOutHero();
    setStatus(nextState);
    scrollChatToBottom();
    return turn;
}

function appendMessage(text, sender, options = {}) {
    if (!chatBox) return null;
    const attachments = Array.isArray(options.attachments) ? options.attachments : [];
    const hasAttachments = attachments.length > 0;
    const displayText = sender === 'user' ? text : sanitizeAssistantText(text);
    if (sender !== 'user' && !String(displayText || '').trim() && !hasAttachments) {
        return null;
    }

    let msgDiv;
    let contentDiv;
    if (sender === 'user') {
        msgDiv = document.createElement('div');
        msgDiv.classList.add('message', 'user-msg');
        contentDiv = document.createElement('div');
        contentDiv.classList.add('message-content');
        contentDiv.textContent = displayText || '';
        msgDiv.appendChild(contentDiv);
    } else {
        msgDiv = createAssistantTurn(displayText, { attachments });
        contentDiv = getAssistantContent(msgDiv);
    }

    if (options.localPending) {
        if (typeof msgDiv.setAttribute === 'function') msgDiv.setAttribute('data-local-pending', 'true');
        if (msgDiv.dataset) msgDiv.dataset.localPending = 'true';
    }
    if (options.isGreeting) {
        if (typeof msgDiv.setAttribute === 'function') msgDiv.setAttribute('data-greeting', 'true');
        if (msgDiv.dataset) msgDiv.dataset.greeting = 'true';
    }

    chatBox.appendChild(msgDiv);
    scrollChatToBottom();
    return msgDiv;
}

let activeTtsRequestId = 0;
let activeTtsAbortController = null;
let currentTtsAudio = null;
let activeAudioUrl = null;
let activeAudioCleanupResolve = null;
let activeSpeechSynthResolve = null;
let currentTtsVolumeHandler = null;
const speechQueue = [];
let isSpeechQueueProcessing = false;
let speechQueueGeneration = 0;
let interruptIdleTimer = null;

function formatTextForSpeech(rawText) {
    let spoken = stripReasoningBlocks(sanitizeAssistantText(rawText));
    if (!spoken || !spoken.trim()) return '';

    spoken = spoken.replace(/P\.I\.X\.I\.E\./gi, 'Pixie');
    spoken = spoken.replace(/!\[[^\]]*\]\([^)]*\)/g, '');
    spoken = spoken.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
    spoken = spoken.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
        const l = String(lang || '').trim().toLowerCase();
        const body = String(code || '').trim();
        if (l === 'json' || l === 'jsonc' || body.startsWith('{') || body.startsWith('[')) {
            return 'the structured data';
        }
        return body;
    });
    spoken = spoken.replace(/https?:\/\/\S+/gi, '');

    const strippedWhole = spoken.trim();
    if (
        (strippedWhole.startsWith('{') && strippedWhole.endsWith('}')) ||
        (strippedWhole.startsWith('[') && strippedWhole.endsWith(']'))
    ) {
        try {
            JSON.parse(strippedWhole);
            return '';
        } catch (_) {
            // Ignore partial JSON braces
        }
    }

    spoken = spoken
        .split('\n')
        .map((line) => {
            const trimmed = line.trim();
            if (
                (trimmed.startsWith('{') && trimmed.endsWith('}')) ||
                (trimmed.startsWith('[') && trimmed.endsWith(']'))
            ) {
                try {
                    JSON.parse(trimmed);
                    return 'the result data';
                } catch (_) {
                    return line;
                }
            }
            return line;
        })
        .join('\n');

    spoken = spoken
        .replace(/`([^`]+)`/g, '$1')
        .replace(/^#{1,6}\s+/gm, '')
        .replace(/^>\s+/gm, '')
        .replace(/^\s*([-*_]){3,}\s*$/gm, '')
        .replace(/^\|[\s\-:|]+\|.*$/gm, '')
        .replace(/^\|.*\|$/gm, '')
        .replace(/\*{3}([^*]+)\*{3}/g, '$1')
        .replace(/\*{2}([^*]+)\*{2}/g, '$1')
        .replace(/\*([^*\n]+)\*/g, '$1')
        .replace(/_{3}([^_]+)_{3}/g, '$1')
        .replace(/_{2}([^_]+)_{2}/g, '$1')
        .replace(/_([^_\n]+)_/g, '$1')
        .replace(/~~([^~]+)~~/g, '$1')
        .replace(/[*`]/g, '')
        .replace(/^\s*(?:[-*+]|\d+\.)\s+/gm, '')
        .replace(/\n+/g, ' ')
        .replace(/\s{2,}/g, ' ')
        .trim();

    return spoken;
}

function isSpeechActive() {
    const synthSpeaking =
        typeof window !== 'undefined' &&
        'speechSynthesis' in window &&
        Boolean(window.speechSynthesis.speaking);
    return (
        currentState === 'SPEAKING' ||
        Boolean(currentTtsAudio) ||
        isSpeechQueueProcessing ||
        synthSpeaking
    );
}

function cleanupActiveAudio() {
    detachTtsAudioAnalyser();
    if (activeAudioCleanupResolve) {
        const resolvePending = activeAudioCleanupResolve;
        activeAudioCleanupResolve = null;
        resolvePending();
    }
    if (currentTtsAudio) {
        try {
            if (
                currentTtsVolumeHandler &&
                typeof currentTtsAudio.removeEventListener === 'function'
            ) {
                currentTtsAudio.removeEventListener('volumechange', currentTtsVolumeHandler);
            }
            currentTtsAudio.onended = null;
            currentTtsAudio.onerror = null;
            currentTtsAudio.pause();
            try {
                currentTtsAudio.muted = false;
                currentTtsAudio.volume = 1.0;
            } catch (_) {
                // Ignore read-only volume assignment on iOS Safari
            }
            currentTtsAudio.src = '';
        } catch (e) {
            // Ignore audio cleanup errors
        }
        currentTtsAudio = null;
    }
    currentTtsVolumeHandler = null;
    if (activeAudioUrl) {
        URL.revokeObjectURL(activeAudioUrl);
        activeAudioUrl = null;
    }
}

function clearSpeechQueue() {
    speechQueueGeneration += 1;
    while (speechQueue.length > 0) {
        const pendingItem = speechQueue.shift();
        if (pendingItem && typeof pendingItem.resolve === 'function') {
            pendingItem.resolve();
        }
    }
}

function stopSpeaking(nextStatus = 'IDLE') {
    if (interruptIdleTimer !== null) {
        clearTimeout(interruptIdleTimer);
        interruptIdleTimer = null;
    }
    clearSpeechQueue();
    activeTtsRequestId += 1;
    if (activeTtsAbortController) {
        activeTtsAbortController.abort();
        activeTtsAbortController = null;
    }
    cleanupActiveAudio();
    if ('speechSynthesis' in window) {
        window.speechSynthesis.cancel();
    }
    if (activeSpeechSynthResolve) {
        const resolveSynth = activeSpeechSynthResolve;
        activeSpeechSynthResolve = null;
        resolveSynth();
    }
    isSpeechQueueProcessing = false;
    if (nextStatus !== null) {
        setStatus(nextStatus);
    }
}

function interruptSpeech(options = {}) {
    const nextState = options.nextState !== undefined ? options.nextState : 'INTERRUPTED';
    const resumeIdleMs = options.resumeIdleMs !== undefined ? options.resumeIdleMs : 900;
    const hadActiveSpeech =
        isSpeechActive() || speechQueue.length > 0 || Boolean(activeTtsAbortController);
    if (!hadActiveSpeech) {
        return false;
    }
    stopSpeaking(nextState);
    if (nextState === 'INTERRUPTED' && resumeIdleMs > 0) {
        interruptIdleTimer = setTimeout(() => {
            interruptIdleTimer = null;
            if (currentState === 'INTERRUPTED') {
                setStatus('IDLE');
            }
        }, resumeIdleMs);
    }
    return true;
}

async function speakWithWebSpeech(text, requestId, options = {}) {
    if (!('speechSynthesis' in window)) {
        if (requestId === activeTtsRequestId && currentState === 'SPEAKING' && speechQueue.length === 0) {
            setStatus('IDLE');
        }
        return;
    }

    const spokenText = formatTextForSpeech(text);
    if (!spokenText) {
        if (options && typeof options.onPlaybackStart === 'function') {
            options.onPlaybackStart();
        }
        return;
    }

    const voice = await waitForVoices();
    if (requestId !== activeTtsRequestId) return;

    window.speechSynthesis.cancel();
    setStatus('SPEAKING');

    const utterance = new SpeechSynthesisUtterance(spokenText);
    const chosenVoice = voice || selectedVoice || loadVoices();
    if (chosenVoice) {
        utterance.voice = chosenVoice;
        utterance.lang = chosenVoice.lang || VOICE_CONFIG.lang;
    } else {
        utterance.lang = VOICE_CONFIG.lang;
    }
    utterance.pitch = VOICE_CONFIG.pitch;
    const rawRate = options && options.rate !== undefined ? options.rate : VOICE_CONFIG.rate;
    utterance.rate = clampSpeechRate(rawRate, DEFAULT_SPEECH_RATE);

    await new Promise((resolve) => {
        let settled = false;
        const finish = () => {
            if (settled) return;
            settled = true;
            if (activeSpeechSynthResolve === finish) {
                activeSpeechSynthResolve = null;
            }
            resolve();
        };
        activeSpeechSynthResolve = finish;

        utterance.onend = () => {
            finish();
        };
        utterance.onerror = (e) => {
            if (e && (e.error === 'canceled' || e.error === 'interrupted')) {
                finish();
                return;
            }
            if (e && e.error === 'not-allowed') {
                finish();
                return;
            }
            console.error('Speech synthesis error:', e);
            if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
                setStatus('ERROR');
                setTimeout(() => {
                    if (currentState === 'ERROR') setStatus('IDLE');
                }, 2000);
            }
            finish();
        };

        if (options && typeof options.onPlaybackStart === 'function') {
            options.onPlaybackStart();
        }
        window.speechSynthesis.speak(utterance);
    });
}

async function requestNeuralTtsOnce(text, requestId, timeoutMs) {
    if (requestId !== activeTtsRequestId) {
        return { aborted: true, blob: null, error: null };
    }

    const controller =
        typeof AbortController === 'function' ? new AbortController() : null;
    activeTtsAbortController = controller;
    let timedOut = false;
    const timeoutId =
        controller && typeof setTimeout === 'function'
            ? setTimeout(() => {
                  timedOut = true;
                  controller.abort();
              }, timeoutMs)
            : null;

    try {
        const lockedRate = clampSpeechRate(VOICE_CONFIG.rate, DEFAULT_SPEECH_RATE);
        const response = await apiFetch(
            `${API_BASE}/api/tts`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    text,
                    voice: VOICE_CONFIG.neuralVoice,
                    rate: lockedRate
                }),
                signal: controller ? controller.signal : undefined
            },
            false
        );

        if (requestId !== activeTtsRequestId) {
            return { aborted: true, blob: null, error: null };
        }

        if (!response.ok) {
            throw new Error(`TTS endpoint failed with status ${response.status}`);
        }

        const audioBlob = await response.blob();
        if (requestId !== activeTtsRequestId) {
            return { aborted: true, blob: null, error: null };
        }
        if (!audioBlob || audioBlob.size === 0) {
            throw new Error('TTS endpoint returned empty audio');
        }

        return { aborted: false, blob: audioBlob, error: null };
    } catch (err) {
        if (
            requestId !== activeTtsRequestId ||
            (!timedOut && err && err.name === 'AbortError')
        ) {
            return { aborted: true, blob: null, error: err };
        }
        return { aborted: false, blob: null, error: err };
    } finally {
        if (timeoutId !== null) clearTimeout(timeoutId);
        if (activeTtsAbortController === controller) {
            activeTtsAbortController = null;
        }
    }
}

async function fetchNeuralTtsBlobWithRetry(text, requestId) {
    const timeoutMs = VOICE_CONFIG.ttsTimeoutMs || 8000;
    const retryCount =
        VOICE_CONFIG.ttsRetryCount !== undefined ? Number(VOICE_CONFIG.ttsRetryCount) : 1;
    const maxAttempts = 1 + Math.max(0, Number.isFinite(retryCount) ? retryCount : 0);
    let lastError = null;

    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
        const result = await requestNeuralTtsOnce(text, requestId, timeoutMs);
        if (result.aborted) {
            return { aborted: true, blob: null, error: result.error };
        }
        if (result.blob) {
            return { aborted: false, blob: result.blob, error: null };
        }
        lastError = result.error || new Error('TTS endpoint failed');
    }

    return { aborted: false, blob: null, error: lastError };
}

function syncVoiceProfileUI(activeVoice = VOICE_CONFIG.neuralVoice, activeSpeed = VOICE_CONFIG.rate) {
    const selectEl = document.getElementById('voice-profile-select');
    const statusEl = document.getElementById('voice-profile-status');
    const speedEl = document.getElementById('voice-speed-select');
    const chosen = activeVoice || VOICE_CONFIG.neuralVoice || 'en-GB-RyanNeural';
    if (selectEl && selectEl.value !== chosen) {
        selectEl.value = chosen;
    }
    if (statusEl) {
        statusEl.textContent = VOICE_PROFILE_LABELS[chosen] || chosen.toUpperCase();
    }
    if (speedEl) {
        const clampedSpeed = clampSpeechRate(activeSpeed, DEFAULT_SPEECH_RATE);
        const speedValue = clampedSpeed === 1 ? '1.0' : String(clampedSpeed);
        if (speedEl.value !== speedValue) {
            speedEl.value = speedValue;
        }
    }
}

function setSpeechSpeed(speed) {
    const clamped = setStoredVoiceSpeed(speed);
    VOICE_CONFIG.rate = clamped;
    VOICE_CONFIG.neuralRate = speedMultiplierToNeuralRate(clamped);
    VOICE_CONFIG.audioPlaybackRate = 1.0;
    syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, clamped);
    return clamped;
}

async function fetchTtsVoices() {
    try {
        const res = await apiFetch(`${API_BASE}/api/tts/voices`, {}, false);
        if (!res.ok) return null;
        const data = await res.json();
        if (data && typeof data.active_voice === 'string' && data.active_voice.trim()) {
            VOICE_CONFIG.neuralVoice = data.active_voice.trim();
            VOICE_CONFIG.lang = VOICE_CONFIG.neuralVoice.startsWith('en-US-') ? 'en-US' : 'en-GB';
            selectedVoice = null;
            loadVoices(true);
            syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, VOICE_CONFIG.rate);
        }
        return data;
    } catch (_) {
        return null;
    }
}

async function setGlobalTtsVoice(voiceId) {
    const chosen = String(voiceId || '').trim();
    if (!chosen) return false;
    try {
        const res = await apiFetch(`${API_BASE}/api/tts/voices`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ voice: chosen })
        });
        if (!res.ok) {
            syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, VOICE_CONFIG.rate);
            return false;
        }
        const data = await res.json();
        VOICE_CONFIG.neuralVoice = (data && data.active_voice) || chosen;
        VOICE_CONFIG.lang = VOICE_CONFIG.neuralVoice.startsWith('en-US-') ? 'en-US' : 'en-GB';
        selectedVoice = null;
        loadVoices(true);
        syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, VOICE_CONFIG.rate);
        return true;
    } catch (_) {
        syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, VOICE_CONFIG.rate);
        return false;
    }
}

async function prewarmNeuralTts() {
    await fetchTtsVoices();
    try {
        await apiFetch(
            `${API_BASE}/api/tts`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    text: ' ',
                    voice: VOICE_CONFIG.neuralVoice,
                    rate: clampSpeechRate(VOICE_CONFIG.rate, DEFAULT_SPEECH_RATE)
                }),
                timeoutMs: 3000
            },
            false
        );
    } catch (_) {
        // Pre-warm is best-effort
    }
}

async function playSpeechQueueItem(text, options = {}, queueGen = speechQueueGeneration) {
    const notifyPlaybackStart = () => {
        if (options && typeof options.onPlaybackStart === 'function') {
            const cb = options.onPlaybackStart;
            options.onPlaybackStart = null;
            cb();
        }
    };

    if (
        VOICE_CONFIG.enabled === false ||
        queueGen !== speechQueueGeneration ||
        !text ||
        !text.trim()
    ) {
        notifyPlaybackStart();
        return;
    }

    if (interruptIdleTimer !== null) {
        clearTimeout(interruptIdleTimer);
        interruptIdleTimer = null;
    }

    activeTtsRequestId += 1;
    const requestId = activeTtsRequestId;
    setStatus('SPEAKING');

    try {
        const ttsResult = await fetchNeuralTtsBlobWithRetry(text, requestId);
        if (
            ttsResult.aborted ||
            requestId !== activeTtsRequestId ||
            queueGen !== speechQueueGeneration
        ) {
            return;
        }
        if (!ttsResult.blob) {
            throw ttsResult.error || new Error('TTS synthesis failed');
        }

        const audioBlob = ttsResult.blob;
        const objectUrl = URL.createObjectURL(audioBlob);
        activeAudioUrl = objectUrl;
        const audio = new Audio(objectUrl);
        currentTtsAudio = audio;
        attachTtsAudioAnalyser(audio);
        const lockedPlaybackRate = clampSpeechRate(VOICE_CONFIG.audioPlaybackRate, 1.0);
        audio.defaultPlaybackRate = lockedPlaybackRate;
        audio.playbackRate = lockedPlaybackRate;

        sessionTtsMode = 'neural';

        let lastAudioVolume = 1.0;
        try {
            audio.muted = false;
            audio.volume = 1.0;
        } catch (_) {
            // Ignore read-only volume assignment on iOS Safari
        }

        const onVolumeChange = () => {
            if (currentTtsAudio !== audio || !isSpeechActive()) return;
            if (
                audio.volume < lastAudioVolume ||
                audio.volume < 1.0 ||
                audio.muted
            ) {
                if (typeof audio.removeEventListener === 'function') {
                    audio.removeEventListener('volumechange', onVolumeChange);
                }
                currentTtsVolumeHandler = null;
                try {
                    audio.muted = false;
                    audio.volume = 1.0;
                } catch (_) {
                    // Ignore read-only volume assignment on iOS Safari
                }
                stopSpeaking();
                return;
            }
            lastAudioVolume = audio.volume;
        };
        currentTtsVolumeHandler = onVolumeChange;
        if (typeof audio.addEventListener === 'function') {
            audio.addEventListener('volumechange', onVolumeChange);
        }

        await new Promise((resolve, reject) => {
            activeAudioCleanupResolve = resolve;
            audio.onended = () => {
                activeAudioCleanupResolve = null;
                cleanupActiveAudio();
                resolve();
            };
            audio.onerror = () => {
                activeAudioCleanupResolve = null;
                cleanupActiveAudio();
                reject(new Error('HTMLAudioElement playback error'));
            };

            const playPromise = audio.play();
            if (playPromise && typeof playPromise.then === 'function') {
                playPromise
                    .then(() => {
                        notifyPlaybackStart();
                        if (currentTtsAudio === audio) {
                            audio.playbackRate = clampSpeechRate(
                                VOICE_CONFIG.audioPlaybackRate,
                                1.0
                            );
                        }
                    })
                    .catch((playErr) => {
                        activeAudioCleanupResolve = null;
                        cleanupActiveAudio();
                        reject(playErr);
                    });
            } else {
                notifyPlaybackStart();
            }
        });
    } catch (err) {
        if (requestId !== activeTtsRequestId || queueGen !== speechQueueGeneration) {
            return;
        }
        console.warn('Edge-TTS playback failed, falling back to browser speech:', err);
        await speakWithWebSpeech(text, requestId, {
            ...options,
            onPlaybackStart: notifyPlaybackStart
        });
    }
}

async function processSpeechQueue() {
    if (isSpeechQueueProcessing) return;
    isSpeechQueueProcessing = true;
    const queueGen = speechQueueGeneration;

    try {
        while (speechQueue.length > 0 && queueGen === speechQueueGeneration) {
            const item = speechQueue.shift();
            if (!item) continue;
            try {
                await playSpeechQueueItem(item.text, item.options, queueGen);
            } finally {
                if (typeof item.resolve === 'function') {
                    item.resolve();
                }
            }
        }
    } finally {
        if (queueGen === speechQueueGeneration) {
            isSpeechQueueProcessing = false;
            if (currentState === 'SPEAKING') {
                setStatus('IDLE');
            }
        }
    }
}

function enqueueSpeech(text, options = {}) {
    const formatted = formatTextForSpeech(text);
    if (VOICE_CONFIG.enabled === false || !formatted) {
        if (options && typeof options.onPlaybackStart === 'function') {
            options.onPlaybackStart();
        }
        if (!isSpeechQueueProcessing && speechQueue.length === 0 && currentState === 'SPEAKING') {
            setStatus('IDLE');
        }
        return Promise.resolve();
    }

    if (pendingGreetingText && text !== pendingGreetingText) {
        pendingGreetingText = null;
    }

    if (options && options.interrupt) {
        stopSpeaking(null);
    }

    return new Promise((resolve) => {
        speechQueue.push({ text: formatted, options, resolve });
        processSpeechQueue();
    });
}

async function speakText(text, options = {}) {
    return enqueueSpeech(text, options);
}

function primeSilentAudioAndSpeech(shouldPrimeSpeech = true) {
    const AudioCtx =
        typeof window !== 'undefined' &&
        (window.AudioContext || window.webkitAudioContext);
    if (AudioCtx) {
        try {
            if (!unlockedAudioContext) {
                unlockedAudioContext = new AudioCtx();
            }
            if (
                unlockedAudioContext.state === 'suspended' &&
                typeof unlockedAudioContext.resume === 'function'
            ) {
                unlockedAudioContext.resume().catch(() => {});
            }
            if (typeof unlockedAudioContext.createBuffer === 'function') {
                const buffer = unlockedAudioContext.createBuffer(1, 1, 22050);
                const source = unlockedAudioContext.createBufferSource();
                source.buffer = buffer;
                source.connect(unlockedAudioContext.destination);
                if (typeof source.start === 'function') {
                    source.start(0);
                }
            }
        } catch (_) {
            // Ignore restricted AudioContext startup failures
        }
    }

    if (
        shouldPrimeSpeech &&
        typeof window !== 'undefined' &&
        'speechSynthesis' in window &&
        typeof SpeechSynthesisUtterance === 'function' &&
        !isSpeechActive()
    ) {
        try {
            const silentUtterance = new SpeechSynthesisUtterance(' ');
            silentUtterance.volume = 0;
            silentUtterance.rate = 10;
            window.speechSynthesis.speak(silentUtterance);
        } catch (_) {
            // Ignore Web Speech priming errors
        }
    }
}

function speakPendingGreeting() {
    // Static initial greetings never trigger TTS playback; only real replies speak.
    pendingGreetingText = null;
    greetingSpoken = true;
    return false;
}

function queueInitialGreeting() {
    pendingGreetingText = null;
}

function unlockAudioContext() {
    if (audioUnlocked) return;
    audioUnlocked = true;
    for (const evtName of AUDIO_UNLOCK_EVENTS) {
        document.removeEventListener(evtName, unlockAudioContext, true);
    }
    primeSilentAudioAndSpeech(true);
}

for (const evtName of AUDIO_UNLOCK_EVENTS) {
    document.addEventListener(evtName, unlockAudioContext, { capture: true });
}

let currentSessionId = null;
let sessionsCache = [];
const pendingSessionCreations = new Map();

function generateClientSessionId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID();
    }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
        const r = Math.random() * 16 | 0;
        const v = c === 'x' ? r : (r & 0x3) | 0x8;
        return v.toString(16);
    });
}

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
const voiceToggleBtn = document.getElementById('voice-toggle-btn');
let isSystemHalted = false;

function updateVoiceToggleUI() {
    if (!voiceToggleBtn) return;
    const isEnabled = VOICE_CONFIG.enabled !== false;
    voiceToggleBtn.classList.toggle('muted', !isEnabled);
    voiceToggleBtn.setAttribute('aria-pressed', isEnabled ? 'true' : 'false');
    voiceToggleBtn.setAttribute(
        'aria-label',
        isEnabled ? 'Mute Voice Output' : 'Unmute Voice Output'
    );
    voiceToggleBtn.setAttribute(
        'title',
        isEnabled ? 'Voice On (Click to Mute)' : 'Voice Muted (Click to Unmute)'
    );
}

function toggleVoiceEnabled(forceEnabled = null) {
    const nextEnabled =
        forceEnabled !== null ? Boolean(forceEnabled) : VOICE_CONFIG.enabled === false;
    VOICE_CONFIG.enabled = nextEnabled;
    setStoredVoiceEnabled(nextEnabled);
    updateVoiceToggleUI();
    if (!nextEnabled && isSpeechActive()) {
        stopSpeaking('IDLE');
    }
    return nextEnabled;
}

if (voiceToggleBtn) {
    updateVoiceToggleUI();
    voiceToggleBtn.addEventListener('click', () => {
        toggleVoiceEnabled();
    });
}

function applyKillSwitchState(halted) {
    const wasHalted = isSystemHalted;
    isSystemHalted = Boolean(halted);
    if (killSwitchBtn) {
        killSwitchBtn.classList.toggle('halted', isSystemHalted);
        killSwitchBtn.setAttribute('aria-pressed', isSystemHalted ? 'true' : 'false');
    }
    if (killSwitchLabel) {
        killSwitchLabel.textContent = isSystemHalted ? 'HALTED' : 'ACTIVE';
    }
    if (isSystemHalted) {
        if (isSpeechActive()) {
            stopSpeaking('HALTED');
        }
        if (isRecording) {
            if (recognition) {
                try { recognition.abort(); } catch(e) {}
            }
            stopRecording();
        }
        setStatus('HALTED');
    } else if (wasHalted && currentState === 'HALTED') {
        setStatus('IDLE');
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
    fetchTokenTelemetry();
    if (typeof syncActiveSessionOnResume === 'function') {
        syncActiveSessionOnResume();
    }
});

if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
            fetchTokenTelemetry();
            if (typeof syncActiveSessionOnResume === 'function') {
                syncActiveSessionOnResume();
            }
        }
    });
}

function syncStorageStatusFromServer(statusData) {
    if (!statusData) return;
    if (statusData.storage_passcode_enabled) {
        if (statusData.storage_unlocked) {
            updateStorageLockUI(true);
        } else {
            if (getStoredStorageUnlockToken()) {
                setStoredStorageUnlockToken('');
            } else {
                updateStorageLockUI(false);
            }
        }
    } else {
        updateStorageLockUI(false);
    }
}

async function fetchTokenTelemetry() {
    const tokenValElem = document.getElementById('header-token-val');
    try {
        let res = await apiFetch(`${API_BASE}/api/usage`, {}, false);
        if (!res.ok) {
            res = await apiFetch(`${API_BASE}/status`, {}, false);
        }
        if (res.ok) {
            const data = await res.json();
            applyKillSwitchState(data.system_status === 'HALTED' || Boolean(data.killed));
            syncStorageStatusFromServer(data);
            if (typeof applyUsageTelemetryToDom === 'function') {
                applyUsageTelemetryToDom(data);
            }
            if (tokenValElem) {
                const used = data.tokens_used_today ?? data.tokens_day ?? 0;
                const limit = data.daily_token_limit ?? data.tpd_limit ?? 0;
                const formattedUsed = used >= 1000 ? (used / 1000).toFixed(1) + 'K' : used;
                const formattedLimit = limit >= 1000 ? (limit / 1000).toFixed(0) + 'K' : limit;
                tokenValElem.textContent = `${formattedUsed} / ${formattedLimit}`;
            }
        } else if (!hasHydratedUsageTelemetry && typeof setDashboardTelemetryState === 'function') {
            setDashboardTelemetryState('UNAVAILABLE');
        }
    } catch (e) {
        console.warn('Failed to fetch token telemetry:', e);
        if (!hasHydratedUsageTelemetry && typeof setDashboardTelemetryState === 'function') {
            setDashboardTelemetryState('UNAVAILABLE');
        }
    }
}

async function fetchSessions(limit = 50) {
    const res = await apiFetch(`${API_BASE}/sessions?limit=${limit}`);
    if (!res.ok) throw new Error(`Fetch sessions failed with status ${res.status}`);
    return await res.json();
}

async function fetchActiveSessionFromServer() {
    try {
        const res = await apiFetch(`${API_BASE}/api/sessions/active`, {}, false);
        if (!res.ok) return null;
        return await res.json();
    } catch (_) {
        return null;
    }
}

async function syncActiveSessionPointerToServer(sessionId) {
    if (!sessionId) return false;
    try {
        const res = await apiFetch(
            `${API_BASE}/api/sessions/active`,
            {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ session_id: sessionId })
            },
            false
        );
        return Boolean(res && res.ok);
    } catch (_) {
        return false;
    }
}

async function createSession(title = 'New Chat', sessionId = null) {
    const payload = sessionId ? { title, session_id: sessionId } : { title };
    const res = await apiFetch(`${API_BASE}/sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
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
    if (res.status === 404) {
        return { status: 'deleted', session_id: sessionId };
    }
    if (!res.ok) throw new Error(`Delete session failed with status ${res.status}`);
    return await res.json();
}

function updateSessionTitleInSidebar(sessionId, newTitle) {
    if (sessionId && newTitle && Array.isArray(sessionsCache)) {
        const cached = sessionsCache.find(s => s && s.id === sessionId);
        if (cached) cached.title = newTitle;
    }
    if (!sessionList || !sessionId || !newTitle) return false;
    const items = Array.from(sessionList.children || []);
    for (const item of items) {
        const itemId =
            (item.dataset && item.dataset.sessionId) ||
            (typeof item.getAttribute === 'function' && item.getAttribute('data-session-id'));
        if (itemId === sessionId) {
            const titleEl =
                (typeof item.querySelector === 'function' && item.querySelector('.session-title')) ||
                (item.children && item.children[0]);
            if (titleEl && titleEl.textContent !== newTitle) {
                titleEl.textContent = newTitle;
                if (typeof item.setAttribute === 'function') {
                    item.setAttribute('aria-label', `Select chat ${newTitle}`);
                }
                return true;
            }
        }
    }
    return false;
}

async function refreshSessionSidebar() {
    try {
        const sessions = await fetchSessions(50);
        sessionsCache = Array.isArray(sessions) ? sessions : [];
        renderSessionList(sessionsCache);
    } catch (err) {
        console.error('Error refreshing session sidebar:', err);
    }
}

function renderSessionList(sessions) {
    if (Array.isArray(sessions)) {
        sessionsCache = sessions;
    }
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
        item.setAttribute('data-session-id', s.id);
        if (item.dataset) {
            item.dataset.sessionId = s.id;
        }
        item.setAttribute('aria-label', `Select chat ${s.title || 'Chat'}`);

        const titleSpan = document.createElement('span');
        titleSpan.className = 'session-title';
        titleSpan.textContent = s.title || 'Chat';

        const delBtn = document.createElement('button');
        delBtn.className = 'session-delete-btn';
        delBtn.setAttribute('aria-label', `Delete chat ${s.title || 'Chat'}`);
        delBtn.setAttribute('title', 'Delete Chat');
        delBtn.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>`;

        delBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            handleDeleteSession(s.id);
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

function getPendingUserNodes() {
    if (!chatBox) return [];
    const children = Array.from(chatBox.children || []);
    return children.filter(
        el =>
            typeof el.getAttribute === 'function' &&
            el.getAttribute('data-local-pending') === 'true'
    );
}

function isGreetingNode(el) {
    if (!el) return false;
    const hasAttr =
        typeof el.getAttribute === 'function' && el.getAttribute('data-greeting') === 'true';
    const hasIdChild =
        typeof el.querySelector === 'function' && Boolean(el.querySelector('#initial-greeting'));
    return hasAttr || hasIdChild;
}

function removeGreetingNodes() {
    if (!chatBox) return;
    const greetingChildren = Array.from(chatBox.children || []).filter(isGreetingNode);
    for (const node of greetingChildren) {
        if (typeof node.remove === 'function') {
            node.remove();
        }
    }
}

let startupSequenceFired = false;

function playStartupGreetingSequence() {
    if (startupSequenceFired) return;
    startupSequenceFired = true;

    const heroStage = document.getElementById('hero-stage');
    const heroGreeting = document.getElementById('hero-greeting') || document.getElementById('initial-greeting');
    const greetingTextEl = document.getElementById('initial-greeting');
    const greetingText = getGreeting();

    if (greetingTextEl) {
        greetingTextEl.textContent = greetingText;
    }

    if (heroGreeting && heroGreeting.classList) {
        heroGreeting.classList.add('intro-pending');
        heroGreeting.classList.remove('hidden');
        heroGreeting.classList.remove('fade-in');
    }

    // 0ms–1200ms: the center orb awakens before any copy or speech appears.
    if (!userSentMessageInSession && !isSpeechActive() && currentState !== 'SPEAKING' && !isSystemHalted) {
        setStatus('IDLE');
    }

    const isNode = typeof process !== 'undefined' && process.versions && process.versions.node;

    const revealHeroGreetingNow = () => {
        if (
            userSentMessageInSession ||
            !isChatConversationEmpty() ||
            (heroStage && heroStage.classList && heroStage.classList.contains('leaving'))
        ) {
            return;
        }
        if (heroGreeting && heroGreeting.classList) {
            heroGreeting.classList.remove('intro-pending');
            heroGreeting.classList.add('fade-in');
        }
    };

    setTimeout(() => {
        if (
            userSentMessageInSession ||
            !isChatConversationEmpty() ||
            (heroStage && heroStage.classList && heroStage.classList.contains('leaving'))
        ) {
            return;
        }

        if (
            !isNode &&
            VOICE_CONFIG.enabled !== false &&
            !isSystemHalted &&
            !userSentMessageInSession &&
            !isSpeechActive()
        ) {
            const safetyRevealTimer = setTimeout(revealHeroGreetingNow, 250);
            speakText(greetingText, {
                onPlaybackStart: () => {
                    clearTimeout(safetyRevealTimer);
                    revealHeroGreetingNow();
                }
            });
        } else {
            revealHeroGreetingNow();
        }
    }, 1200);
}

function isChatConversationEmpty() {
    if (!chatBox) return true;
    return !Array.from(chatBox.children || []).some(node => {
        if (!node || isGreetingNode(node)) return false;
        if (node === activeAssistantTurn) {
            const content = getAssistantContent(node);
            return Boolean(content && String(content.textContent || '').trim());
        }
        return true;
    });
}

function ensureHeroStageOrder() {
    const heroStage = document.getElementById('hero-stage');
    if (!heroStage || typeof heroStage.appendChild !== 'function') return;
    const heroLockup = document.getElementById('hero-brand-lockup');
    const statusPill = document.getElementById('agent-status-pill');
    const heroGreeting = document.getElementById('hero-greeting');
    if (heroLockup && heroLockup.parentNode === heroStage) {
        heroStage.appendChild(heroLockup);
    }
    if (statusPill && statusPill.parentNode === heroStage) {
        heroStage.appendChild(statusPill);
    }
    if (heroGreeting && heroGreeting.parentNode === heroStage) {
        heroStage.appendChild(heroGreeting);
    }
}

function showHeroStage(greetingText = null, options = {}) {
    userSentMessageInSession = false;
    const wasDocked = isOrbDockedLeft;
    isOrbDockedLeft = false;
    const heroStage = document.getElementById('hero-stage');
    if (heroHideTimer !== null) {
        clearTimeout(heroHideTimer);
        heroHideTimer = null;
    }
    if (heroStage && heroStage.classList) {
        heroStage.classList.remove('hidden');
        heroStage.classList.remove('leaving');
    }
    const text = greetingText || getGreeting();
    const heroGreeting = document.getElementById('hero-greeting') || document.getElementById('initial-greeting');
    const greetingTextEl = document.getElementById('initial-greeting');
    if (greetingTextEl) {
        greetingTextEl.textContent = text;
    }
    if (heroGreeting && heroGreeting.classList) {
        heroGreeting.classList.remove('hidden', 'fade-in');
        if (options.revealGreeting) {
            heroGreeting.classList.remove('intro-pending');
            heroGreeting.classList.add('fade-in');
        } else {
            heroGreeting.classList.add('intro-pending');
        }
    }
    ensureHeroStageOrder();
    if (chatBox && chatBox.classList && typeof chatBox.classList.add === 'function') {
        chatBox.classList.add('hidden');
    }
    if (wasDocked && typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
    }
}

function returnLiveOrbToCenter() {
    if (!isChatConversationEmpty() || isRecording) return;
    const heroStage = document.getElementById('hero-stage');
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    const greetingTextEl = document.getElementById('initial-greeting');

    const wasDocked = isOrbDockedLeft;
    isOrbDockedLeft = false;
    if (heroStage) {
        if (orb) reparentWithFlip(orb, heroStage);
        if (statusPill) reparentWithFlip(statusPill, heroStage);
        ensureHeroStageOrder();
    }
    if (activeAssistantTurn) {
        removeFromParent(activeAssistantTurn);
        activeAssistantTurn = null;
    }
    showHeroStage((greetingTextEl && greetingTextEl.textContent) || getGreeting(), {
        revealGreeting: true
    });
    if (wasDocked && typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
    }
    setStatus('IDLE');
}

function parkLiveOrbAtHeroStage() {
    const heroStage = document.getElementById('hero-stage');
    const wasDocked = isOrbDockedLeft;
    isOrbDockedLeft = false;
    if (!heroStage) return;
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    if (orb) reparentWithFlip(orb, heroStage);
    if (statusPill) reparentWithFlip(statusPill, heroStage);
    ensureHeroStageOrder();
    activeAssistantTurn = null;
    if (wasDocked && typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
    }
}

function collapseHeroStage() {
    return prepareAssistantTurn('LISTENING');
}

function renderSingleGreeting(greetingText) {
    if (!isChatConversationEmpty()) return;
    showHeroStage(greetingText);
    pendingGreetingText = null;
}

let isTurnInFlight = false;
let lastSyncedMessageCount = 0;

async function loadSessionHistory(sessionId) {
    if (!chatBox) return;
    const pendingNodes = getPendingUserNodes();
    parkLiveOrbAtHeroStage();
    try {
        const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/messages`);
        if (res.ok) {
            const messages = await res.json();
            lastSyncedMessageCount = Array.isArray(messages) ? messages.length : 0;
            const renderableMessages = (Array.isArray(messages) ? messages : []).filter(msg => {
                if (!msg || (msg.role !== 'user' && msg.role !== 'assistant')) return false;
                if (msg.role === 'user') return Boolean(String(msg.content || '').trim());
                if (parseRawToolPayload(msg.content)) return false;
                return Boolean(sanitizeAssistantText(msg.content).trim());
            });

            if (renderableMessages.length > 0) {
                chatBox.innerHTML = '';
                pendingGreetingText = null;
                renderableMessages.forEach(msg => {
                    appendMessage(msg.content, msg.role === 'user' ? 'user' : 'system');
                });
                pendingNodes.forEach(node => chatBox.appendChild(node));
                removeGreetingNodes();
                userSentMessageInSession = true;
                hideHeroGreeting();
                if (pendingNodes.length > 0) {
                    prepareAssistantTurn('THINKING');
                } else {
                    const chatChildren = Array.from(chatBox.children || []);
                    const lastChild = chatChildren.length ? chatChildren[chatChildren.length - 1] : null;
                    if (lastChild && lastChild.classList && lastChild.classList.contains('assistant-turn')) {
                        moveLiveOrbToAssistantTurn(lastChild);
                        stageOutHero();
                        if (!isSpeechActive() && !isSystemHalted) {
                            setStatus('IDLE');
                        }
                    } else {
                        prepareAssistantTurn('IDLE');
                    }
                }
                scrollChatToBottom();
                return;
            }
        }
    } catch (err) {
        console.warn(`Failed to fetch history for session ${sessionId}:`, err);
    }
    chatBox.innerHTML = '';
    pendingNodes.forEach(node => chatBox.appendChild(node));
    if (pendingNodes.length > 0) {
        userSentMessageInSession = true;
        prepareAssistantTurn('THINKING');
        return;
    }
    const greetingText = getGreeting();
    renderSingleGreeting(greetingText);
    showHeroStage(greetingText);
    playStartupGreetingSequence();
    scrollChatToBottom();
}

async function handleSelectSession(sessionId) {
    if (currentSessionId === sessionId) return;
    currentSessionId = sessionId;
    setPersistedSessionId(currentSessionId);
    syncActiveSessionPointerToServer(currentSessionId);
    await loadSessionHistory(sessionId);
    await refreshSessionSidebar();
}

function handleCreateNewSession() {
    // If current session is already empty and active, avoid creating duplicate empty sessions
    if (currentSessionId && isChatConversationEmpty() && !userSentMessageInSession) {
        if (chatBox) chatBox.innerHTML = '';
        parkLiveOrbAtHeroStage();
        showHeroStage(getGreeting());
        startupSequenceFired = false;
        playStartupGreetingSequence();
        return;
    }

    const optimisticId = generateClientSessionId();
    const nowSec = Date.now() / 1000;
    const optimisticSession = {
        id: optimisticId,
        title: 'New Chat',
        created_at: nowSec,
        updated_at: nowSec
    };

    // Optimistic immediate UI & local state update (0ms perceived delay)
    currentSessionId = optimisticId;
    setPersistedSessionId(optimisticId);
    sessionsCache = [
        optimisticSession,
        ...(Array.isArray(sessionsCache) ? sessionsCache.filter(s => s && s.id !== optimisticId) : [])
    ];
    renderSessionList(sessionsCache);

    if (chatBox) chatBox.innerHTML = '';
    parkLiveOrbAtHeroStage();
    showHeroStage(getGreeting());
    startupSequenceFired = false;
    playStartupGreetingSequence();
    scrollChatToBottom();

    // Persist asynchronously in background
    const createPromise = createSession('New Chat', optimisticId)
        .then(created => {
            if (created && created.id) {
                sessionsCache = (Array.isArray(sessionsCache) ? sessionsCache : []).map(s =>
                    s && s.id === optimisticId ? created : s
                );
                renderSessionList(sessionsCache);
            }
            return created;
        })
        .catch(err => {
            console.error('Error creating new session:', err);
        })
        .finally(() => {
            pendingSessionCreations.delete(optimisticId);
        });
    pendingSessionCreations.set(optimisticId, createPromise);
}

function handleDeleteSession(targetSessionId) {
    if (!targetSessionId) return;
    const wasActive = currentSessionId === targetSessionId;

    // Optimistic immediate UI & local state removal (0ms perceived delay)
    sessionsCache = (Array.isArray(sessionsCache) ? sessionsCache : []).filter(
        s => s && s.id !== targetSessionId
    );

    if (wasActive) {
        if (sessionsCache.length > 0) {
            currentSessionId = sessionsCache[0].id;
            setPersistedSessionId(currentSessionId);
            renderSessionList(sessionsCache);
            loadSessionHistory(currentSessionId);
        } else {
            const replacementId = generateClientSessionId();
            const nowSec = Date.now() / 1000;
            const replacementSession = {
                id: replacementId,
                title: 'New Chat',
                created_at: nowSec,
                updated_at: nowSec
            };
            currentSessionId = replacementId;
            setPersistedSessionId(replacementId);
            sessionsCache = [replacementSession];
            renderSessionList(sessionsCache);

            if (chatBox) chatBox.innerHTML = '';
            parkLiveOrbAtHeroStage();
            showHeroStage(getGreeting());
            startupSequenceFired = false;
            playStartupGreetingSequence();
            scrollChatToBottom();

            const createPromise = createSession('New Chat', replacementId)
                .then(created => {
                    if (created && created.id) {
                        sessionsCache = sessionsCache.map(s =>
                            s && s.id === replacementId ? created : s
                        );
                        renderSessionList(sessionsCache);
                    }
                    return created;
                })
                .catch(err => {
                    console.error('Error creating replacement session:', err);
                })
                .finally(() => {
                    pendingSessionCreations.delete(replacementId);
                });
            pendingSessionCreations.set(replacementId, createPromise);
        }
    } else {
        renderSessionList(sessionsCache);
    }

    // Fire DELETE asynchronously in background (wait for pending creation only if same ID)
    const pendingCreate = pendingSessionCreations.get(targetSessionId);
    const deletePromise = pendingCreate
        ? pendingCreate.catch(() => null).then(() => deleteSession(targetSessionId))
        : deleteSession(targetSessionId);
    deletePromise.catch(err => {
        console.error('Error deleting session:', err);
        refreshSessionSidebar();
    });
}

let sessionInitPromise = null;

async function initializeSession(options = {}) {
    if (sessionInitPromise) {
        return await sessionInitPromise;
    }

    const loadHistory = options.loadHistory !== false;
    sessionInitPromise = (async () => {
        const serverActive = await fetchActiveSessionFromServer();
        const serverSid =
            serverActive && typeof serverActive.session_id === 'string' && serverActive.session_id.trim()
                ? serverActive.session_id.trim()
                : null;
        if (serverSid) {
            currentSessionId = serverSid;
            setPersistedSessionId(currentSessionId);
            if (loadHistory) {
                await loadSessionHistory(currentSessionId);
            }
            if (typeof serverActive.message_count === 'number') {
                lastSyncedMessageCount = serverActive.message_count;
            }
            await refreshSessionSidebar();
            fetchTokenTelemetry();
            return currentSessionId;
        }

        let targetSessionId = currentSessionId || getPersistedSessionId();

        if (targetSessionId) {
            try {
                const meta = await getSession(targetSessionId);
                if (meta && meta.id) {
                    currentSessionId = meta.id;
                    setPersistedSessionId(currentSessionId);
                    syncActiveSessionPointerToServer(currentSessionId);
                    if (loadHistory) {
                        await loadSessionHistory(currentSessionId);
                    }
                    await refreshSessionSidebar();
                    fetchTokenTelemetry();
                    return currentSessionId;
                }
            } catch (err) {
                console.warn(`Persisted session ${targetSessionId} invalid or missing:`, err);
                setPersistedSessionId(null);
                currentSessionId = null;
            }
        }

        try {
            const sessions = await fetchSessions(50);
            if (sessions && sessions.length > 0) {
                currentSessionId = sessions[0].id;
                syncActiveSessionPointerToServer(currentSessionId);
            } else {
                const newSession = await createSession('New Chat');
                currentSessionId = newSession.id;
            }
            setPersistedSessionId(currentSessionId);
            if (loadHistory) {
                await loadSessionHistory(currentSessionId);
            }
            await refreshSessionSidebar();
            fetchTokenTelemetry();
        } catch (err) {
            console.error('Session initialization error:', err);
            try {
                const newSession = await createSession('New Chat');
                currentSessionId = newSession.id;
                setPersistedSessionId(currentSessionId);
                if (loadHistory) {
                    await loadSessionHistory(currentSessionId);
                }
                await refreshSessionSidebar();
                fetchTokenTelemetry();
            } catch (createErr) {
                console.error('Failed to create fallback session:', createErr);
                if (loadHistory && !userSentMessageInSession) {
                    renderSingleGreeting(getGreeting());
                }
            }
        }
        return currentSessionId;
    })().finally(() => {
        sessionInitPromise = null;
    });

    return await sessionInitPromise;
}

async function ensureActiveSession(options = {}) {
    if (currentSessionId) {
        const pendingCreate = pendingSessionCreations.get(currentSessionId);
        if (pendingCreate) {
            try {
                await pendingCreate;
            } catch (_) {
                // Fall through to verification
            }
        }
        try {
            const meta = await getSession(currentSessionId);
            if (meta && meta.id) return currentSessionId;
        } catch (err) {
            console.warn(`Active session ${currentSessionId} invalid or missing:`, err);
            currentSessionId = null;
        }
    }
    return await initializeSession(options);
}

let sessionResumeSyncInFlight = false;

async function syncActiveSessionOnResume() {
    if (
        sessionResumeSyncInFlight ||
        sessionInitPromise ||
        isTurnInFlight ||
        isRecording ||
        currentState === 'THINKING' ||
        currentState === 'PROCESSING'
    ) {
        return false;
    }
    sessionResumeSyncInFlight = true;
    try {
        const serverActive = await fetchActiveSessionFromServer();
        const remoteSid =
            serverActive && typeof serverActive.session_id === 'string' && serverActive.session_id.trim()
                ? serverActive.session_id.trim()
                : null;
        if (!remoteSid) return false;
        const remoteMsgCount = Number(serverActive.message_count) || 0;
        const sessionChanged = remoteSid !== currentSessionId;
        const hasNewRemoteMessages =
            !sessionChanged && remoteMsgCount > lastSyncedMessageCount;

        if (sessionChanged || hasNewRemoteMessages) {
            currentSessionId = remoteSid;
            setPersistedSessionId(currentSessionId);
            await loadSessionHistory(currentSessionId);
            await refreshSessionSidebar();
            lastSyncedMessageCount = remoteMsgCount;
            return true;
        }
        return false;
    } catch (_) {
        return false;
    } finally {
        sessionResumeSyncInFlight = false;
    }
}

// Event Listeners for Sidebar Controls & Header Controls
const closeSidebarBtn = document.getElementById('close-sidebar-btn');

if (sidebarToggleBtn && sessionSidebar) {
    sidebarToggleBtn.addEventListener('click', () => {
        if (typeof setUsagePopoverVisible === 'function') setUsagePopoverVisible(false);
        sessionSidebar.classList.toggle('hidden');
    });
}
if (chatHistoryBtn && sessionSidebar) {
    chatHistoryBtn.addEventListener('click', () => {
        if (typeof setUsagePopoverVisible === 'function') setUsagePopoverVisible(false);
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

// Auto-initialize session on script load
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
        initPlasmaOrb();
        initializeSession();
        prewarmNeuralTts();
    });
} else {
    initPlasmaOrb();
    initializeSession();
    prewarmNeuralTts();
}

let lastSubmittedPromptText = '';
let lastSubmittedIsVoice = false;

function formatRelativeLastSeen(tsSeconds) {
    const num = Number(tsSeconds);
    if (!Number.isFinite(num) || num <= 0) return 'Never connected';
    const elapsedSec = Math.max(0, Math.floor(Date.now() / 1000 - num));
    if (elapsedSec < 60) return 'Just now';
    if (elapsedSec < 3600) return `${Math.floor(elapsedSec / 60)}m ago`;
    if (elapsedSec < 86400) return `${Math.floor(elapsedSec / 3600)}h ago`;
    return new Date(num * 1000).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function extractOfflineDeviceInfo(data, fallbackText = '') {
    if (data && typeof data === 'object' && data.device_offline && typeof data.device_offline === 'object') {
        return {
            device_id: String(data.device_offline.device_id || 'mac'),
            connected_devices: Array.isArray(data.device_offline.connected_devices)
                ? data.device_offline.connected_devices
                : [],
            last_seen:
                typeof data.device_offline.last_seen === 'number'
                    ? data.device_offline.last_seen
                    : null,
            message: String(data.device_offline.message || fallbackText || '')
        };
    }
    const text = String(fallbackText || '');
    const match = text.match(/Device\s+'([^']+)'\s+is\s+currently\s+offline/i);
    if (match) {
        return {
            device_id: match[1],
            connected_devices: [],
            last_seen: null,
            message: text
        };
    }
    return null;
}

function appendDeviceOfflineCard(
    offlineInfo,
    retryText = '',
    isVoice = false,
    retryCallback = null,
    queueOptions = null
) {
    if (!chatBox || !offlineInfo) return null;
    const deviceId = String(offlineInfo.device_id || 'mac');
    const onlineDevices = Array.isArray(offlineInfo.connected_devices)
        ? offlineInfo.connected_devices
        : [];
    let currentLastSeen =
        typeof offlineInfo.last_seen === 'number' ? offlineInfo.last_seen : null;

    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');

    const card = document.createElement('div');
    card.classList.add('message-content', 'confirmation-card', 'device-offline-card');

    const header = document.createElement('div');
    header.className = 'device-offline-header';

    const title = document.createElement('span');
    title.className = 'device-offline-title';
    title.textContent = 'Device Offline';

    const badge = document.createElement('span');
    badge.className = 'device-offline-badge';
    badge.textContent = deviceId.toUpperCase();

    header.appendChild(title);
    header.appendChild(badge);

    const body = document.createElement('p');
    body.className = 'device-offline-body';
    body.textContent = `Target device '${deviceId}' is currently disconnected. Retry once started, or queue until online.`;

    const meta = document.createElement('div');
    meta.className = 'device-offline-meta';
    const renderMetaText = () => {
        meta.textContent = `Online devices: ${onlineDevices.length ? onlineDevices.join(', ') : 'none'} · Last seen: ${formatRelativeLastSeen(currentLastSeen)} · python scripts/device_worker.py --device ${deviceId}`;
    };
    renderMetaText();

    const queueStatusEl = document.createElement('div');
    queueStatusEl.className = 'device-queue-status hidden';

    const actions = document.createElement('div');
    actions.className = 'confirmation-buttons';

    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.classList.add('action-btn', 'primary-action-btn', 'device-retry-btn');
    retryBtn.textContent = 'Retry Now';

    const queueBtn = document.createElement('button');
    queueBtn.type = 'button';
    queueBtn.classList.add('action-btn', 'device-queue-btn');
    queueBtn.textContent = 'Queue Until Online';

    let pollTimer = null;
    const stopPolling = () => {
        if (pollTimer !== null) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    };

    retryBtn.addEventListener('click', async () => {
        stopPolling();
        retryBtn.disabled = true;
        queueBtn.disabled = true;
        retryBtn.textContent = 'Retrying...';
        if (typeof msgDiv.remove === 'function') {
            msgDiv.remove();
        }
        if (typeof retryCallback === 'function') {
            await retryCallback();
        } else if (retryText) {
            await sendMessage(Boolean(isVoice), { textOverride: retryText, skipUserAppend: true });
        }
    });

    queueBtn.addEventListener('click', async () => {
        queueBtn.disabled = true;
        queueBtn.textContent = 'Queuing...';
        try {
            let res;
            if (queueOptions && queueOptions.file) {
                const formData = new FormData();
                formData.append('file', queueOptions.file, queueOptions.file.name);
                formData.append('target_device', deviceId);
                formData.append('destination_dir', queueOptions.destinationDir || 'Downloads');
                res = await apiFetch(
                    `${API_BASE}/api/devices/queue`,
                    { method: 'POST', body: formData },
                    false
                );
            } else {
                const action = (queueOptions && queueOptions.action) || 'agent_prompt';
                const payload = (queueOptions && queueOptions.payload) || {
                    message: retryText || `Check device '${deviceId}'`,
                    session_id: currentSessionId
                };
                const summary =
                    (queueOptions && queueOptions.summary) ||
                    (retryText ? retryText.slice(0, 100) : `Queued action for ${deviceId}`);
                res = await apiFetch(
                    `${API_BASE}/api/devices/queue`,
                    {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            device_id: deviceId,
                            action,
                            payload,
                            summary,
                            session_id: currentSessionId
                        })
                    },
                    false
                );
            }
            if (!res.ok) {
                throw new Error(`Queue request failed (${res.status})`);
            }
            const data = await res.json();
            const queuedItem = data && data.item ? data.item : null;
            const queuedId = queuedItem && queuedItem.id ? queuedItem.id : null;
            badge.textContent = 'QUEUED';
            queueBtn.textContent = 'Queued';
            if (queueStatusEl.classList) queueStatusEl.classList.remove('hidden');
            queueStatusEl.textContent = `QUEUED · Auto-delivering once '${deviceId}' reconnects.`;
            if (typeof updateTaskCentre === 'function') {
                updateTaskCentre();
            }

            if (queuedId && typeof setInterval === 'function') {
                pollTimer = setInterval(async () => {
                    try {
                        const statusRes = await apiFetch(
                            `${API_BASE}/api/devices/status`,
                            {},
                            false
                        );
                        if (!statusRes.ok) return;
                        const statusData = await statusRes.json();
                        const queueList = Array.isArray(statusData.queue) ? statusData.queue : [];
                        const matchItem = queueList.find((it) => it && it.id === queuedId);
                        if (!matchItem) return;
                        if (matchItem.status === 'DELIVERED') {
                            stopPolling();
                            badge.textContent = 'DELIVERED';
                            queueStatusEl.textContent = `QUEUED → DELIVERED (${deviceId})`;
                            if (typeof updateTaskCentre === 'function') {
                                updateTaskCentre();
                            }
                        } else if (matchItem.status === 'FAILED' || matchItem.status === 'CANCELLED') {
                            stopPolling();
                            badge.textContent = matchItem.status;
                            queueStatusEl.textContent = `${matchItem.status}: ${matchItem.error_message || 'Delivery failed.'}`;
                            queueBtn.disabled = false;
                            queueBtn.textContent = 'Queue Until Online';
                            if (typeof updateTaskCentre === 'function') {
                                updateTaskCentre();
                            }
                        }
                    } catch (_) {
                        // Best-effort status polling
                    }
                }, 2000);
            }
        } catch (err) {
            queueBtn.disabled = false;
            queueBtn.textContent = 'Queue Until Online';
            if (queueStatusEl.classList) queueStatusEl.classList.remove('hidden');
            queueStatusEl.textContent = `FAILED TO QUEUE: ${err && err.message ? err.message : 'Request failed.'}`;
        }
    });

    actions.appendChild(retryBtn);
    actions.appendChild(queueBtn);
    card.appendChild(header);
    card.appendChild(body);
    card.appendChild(meta);
    card.appendChild(queueStatusEl);
    card.appendChild(actions);
    msgDiv.appendChild(card);

    stageOutHero();
    chatBox.appendChild(msgDiv);
    scrollChatToBottom(true);

    if (currentLastSeen === null && typeof apiFetch === 'function') {
        apiFetch(`${API_BASE}/api/devices/status`, {}, false)
            .then((r) => (r && r.ok ? r.json() : null))
            .then((snapshot) => {
                if (snapshot && snapshot.last_seen && typeof snapshot.last_seen[deviceId] === 'number') {
                    currentLastSeen = snapshot.last_seen[deviceId];
                    renderMetaText();
                }
            })
            .catch(() => {});
    }

    return msgDiv;
}

function buildCalendarPreviewElement(previewData, options = {}) {
    if (!previewData || typeof previewData !== 'object') return null;
    const card = document.createElement('div');
    card.className = options.standalone
        ? 'message-content confirmation-card calendar-preview-card'
        : 'calendar-preview-card';

    const header = document.createElement('div');
    header.className = 'calendar-preview-header';

    const title = document.createElement('span');
    title.className = 'calendar-preview-title';
    title.textContent = 'Calendar Preview';

    const statusBadge = document.createElement('span');
    statusBadge.className = 'calendar-preview-status';
    statusBadge.textContent = String(previewData.status || 'PROPOSED').replace(/_/g, ' ');

    header.appendChild(title);
    header.appendChild(statusBadge);
    card.appendChild(header);

    const table = document.createElement('table');
    table.classList.add('calendar-preview-table');
    const tbody = document.createElement('tbody');
    const rows = [
        ['Title', previewData.title || '—'],
        ['Date', previewData.date || '—'],
        ['Start Time', previewData.start_time || '—'],
        ['Duration', previewData.duration || '—'],
        ['Location', previewData.location || '—'],
        ['Status', String(previewData.status || 'PROPOSED').replace(/_/g, ' ')]
    ];
    rows.forEach(([label, val]) => {
        const tr = document.createElement('tr');
        const th = document.createElement('th');
        th.textContent = label;
        const td = document.createElement('td');
        td.textContent = String(val || '—');
        tr.appendChild(th);
        tr.appendChild(td);
        tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    card.appendChild(table);
    return card;
}

function appendCalendarPreviewCard(previewData) {
    if (!chatBox || !previewData || typeof previewData !== 'object') return null;
    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');
    const card = buildCalendarPreviewElement(previewData, { standalone: true });
    if (!card) return null;
    msgDiv.appendChild(card);
    stageOutHero();
    chatBox.appendChild(msgDiv);
    scrollChatToBottom(false);
    return msgDiv;
}

function handleAssistantResponsePayload(data, sessionId = currentSessionId) {
    if (!data || typeof data !== 'object') {
        setStatus('IDLE');
        return;
    }

    const activeSid = data.session_id || sessionId || currentSessionId;
    const updatedTitle = (data.session_title || data.title || '').trim();
    if (updatedTitle && activeSid) {
        updateSessionTitleInSidebar(activeSid, updatedTitle);
        refreshSessionSidebar();
    }

    const attachments = Array.isArray(data.attachments) ? data.attachments : [];
    const safeResponse = data.response ? sanitizeAssistantText(data.response) : '';
    let responseTurn = null;
    if (safeResponse || attachments.length > 0) {
        responseTurn = activeAssistantTurn || prepareAssistantTurn('THINKING');
        if (responseTurn) {
            const contentDiv = getAssistantContent(responseTurn);
            if (contentDiv) {
                contentDiv.textContent = safeResponse || 'File ready for download.';
                if (attachments.length) {
                    const attachmentEl = buildAttachmentsContainer(attachments);
                    if (attachmentEl) contentDiv.appendChild(attachmentEl);
                }
                contentDiv.classList.remove('assistant-response-reveal');
                // Restart the reveal when an existing response slot is re-used.
                void contentDiv.offsetWidth;
                contentDiv.classList.add('assistant-response-reveal');
            }
        } else {
            responseTurn = appendMessage(safeResponse, 'system', { attachments });
        }
        scrollChatToBottom(false);
    }

    if (data.action_required === 'PASSCODE_REQUIRED') {
        if (!safeResponse && !attachments.length) {
            stageOutHero();
        }
        appendStoragePasscodeCard(data, sessionId);
    } else if (data.action_required) {
        if (!safeResponse && !attachments.length) {
            stageOutHero();
        }
        appendConfirmationCard(data.action_required);
    } else if (data.calendar_preview && typeof data.calendar_preview === 'object') {
        appendCalendarPreviewCard(data.calendar_preview);
    }

    const offlineInfo = extractOfflineDeviceInfo(data, safeResponse);
    if (offlineInfo && lastSubmittedPromptText) {
        appendDeviceOfflineCard(offlineInfo, lastSubmittedPromptText, lastSubmittedIsVoice);
    }

    const rawSpoken = data.spoken_response ? data.spoken_response : safeResponse;
    const textToSpeak = rawSpoken ? formatTextForSpeech(rawSpoken) : '';
    if (textToSpeak && VOICE_CONFIG.enabled !== false) {
        speakText(textToSpeak);
    } else if (!isSpeechActive() && speechQueue.length === 0) {
        setStatus('IDLE');
    }
}

function appendStoragePasscodeCard(challengeData, targetSessionId = currentSessionId) {
    const challengeId = challengeData.challenge_id || challengeData.passcode_challenge?.challenge_id;
    const summaryText =
        challengeData.target_summary ||
        challengeData.passcode_challenge?.target_summary ||
        'Device Storage Access';

    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');

    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content', 'confirmation-card', 'passcode-card', 'storage-passcode-card');

    const title = document.createElement('p');
    title.className = 'passcode-card-title';
    title.textContent = 'Device Storage Locked';

    const targetEl = document.createElement('div');
    targetEl.className = 'passcode-card-target';
    targetEl.textContent = summaryText;

    const form = document.createElement('form');
    form.className = 'passcode-card-form';

    const input = document.createElement('input');
    input.type = 'password';
    input.className = 'passcode-card-input';
    input.placeholder = 'Enter storage passcode';
    input.autocomplete = 'current-password';
    input.setAttribute('aria-label', 'Storage passcode');

    const actions = document.createElement('div');
    actions.className = 'passcode-card-actions';

    const unlockBtn = document.createElement('button');
    unlockBtn.type = 'submit';
    unlockBtn.className = 'action-btn primary-action-btn passcode-unlock-btn';
    unlockBtn.textContent = 'Unlock & Continue';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'action-btn passcode-cancel-btn';
    cancelBtn.textContent = 'Cancel';

    const errorEl = document.createElement('div');
    errorEl.className = 'passcode-card-error hidden';
    errorEl.setAttribute('role', 'alert');

    const statusEl = document.createElement('div');
    statusEl.className = 'passcode-card-status hidden';

    actions.appendChild(unlockBtn);
    actions.appendChild(cancelBtn);
    form.appendChild(input);
    form.appendChild(actions);

    contentDiv.appendChild(title);
    contentDiv.appendChild(targetEl);
    contentDiv.appendChild(form);
    contentDiv.appendChild(errorEl);
    contentDiv.appendChild(statusEl);
    msgDiv.appendChild(contentDiv);

    stageOutHero();
    chatBox.appendChild(msgDiv);
    chatBox.scrollTop = chatBox.scrollHeight;
    setTimeout(() => input.focus(), 20);

    const setCardDisabled = (disabled) => {
        input.disabled = disabled;
        unlockBtn.disabled = disabled;
        cancelBtn.disabled = disabled;
    };

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const passcode = input.value;
        if (!passcode) {
            errorEl.textContent = 'Enter passcode to unlock storage.';
            errorEl.classList.remove('hidden');
            input.focus();
            return;
        }

        errorEl.textContent = '';
        errorEl.classList.add('hidden');
        setCardDisabled(true);
        userInput.disabled = true;
        sendBtn.disabled = true;
        setStatus('PROCESSING');

        try {
            authPromptDismissed = false;
            const res = await apiFetch(`${API_BASE}/api/storage/unlock`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    passcode,
                    challenge_id: challengeId,
                    session_id: targetSessionId
                })
            });

            let resData = null;
            try {
                resData = await res.json();
            } catch (_) {
                resData = null;
            }

            if (!res.ok && !(resData && resData.unlocked)) {
                const detail = (resData && (resData.detail || resData.response)) || (
                    res.status === 429
                        ? 'Too many failed passcode attempts. Try again later.'
                        : 'Invalid passcode.'
                );
                errorEl.textContent = detail;
                errorEl.classList.remove('hidden');
                setCardDisabled(false);
                input.value = '';
                input.focus();
                setStatus('IDLE');
                return;
            }

            const unlockToken = (resData && resData.token) || res.headers.get('X-Pixie-Storage-Unlock') || '';
            if (unlockToken) {
                setStoredStorageUnlockToken(unlockToken);
            }

            form.classList.add('hidden');
            statusEl.textContent = 'Storage unlocked.';
            statusEl.classList.remove('hidden');

            if (resData) {
                const activeContent = getAssistantContent(activeAssistantTurn);
                if (activeContent && String(activeContent.textContent || '').trim()) {
                    prepareAssistantTurn('PROCESSING');
                }
                handleAssistantResponsePayload(resData, targetSessionId);
            } else {
                setStatus('IDLE');
            }
        } catch (err) {
            console.error('Error unlocking storage:', err);
            errorEl.textContent = 'Failed to reach backend to unlock storage.';
            errorEl.classList.remove('hidden');
            setCardDisabled(false);
            setStatus('ERROR');
            setTimeout(() => setStatus('IDLE'), 2000);
        } finally {
            userInput.disabled = false;
            sendBtn.disabled = false;
            if (form.classList.contains('hidden')) {
                focusComposerIfDesktop();
            }
        }
    });

    cancelBtn.addEventListener('click', async () => {
        setCardDisabled(true);
        setStatus('PROCESSING');
        try {
            const res = await apiFetch(`${API_BASE}/api/storage/cancel`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    challenge_id: challengeId,
                    session_id: targetSessionId
                })
            });
            const data = res.ok ? await res.json() : { response: 'Storage access cancelled.' };
            form.classList.add('hidden');
            statusEl.textContent = 'Cancelled.';
            statusEl.classList.remove('hidden');
            appendMessage(data.response || 'Storage access cancelled.', 'system');
        } catch (_) {
            form.classList.add('hidden');
            statusEl.textContent = 'Cancelled.';
            statusEl.classList.remove('hidden');
            appendMessage('Storage access cancelled.', 'system');
        } finally {
            setStatus('IDLE');
            focusComposerIfDesktop();
        }
    });
}

function deriveCalendarPreviewFromAction(actionRequired) {
    if (!actionRequired || typeof actionRequired !== 'object') return null;
    if (actionRequired.calendar_preview && typeof actionRequired.calendar_preview === 'object') {
        return actionRequired.calendar_preview;
    }
    const toolName = String(actionRequired.tool_name || '');
    if (!['create_event', 'update_event', 'delete_event'].includes(toolName)) {
        return null;
    }
    const args = actionRequired.arguments && typeof actionRequired.arguments === 'object' ? actionRequired.arguments : {};
    const rawStart = args.start_iso || args.start || '';
    const rawEnd = args.end_iso || args.end || '';
    let dateStr = '—';
    let timeStr = '—';
    let durationStr = '—';
    if (rawStart) {
        const dStart = new Date(rawStart);
        if (!Number.isNaN(dStart.getTime())) {
            dateStr = dStart.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
            timeStr = dStart.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
            if (rawEnd) {
                const dEnd = new Date(rawEnd);
                if (!Number.isNaN(dEnd.getTime())) {
                    const mins = Math.round((dEnd.getTime() - dStart.getTime()) / 60000);
                    if (mins > 0) {
                        const h = Math.floor(mins / 60);
                        const m = mins % 60;
                        durationStr = h && m ? `${h}h ${m}m` : h ? `${h}h` : `${m} min`;
                    }
                }
            }
        } else {
            dateStr = String(rawStart);
        }
    }
    return {
        title: args.title || (toolName === 'delete_event' ? 'Delete Calendar Event' : 'Calendar Event'),
        date: dateStr,
        start_time: timeStr,
        duration: durationStr,
        location: args.location || '—',
        status: 'PENDING_CONFIRMATION'
    };
}

function appendConfirmationCard(actionRequired) {
    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');

    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content', 'confirmation-card');

    const calendarPreview = deriveCalendarPreviewFromAction(actionRequired);
    const btnContainer = document.createElement('div');
    btnContainer.classList.add('confirmation-buttons');
    btnContainer.style.marginTop = '15px';

    const allowBtn = document.createElement('button');
    allowBtn.classList.add('action-btn');

    const rejectBtn = document.createElement('button');
    rejectBtn.classList.add('action-btn', 'danger-btn');

    if (calendarPreview) {
        const previewEl = buildCalendarPreviewElement(calendarPreview, { standalone: false });
        if (previewEl) contentDiv.appendChild(previewEl);
        allowBtn.classList.add('primary-action-btn');
        allowBtn.textContent = actionRequired.tool_name === 'create_event' ? 'Confirm & Create' : 'Confirm';
        rejectBtn.textContent = 'Cancel';
    } else {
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

        contentDiv.appendChild(header);
        contentDiv.appendChild(params);
        allowBtn.textContent = 'Allow';
        rejectBtn.textContent = 'Reject';
    }

    btnContainer.appendChild(allowBtn);
    btnContainer.appendChild(rejectBtn);
    contentDiv.appendChild(btnContainer);
    msgDiv.appendChild(contentDiv);
    chatBox.appendChild(msgDiv);
    scrollChatToBottom(false);

    const handleConfirm = async (approved) => {
        allowBtn.disabled = true;
        rejectBtn.disabled = true;
        userInput.disabled = true;
        sendBtn.disabled = true;
        setStatus('PROCESSING');

        try {
            authPromptDismissed = false;
            await ensureActiveSession({ loadHistory: false });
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
                    handleAssistantResponsePayload(
                        {
                            response: data.response,
                            spoken_response: data.spoken_response || data.response
                        },
                        currentSessionId
                    );
                    return;
                }
                throw new Error(`HTTP error! status: ${response.status}`);
            }

            const data = await response.json();
            handleAssistantResponsePayload(data, currentSessionId);
        } catch (error) {
            console.error('Error in confirmation:', error);
            setStatus('ERROR');
            appendMessage('Error: Confirmation request failed.', 'system');
            setTimeout(() => setStatus('IDLE'), 2000);
        } finally {
            userInput.disabled = false;
            sendBtn.disabled = false;
            focusComposerIfDesktop();
        }
    };

    allowBtn.addEventListener('click', () => handleConfirm(true));
    rejectBtn.addEventListener('click', () => handleConfirm(false));
}

function appendRetryableErrorMessage(originalText, isVoice, error, targetTurn = null) {
    if (!chatBox) return null;
    const isTimeout = Boolean(error && (error.isTimeout || error.name === 'AbortError'));
    const statusMessage = isTimeout
        ? 'Request timed out after 90 seconds while waiting for a response or tool call.'
        : 'Temporary connection issue while P.I.X.I.E. was processing your request. Click Retry to send again.';

    const canReuseTurn = Boolean(
        targetTurn &&
        targetTurn.parentNode === chatBox &&
        getAssistantContent(targetTurn) &&
        !String(getAssistantContent(targetTurn).textContent || '').trim()
    );
    const msgDiv = canReuseTurn ? targetTurn : document.createElement('div');
    if (canReuseTurn) {
        msgDiv.classList.add('retryable-error-msg');
    } else {
        msgDiv.classList.add('message', 'system-msg', 'retryable-error-msg');
    }

    const contentDiv = canReuseTurn ? getAssistantContent(msgDiv) : document.createElement('div');
    if (canReuseTurn) {
        contentDiv.innerHTML = '';
    } else {
        contentDiv.classList.add('message-content');
    }

    const statusSpanEl = document.createElement('span');
    statusSpanEl.textContent = `${statusMessage} `;
    contentDiv.appendChild(statusSpanEl);

    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.classList.add('action-btn', 'retry-request-btn');
    retryBtn.textContent = 'Retry';
    retryBtn.addEventListener('click', () => {
        if (canReuseTurn && msgDiv === activeAssistantTurn) {
            msgDiv.classList.remove('retryable-error-msg');
            contentDiv.innerHTML = '';
            contentDiv.textContent = '';
        } else if (typeof msgDiv.remove === 'function') {
            msgDiv.remove();
        }
        sendMessage(isVoice, { textOverride: originalText, skipUserAppend: true });
    });
    contentDiv.appendChild(retryBtn);

    if (!canReuseTurn) {
        msgDiv.appendChild(contentDiv);
        chatBox.appendChild(msgDiv);
    }
    scrollChatToBottom();
    return msgDiv;
}

async function sendMessage(isVoice = false, retryOptions = null) {
    if (isSystemHalted) return;
    const rawText =
        retryOptions && typeof retryOptions.textOverride === 'string'
            ? retryOptions.textOverride
            : userInput.value;
    const text = rawText.trim();
    if (!text) return;

    // Interruption support for typed text
    if (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0) {
        interruptSpeech({ nextState: 'INTERRUPTED', resumeIdleMs: 0 });
    }

    userSentMessageInSession = true;
    pendingGreetingText = null;
    lastSubmittedPromptText = text;
    lastSubmittedIsVoice = Boolean(isVoice);
    const shouldAppendUser = !(retryOptions && retryOptions.skipUserAppend);
    let userMsgDiv = null;
    let responseTurn = null;
    const activeContent = getAssistantContent(activeAssistantTurn);
    const hasEmptyDockedTurn = Boolean(
        activeAssistantTurn &&
        activeAssistantTurn.parentNode === chatBox &&
        (!activeContent || !String(activeContent.textContent || '').trim())
    );

    if (shouldAppendUser) {
        if (hasEmptyDockedTurn && typeof chatBox.insertBefore === 'function') {
            userMsgDiv = document.createElement('div');
            userMsgDiv.classList.add('message', 'user-msg');
            const uContent = document.createElement('div');
            uContent.classList.add('message-content');
            uContent.textContent = text;
            userMsgDiv.appendChild(uContent);
            if (typeof userMsgDiv.setAttribute === 'function') userMsgDiv.setAttribute('data-local-pending', 'true');
            if (userMsgDiv.dataset) userMsgDiv.dataset.localPending = 'true';
            chatBox.insertBefore(userMsgDiv, activeAssistantTurn);
            responseTurn = activeAssistantTurn;
            scrollChatToBottom(true);
        } else {
            userMsgDiv = appendMessage(text, 'user', { localPending: true });
            scrollChatToBottom(true);
            responseTurn = prepareAssistantTurn('THINKING');
        }
        userInput.value = '';
    } else {
        responseTurn = prepareAssistantTurn('THINKING');
    }

    // Disable input while waiting
    userInput.disabled = true;
    sendBtn.disabled = true;

    setStatus('THINKING');

    const endpoint = isVoice ? '/voice' : '/chat';
    isTurnInFlight = true;

    try {
        authPromptDismissed = false;
        await ensureActiveSession({ loadHistory: false });
        const response = await apiFetch(
            `${API_BASE}${endpoint}`,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({
                    message: text,
                    session_id: currentSessionId
                }),
                timeoutMs: CHAT_REQUEST_TIMEOUT_MS
            }
        );

        if (!response.ok) {
            if (response.status === 429) {
                const data = await response.json();
                handleAssistantResponsePayload(
                    {
                        response: data.response,
                        spoken_response: data.spoken_response || data.response
                    },
                    currentSessionId
                );
                return;
            }
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();
        lastSyncedMessageCount += 2;
        handleAssistantResponsePayload(data, currentSessionId); // This transitions to SPEAKING and then IDLE
    } catch (error) {
        console.error('Error connecting to backend:', error);
        setStatus('ERROR');
        appendRetryableErrorMessage(text, isVoice, error, responseTurn);
        setTimeout(() => setStatus('IDLE'), 2000);
    } finally {
        isTurnInFlight = false;
        if (userMsgDiv) {
            if (typeof userMsgDiv.removeAttribute === 'function') {
                userMsgDiv.removeAttribute('data-local-pending');
            }
            if (userMsgDiv.dataset) {
                delete userMsgDiv.dataset.localPending;
            }
        }
        // Re-enable input
        userInput.disabled = false;
        sendBtn.disabled = false;
        focusComposerIfDesktop();
    }
}

sendBtn.addEventListener('click', () => {
    if (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0) {
        interruptSpeech({ nextState: 'INTERRUPTED' });
        return;
    }
    sendMessage(false);
});
userInput.addEventListener('keydown', (e) => {
    if (isSystemHalted) return;
    const k = (e && e.key) || '';
    const isModifierOnly =
        k === 'Shift' ||
        k === 'Control' ||
        k === 'Alt' ||
        k === 'Meta' ||
        k === 'CapsLock' ||
        k === 'Tab' ||
        k === 'Escape';
    if (!isModifierOnly && (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0)) {
        interruptSpeech({ nextState: 'INTERRUPTED', resumeIdleMs: 0 });
    }
});
userInput.addEventListener('input', () => {
    if (isSystemHalted) return;
    if (String(userInput.value || '').trim()) {
        if (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0) {
            interruptSpeech({ nextState: 'INTERRUPTED', resumeIdleMs: 0 });
        }
        if (!isOrbDockedLeft) {
            prepareAssistantTurn('LISTENING');
        } else if (
            currentState !== 'LISTENING' &&
            currentState !== 'THINKING' &&
            currentState !== 'PROCESSING'
        ) {
            setStatus('LISTENING');
        }
    } else if (isChatConversationEmpty() && !isRecording && isOrbDockedLeft) {
        returnLiveOrbToCenter();
    }
});
userInput.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') {
        sendMessage(false);
    }
});

async function uploadSelectedFileToMac(file) {
    if (!file) return;
    userSentMessageInSession = true;
    pendingGreetingText = null;
    stageOutHero();
    appendMessage(`Send file to Mac: ${file.name} (${formatAttachmentBytes(file.size)})`, 'user');
    const uploadTurn = prepareAssistantTurn('PROCESSING');
    if (attachFileBtn) attachFileBtn.disabled = true;

    try {
        const formData = new FormData();
        formData.append('file', file, file.name);
        formData.append('target_device', 'mac');
        formData.append('destination_dir', 'Downloads');

        const res = await apiFetch(
            `${API_BASE}/files/upload-to-device`,
            {
                method: 'POST',
                body: formData,
                timeoutMs: CHAT_REQUEST_TIMEOUT_MS
            }
        );

        let payload = null;
        try {
            payload = await res.json();
        } catch (_) {
            payload = null;
        }

        if (!res.ok) {
            const detail = (payload && payload.detail) || `Upload failed with status ${res.status}`;
            const uploadErr = new Error(detail);
            if (payload && payload.device_offline) {
                uploadErr.deviceOffline = payload.device_offline;
            }
            throw uploadErr;
        }

        const savedName = (payload && payload.filename) || file.name;
        const sizeLabel = formatAttachmentBytes((payload && payload.size_bytes) || file.size);
        const successText = `Saved '${savedName}' (${sizeLabel}) to ~/Downloads on your Mac.`;
        const contentDiv = getAssistantContent(uploadTurn);
        if (contentDiv) {
            contentDiv.textContent = successText;
        } else {
            appendMessage(successText, 'system');
        }
        scrollChatToBottom(false);
        setStatus('IDLE');
    } catch (err) {
        console.error('File upload to Mac failed:', err);
        setStatus('ERROR');
        const errText = `Failed to send '${file.name}' to your Mac: ${err && err.message ? err.message : 'Connection failed.'}`;
        const contentDiv = getAssistantContent(uploadTurn);
        if (contentDiv) {
            contentDiv.textContent = errText;
        } else {
            appendMessage(errText, 'system');
        }
        const offlineInfo =
            (err && err.deviceOffline) ||
            extractOfflineDeviceInfo(null, err && err.message ? err.message : '');
        if (offlineInfo) {
            appendDeviceOfflineCard(
                offlineInfo,
                '',
                false,
                () => uploadSelectedFileToMac(file),
                { file, destinationDir: 'Downloads' }
            );
        }
        scrollChatToBottom(false);
        setTimeout(() => setStatus('IDLE'), 2000);
    } finally {
        if (attachFileBtn) attachFileBtn.disabled = false;
        if (fileUploadInput) fileUploadInput.value = '';
    }
}

if (attachFileBtn && fileUploadInput) {
    attachFileBtn.addEventListener('click', () => {
        fileUploadInput.click();
    });
    fileUploadInput.addEventListener('change', (e) => {
        const files = e && e.target && e.target.files;
        if (files && files[0]) {
            uploadSelectedFileToMac(files[0]);
        }
    });
}

// --------------------------------------------------
// Usage & Token Governor Popover Logic
// --------------------------------------------------

const usageToggleBtn = document.getElementById('usage-toggle-btn');
const usageDashboard = document.getElementById('usage-dashboard');
const closeUsageBtn = document.getElementById('close-usage-btn');

let dashboardInterval = null;
let isDashboardVisible = false;
let activeDrawerTab = 'telemetry';

function setDrawerTab(tabName) {
    const nextTab =
        tabName === 'tasks' ? 'tasks' : tabName === 'memory' ? 'memory' : 'telemetry';
    activeDrawerTab = nextTab;
    const telemetryTabBtn = document.getElementById('drawer-tab-telemetry');
    const tasksTabBtn = document.getElementById('drawer-tab-tasks');
    const memoryTabBtn = document.getElementById('drawer-tab-memory');
    const telemetryPanel = document.getElementById('drawer-telemetry-panel');
    const tasksPanel = document.getElementById('drawer-tasks-panel');
    const memoryPanel = document.getElementById('drawer-memory-panel');

    if (telemetryTabBtn) {
        telemetryTabBtn.classList.toggle('is-active', nextTab === 'telemetry');
        if (typeof telemetryTabBtn.setAttribute === 'function') {
            telemetryTabBtn.setAttribute('aria-selected', nextTab === 'telemetry' ? 'true' : 'false');
        }
    }
    if (tasksTabBtn) {
        tasksTabBtn.classList.toggle('is-active', nextTab === 'tasks');
        if (typeof tasksTabBtn.setAttribute === 'function') {
            tasksTabBtn.setAttribute('aria-selected', nextTab === 'tasks' ? 'true' : 'false');
        }
    }
    if (memoryTabBtn) {
        memoryTabBtn.classList.toggle('is-active', nextTab === 'memory');
        if (typeof memoryTabBtn.setAttribute === 'function') {
            memoryTabBtn.setAttribute('aria-selected', nextTab === 'memory' ? 'true' : 'false');
        }
    }
    if (telemetryPanel && telemetryPanel.classList) {
        telemetryPanel.classList.toggle('hidden', nextTab !== 'telemetry');
    }
    if (tasksPanel && tasksPanel.classList) {
        tasksPanel.classList.toggle('hidden', nextTab !== 'tasks');
    }
    if (memoryPanel && memoryPanel.classList) {
        memoryPanel.classList.toggle('hidden', nextTab !== 'memory');
    }
    if (nextTab === 'tasks' && typeof updateTaskCentre === 'function') {
        updateTaskCentre();
    } else if (nextTab === 'memory' && typeof updateMemoryPanel === 'function') {
        updateMemoryPanel();
    }
}

function setUsagePopoverVisible(visible) {
    isDashboardVisible = Boolean(visible);
    if (usageToggleBtn && typeof usageToggleBtn.setAttribute === 'function') {
        usageToggleBtn.setAttribute('aria-expanded', isDashboardVisible ? 'true' : 'false');
    }
    if (!usageDashboard || !usageDashboard.classList) return;

    if (isDashboardVisible) {
        if (sessionSidebar && sessionSidebar.classList) {
            sessionSidebar.classList.add('hidden');
        }
        usageDashboard.classList.remove('hidden');
        updateDashboard();
        fetchTtsVoices();
        if (typeof updateTaskCentre === 'function') {
            updateTaskCentre();
        }
        if (activeDrawerTab === 'memory' && typeof updateMemoryPanel === 'function') {
            updateMemoryPanel();
        }
        if (dashboardInterval) clearInterval(dashboardInterval);
        dashboardInterval = setInterval(() => {
            updateDashboard();
            if (typeof updateTaskCentre === 'function') {
                updateTaskCentre();
            }
        }, 5000);
    } else {
        usageDashboard.classList.add('hidden');
        if (dashboardInterval) {
            clearInterval(dashboardInterval);
            dashboardInterval = null;
        }
    }
}

function renderTaskCentreDevices(snapshot) {
    const devicesEl = document.getElementById('task-centre-devices');
    if (!devicesEl) return;
    const devices = snapshot && Array.isArray(snapshot.devices) ? snapshot.devices : [];
    devicesEl.innerHTML = '';
    if (!devices.length) {
        const empty = document.createElement('div');
        empty.className = 'history-empty';
        empty.textContent = 'NO REGISTERED DEVICES';
        devicesEl.appendChild(empty);
        return;
    }
    for (const dev of devices) {
        const chip = document.createElement('div');
        chip.className = `task-device-chip${dev.online ? ' is-online' : ''}`;

        const main = document.createElement('div');
        main.className = 'task-device-chip-main';
        const dot = document.createElement('span');
        dot.className = 'task-device-dot';
        const name = document.createElement('span');
        name.className = 'task-device-name';
        name.textContent = String(dev.device_id || 'device').toUpperCase();
        main.appendChild(dot);
        main.appendChild(name);

        const meta = document.createElement('span');
        meta.className = 'task-device-meta';
        const stateLabel = dev.online ? 'ONLINE' : `OFFLINE · ${formatRelativeLastSeen(dev.last_seen)}`;
        const queueLabel = dev.queued_count > 0 ? ` · ${dev.queued_count} QUEUED` : '';
        meta.textContent = `${stateLabel}${queueLabel}`;

        chip.appendChild(main);
        chip.appendChild(meta);
        devicesEl.appendChild(chip);
    }
}

function renderTaskCentreList(tasksData) {
    const listEl = document.getElementById('task-centre-list');
    const summaryEl = document.getElementById('task-centre-summary');
    const badgeEl = document.getElementById('tasks-tab-badge');
    const counts = (tasksData && tasksData.counts) || {};
    const activeCount =
        (Number(counts.RUNNING) || 0) +
        (Number(counts.WAITING_APPROVAL) || 0) +
        (Number(counts.QUEUED_DEVICE) || 0);

    if (badgeEl) {
        badgeEl.textContent = String(activeCount);
        if (badgeEl.classList) {
            badgeEl.classList.toggle('hidden', activeCount <= 0);
        }
    }
    if (summaryEl) {
        summaryEl.textContent = activeCount > 0 ? `${activeCount} ACTIVE` : 'ALL CLEAR';
    }
    if (!listEl) return;

    const tasks = tasksData && Array.isArray(tasksData.tasks) ? tasksData.tasks : [];
    listEl.innerHTML = '';
    if (!tasks.length) {
        const empty = document.createElement('div');
        empty.className = 'history-empty';
        empty.textContent = 'NO RECENT TASKS';
        listEl.appendChild(empty);
        return;
    }

    for (const task of tasks) {
        const card = document.createElement('div');
        card.className = 'task-item-card';

        const header = document.createElement('div');
        header.className = 'task-item-header';
        const titleEl = document.createElement('span');
        titleEl.className = 'task-item-title';
        titleEl.textContent = String(task.title || 'Task');
        const statusEl = document.createElement('span');
        const st = String(task.status || 'COMPLETED').toUpperCase();
        const isActive = st === 'RUNNING' || st === 'WAITING_APPROVAL' || st === 'QUEUED_DEVICE';
        statusEl.className = `task-item-status${isActive ? ' is-active' : ''}`;
        statusEl.textContent = st;
        header.appendChild(titleEl);
        header.appendChild(statusEl);
        card.appendChild(header);

        if (task.detail) {
            const metaEl = document.createElement('div');
            metaEl.className = 'task-item-meta';
            metaEl.textContent = String(task.detail);
            card.appendChild(metaEl);
        }

        if (task.can_retry || task.can_cancel) {
            const actionsEl = document.createElement('div');
            actionsEl.className = 'task-item-actions';
            if (task.can_retry) {
                const retryBtn = document.createElement('button');
                retryBtn.type = 'button';
                retryBtn.className = 'connection-action-btn primary-action-btn';
                retryBtn.textContent = 'Retry';
                retryBtn.addEventListener('click', async () => {
                    retryBtn.disabled = true;
                    try {
                        await apiFetch(
                            `${API_BASE}/api/tasks/${encodeURIComponent(task.id)}/retry`,
                            { method: 'POST' },
                            false
                        );
                    } finally {
                        await updateTaskCentre();
                    }
                });
                actionsEl.appendChild(retryBtn);
            }
            if (task.can_cancel) {
                const cancelBtn = document.createElement('button');
                cancelBtn.type = 'button';
                cancelBtn.className = 'connection-action-btn';
                cancelBtn.textContent = 'Cancel';
                cancelBtn.addEventListener('click', async () => {
                    cancelBtn.disabled = true;
                    try {
                        await apiFetch(
                            `${API_BASE}/api/tasks/${encodeURIComponent(task.id)}/cancel`,
                            { method: 'POST' },
                            false
                        );
                    } finally {
                        await updateTaskCentre();
                    }
                });
                actionsEl.appendChild(cancelBtn);
            }
            card.appendChild(actionsEl);
        }

        listEl.appendChild(card);
    }
}

function formatAutomationTriggerLabel(defn) {
    const trig = defn && defn.trigger_definition ? defn.trigger_definition : {};
    const cfg = trig.configuration || {};
    if (trig.type === 'state') {
        const dev = cfg.device_id ? String(cfg.device_id).toUpperCase() : 'ANY DEVICE';
        return `Event: ${dev} ${cfg.event || 'device_online'}`;
    }
    if (cfg.type === 'daily') {
        return `Daily ${cfg.time || '08:00'} (${cfg.timezone || 'UTC'})`;
    }
    if (cfg.type === 'weekly') {
        const days = Array.isArray(cfg.days) ? cfg.days.map((d) => d.slice(0, 3)).join(', ') : '';
        return `Weekly ${days} ${cfg.time || '08:00'}`;
    }
    if (cfg.type === 'exact') {
        return `Once @ ${cfg.timestamp || ''}`;
    }
    return String(trig.type || 'trigger');
}

function renderAutomationsList(data) {
    const listEl = document.getElementById('automations-list');
    const summaryEl = document.getElementById('automations-summary');
    const automations = data && Array.isArray(data.automations) ? data.automations : [];
    if (summaryEl) {
        summaryEl.textContent = `${automations.length} RULE${automations.length === 1 ? '' : 'S'}`;
    }
    if (!listEl) return;
    listEl.innerHTML = '';
    if (!automations.length) {
        const empty = document.createElement('div');
        empty.className = 'history-empty';
        empty.textContent = 'NO AUTOMATIONS CONFIGURED';
        listEl.appendChild(empty);
        return;
    }

    for (const rule of automations) {
        const card = document.createElement('div');
        card.className = 'task-item-card';

        const header = document.createElement('div');
        header.className = 'task-item-header';
        const titleEl = document.createElement('span');
        titleEl.className = 'task-item-title';
        titleEl.textContent = String(rule.name || 'Automation');
        const statusEl = document.createElement('span');
        const isEnabled = Boolean(rule.enabled);
        statusEl.className = `task-item-status${isEnabled ? ' is-active' : ''}`;
        statusEl.textContent = isEnabled ? 'ENABLED' : 'DISABLED';
        header.appendChild(titleEl);
        header.appendChild(statusEl);
        card.appendChild(header);

        const metaEl = document.createElement('div');
        metaEl.className = 'task-item-meta';
        const latest = rule.latest_execution && rule.latest_execution.status
            ? ` · Last: ${rule.latest_execution.status}`
            : '';
        metaEl.textContent = `${formatAutomationTriggerLabel(rule)}${latest}`;
        card.appendChild(metaEl);

        const actionsEl = document.createElement('div');
        actionsEl.className = 'task-item-actions';

        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = 'connection-action-btn';
        toggleBtn.textContent = isEnabled ? 'Disable' : 'Enable';
        toggleBtn.addEventListener('click', async () => {
            toggleBtn.disabled = true;
            try {
                await apiFetch(
                    `${API_BASE}/api/automations/${encodeURIComponent(rule.automation_id)}`,
                    {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ enabled: !isEnabled })
                    },
                    false
                );
            } finally {
                await updateAutomationsPanel();
            }
        });

        const deleteBtn = document.createElement('button');
        deleteBtn.type = 'button';
        deleteBtn.className = 'connection-action-btn';
        deleteBtn.textContent = 'Delete';
        deleteBtn.addEventListener('click', async () => {
            deleteBtn.disabled = true;
            try {
                await apiFetch(
                    `${API_BASE}/api/automations/${encodeURIComponent(rule.automation_id)}`,
                    { method: 'DELETE' },
                    false
                );
            } finally {
                await updateAutomationsPanel();
            }
        });

        actionsEl.appendChild(toggleBtn);
        actionsEl.appendChild(deleteBtn);
        card.appendChild(actionsEl);
        listEl.appendChild(card);
    }
}

async function updateAutomationsPanel() {
    try {
        const res = await apiFetch(`${API_BASE}/api/automations`, {}, false);
        if (res && res.ok) {
            const data = await res.json();
            renderAutomationsList(data);
        }
    } catch (_) {
        // Ignore offline errors
    }
}

async function createAutomationPreset(presetKind) {
    let tz = 'UTC';
    try {
        tz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    } catch (_) {
        tz = 'UTC';
    }
    const payload =
        presetKind === 'mac_online_briefing'
            ? {
                  name: 'On Mac Online → Daily Briefing',
                  description: 'Runs safe daily briefing when Mac device worker comes online',
                  trigger_definition: {
                      type: 'state',
                      configuration: {
                          source: 'device_relay',
                          event: 'device_online',
                          device_id: 'mac',
                          cooldown_seconds: 300
                      }
                  },
                  workflow_definition: {
                      steps: [
                          {
                              step_id: 'briefing',
                              tool_name: 'daily_briefing',
                              arguments: {},
                              dependencies: []
                          }
                      ]
                  },
                  enabled: true
              }
            : {
                  name: 'Morning Briefing (08:00)',
                  description: 'Runs safe daily briefing every morning at 08:00',
                  trigger_definition: {
                      type: 'time',
                      configuration: {
                          type: 'daily',
                          time: '08:00',
                          timezone: tz
                      }
                  },
                  workflow_definition: {
                      steps: [
                          {
                              step_id: 'briefing',
                              tool_name: 'daily_briefing',
                              arguments: {},
                              dependencies: []
                          }
                      ]
                  },
                  enabled: true
              };

    const res = await apiFetch(
        `${API_BASE}/api/automations`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        },
        false
    );
    if (res && res.ok) {
        await updateAutomationsPanel();
        return true;
    }
    return false;
}

async function updateTaskCentre() {
    try {
        const [tasksRes, devicesRes, automationsRes] = await Promise.all([
            apiFetch(`${API_BASE}/api/tasks`, {}, false),
            apiFetch(`${API_BASE}/api/devices/status`, {}, false),
            apiFetch(`${API_BASE}/api/automations`, {}, false)
        ]);
        if (tasksRes && tasksRes.ok) {
            const tasksData = await tasksRes.json();
            renderTaskCentreList(tasksData);
        }
        if (devicesRes && devicesRes.ok) {
            const devicesData = await devicesRes.json();
            renderTaskCentreDevices(devicesData);
        }
        if (automationsRes && automationsRes.ok) {
            const autoData = await automationsRes.json();
            renderAutomationsList(autoData);
        }
    } catch (_) {
        // Ignore background refresh failures in offline environments
    }
}

function appendDailyBriefingCard(briefing) {
    if (!chatBox || !briefing || typeof briefing !== 'object') return null;
    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg');

    const card = document.createElement('div');
    card.classList.add('message-content', 'daily-briefing-card');

    const header = document.createElement('div');
    header.className = 'calendar-preview-header';
    const titleEl = document.createElement('span');
    titleEl.className = 'calendar-preview-title';
    titleEl.textContent = 'Daily Briefing';
    const badgeEl = document.createElement('span');
    badgeEl.className = 'calendar-preview-status';
    badgeEl.textContent = briefing.generated_at
        ? String(briefing.generated_at).slice(11, 16)
        : 'LIVE';
    header.appendChild(titleEl);
    header.appendChild(badgeEl);
    card.appendChild(header);

    const summaryEl = document.createElement('p');
    summaryEl.className = 'briefing-summary-text';
    summaryEl.textContent = String(briefing.spoken_summary || 'Daily briefing ready.');
    card.appendChild(summaryEl);

    const grid = document.createElement('div');
    grid.className = 'briefing-sections-grid';

    const addSection = (label, sec, rows, emptyText) => {
        const box = document.createElement('div');
        box.className = 'briefing-section';
        const secHead = document.createElement('div');
        secHead.className = 'briefing-section-header';
        const secTitle = document.createElement('span');
        secTitle.className = 'briefing-section-title';
        secTitle.textContent = label;
        const secMeta = document.createElement('span');
        secMeta.className = 'briefing-section-meta';
        if (!sec || sec.status !== 'available') {
            secMeta.textContent = 'UNAVAILABLE';
        } else {
            const countVal =
                sec.count !== undefined
                    ? Number(sec.count) || 0
                    : Number(sec.queued_count || 0);
            secMeta.textContent = String(countVal);
        }
        secHead.appendChild(secTitle);
        secHead.appendChild(secMeta);
        box.appendChild(secHead);

        if (!sec || sec.status !== 'available') {
            const note = document.createElement('div');
            note.className = 'briefing-empty';
            note.textContent = emptyText || 'Source unavailable right now.';
            box.appendChild(note);
        } else if (!rows.length) {
            const note = document.createElement('div');
            note.className = 'briefing-empty';
            note.textContent = emptyText || 'None';
            box.appendChild(note);
        } else {
            const ul = document.createElement('ul');
            ul.className = 'briefing-item-list';
            rows.slice(0, 4).forEach((text) => {
                const li = document.createElement('li');
                li.textContent = text;
                ul.appendChild(li);
            });
            box.appendChild(ul);
        }
        grid.appendChild(box);
    };

    const calEvents = (briefing.calendar && Array.isArray(briefing.calendar.events)
        ? briefing.calendar.events
        : []
    ).map((ev) => `${ev.title || 'Event'}${ev.start_date ? ` (${String(ev.start_date).slice(11, 16) || ev.start_date})` : ''}`);
    addSection(
        'Calendar',
        briefing.calendar,
        calEvents,
        briefing.calendar && briefing.calendar.status === 'available'
            ? 'No events scheduled.'
            : 'Calendar unavailable on this host.'
    );

    const rems = (briefing.reminders && Array.isArray(briefing.reminders.reminders)
        ? briefing.reminders.reminders
        : []
    ).map((r) => `${r.title || 'Reminder'}${r.priority ? ` [${r.priority}]` : ''}`);
    addSection(
        'Reminders',
        briefing.reminders,
        rems,
        briefing.reminders && briefing.reminders.status === 'available'
            ? 'No open reminders.'
            : 'Reminders unavailable on this host.'
    );

    const mails = (briefing.emails && Array.isArray(briefing.emails.messages)
        ? briefing.emails.messages
        : []
    ).map((m) => `${m.subject || '(No subject)'}${m.from ? ` — ${m.from}` : ''}`);
    addSection(
        'Unread Gmail',
        briefing.emails,
        mails,
        briefing.emails && briefing.emails.status === 'available'
            ? 'Inbox clear.'
            : 'Gmail not connected.'
    );

    const qItems = (briefing.tasks && Array.isArray(briefing.tasks.items)
        ? briefing.tasks.items
        : []
    ).map((t) => `${t.summary || t.action || 'Task'} [${t.status || 'QUEUED'}]`);
    addSection(
        'Device Queue',
        briefing.tasks,
        qItems,
        'No queued device transfers.'
    );

    card.appendChild(grid);
    msgDiv.appendChild(card);

    stageOutHero();
    chatBox.appendChild(msgDiv);
    scrollChatToBottom(true);
    return msgDiv;
}

async function runDailyBriefing() {
    const btn = document.getElementById('daily-briefing-btn');
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'Loading...';
    }
    try {
        const res = await apiFetch(`${API_BASE}/api/briefing`, {}, false);
        if (!res.ok) throw new Error(`Briefing failed (${res.status})`);
        const briefing = await res.json();
        appendDailyBriefingCard(briefing);
        if (typeof setUsagePopoverVisible === 'function' && isDashboardVisible) {
            setUsagePopoverVisible(false);
        }
        const spoken = briefing && briefing.spoken_summary ? String(briefing.spoken_summary) : '';
        if (spoken && VOICE_CONFIG.enabled !== false) {
            speakText(spoken);
        }
        return briefing;
    } catch (err) {
        appendMessage(
            `Daily Briefing failed: ${err && err.message ? err.message : 'Unable to reach server.'}`,
            'system'
        );
        return null;
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = 'Daily Briefing';
        }
    }
}

function renderMemoryList(data) {
    const listEl = document.getElementById('memory-list');
    const countEl = document.getElementById('memory-panel-count');
    const memories = data && Array.isArray(data.memories) ? data.memories : [];
    if (countEl) {
        countEl.textContent = `${memories.length} FACT${memories.length === 1 ? '' : 'S'}`;
    }
    if (!listEl) return;
    listEl.innerHTML = '';
    if (!memories.length) {
        const empty = document.createElement('div');
        empty.className = 'history-empty';
        empty.textContent = 'NO STORED FACTS';
        listEl.appendChild(empty);
        return;
    }

    for (const mem of memories) {
        const card = document.createElement('div');
        card.className = 'memory-item-card';

        const header = document.createElement('div');
        header.className = 'memory-item-header';
        const keyEl = document.createElement('span');
        keyEl.className = 'memory-item-key';
        keyEl.textContent = String(mem.key || 'fact');
        const catEl = document.createElement('span');
        catEl.className = 'task-item-status';
        catEl.textContent = String(mem.category || 'user_fact').replace(/_/g, ' ');
        header.appendChild(keyEl);
        header.appendChild(catEl);
        card.appendChild(header);

        const valueEl = document.createElement('div');
        valueEl.className = 'memory-item-value';
        valueEl.textContent = String(mem.value || '');
        card.appendChild(valueEl);

        const editRow = document.createElement('div');
        editRow.className = 'memory-edit-row hidden';
        const editInput = document.createElement('input');
        editInput.type = 'text';
        editInput.className = 'memory-edit-input';
        editInput.value = String(mem.value || '');
        const saveBtn = document.createElement('button');
        saveBtn.type = 'button';
        saveBtn.className = 'connection-action-btn primary-action-btn';
        saveBtn.textContent = 'Save';
        const cancelEditBtn = document.createElement('button');
        cancelEditBtn.type = 'button';
        cancelEditBtn.className = 'connection-action-btn';
        cancelEditBtn.textContent = 'Cancel';
        editRow.appendChild(editInput);
        editRow.appendChild(saveBtn);
        editRow.appendChild(cancelEditBtn);
        card.appendChild(editRow);

        const actionsEl = document.createElement('div');
        actionsEl.className = 'task-item-actions';

        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'connection-action-btn';
        editBtn.textContent = 'Edit';
        editBtn.addEventListener('click', () => {
            if (editRow.classList) editRow.classList.remove('hidden');
            if (valueEl.classList) valueEl.classList.add('hidden');
            editInput.value = String(mem.value || '');
            editInput.focus();
        });

        cancelEditBtn.addEventListener('click', () => {
            if (editRow.classList) editRow.classList.add('hidden');
            if (valueEl.classList) valueEl.classList.remove('hidden');
        });

        saveBtn.addEventListener('click', async () => {
            const nextVal = String(editInput.value || '').trim();
            if (!nextVal) return;
            saveBtn.disabled = true;
            try {
                const res = await apiFetch(
                    `${API_BASE}/api/memory/${encodeURIComponent(mem.id)}`,
                    {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ value: nextVal })
                    },
                    false
                );
                if (res && res.ok) {
                    await updateMemoryPanel();
                }
            } finally {
                saveBtn.disabled = false;
            }
        });

        const forgetBtn = document.createElement('button');
        forgetBtn.type = 'button';
        forgetBtn.className = 'connection-action-btn';
        forgetBtn.textContent = 'Forget';
        forgetBtn.addEventListener('click', async () => {
            forgetBtn.disabled = true;
            try {
                await apiFetch(
                    `${API_BASE}/api/memory/${encodeURIComponent(mem.id)}?hard=false`,
                    { method: 'DELETE' },
                    false
                );
            } finally {
                await updateMemoryPanel();
            }
        });

        const deleteBtn = document.createElement('button');
        deleteBtn.type = 'button';
        deleteBtn.className = 'connection-action-btn';
        deleteBtn.textContent = 'Delete';
        deleteBtn.addEventListener('click', async () => {
            deleteBtn.disabled = true;
            try {
                await apiFetch(
                    `${API_BASE}/api/memory/${encodeURIComponent(mem.id)}?hard=true`,
                    { method: 'DELETE' },
                    false
                );
            } finally {
                await updateMemoryPanel();
            }
        });

        actionsEl.appendChild(editBtn);
        actionsEl.appendChild(forgetBtn);
        actionsEl.appendChild(deleteBtn);
        card.appendChild(actionsEl);
        listEl.appendChild(card);
    }
}

async function updateMemoryPanel() {
    try {
        const searchEl = document.getElementById('memory-search-input');
        const categoryEl = document.getElementById('memory-category-select');
        const params = new URLSearchParams({ active_only: 'true' });
        const q = searchEl ? String(searchEl.value || '').trim() : '';
        const cat = categoryEl ? String(categoryEl.value || '').trim() : 'all';
        if (q) params.set('query', q);
        if (cat && cat !== 'all') params.set('category', cat);

        const res = await apiFetch(`${API_BASE}/api/memory?${params.toString()}`, {}, false);
        if (res && res.ok) {
            const data = await res.json();
            renderMemoryList(data);
        }
    } catch (_) {
        // Ignore offline memory refresh errors
    }
}

async function addMemoryFactFromPanel() {
    const keyEl = document.getElementById('memory-add-key');
    const valEl = document.getElementById('memory-add-value');
    const categoryEl = document.getElementById('memory-category-select');
    const key = keyEl ? String(keyEl.value || '').trim() : '';
    const value = valEl ? String(valEl.value || '').trim() : '';
    if (!key || !value) return false;
    const rawCat = categoryEl ? String(categoryEl.value || '').trim() : 'all';
    const category = rawCat && rawCat !== 'all' ? rawCat : 'user_fact';

    const res = await apiFetch(
        `${API_BASE}/api/memory`,
        {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ category, key, value })
        },
        false
    );
    if (res && res.ok) {
        if (keyEl) keyEl.value = '';
        if (valEl) valEl.value = '';
        await updateMemoryPanel();
        return true;
    }
    return false;
}

const drawerTelemetryTabBtn = document.getElementById('drawer-tab-telemetry');
const drawerTasksTabBtn = document.getElementById('drawer-tab-tasks');
const drawerMemoryTabBtn = document.getElementById('drawer-tab-memory');
const refreshTasksBtn = document.getElementById('refresh-tasks-btn');
const dailyBriefingBtn = document.getElementById('daily-briefing-btn');
const memorySearchInput = document.getElementById('memory-search-input');
const memoryCategorySelect = document.getElementById('memory-category-select');
const memoryAddBtn = document.getElementById('memory-add-btn');
const presetMorningBriefingBtn = document.getElementById('preset-morning-briefing-btn');
const presetMacOnlineBriefingBtn = document.getElementById('preset-mac-online-briefing-btn');

if (drawerTelemetryTabBtn && typeof drawerTelemetryTabBtn.addEventListener === 'function') {
    drawerTelemetryTabBtn.addEventListener('click', () => setDrawerTab('telemetry'));
}
if (drawerTasksTabBtn && typeof drawerTasksTabBtn.addEventListener === 'function') {
    drawerTasksTabBtn.addEventListener('click', () => setDrawerTab('tasks'));
}
if (drawerMemoryTabBtn && typeof drawerMemoryTabBtn.addEventListener === 'function') {
    drawerMemoryTabBtn.addEventListener('click', () => setDrawerTab('memory'));
}
if (refreshTasksBtn && typeof refreshTasksBtn.addEventListener === 'function') {
    refreshTasksBtn.addEventListener('click', () => updateTaskCentre());
}
if (dailyBriefingBtn && typeof dailyBriefingBtn.addEventListener === 'function') {
    dailyBriefingBtn.addEventListener('click', () => runDailyBriefing());
}
if (memorySearchInput && typeof memorySearchInput.addEventListener === 'function') {
    memorySearchInput.addEventListener('input', () => updateMemoryPanel());
}
if (memoryCategorySelect && typeof memoryCategorySelect.addEventListener === 'function') {
    memoryCategorySelect.addEventListener('change', () => updateMemoryPanel());
}
if (memoryAddBtn && typeof memoryAddBtn.addEventListener === 'function') {
    memoryAddBtn.addEventListener('click', () => addMemoryFactFromPanel());
}
if (presetMorningBriefingBtn && typeof presetMorningBriefingBtn.addEventListener === 'function') {
    presetMorningBriefingBtn.addEventListener('click', () => createAutomationPreset('morning_briefing'));
}
if (presetMacOnlineBriefingBtn && typeof presetMacOnlineBriefingBtn.addEventListener === 'function') {
    presetMacOnlineBriefingBtn.addEventListener('click', () => createAutomationPreset('mac_online_briefing'));
}

if (usageToggleBtn) {
    usageToggleBtn.addEventListener('click', () => {
        setUsagePopoverVisible(!isDashboardVisible);
    });
}

if (closeUsageBtn) {
    closeUsageBtn.addEventListener('click', () => {
        setUsagePopoverVisible(false);
    });
}

function formatNumber(num) {
    return new Intl.NumberFormat('en-US').format(Number(num) || 0);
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

let dashboardTelemetryState = 'LOADING';
let hasHydratedUsageTelemetry = false;
let usageLastUpdatedAt = null;

function formatTelemetryTime(ts) {
    if (!ts) return '—';
    try {
        return new Date(ts).toLocaleTimeString('en-US', {
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit'
        });
    } catch (_) {
        return 'JUST NOW';
    }
}

function setDashboardTelemetryState(state) {
    dashboardTelemetryState = state;
    const panel = document.getElementById('usage-dashboard') || usageDashboard;
    if (panel) {
        if (panel.dataset) panel.dataset.telemetryState = state;
        if (typeof panel.setAttribute === 'function') panel.setAttribute('data-telemetry-state', state);
        if (panel.classList) {
            panel.classList.toggle('is-loading', state === 'LOADING');
            panel.classList.toggle('is-unavailable', state === 'UNAVAILABLE');
        }
    }

    const updatedEl = document.getElementById('usage-last-updated');
    const govBadgeEl = document.getElementById('governor-status-badge');

    if (state === 'LOADING' && !hasHydratedUsageTelemetry) {
        if (govBadgeEl) govBadgeEl.textContent = 'LOADING...';
        if (updatedEl) updatedEl.textContent = 'LOADING TELEMETRY...';
    } else if (state === 'UNAVAILABLE') {
        if (!hasHydratedUsageTelemetry && govBadgeEl) {
            govBadgeEl.textContent = 'UNAVAILABLE';
        }
        if (updatedEl) updatedEl.textContent = 'TELEMETRY UNAVAILABLE';
    } else if (state === 'AVAILABLE' && updatedEl) {
        updatedEl.textContent = `UPDATED ${formatTelemetryTime(usageLastUpdatedAt)}`;
    }
}

function renderUsageHistoryRows(historyDays) {
    const historyList = document.getElementById('history-list');
    if (!historyList || !Array.isArray(historyDays)) return;
    historyList.innerHTML = '';

    let totalBlocks = 0;

    if (historyDays.length > 0) {
        const headerItem = document.createElement('div');
        headerItem.className = 'history-header';
        headerItem.innerHTML = `
            <span>DATE</span>
            <span>REQUESTS</span>
            <span>TOKENS</span>
            <span>BLOCKS</span>
        `;
        historyList.appendChild(headerItem);

        historyDays.slice(0, 7).forEach(day => {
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

    const protectionBlocksEl = document.getElementById('protection-blocks');
    if (protectionBlocksEl) {
        protectionBlocksEl.textContent = `${formatNumber(totalBlocks)} RATE-LIMIT BLOCKS`;
    }
}

function applyUsageTelemetryToDom(statusData) {
    if (!statusData || typeof statusData !== 'object') return;

    updateConnectionUI();
    applyKillSwitchState(statusData.system_status === 'HALTED' || Boolean(statusData.killed));
    syncStorageStatusFromServer(statusData);

    const activeProviderRaw = String(statusData.active_provider || statusData.provider || '');
    const activeProviderLabel =
        activeProviderRaw === 'google_ai_studio'
            ? 'GOOGLE AI STUDIO'
            : activeProviderRaw
                ? activeProviderRaw.replace(/_/g, ' ').toUpperCase()
                : 'UNKNOWN';
    const activeModel = String(statusData.active_model || statusData.model || 'UNKNOWN');
    const fallbackModel = String(statusData.fallback_model || activeModel);
    const governorStatus = String(statusData.governor_status || (statusData.killed ? 'HALTED' : 'OPTIMAL')).toUpperCase();
    const usedToday = Number(statusData.tokens_used_today ?? statusData.tokens_day ?? 0);
    const dailyLimit = Number(statusData.daily_token_limit ?? statusData.tpd_limit ?? 0);
    const remainingToday = Number(
        statusData.remaining_tokens ?? statusData.tpd_remaining ?? Math.max(0, dailyLimit - usedToday)
    );
    const requestsToday = Number(statusData.requests_today ?? statusData.requests_day ?? 0);
    const rpdLimit = Number(statusData.rpd_limit ?? 0);
    const reqMin = Number(statusData.requests_minute ?? 0);
    const rpmLimit = Number(statusData.rpm_limit ?? 0);
    const tokMin = Number(statusData.tokens_minute ?? 0);
    const tpmLimit = Number(statusData.tpm_limit ?? 0);

    const govBadgeEl = document.getElementById('governor-status-badge');
    if (govBadgeEl) {
        govBadgeEl.textContent = governorStatus;
        govBadgeEl.classList.remove('throttled', 'halted');
        if (governorStatus === 'THROTTLED') govBadgeEl.classList.add('throttled');
        else if (governorStatus === 'HALTED') govBadgeEl.classList.add('halted');
    }

    const activeProviderEl = document.getElementById('active-provider');
    if (activeProviderEl) activeProviderEl.textContent = activeProviderLabel;

    const activeModelEl = document.getElementById('active-model');
    if (activeModelEl) activeModelEl.textContent = activeModel.toUpperCase();

    const fallbackModelEl = document.getElementById('fallback-model');
    if (fallbackModelEl) fallbackModelEl.textContent = fallbackModel.toUpperCase();

    const storageFootprintEl = document.getElementById('storage-footprint');
    if (storageFootprintEl) {
        const fp = statusData.storage_footprint || '0 B';
        const sessCount = statusData.sessions_count;
        storageFootprintEl.textContent =
            typeof sessCount === 'number' ? `${fp} (${sessCount} chats)` : fp;
    }

    const tokensTodayEl = document.getElementById('tokens-today');
    if (tokensTodayEl) tokensTodayEl.textContent = formatNumber(usedToday);

    let percentUsed = 0;
    if (dailyLimit > 0) {
        percentUsed = Math.min(100, (usedToday / dailyLimit) * 100);
    }

    const progressFillEl = document.getElementById('usage-progress-fill');
    if (progressFillEl && progressFillEl.style) {
        progressFillEl.style.width = `${percentUsed.toFixed(1)}%`;
    }

    let percentStr = percentUsed.toFixed(2);
    if (percentStr.endsWith('.00')) {
        percentStr = percentUsed.toFixed(0);
    }

    const barLength = 20;
    const filledLength = Math.min(barLength, Math.ceil((percentUsed / 100) * barLength));
    const emptyLength = Math.max(0, barLength - filledLength);
    const bar = '[' + '-'.repeat(filledLength) + ' '.repeat(emptyLength) + ']';

    const tokensPercentEl = document.getElementById('tokens-percent');
    if (tokensPercentEl) {
        tokensPercentEl.innerHTML = `<span style="font-family: monospace; white-space: pre;">${bar}</span> ${percentStr}%`;
    }

    const reqTodayEl = document.getElementById('req-today');
    if (reqTodayEl) reqTodayEl.textContent = `${formatNumber(requestsToday)} / ${formatNumber(rpdLimit)}`;

    const tokTodayEl = document.getElementById('tok-today');
    if (tokTodayEl) tokTodayEl.textContent = `${formatNumber(usedToday)} / ${formatNumber(dailyLimit)}`;

    const reqMinEl = document.getElementById('req-min');
    if (reqMinEl) reqMinEl.textContent = `${formatNumber(reqMin)} / ${formatNumber(rpmLimit)}`;

    const tokMinEl = document.getElementById('tok-min');
    if (tokMinEl) tokMinEl.textContent = `${formatNumber(tokMin)} / ${formatNumber(tpmLimit)}`;

    const remReqMinEl = document.getElementById('rem-req-min');
    if (remReqMinEl) remReqMinEl.textContent = formatNumber(statusData.rpm_remaining ?? Math.max(0, rpmLimit - reqMin));

    const remTokMinEl = document.getElementById('rem-tok-min');
    if (remTokMinEl) remTokMinEl.textContent = formatNumber(statusData.tpm_remaining ?? Math.max(0, tpmLimit - tokMin));

    const remReqDayEl = document.getElementById('rem-req-day');
    if (remReqDayEl) remReqDayEl.textContent = formatNumber(statusData.rpd_remaining ?? Math.max(0, rpdLimit - requestsToday));

    const remTokDayEl = document.getElementById('rem-tok-day');
    if (remTokDayEl) remTokDayEl.textContent = formatNumber(remainingToday);

    if (Array.isArray(statusData.days)) {
        renderUsageHistoryRows(statusData.days);
    }

    hasHydratedUsageTelemetry = true;
    usageLastUpdatedAt = Date.now();
    setDashboardTelemetryState('AVAILABLE');
}

async function updateDashboard() {
    if (!isDashboardVisible) return;

    if (!hasHydratedUsageTelemetry) {
        setDashboardTelemetryState('LOADING');
    }

    try {
        // Fetch live TokenGovernor + storage telemetry from /api/usage (with /status fallback)
        let statusRes = await apiFetch(`${API_BASE}/api/usage`, {}, false);
        if (!statusRes.ok) {
            statusRes = await apiFetch(`${API_BASE}/status`, {}, false);
        }
        if (!statusRes.ok) throw new Error('Usage fetch failed');
        const statusData = await statusRes.json();

        applyUsageTelemetryToDom(statusData);

        // Historical usage (prefer embedded days from /api/usage, fallback to /usage/history)
        if (!Array.isArray(statusData.days)) {
            const historyRes = await apiFetch(`${API_BASE}/usage/history`, {}, false);
            if (!historyRes.ok) throw new Error('History fetch failed');
            const historyData = await historyRes.json();
            const historyDays = Array.isArray(historyData.days) ? historyData.days : [];
            renderUsageHistoryRows(historyDays);
        }

    } catch (e) {
        console.error('Error updating dashboard:', e);
        setDashboardTelemetryState('UNAVAILABLE');
        const historyList = document.getElementById('history-list');
        if (historyList && (historyList.children.length === 0 || historyList.querySelector('.error-state'))) {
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
        await initializeSession();
        await updateDashboard();
    } else {
        setStoredApiToken(raw.trim());
        authPromptDismissed = false;
        closeDrawerEditor();
        hideConnectionBanner(raw.trim() || null);
        await initializeSession();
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
            await initializeSession();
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
            await initializeSession();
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
        setStoredStorageUnlockToken('');
        serverPromptDismissed = false;
        authPromptDismissed = false;
        closeDrawerEditor();
        hideConnectionBanner(null);
        API_BASE = resolveInitialApiBase();
        updateConnectionUI();
        await initializeSession();
        await updateDashboard();
    });
}

const lockStorageBtn = document.getElementById('lock-storage-btn');

async function handleLockStorage() {
    try {
        await apiFetch(`${API_BASE}/api/storage/lock`, { method: 'POST' }, false);
    } catch (_) {
        // Always clear local token even if server is unreachable
    }
    setStoredStorageUnlockToken('');
}

if (lockStorageBtn) {
    lockStorageBtn.addEventListener('click', handleLockStorage);
}

const voiceProfileSelect = document.getElementById('voice-profile-select');
const voiceSpeedSelect = document.getElementById('voice-speed-select');
const voicePreviewBtn = document.getElementById('voice-preview-btn');
const plasmaOrbContainerEl = document.getElementById('plasma-orb-container');
if (voiceProfileSelect && typeof voiceProfileSelect.addEventListener === 'function') {
    voiceProfileSelect.addEventListener('change', (e) => {
        const chosen = e && e.target ? e.target.value : voiceProfileSelect.value;
        setGlobalTtsVoice(chosen);
    });
}
if (voiceSpeedSelect && typeof voiceSpeedSelect.addEventListener === 'function') {
    voiceSpeedSelect.addEventListener('change', (e) => {
        const chosenSpeed = e && e.target ? e.target.value : voiceSpeedSelect.value;
        setSpeechSpeed(chosenSpeed);
    });
}
if (voicePreviewBtn && typeof voicePreviewBtn.addEventListener === 'function') {
    voicePreviewBtn.addEventListener('click', () => {
        speakText('P.I.X.I.E. neural voice locked across all devices.', { interrupt: true });
    });
}
if (plasmaOrbContainerEl && typeof plasmaOrbContainerEl.addEventListener === 'function') {
    plasmaOrbContainerEl.addEventListener('click', () => {
        if (isSystemHalted) return;
        if (currentState === 'SPEAKING' || isSpeechActive() || speechQueue.length > 0) {
            interruptSpeech({ nextState: 'INTERRUPTED' });
        }
    });
}
syncVoiceProfileUI(VOICE_CONFIG.neuralVoice, VOICE_CONFIG.rate);

if ('serviceWorker' in navigator && !isTauriEnv && window.isSecureContext) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
}

updateConnectionUI();
updateStorageLockUI();

if (
    isAndroidClient &&
    (window.location.hostname === 'tauri.localhost' || window.location.hostname.endsWith('.tauri.localhost')) &&
    !getStoredServerUrl()
) {
    promptForServerUrl('Connect P.I.X.I.E. to your Mac Tailscale URL (e.g. http://100.x.x.x:8000):');
}

function handleGlobalSpeechStopKeydown(event) {
    if (!event || !isSpeechActive()) return;
    const code = event.code || '';
    const key = event.key || '';
    const isStopKey =
        code === 'AltRight' ||
        key === 'Escape' ||
        code === 'Escape' ||
        key === 'AudioVolumeDown' ||
        code === 'AudioVolumeDown' ||
        key === 'VolumeDown' ||
        code === 'VolumeDown' ||
        key === 'MediaStop' ||
        code === 'MediaStop';

    if (!isStopKey) return;

    if (
        (code === 'AltRight' ||
            key === 'Escape' ||
            code === 'Escape' ||
            key === 'MediaStop' ||
            code === 'MediaStop') &&
        typeof event.preventDefault === 'function'
    ) {
        event.preventDefault();
    }
    stopSpeaking();
}

document.addEventListener('keydown', handleGlobalSpeechStopKeydown);

function syncAppViewportHeight() {
    if (typeof window === 'undefined') return;
    const vvHeight = (window.visualViewport && window.visualViewport.height) || window.innerHeight;
    if (vvHeight && document.documentElement && document.documentElement.style) {
        document.documentElement.style.setProperty('--app-height', `${vvHeight}px`);
    }
}

syncAppViewportHeight();

if (typeof window !== 'undefined' && window.visualViewport) {
    const onViewportChange = () => {
        syncAppViewportHeight();
        scrollChatToBottom(false);
    };
    window.visualViewport.addEventListener('resize', onViewportChange);
    if (typeof window.visualViewport.addEventListener === 'function') {
        window.visualViewport.addEventListener('scroll', onViewportChange);
    }
} else if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('resize', syncAppViewportHeight);
}
