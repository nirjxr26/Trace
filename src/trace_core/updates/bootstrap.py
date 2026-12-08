from trace_core.core.keyid import KEY_PREFIX, key_id_for_pubkey

PUBKEY_HEX = "06f861cd99c820c0b2f8660182c10b8dad34e0a14474cdfabc7d03c759dc8322"
KEY_ID = key_id_for_pubkey(bytes.fromhex(PUBKEY_HEX))
SUFFIX = KEY_ID.removeprefix(KEY_PREFIX)
