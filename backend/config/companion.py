from .env import _bool_env, _csv_env, _env

# Fixed release behavior, never selected through environment variables.
AI_COMPANION_ENABLED = True
AI_COMPANION_DIALOGUE_ENABLED = True
AI_COMPANION_CONSENT_VERSION = "companion-v1"
# Stable, dedicated Fernet key. Without it the private notes feature is disabled.
AI_COMPANION_HEALTH_KEY = _env("AI_COMPANION_HEALTH_KEY", "")

# Curated SKUs of physical paper diaries only. No health data is used in catalog queries.
MENTOR_COURSE_NOTEBOOK_SKUS = _csv_env("MENTOR_COURSE_NOTEBOOK_SKUS")

# Dedicated Telegram bot bridge. Native attestation requirements remain unchanged.
TELEGRAM_AI_BRIDGE_ENABLED = _bool_env("TELEGRAM_AI_BRIDGE_ENABLED", False)
TELEGRAM_AI_BRIDGE_SECRET = _env("TELEGRAM_AI_BRIDGE_SECRET", "")
