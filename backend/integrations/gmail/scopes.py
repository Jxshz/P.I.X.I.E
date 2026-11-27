"""
Centralized scopes for the Gmail API integration.
"""

# Restrict the agent to read-only operations for Phase 9.1 boundaries,
# but Phase 9.5 introduces compose scope for drafts, and Phase 9.6 introduces send.
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
]
