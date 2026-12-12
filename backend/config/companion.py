from .env import _bool_env, _env, _int_env

# Fixed release behavior, never selected through environment variables.
AI_COMPANION_ENABLED = True
AI_COMPANION_DIALOGUE_ENABLED = True
AI_COMPANION_CONSENT_VERSION = "companion-v1"
# Stable, dedicated Fernet key. Without it the private notes feature is disabled.
AI_COMPANION_HEALTH_KEY = _env("AI_COMPANION_HEALTH_KEY", "")

# Opt-in OpenAI request and response tracing for a single app account.
AI_REQUEST_TRACE_USER_ID = _int_env("AI_REQUEST_TRACE_USER_ID", 0)

# Dedicated Telegram bot bridge. Native attestation requirements remain unchanged.
TELEGRAM_AI_BRIDGE_ENABLED = _bool_env("TELEGRAM_AI_BRIDGE_ENABLED", False)
TELEGRAM_AI_BRIDGE_SECRET = _env("TELEGRAM_AI_BRIDGE_SECRET", "")

# Opt-in capture of complete course-review API bodies for one test account.
AI_COURSE_REVIEW_TRACE_USER_ID = _int_env("AI_COURSE_REVIEW_TRACE_USER_ID", 0)
AI_COURSE_REVIEW_TRACE_UNTIL = _int_env("AI_COURSE_REVIEW_TRACE_UNTIL", 0)

# Opt-in capture of course-draft bodies for one account until a UTC Unix timestamp.
AI_COURSE_DRAFT_TRACE_USER_ID = _int_env("AI_COURSE_DRAFT_TRACE_USER_ID", 0)
AI_COURSE_DRAFT_TRACE_UNTIL = _int_env("AI_COURSE_DRAFT_TRACE_UNTIL", 0)
