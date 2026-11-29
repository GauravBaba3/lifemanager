import logging
import re

_URL_CREDENTIALS_RE = re.compile(
    r'((?:postgres(?:ql)?|cloudinary|redis|rediss)://)([^:/\s@]+):([^@/\s]+)@',
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r'(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}', re.IGNORECASE)
_SENSITIVE_KV_RE = re.compile(
    r'((?:password|secret_key|api_secret|cron_token|token)=)([^\s&\'"]+)',
    re.IGNORECASE,
)


def redact_secrets(text):
    """Mask connection-string passwords, bearer tokens, and secret key-value pairs."""
    if not text:
        return text
    masked = _URL_CREDENTIALS_RE.sub(r'\1***:***@', text)
    masked = _BEARER_TOKEN_RE.sub(r'\1[REDACTED]', masked)
    return _SENSITIVE_KV_RE.sub(r'\1[REDACTED]', masked)


class SecretRedactingFormatter(logging.Formatter):
    """Formatter ensuring credentials and connection URIs are redacted from log output."""

    def format(self, record):
        return redact_secrets(super().format(record))
