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

async function apiFetch(url, options = {}, allowPrompt = true) {
    const { timeoutMs = 0, signal: externalSignal, ...fetchOptions } = options || {};
    const headers = new Headers(fetchOptions.headers || {});
    const token = getStoredApiToken();
    if (token && !headers.has('Authorization')) {
        headers.set('Authorization', `Bearer ${token}`);
    }
    const storageUnlockToken = getStoredStorageUnlockToken();
    if (storageUnlockToken && !headers.has('X-Pixie-Storage-Unlock')) {
        headers.set('X-Pixie-Storage-Unlock', storageUnlockToken);
    }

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
        response = await doTimedFetch(activeUrl, headers);
    }

    if (response.status === 401) {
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
                const retryHeaders = new Headers(fetchOptions.headers || {});
                retryHeaders.set('Authorization', `Bearer ${newToken}`);
                const latestStorageToken = getStoredStorageUnlockToken();
                if (latestStorageToken && !retryHeaders.has('X-Pixie-Storage-Unlock')) {
                    retryHeaders.set('X-Pixie-Storage-Unlock', latestStorageToken);
                }
                return await doTimedFetch(activeUrl, retryHeaders);
            }
        }
    }
    return response;
}

const VOICE_ENABLED_STORAGE_KEY = 'pixie_voice_enabled';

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

const VOICE_CONFIG = {
    enabled: getStoredVoiceEnabled(),
    lang: 'en-GB',
    pitch: 1.0,
    rate: 1.12,
    neuralVoice: 'en-GB-RyanNeural',
    neuralRate: '+12%',
    audioPlaybackRate: 1.0,
    ttsTimeoutMs: 1500,
    ttsRetryCount: 0,
    voiceWaitTimeoutMs: 300,
    preferredVoices: [
        'Google UK English Male',
        'Daniel',
        'Ryan',
        'Google UK English',
        'Google US English',
        'Alex',
        'Samantha'
    ],
    qualityKeywords: ['Natural', 'Neural', 'Enhanced', 'Premium']
};

function clampSpeechRate(rate, fallback = 1.12) {
    const numeric = Number(rate);
    if (!Number.isFinite(numeric) || numeric <= 0) {
        return fallback;
    }
    return Math.max(1.0, Math.min(1.3, numeric));
}

function clampNeuralRate(rate, fallback = '+12%') {
    const match = typeof rate === 'string' && rate.trim().match(/^([+-]?\d+(?:\.\d+)?)%$/);
    if (!match) {
        return fallback;
    }
    const pct = Math.max(5, Math.min(30, Number(match[1])));
    return `+${Math.round(pct)}%`;
}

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
    const enhanced = candidates.find(v =>
        VOICE_CONFIG.qualityKeywords.some(kw =>
            (v.name || '').toLowerCase().includes(kw.toLowerCase())
        )
    );
    return enhanced || candidates[0];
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

    // 1. Primary consistent voices across Android/iOS/macOS
    const primaryMatch = matchPreferredInPool(pool, ['Google UK English Male', 'Daniel', 'Ryan']);
    if (primaryMatch) return primaryMatch;

    // 2. en-GB locale voices
    const enGbVoices = pool.filter(v => {
        const normLang = normalizeVoiceLang(v.lang);
        return normLang === 'en-gb' || normLang.startsWith('en-gb-');
    });
    if (enGbVoices.length) {
        return (
            matchPreferredInPool(enGbVoices, ['Google UK English']) ||
            pickQualityOrFirst(enGbVoices)
        );
    }

    // 3. en-US locale voices
    const enUsVoices = pool.filter(v => {
        const normLang = normalizeVoiceLang(v.lang);
        return normLang === 'en-us' || normLang.startsWith('en-us-');
    });
    if (enUsVoices.length) {
        return (
            matchPreferredInPool(enUsVoices, ['Google US English', 'Alex', 'Samantha']) ||
            pickQualityOrFirst(enUsVoices)
        );
    }

    // 4. Remaining named/natural English voices
    const namedFallback = matchPreferredInPool(pool, VOICE_CONFIG.preferredVoices);
    if (namedFallback) return namedFallback;

    const neuralOrEnhanced = pickQualityOrFirst(pool);
    if (neuralOrEnhanced) return neuralOrEnhanced;

    return englishVoices[0] || voices[0];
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

