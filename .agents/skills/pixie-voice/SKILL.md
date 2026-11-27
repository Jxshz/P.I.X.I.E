---
name: pixie-voice
description: Guidelines for working with P.I.X.I.E. Voice and Speech systems.
---
# P.I.X.I.E. Voice Guidelines

- **TTS**: Text-to-speech uses `window.speechSynthesis` natively in the browser.
- **Formatting**: The backend `/voice` endpoint parses markdown and optimizes it for TTS (removing bullet points, bolding, etc.).
- **Changes**: Ensure new features support both text and voice. If modifying backend prompts, remember they may be spoken aloud.
