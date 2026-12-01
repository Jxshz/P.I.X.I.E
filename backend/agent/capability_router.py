import re
from typing import Any


class CapabilityRouter:
    """
    A deterministic router that analyzes conversational history to select relevant tool capabilities.
    Prevents sending all 42 schemas on every inference turn, saving thousands of tokens.
    """

    TOOL_CAPABILITIES = {
        # System
        "system_diagnostics": "system",
        # Filesystem
        "list_directory": "filesystem",
        "get_file_metadata": "filesystem",
        "read_file": "filesystem",
        "search_files": "filesystem",
        "grab_file": "filesystem",
        "write_file": "filesystem",
        "create_directory": "filesystem",
        "move_file": "filesystem",
        "delete_file": "filesystem",
        # Gmail
        "summarize_email": "gmail_read",
        "summarize_email_thread": "gmail_read",
        "extract_email_tasks": "gmail_read",
        "read_emails": "gmail_read",
        "get_email": "gmail_read",
        "get_email_thread": "gmail_read",
        "search_emails": "gmail_read",
        "create_email_draft": "gmail_write",
        "create_reply_draft": "gmail_write",
        "create_forward_draft": "gmail_write",
        "send_email": "gmail_write",
        "send_reply": "gmail_write",
        "send_forward": "gmail_write",
        # Calendar
        "summarize_schedule": "calendar",
        "combined_schedule_summary": "calendar",
        "detect_schedule_conflicts": "calendar",
        "find_free_time": "calendar",
        "propose_calendar_action_plan": "calendar",
        "daily_briefing": "calendar",
        "list_events": "calendar",
        "get_event": "calendar",
        "create_event": "calendar",
        "update_event": "calendar",
        "delete_event": "calendar",
        # Reminders
        "summarize_reminders": "reminders",
        "recommend_task_priorities": "reminders",
        "list_reminders": "reminders",
        "create_reminder": "reminders",
        "complete_reminder": "reminders",
        "update_reminder": "reminders",
        "delete_reminder": "reminders",
        "set_task_priority": "reminders",
        "set_reminder_recurrence": "reminders",
        # Orchestration
        "execute_action_plan": "orchestration",
        # Cross-Device Bridge (Part B)
        "push_link": "device_bridge",
        "sync_clipboard": "device_bridge",
        "send_media_chunked": "device_bridge",
        # Active macOS Control (Part C)
        "open_mac_app": "mac_control",
        "mac_media_and_volume": "mac_control",
        "run_mac_shortcut": "mac_control",
        "capture_mac_screen": "mac_control",
    }

    DOMAIN_KEYWORDS = {
        "calendar": [
            r"\bcalendar(?:s)?\b",
            r"\bevent(?:s)?\b",
            r"\bmeeting(?:s)?\b",
            r"\bschedule(?:s)?\b",
            r"\bappointment(?:s)?\b",
            r"\bfree time\b",
            r"\bconflict(?:s)?\b",
            r"\bbriefing\b",
            r"\bmorning\s+brief(?:ing)?\b",
            r"\bdaily\s+brief(?:ing)?\b",
        ],
        "reminders": [
            r"\breminder(?:s)?\b",
            r"\btask(?:s)?\b",
            r"\bto[- ]?do(?:s)?\b",
            r"\bpriority\b",
            r"\brecurrence\b",
        ],
        "gmail_read": [
            r"\bgmail\b",
            r"\bemail(?:s)?\b",
            r"\bmails?\b",
            r"\bmailbox(?:es)?\b",
            r"\bunread\b",
            r"\binbox\b",
            r"\bmessage(?:s)?\b",
            r"\bthread(?:s)?\b",
            r"\bsearch\b",
            r"\bplacement(?:s)?\b",
            r"\bjobs?\b",
            r"\binterview(?:s)?\b",
            r"\boffer(?:s)?\b",
            r"\brecruiter(?:s)?\b",
            r"\bapplication(?:s)?\b",
        ],
        "gmail_write": [
            r"\bdraft(?:s)?\b",
            r"\bsend\b",
            r"\breply\b",
            r"\bforward\b",
            r"\bwrite\b",
        ],
        "filesystem": [
            r"\bfile(?:s)?\b",
            r"\bfolder(?:s)?\b",
            r"\bdirectory\b",
            r"\bpath\b",
            r"\bmetadata\b",
            r"\bgrab\b",
            r"\bfetch\b",
            r"\bscreenshot(?:s)?\b",
            r"\bimage(?:s)?\b",
            r"\bphoto(?:s)?\b",
            r"\bpdf\b",
            r"\battachment(?:s)?\b",
            r"\bmac\b",
            r"\bmacbook(?:\s+(?:air|pro))?\b",
            r"\blaptop\b",
            r"\bdesktop\b",
            r"\bdownloads?\b",
            r"\bdocuments?\b",
            r"\bdcim\b",
            r"\bcamera\b",
            r"\bpictures?\b",
            r"\bs24\b",
            r"\bs23\s*u(?:ltra)?\b",
        ],
        "system": [
            r"\bsystem\b",
            r"\bdiagnostic(?:s)?\b",
            r"\bcpu\b",
            r"\bmemory\b",
            r"\bos\b",
        ],
        "orchestration": [
            r"\bplan(?:s)?\b",
            r"\borchestrat(?:e|ion)\b",
            r"\bstep(?:s)?\b",
            r"\bworkflow\b",
        ],
        "device_bridge": [
            r"\bclipboard\b",
            r"\bshare\s+link\b",
            r"\bpush\s+link\b",
            r"\bopen\s+link\b",
            r"\bsend\s+video\b",
            r"\bsend\s+photo\b",
            r"\bsend\s+media\b",
            r"\bs23\s*u(?:ltra)?\b",
            r"\bs24\b",
            r"\bmac\b",
            r"\blink\b",
            r"\burl\b",
        ],
        "mac_control": [
            r"\bopen\s+on\s+mac\b",
            r"\blaunch\b",
            r"\bvolume\b",
            r"\bmute\b",
            r"\bunmute\b",
            r"\bplay\b",
            r"\bpause\b",
            r"\bscreenshot(?:s)?\b",
            r"\bshortcut(?:s)?\b",
            r"\bmac\s+screen\b",
            r"\bmac\b",
            r"\bcursor\b",
            r"\bspotify\b",
            r"\bmatlab\b",
            r"\bterminal\b",
            r"\bsafari\b",
            r"\bantigravity\b",
        ],
    }

    _MAIL_WORD_PATTERN = re.compile(r"\bmails?\b", re.IGNORECASE)

    def __init__(self):
        self.compiled_domains = {
            domain: [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
            for domain, patterns in self.DOMAIN_KEYWORDS.items()
        }

    def _get_active_context_capabilities(
        self, conversation_history: list[dict[str, Any]]
    ) -> set[str]:
        """
        Scans the last 3 messages for recent tool invocations.
        If the assistant recently used a tool, we assume that domain is still contextually active.
        """
        capabilities = set()
        recent_history = (
            conversation_history[-3:]
            if len(conversation_history) >= 3
            else conversation_history
        )
        for msg in recent_history:
            if (
                msg.get("role") == "assistant"
                and "tool_calls" in msg
                and msg["tool_calls"]
            ):
                for tc in msg["tool_calls"]:
                    fn_name = tc.get("function", {}).get("name")
                    if fn_name in self.TOOL_CAPABILITIES:
                        capabilities.add(self.TOOL_CAPABILITIES[fn_name])
        return capabilities

    def route(self, conversation_history: list[dict[str, Any]]) -> set[str]:
        """
        Determines which capabilities are currently required based on conversation history.
        Returns a set of capability domain strings.
        If an empty set is returned, no tools should be attached to the inference request.
        """
        capabilities = set()

        last_user_msg = ""
        for msg in reversed(conversation_history):
            if msg.get("role") == "user":
                last_user_msg = msg.get("content", "")
                if last_user_msg:
                    break

        if not last_user_msg:
            # Fallback to system and orchestration if completely empty initialization
            return {"system", "orchestration"}

        # 1. Match specific capability keywords
        for domain, patterns in self.compiled_domains.items():
            for pattern in patterns:
                if pattern.search(last_user_msg):
                    capabilities.add(domain)
                    break  # Skip other patterns in this domain

        # 2. Inherit contextual capabilities from recent tool usage
        context_caps = self._get_active_context_capabilities(conversation_history)
        capabilities.update(context_caps)

        # 3. Handle pure conversation vs. ambiguous actions
        if not capabilities:
            # Check for strong action verbs that might imply a missing domain
            action_verbs = re.compile(
                r"\b(create|make|delete|remove|update|change|list|show|find|search|read|write|move|send)\b",
                re.IGNORECASE,
            )
            if action_verbs.search(last_user_msg):
                # The user asked for an action but we couldn't resolve the domain exactly.
                # Safe fallback: enable all domains rather than silently breaking.
                return set(self.DOMAIN_KEYWORDS.keys())
            if self._MAIL_WORD_PATTERN.search(last_user_msg):
                capabilities.add("gmail_read")
            else:
                # The user is just chatting (e.g., "Hello", "How are you?")
                return set()

        # Always guarantee email tools when "mail" or "mails" appears as a whole word
        if self._MAIL_WORD_PATTERN.search(last_user_msg):
            capabilities.add("gmail_read")

        # 4. Orchestration is always useful alongside any active domain if they ask to make a plan
        if "plan" in last_user_msg.lower() or "orchestrat" in last_user_msg.lower():
            capabilities.add("orchestration")

        return capabilities

    def is_tool_allowed(self, tool_name: str, active_capabilities: set[str]) -> bool:
        """
        Returns True if the tool belongs to any of the currently active capabilities.
        """
        if not active_capabilities:
            return False

        req_capability = self.TOOL_CAPABILITIES.get(tool_name)
        if not req_capability:
            # If a new tool isn't mapped, fail safely (deny) to force explicit mapping
            return False

        return req_capability in active_capabilities