// Smooth dynamics state tracking
let currentOrbSpeed = 0.45;
let currentSwirlSpeed = 0.25;
let currentLuminance = 1.0;
let currentFoldAmp = 0.35;
let currentRippleAmp = 0.0;
let currentPulseAmp = 0.0;

function updatePlasmaOrbState(state) {
    plasmaState = state;
}

function resizePlasmaCanvas() {
    if (!plasmaCanvas) return;
    const rect = plasmaCanvas.getBoundingClientRect ? plasmaCanvas.getBoundingClientRect() : null;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
    const w = (rect && rect.width) || plasmaCanvas.width || 220;
    const h = (rect && rect.height) || plasmaCanvas.height || 220;
    plasmaCanvas.width = Math.round(w * dpr);
    plasmaCanvas.height = Math.round(h * dpr);
    if (plasmaCtx && plasmaCtx.setTransform) {
        plasmaCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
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

        const rect = plasmaCanvas.getBoundingClientRect ? plasmaCanvas.getBoundingClientRect() : null;
        const width = (rect && rect.width) || plasmaCanvas.width || 220;
        const height = (rect && rect.height) || plasmaCanvas.height || 220;

        // Target dynamics by state
        let targetSpeed = 0.45;
        let targetSwirl = 0.25;
        let targetLuminance = 1.0;
        let targetFoldAmp = 0.32;
        let targetRipple = 0.0;
        let targetPulse = 0.0;

        if (plasmaState === 'HALTED') {
            targetSpeed = 0.0;
            targetSwirl = 0.0;
            targetLuminance = 0.25;
            targetFoldAmp = 0.20;
        } else if (plasmaState === 'LISTENING') {
            targetSpeed = 0.95;
            targetSwirl = 0.45;
            targetLuminance = 1.35;
            targetFoldAmp = 0.40;
            targetRipple = 3.2;
        } else if (plasmaState === 'THINKING' || plasmaState === 'PROCESSING') {
            // High-energy vortex while the response is being composed.
            targetSpeed = 2.8;
            targetSwirl = 3.4;
            targetLuminance = 1.55;
            targetFoldAmp = 0.54;
        } else if (plasmaState === 'SPEAKING') {
            targetSpeed = 0.95;
            targetSwirl = 0.42;
            targetLuminance = 1.35;
            targetFoldAmp = 0.38;
            targetPulse = Math.sin(plasmaTime * 6.0) * 0.15;
        } else {
            // IDLE: slow liquid drift
            targetSpeed = 0.45;
            targetSwirl = 0.25;
            targetLuminance = 1.0;
            targetFoldAmp = 0.32;
            targetPulse = Math.sin(plasmaTime * 1.5) * 0.04;
        }

        // Smooth parameter interpolation (lerp)
        const lerpFactor = Math.min(1.0, dt * 5.0);
        currentOrbSpeed += (targetSpeed - currentOrbSpeed) * lerpFactor;
        currentSwirlSpeed += (targetSwirl - currentSwirlSpeed) * lerpFactor;
        currentLuminance += (targetLuminance - currentLuminance) * lerpFactor;
        currentFoldAmp += (targetFoldAmp - currentFoldAmp) * lerpFactor;
        currentRippleAmp += (targetRipple - currentRippleAmp) * lerpFactor;
        currentPulseAmp += (targetPulse - currentPulseAmp) * lerpFactor;

        if (currentOrbSpeed > 0.001) {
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

        // 1. Clean spherical clipping edge
        plasmaCtx.save();
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
        plasmaCtx.clip();

        // 2. Translucent deep sphere backdrop (strict monochrome #000000)
        plasmaCtx.fillStyle = '#000000';
        plasmaCtx.fillRect(0, 0, width, height);

        const sphereBackdrop = plasmaCtx.createRadialGradient(cx, cy, 0, cx, cy, baseRadius);
        sphereBackdrop.addColorStop(0, '#000000');
        sphereBackdrop.addColorStop(0.72, 'rgba(6, 6, 6, 0.96)');
        sphereBackdrop.addColorStop(1, 'rgba(28, 28, 28, 0.90)');
        plasmaCtx.fillStyle = sphereBackdrop;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
        plasmaCtx.fill();

        // 3. Volumetric folded liquid-silk wave ribbons (globalCompositeOperation = 'lighter')
        plasmaCtx.globalCompositeOperation = 'lighter';

        const ribbonCount = 7;
        for (let b = 0; b < ribbonCount; b++) {
            const ribbonProg = b / ribbonCount;
            const rotBase = ribbonProg * Math.PI * 2 + (plasmaTime * currentSwirlSpeed * 0.4);

            // Compute parametric 3D spine and folded ribbon vertices
            const spinePoints = [];
            const sampleSteps = 32;
            for (let s = 0; s <= sampleSteps; s++) {
                const u = (s / sampleSteps) * 2 - 1; // -1 to +1
                const ang = u * Math.PI * 0.88 + rotBase;

                // Harmonics simulating folded silk folds
                const harm1 = Math.sin(u * 2.5 + plasmaTime * 1.6 + b * 1.2) * (currentFoldAmp * baseRadius * 0.55);
                const harm2 = Math.cos(u * 3.4 - plasmaTime * 1.1 + b * 0.8) * (baseRadius * 0.15);
                const rip = currentRippleAmp > 0.05 ? Math.sin(u * 14.0 + plasmaTime * 8.0) * currentRippleAmp : 0;

                const r = (0.32 + 0.54 * Math.cos(u * Math.PI * 0.48)) * baseRadius + harm1 + harm2 + rip;
                const px = cx + Math.cos(ang) * r;
                const py = cy + Math.sin(ang) * r;

                // Envelope width: tapered at ends, swollen in belly
                const env = (1 - u * u);
                const widthAtStep = Math.max(2, env * baseRadius * 0.20 * (0.75 + 0.25 * Math.sin(u * 3.0 + plasmaTime + b)));
                spinePoints.push({ x: px, y: py, w: widthAtStep, u });
            }

            // Generate upper and lower boundaries via normals
            const upperEdge = [];
            const lowerEdge = [];
            for (let i = 0; i < spinePoints.length; i++) {
                const pt = spinePoints[i];
                const prev = spinePoints[Math.max(0, i - 1)];
                const next = spinePoints[Math.min(spinePoints.length - 1, i + 1)];
                let dx = next.x - prev.x;
                let dy = next.y - prev.y;
                const len = Math.hypot(dx, dy) || 1;
                const nx = -dy / len;
                const ny = dx / len;
                const halfW = pt.w * 0.5;

                upperEdge.push({ x: pt.x + nx * halfW, y: pt.y + ny * halfW });
                lowerEdge.push({ x: pt.x - nx * halfW, y: pt.y - ny * halfW });
            }

            // Draw filled sweeping ribbon volume
            plasmaCtx.beginPath();
            if (upperEdge.length > 0) {
                plasmaCtx.moveTo(upperEdge[0].x, upperEdge[0].y);
                for (let i = 1; i < upperEdge.length; i++) {
                    plasmaCtx.lineTo(upperEdge[i].x, upperEdge[i].y);
                }
                for (let i = lowerEdge.length - 1; i >= 0; i--) {
                    plasmaCtx.lineTo(lowerEdge[i].x, lowerEdge[i].y);
                }
            }
            plasmaCtx.closePath();

            const fillAlpha = Math.min(0.14, 0.045 * currentLuminance);
            plasmaCtx.fillStyle = `rgba(255, 255, 255, ${fillAlpha})`;
            plasmaCtx.fill();

            // Fine mesh-ribbon striations (longitudinal silk threads)
            const striationOffsets = [-0.35, 0.0, 0.35];
            for (const off of striationOffsets) {
                plasmaCtx.beginPath();
                for (let i = 0; i < spinePoints.length; i++) {
                    const pt = spinePoints[i];
                    const prev = spinePoints[Math.max(0, i - 1)];
                    const next = spinePoints[Math.min(spinePoints.length - 1, i + 1)];
                    const dx = next.x - prev.x;
                    const dy = next.y - prev.y;
                    const len = Math.hypot(dx, dy) || 1;
                    const nx = -dy / len;
                    const ny = dx / len;
                    const sx = pt.x + nx * pt.w * off;
                    const sy = pt.y + ny * pt.w * off;

                    if (i === 0) plasmaCtx.moveTo(sx, sy);
                    else plasmaCtx.lineTo(sx, sy);
                }
                plasmaCtx.strokeStyle = `rgba(255, 255, 255, ${0.11 * currentLuminance})`;
                plasmaCtx.lineWidth = 0.85;
                plasmaCtx.stroke();
            }

            // Bright specular fold crest highlights
            plasmaCtx.beginPath();
            for (let i = 0; i < upperEdge.length; i++) {
                if (i === 0) plasmaCtx.moveTo(upperEdge[i].x, upperEdge[i].y);
                else plasmaCtx.lineTo(upperEdge[i].x, upperEdge[i].y);
            }
            const crestAlpha = Math.min(0.75, 0.65 * currentLuminance);
            plasmaCtx.strokeStyle = `rgba(255, 255, 255, ${crestAlpha})`;
            plasmaCtx.lineWidth = 1.25;
            plasmaCtx.stroke();
        }

        // 4. Deep hollow black core (#000000)
        plasmaCtx.globalCompositeOperation = 'source-over';
        const coreRadius = baseRadius * 0.44;
        const coreGrad = plasmaCtx.createRadialGradient(cx, cy, 0, cx, cy, coreRadius);
        coreGrad.addColorStop(0, '#000000');
        coreGrad.addColorStop(0.40, '#000000');
        coreGrad.addColorStop(0.75, 'rgba(0, 0, 0, 0.85)');
        coreGrad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        plasmaCtx.fillStyle = coreGrad;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, coreRadius, 0, Math.PI * 2);
        plasmaCtx.fill();

        // 5. Restore clipping & Draw subtle outer spherical edge + specular rim highlight
        plasmaCtx.restore();

        // Spherical edge rim
        plasmaCtx.strokeStyle = 'rgba(255, 255, 255, 0.24)';
        plasmaCtx.lineWidth = 1.0;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, 0, Math.PI * 2);
        plasmaCtx.stroke();

        // Bright specular rim highlight on top-left quadrant
        plasmaCtx.strokeStyle = 'rgba(255, 255, 255, 0.65)';
        plasmaCtx.lineWidth = 1.5;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, baseRadius, -Math.PI * 0.88, -Math.PI * 0.32);
        plasmaCtx.stroke();

        // Delicate outer luminous halo
        const haloRadius = baseRadius * 1.15;
        const haloGrad = plasmaCtx.createRadialGradient(cx, cy, baseRadius * 0.94, cx, cy, haloRadius);
        haloGrad.addColorStop(0, `rgba(255, 255, 255, ${0.07 * currentLuminance})`);
        haloGrad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        plasmaCtx.fillStyle = haloGrad;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, haloRadius, 0, Math.PI * 2);
        plasmaCtx.fill();

        // 6. Smooth radial alpha falloff to eliminate any square box clipping on #000000
        const maxRadius = Math.max(haloRadius, baseRadius * 1.05);
        plasmaCtx.globalCompositeOperation = 'destination-in';
        const maskGrad = plasmaCtx.createRadialGradient(cx, cy, 0, cx, cy, maxRadius);
        maskGrad.addColorStop(0, 'rgba(0, 0, 0, 1)');
        maskGrad.addColorStop(0.78, 'rgba(0, 0, 0, 1)');
        maskGrad.addColorStop(0.96, 'rgba(0, 0, 0, 0)');
        maskGrad.addColorStop(1, 'rgba(0, 0, 0, 0)');
        plasmaCtx.fillStyle = maskGrad;
        plasmaCtx.beginPath();
        plasmaCtx.arc(cx, cy, maxRadius, 0, Math.PI * 2);
        plasmaCtx.fill();
        plasmaCtx.globalCompositeOperation = 'source-over';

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
    if (isSystemHalted) return;
    // Interruption support: stop speech if currently speaking
    if (currentState === 'SPEAKING') {
        stopSpeaking('IDLE');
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

function scrollChatToBottom() {
    if (!chatBox) return;
    chatBox.scrollTop = chatBox.scrollHeight;
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
            if (chatBox) {
                chatBox.scrollTop = chatBox.scrollHeight;
            }
        });
    }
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

