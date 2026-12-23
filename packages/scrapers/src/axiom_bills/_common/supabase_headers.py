"""Supabase project keys for PostgREST requests."""


def project_headers(key: str) -> dict[str, str]:
    headers = {"apikey": key}
    # Only legacy project keys are JWTs.
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def redact_key(message: str, key: str) -> str:
    """Remove any echoed key before truncating an error response."""
    return message.replace(key, "[redacted]") if key else message
