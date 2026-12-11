"""Stable provider identity derived from an authenticated credential."""
import base64
import binascii
import hashlib
import json
from uuid import UUID

from .crypto import decrypt_token
from .ozon import open_ozon_credentials


def wb_identity(token):
    try:
        body = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        # WB documents sid as the unique seller/profile UUID, not token id.
        sid = str(UUID(data["sid"]))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, binascii.Error):
        raise ValueError("WB seller identity unavailable") from None
    return hashlib.sha256(("wb:" + sid).encode()).hexdigest()


def ozon_identity(client_id):
    if not isinstance(client_id, str) or not client_id.isascii() or not client_id.isdecimal():
        raise ValueError("Ozon seller identity unavailable")
    return hashlib.sha256(("ozon:" + str(int(client_id))).encode()).hexdigest()


def credential_identity(marketplace, ciphertext):
    if marketplace == "wb":
        return wb_identity(decrypt_token(ciphertext))
    if marketplace == "ozon":
        client_id, _ = open_ozon_credentials(ciphertext)
        return ozon_identity(client_id)
    raise ValueError("Unsupported marketplace")
