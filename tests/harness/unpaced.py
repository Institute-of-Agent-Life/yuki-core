"""The settings a scene runs under unless it sets its own: nothing pauses, waits its turn or is limited,
and the plugins it declares run. Upstream's
defaults, which Yuki has where nothing is set, pace a conversation between people; a scene asks more in a second than
they do in minutes. Their values are checked in src/settings. src/settings.rs gives its unit tests the same."""
import os

SETTINGS = {
    "DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS": "0",
    "DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS": "0",
    "CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS": "0",
    "CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE": "false",
    "GLOBAL_LLM_CONCURRENCY": "1024",
    "PER_USER_REQUESTS_PER_MINUTE": "1000000",
    "PER_GROUP_REQUESTS_PER_MINUTE": "1000000",
    "SUBAGENT_CONCURRENCY": "1024",
    "AUTOMATION_POLL_SECONDS": "0.01",
    "MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS": "0.3",
    "MEMORY_EMBEDDING_HTTP_CONCURRENCY": "1024",
    "ASR_TIMEOUT_SECONDS": "8",
    "MAX_INPUT_CHARACTERS": "1000000",
    "MAX_OUTPUT_CHARACTERS": "1000000",
    "PLUGIN_SYSTEM_ENABLED": "true",
}
for name, value in SETTINGS.items():
    os.environ.setdefault(name, value)
