import subprocess
from pathlib import Path

from backend.agent.core import _is_generic_greeting_reply

ROOT = Path(__file__).resolve().parent.parent


def test_monochrome_css_tokens_and_hero_styles():
    css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    # Strict monochrome palette
    assert "--bg: #000000;" in css
    assert "--surface: #0a0a0a;" in css
    assert "--surface-soft: #141414;" in css
    assert "--text: #ffffff;" in css
    assert "--text-muted: #a3a3a3;" in css
    assert "--border: #262626;" in css

    # Hero stage elements in index.html
    assert 'id="hero-stage"' in html
    assert 'id="initial-greeting"' in html
    assert 'id="plasma-orb-canvas"' in html
    assert 'id="agent-status"' in html
    assert 'id="kill-switch-btn"' in html
    assert 'id="kill-switch-label"' in html

    # Hero stage CSS rules
    assert ".hero-stage" in css
    assert ".hero-stage.hidden" in css
    assert ".hero-greeting-text" in css
    assert ".plasma-orb-container" in css
    assert ".plasma-orb-canvas" in css
    assert ".assistant-turn.active-assistant-turn" in css
    assert ".assistant-orb-emblem" in css
    assert "44px" in css
    assert "32px" in css
    assert ".hero-stage.docked" not in css

    # No red accent colors for halted / danger buttons
    assert "var(--danger)" not in css
    assert "#ef4444" not in css

    # JavaScript hero stage and plasma functions
    assert "initPlasmaOrb" in app_js
    assert "updatePlasmaOrbState" in app_js
    assert "showHeroStage" in app_js
    assert "prepareAssistantTurn" in app_js
    assert "returnLiveOrbToCenter" in app_js
    assert "1000" in app_js


def test_assist_phrase_greeting_guard_matching():
    # Matches short assist offer phrases (< 160 chars)
    assist_phrases = [
        "How can I assist you?",
        "How may I assist you?",
        "How can I help you?",
        "How may I help you?",
        "How can I assist you today, Sir?",
        "Good morning, Sir. How may I assist you today?",
        "Good afternoon! How can I help you?",
        "Good evening, Sir. How may I assist you?",
        "Hello! How can I assist you today, Sir?",
        "Hi there! How may I help?",
    ]
    for phrase in assist_phrases:
        assert _is_generic_greeting_reply(phrase) is True, f"Failed to match assist greeting: {phrase}"

    # Legitimate non-greeting replies must not be blocked
    legit_replies = [
        "You have 2 new emails regarding placement offers from Google and Microsoft.",
        "Your inbox contains no matching emails for that query.",
        "Gmail is not connected on this server because Gmail credentials or tokens are missing.",
        "Subject: Interview scheduled for tomorrow at 2 PM. From: recruiter@example.com",
    ]
    for reply in legit_replies:
        assert _is_generic_greeting_reply(reply) is False, f"Erroneously blocked legit reply: {reply}"


