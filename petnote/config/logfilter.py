import logging
import re
from urllib.parse import unquote_plus

PRIVATE_QUERY_KEYS = {
    "code", "state", "token", "id_token", "access_token",
    "refresh_token", "client_secret", "code_verifier", "csrfmiddlewaretoken", "csrf_token",
    "request_token", "client_key", "cursor", "q", "email", "return_to",
}
QUERY_VALUE = re.compile(r"""([?&])([^=?&\s"']+)=([^&\s"']*)""")
URL_IDENTITY = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/\s@]+" + chr(64), re.IGNORECASE)
INVITE_FRAGMENT = re.compile(r"(/join/#)([A-Za-z0-9_-]{32,120})(?=[^A-Za-z0-9_-]|$)")
COOKIE_HEADER = re.compile(r"(?im)(\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]+")
CSRF_HEADER = re.compile(r"""(?i)(\bx-csrftoken\s*[:=]\s*)[^\s,"']+""")
AUTHORIZATION_VALUE = re.compile(
    r"""(\bauthorization\s*[:=]\s*(?:Bearer|Basic)\s+)[^\s,"']+""", re.IGNORECASE,
)


def redact_diagnostic(text):
    def query(match):
        key = unquote_plus(match[2]).casefold()
        if key in PRIVATE_QUERY_KEYS:
            return match[1] + match[2] + "=[redacted]"
        return match[0]

    text = QUERY_VALUE.sub(query, text)
    text = COOKIE_HEADER.sub(r"\1[redacted]", text)
    text = CSRF_HEADER.sub(r"\1[redacted]", text)
    text = INVITE_FRAGMENT.sub(r"\1[redacted]", text)
    text = URL_IDENTITY.sub(lambda match: match[1] + "[redacted]" + chr(64), text)
    return AUTHORIZATION_VALUE.sub(r"\1[redacted]", text)


class RedactQuery(logging.Filter):
    def filter(self, record):
        record.msg, record.args = redact_diagnostic(record.getMessage()), ()
        # A filter normally sees only the message; a formatter appends the
        # exception later. Format and redact the chain before that happens.
        if record.exc_info:
            record.exc_text = redact_diagnostic(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_diagnostic(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_diagnostic(record.stack_info)
        return True