function sanitizeAssistantText(text) {
    if (typeof text !== 'string') return '';
    const trimmed = text.trim();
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
    return text;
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

function moveLiveOrbToAssistantTurn(turn) {
    if (!turn) return;
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    const priorTurn = activeAssistantTurn;

    if (orb && turn._assistantOrbColumn) {
        reparentWithFlip(orb, turn._assistantOrbColumn);
    }
    if (statusPill && turn._assistantStatusSlot) {
        reparentWithFlip(statusPill, turn._assistantStatusSlot);
    }
    if (priorTurn && priorTurn !== turn) demoteAssistantTurn(priorTurn);
    activeAssistantTurn = turn;
    if (typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
        setTimeout(resizePlasmaCanvas, 550);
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
    if (
        !turn ||
        !turn.parentNode ||
        (activeContent && String(activeContent.textContent || '').trim())
    ) {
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
let currentTtsVolumeHandler = null;

function isSpeechActive() {
    const synthSpeaking =
        typeof window !== 'undefined' &&
        'speechSynthesis' in window &&
        Boolean(window.speechSynthesis.speaking);
    return currentState === 'SPEAKING' || Boolean(currentTtsAudio) || synthSpeaking;
}

function cleanupActiveAudio() {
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

function stopSpeaking(nextStatus = 'IDLE') {
    activeTtsRequestId += 1;
    if (activeTtsAbortController) {
        activeTtsAbortController.abort();
        activeTtsAbortController = null;
    }
    cleanupActiveAudio();
    if ('speechSynthesis' in window) {
        window.speechSynthesis.cancel();
    }
    if (nextStatus !== null) {
        setStatus(nextStatus);
    }
}

async function speakWithWebSpeech(text, requestId, options = {}) {
    if (!('speechSynthesis' in window)) {
        if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
            setStatus('IDLE');
        }
        return;
    }

    const voice = await waitForVoices();
    if (requestId !== activeTtsRequestId) return;

    window.speechSynthesis.cancel();
    setStatus('SPEAKING');

    const utterance = new SpeechSynthesisUtterance(text);
    const chosenVoice = voice || selectedVoice || loadVoices();
    if (chosenVoice) {
        utterance.voice = chosenVoice;
        utterance.lang = chosenVoice.lang || VOICE_CONFIG.lang;
    } else {
        utterance.lang = VOICE_CONFIG.lang;
    }
    utterance.pitch = VOICE_CONFIG.pitch;
    const rawRate = options && options.rate !== undefined ? options.rate : VOICE_CONFIG.rate;
    utterance.rate = clampSpeechRate(rawRate, 1.12);

    utterance.onend = () => {
        if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
            setStatus('IDLE');
        }
    };
    utterance.onerror = (e) => {
        if (e.error === 'canceled' || e.error === 'interrupted') return;
        if (e.error === 'not-allowed') {
            if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
                setStatus('IDLE');
            }
            return;
        }
        console.error('Speech synthesis error:', e);
        if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
            setStatus('ERROR');
            setTimeout(() => {
                if (currentState === 'ERROR') setStatus('IDLE');
            }, 2000);
        }
    };
    window.speechSynthesis.speak(utterance);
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
        const response = await apiFetch(
            `${API_BASE}/api/tts`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    text,
                    voice: VOICE_CONFIG.neuralVoice,
                    rate: clampNeuralRate(VOICE_CONFIG.neuralRate, '+12%')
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
    const timeoutMs = VOICE_CONFIG.ttsTimeoutMs || 1500;
    const retryCount =
        VOICE_CONFIG.ttsRetryCount !== undefined ? Number(VOICE_CONFIG.ttsRetryCount) : 0;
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

async function prewarmNeuralTts() {
    try {
        await apiFetch(
            `${API_BASE}/api/tts`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    text: ' ',
                    voice: VOICE_CONFIG.neuralVoice,
                    rate: clampNeuralRate(VOICE_CONFIG.neuralRate, '+12%')
                }),
                timeoutMs: 3000
            },
            false
        );
    } catch (_) {
        // Pre-warm is best-effort
    }
}

