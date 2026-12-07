import re

_CREDENTIAL_URL_RE = re.compile(r"(://)[^@\s/]+@")


def redact_url_credentials(text: str, marker: str = "") -> str:
    return _CREDENTIAL_URL_RE.sub(lambda match: f"{match.group(1)}{marker}", text)
