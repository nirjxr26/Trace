"""Ed25519 key-id grammar shared by the audit keystore and the release trust store."""

import hashlib
import re

KEY_PREFIX = "ed25519:"
KEY_SUFFIX_LENGTH = 16
KEY_SUFFIX_RE = re.compile(rf"^[0-9a-f]{{{KEY_SUFFIX_LENGTH}}}$")


def key_id_for_pubkey(raw_pub: bytes) -> str:
    return f"{KEY_PREFIX}{hashlib.sha256(raw_pub).hexdigest()[:KEY_SUFFIX_LENGTH]}"


def key_suffix(key_id: str) -> str:
    """Validated filename stem for a key id, or '' when the id does not match the grammar."""
    candidate = key_id.strip()
    if not candidate.startswith(KEY_PREFIX):
        return ""
    suffix = candidate[len(KEY_PREFIX) :]
    return suffix if KEY_SUFFIX_RE.match(suffix) else ""