async function speakText(text) {
    if (VOICE_CONFIG.enabled === false || !text || !text.trim()) {
        setStatus('IDLE');
        return;
    }

    if (pendingGreetingText && text !== pendingGreetingText) {
        pendingGreetingText = null;
    }

    stopSpeaking(null);
    const requestId = activeTtsRequestId;
    setStatus('SPEAKING');

    // If session has already locked into webspeech, bypass neural endpoint directly
    if (sessionTtsMode === 'webspeech') {
        await speakWithWebSpeech(text, requestId);
        return;
    }

    try {
        const ttsResult = await fetchNeuralTtsBlobWithRetry(text, requestId);
        if (ttsResult.aborted || requestId !== activeTtsRequestId) {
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
        const lockedPlaybackRate = clampSpeechRate(VOICE_CONFIG.audioPlaybackRate, 1.0);
        audio.defaultPlaybackRate = lockedPlaybackRate;
        audio.playbackRate = lockedPlaybackRate;

        // Lock active TTS engine to neural on first successful synthesis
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
                if (requestId === activeTtsRequestId && currentState === 'SPEAKING') {
                    setStatus('IDLE');
                }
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
            }
        });
    } catch (err) {
        if (requestId !== activeTtsRequestId) {
            return;
        }
        console.warn('Edge-TTS playback failed, falling back to browser speech:', err);
        sessionTtsMode = 'webspeech';
        await speakWithWebSpeech(text, requestId);
    }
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
});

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
        const res = await apiFetch(`${API_BASE}/status`, {}, false);
        if (res.ok) {
            const data = await res.json();
            applyKillSwitchState(data.system_status === 'HALTED' || Boolean(data.killed));
            syncStorageStatusFromServer(data);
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
    if (res.status === 404) {
        return { status: 'deleted', session_id: sessionId };
    }
    if (!res.ok) throw new Error(`Delete session failed with status ${res.status}`);
    return await res.json();
}