def test_node_plasma_orb_and_hero_lifecycle():
    node_script = """
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    const vm = require('node:vm');

    function makeElement(tag = 'div', id = '') {
        const classes = new Set();
        return {
            tagName: tag.toUpperCase(),
            id,
            value: '',
            textContent: '',
            attrs: {},
            style: {},
            children: [],
            parentNode: null,
            classList: {
                add(...names) { names.forEach(n => classes.add(n)); },
                remove(...names) { names.forEach(n => classes.delete(n)); },
                contains(n) { return classes.has(n); },
                toggle(n) { if (classes.has(n)) classes.delete(n); else classes.add(n); },
            },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            getAttribute(k) { return this.attrs[k] || null; },
            appendChild(child) {
                child.parentNode = this;
                this.children.push(child);
                return child;
            },
            prepend(child) {
                child.parentNode = this;
                this.children.unshift(child);
                return child;
            },
            closest(sel) { return this.parentNode; },
            remove() {
                if (this.parentNode && Array.isArray(this.parentNode.children)) {
                    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
                    this.parentNode = null;
                }
            },
            getContext() { return null; },
            addEventListener() {},
            getBoundingClientRect() { return { width: 260, height: 260 }; },
        };
    }

    const els = {};
    function reg(id, tag = 'div') {
        if (!els[id]) els[id] = makeElement(tag, id);
        return els[id];
    }

    reg('chat-box', 'main');
    reg('hero-stage', 'section');
    reg('initial-greeting', 'div');
    reg('agent-status', 'span');
    reg('agent-status-pill', 'div');
    reg('kill-switch-btn', 'button');
    reg('kill-switch-label', 'span');
    reg('plasma-orb-canvas', 'canvas');
    reg('plasma-orb-container', 'div');
    reg('user-input', 'input');
    reg('send-btn', 'button');
    reg('mic-btn', 'button');

    const context = {
        console,
        setTimeout,
        clearTimeout,
        requestAnimationFrame: (fn) => fn(),
        document: {
            getElementById: (id) => reg(id),
            querySelector: () => makeElement('div'),
            querySelectorAll: () => [],
            createElement: (tag) => makeElement(tag),
            body: makeElement('body'),
            addEventListener: () => {},
        },
        window: {
            location: { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', port: '8000' },
            localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
            sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
            addEventListener: () => {},
        },
        navigator: { userAgent: 'Mozilla/5.0' },
        fetch: () => Promise.resolve({ ok: true, status: 200, json: async () => ({}) }),
    };

    vm.createContext(context);
    vm.runInContext(fs.readFileSync('frontend/app.js', 'utf8'), context);

    // Initial hero state
    context.showHeroStage('Good afternoon, Sir.');
    assert.equal(els['initial-greeting'].textContent, 'Good afternoon, Sir.');
    assert.ok(!els['hero-stage'].classList.contains('hidden'));
    assert.ok(els['chat-box'].classList.contains('hidden'));

    // Status updates
    context.setStatus('LISTENING');
    assert.equal(els['agent-status'].textContent, 'LISTENING');

    // Typing stages the live canvas inside the upcoming assistant row,
    // without reintroducing a docked hero banner.
    context.collapseHeroStage();
    assert.ok(!els['hero-stage'].classList.contains('docked'));
    assert.ok(!els['chat-box'].classList.contains('hidden'));
    const activeTurn = vm.runInContext('activeAssistantTurn', context);
    assert.ok(activeTurn.classList.contains('active-assistant-turn'));
    assert.ok(activeTurn._assistantOrbColumn.children.includes(els['plasma-orb-container']));
    assert.ok(activeTurn._assistantStatusSlot.children.includes(els['agent-status-pill']));

    // A later turn transfers the single live canvas and leaves the completed
    // assistant row with a small monochrome emblem.
    activeTurn._assistantContent.textContent = 'First response.';
    const nextTurn = context.prepareAssistantTurn('LISTENING');
    assert.notEqual(nextTurn, activeTurn);
    assert.ok(!activeTurn.classList.contains('active-assistant-turn'));
    assert.ok(activeTurn._assistantOrbEmblem);
    assert.ok(nextTurn._assistantOrbColumn.children.includes(els['plasma-orb-container']));

    // Kill switch halting
    context.applyKillSwitchState(true);
    assert.equal(els['kill-switch-label'].textContent, 'HALTED');
    assert.ok(els['kill-switch-btn'].classList.contains('halted'));
    assert.equal(els['agent-status'].textContent, 'HALTED');

    // Kill switch reactivation
    context.applyKillSwitchState(false);
    assert.equal(els['kill-switch-label'].textContent, 'ACTIVE');
    assert.ok(!els['kill-switch-btn'].classList.contains('halted'));
    assert.equal(els['agent-status'].textContent, 'IDLE');
    """
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node script failed:\n{proc.stderr}\n{proc.stdout}"
