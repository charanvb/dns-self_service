# Single source of truth for the CloudOps support contact shown across the app
# (error messages, dead-end states, templates) — update once here if it changes.
SUPPORT_EMAIL = "Ul_cloudops@hcltech.com"


def contact_support(prefix: str = "Need help?") -> str:
    return f"{prefix} Contact CloudOps at {SUPPORT_EMAIL}."