function updateSessionTitleInSidebar(sessionId, newTitle) {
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

    // 0ms–1000ms: the center orb wakes before any copy or speech appears.
    if (!userSentMessageInSession && !isSpeechActive() && currentState !== 'SPEAKING' && !isSystemHalted) {
        setStatus('IDLE');
    }

    const isNode = typeof process !== 'undefined' && process.versions && process.versions.node;

    setTimeout(() => {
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

        if (
            !isNode &&
            VOICE_CONFIG.enabled !== false &&
            !isSystemHalted &&
            !userSentMessageInSession &&
            !isSpeechActive()
        ) {
            speakText(greetingText);
        }
    }, 1000);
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

function showHeroStage(greetingText = null, options = {}) {
    userSentMessageInSession = false;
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
    if (chatBox && chatBox.classList && typeof chatBox.classList.add === 'function') {
        chatBox.classList.add('hidden');
    }
    if (typeof resizePlasmaCanvas === 'function') {
        resizePlasmaCanvas();
        setTimeout(resizePlasmaCanvas, 150);
    }
}

function returnLiveOrbToCenter() {
    if (!isChatConversationEmpty() || isRecording) return;
    const heroStage = document.getElementById('hero-stage');
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    const greetingTextEl = document.getElementById('initial-greeting');

    if (heroStage) {
        if (statusPill) reparentWithFlip(statusPill, heroStage);
        if (orb) reparentWithFlip(orb, heroStage);
    }
    if (activeAssistantTurn) {
        removeFromParent(activeAssistantTurn);
        activeAssistantTurn = null;
    }
    showHeroStage((greetingTextEl && greetingTextEl.textContent) || getGreeting(), {
        revealGreeting: true
    });
    setStatus('IDLE');
}

function parkLiveOrbAtHeroStage() {
    const heroStage = document.getElementById('hero-stage');
    if (!heroStage) return;
    const orb = document.getElementById('plasma-orb-container');
    const statusPill = document.getElementById('agent-status-pill');
    if (statusPill) reparentWithFlip(statusPill, heroStage);
    if (orb) reparentWithFlip(orb, heroStage);
    activeAssistantTurn = null;
}

function collapseHeroStage() {
    return prepareAssistantTurn('LISTENING');
}

function renderSingleGreeting(greetingText) {
    if (!isChatConversationEmpty()) return;
    showHeroStage(greetingText);
    pendingGreetingText = null;
}

async function loadSessionHistory(sessionId) {
    if (!chatBox) return;
    const pendingNodes = getPendingUserNodes();
    parkLiveOrbAtHeroStage();
    try {
        const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/messages`);
        if (res.ok) {
            const messages = await res.json();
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
                stageOutHero();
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
    await loadSessionHistory(sessionId);
    await refreshSessionSidebar();
}

async function handleCreateNewSession() {
    try {
        // If current session is already empty and active, avoid creating duplicate empty sessions
        if (currentSessionId && isChatConversationEmpty() && !userSentMessageInSession) {
            try {
                const res = await apiFetch(`${API_BASE}/sessions/${encodeURIComponent(currentSessionId)}/messages`);
                if (res.ok) {
                    const msgs = await res.json();
                    if (!Array.isArray(msgs) || msgs.length === 0) {
                        showHeroStage(getGreeting());
                        startupSequenceFired = false;
                        playStartupGreetingSequence();
                        await refreshSessionSidebar();
                        return;
                    }
                }
            } catch (_) {
                // If checking messages fails, continue with normal session creation
            }
        }

        const newSession = await createSession('New Chat');
        currentSessionId = newSession.id;
        setPersistedSessionId(currentSessionId);
        showHeroStage(getGreeting());
        startupSequenceFired = false;
        playStartupGreetingSequence();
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

let sessionInitPromise = null;

async function initializeSession(options = {}) {
    if (sessionInitPromise) {
        return await sessionInitPromise;
    }

    const loadHistory = options.loadHistory !== false;
    sessionInitPromise = (async () => {
        let targetSessionId = currentSessionId || getPersistedSessionId();

        if (targetSessionId) {
            try {
                const meta = await getSession(targetSessionId);
                if (meta && meta.id) {
                    currentSessionId = meta.id;
                    setPersistedSessionId(currentSessionId);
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
        scrollChatToBottom();
    }

    if (data.action_required === 'PASSCODE_REQUIRED') {
        appendStoragePasscodeCard(data, sessionId);
    } else if (data.action_required) {
        appendConfirmationCard(data.action_required);
    }

    const rawSpoken = data.spoken_response ? data.spoken_response : safeResponse;
    const textToSpeak = rawSpoken ? sanitizeAssistantText(rawSpoken) : '';
    if (textToSpeak && VOICE_CONFIG.enabled !== false) {
        setStatus('SPEAKING');
        speakText(textToSpeak);
    } else {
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
    contentDiv.classList.add('message-content', 'confirmation-card', 'passcode-card');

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

            if (!res.ok) {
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
                userInput.focus();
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
            userInput.focus();
        }
    });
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
                    appendMessage(data.response, 'system');
                    const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
                    speakText(textToSpeak);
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
            userInput.focus();
        }
    };

    allowBtn.addEventListener('click', () => handleConfirm(true));
    rejectBtn.addEventListener('click', () => handleConfirm(false));
}

function appendRetryableErrorMessage(originalText, isVoice, error) {
    if (!chatBox) return null;
    const isTimeout = Boolean(error && (error.isTimeout || error.name === 'AbortError'));
    const statusMessage = isTimeout
        ? 'Request timed out after 90 seconds while waiting for a response or tool call.'
        : 'Temporary connection issue while P.I.X.I.E. was processing your request. Click Retry to send again.';

    const msgDiv = document.createElement('div');
    msgDiv.classList.add('message', 'system-msg', 'retryable-error-msg');

    const contentDiv = document.createElement('div');
    contentDiv.classList.add('message-content');

    const statusSpanEl = document.createElement('span');
    statusSpanEl.textContent = `${statusMessage} `;
    contentDiv.appendChild(statusSpanEl);

    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.classList.add('action-btn', 'retry-request-btn');
    retryBtn.textContent = 'Retry';
    retryBtn.addEventListener('click', () => {
        if (typeof msgDiv.remove === 'function') {
            msgDiv.remove();
        }
        sendMessage(isVoice, { textOverride: originalText, skipUserAppend: true });
    });
    contentDiv.appendChild(retryBtn);

    msgDiv.appendChild(contentDiv);
    chatBox.appendChild(msgDiv);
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
    if (currentState === 'SPEAKING') {
        stopSpeaking(null);
    }

    userSentMessageInSession = true;
    pendingGreetingText = null;
    const responseTurn = prepareAssistantTurn('THINKING');
    const shouldAppendUser = !(retryOptions && retryOptions.skipUserAppend);
    const userMsgDiv = shouldAppendUser
        ? appendMessage(text, 'user', { localPending: true })
        : null;
    if (shouldAppendUser) {
        userInput.value = '';
    }

    // The response slot always follows the newly sent user bubble.
    if (responseTurn && responseTurn.parentNode === chatBox) {
        reparentWithFlip(responseTurn, chatBox);
    }

    // Disable input while waiting
    userInput.disabled = true;
    sendBtn.disabled = true;

    setStatus('THINKING');

    const endpoint = isVoice ? '/voice' : '/chat';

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
                appendMessage(data.response, 'system');
                const textToSpeak = data.spoken_response ? data.spoken_response : data.response;
                speakText(textToSpeak);
                return;
            }
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();
        handleAssistantResponsePayload(data, currentSessionId); // This transitions to SPEAKING and then IDLE
    } catch (error) {
        console.error('Error connecting to backend:', error);
        setStatus('ERROR');
        appendRetryableErrorMessage(text, isVoice, error);
        setTimeout(() => setStatus('IDLE'), 2000);
    } finally {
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
        userInput.focus();
    }
}

sendBtn.addEventListener('click', () => {
    if (currentState === 'SPEAKING') {
        stopSpeaking('IDLE');
        return;
    }
    sendMessage(false);
});
userInput.addEventListener('input', () => {
    if (isSystemHalted) return;
    if (String(userInput.value || '').trim()) {
        if (currentState === 'SPEAKING') stopSpeaking(null);
        prepareAssistantTurn('LISTENING');
    } else if (isChatConversationEmpty() && !isRecording) {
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
    appendMessage(`Send file to Mac: ${file.name} (${formatAttachmentBytes(file.size)})`, 'user');
    setStatus('PROCESSING');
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
            throw new Error(detail);
        }

        const savedName = (payload && payload.filename) || file.name;
        const sizeLabel = formatAttachmentBytes((payload && payload.size_bytes) || file.size);
        appendMessage(
            `Saved '${savedName}' (${sizeLabel}) to ~/Downloads on your Mac.`,
            'system'
        );
        setStatus('IDLE');
    } catch (err) {
        console.error('File upload to Mac failed:', err);
        setStatus('ERROR');
        appendMessage(
            `Failed to send '${file.name}' to your Mac: ${err && err.message ? err.message : 'Connection failed.'}`,
            'system'
        );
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

        // Update model, connection target, storage lock UI, and kill-switch state
        updateConnectionUI();
        applyKillSwitchState(statusData.system_status === 'HALTED' || Boolean(statusData.killed));
        syncStorageStatusFromServer(statusData);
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

if (typeof window !== 'undefined' && window.visualViewport) {
    window.visualViewport.addEventListener('resize', () => {
        const vvHeight = window.visualViewport.height;
        if (vvHeight && document.documentElement && document.documentElement.style) {
            document.documentElement.style.setProperty('--app-height', `${vvHeight}px`);
        }
        scrollChatToBottom();
    });
}
