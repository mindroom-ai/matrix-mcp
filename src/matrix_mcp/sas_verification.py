"""Responder side of interactive SAS verification with another of the user's devices."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import vodozemac
from nio.crypto.sas import Sas as _NioSas

from matrix_mcp.cross_signing import canonical_json, unpadded_b64encode

SAS_METHOD = "m.sas.v1"
_KEY_AGREEMENT = "curve25519-hkdf-sha256"
_HASH = "sha256"
_MAC_METHOD = "hkdf-hmac-sha256.v2"
_EMOJI: list[tuple[str, str]] = list(_NioSas.emoji)
_UNEXPECTED_START = ("m.unexpected_message", "Unexpected start message")
_UNKNOWN_METHOD = ("m.unknown_method", "Unsupported verification method")
_UNEXPECTED_KEY = ("m.unexpected_message", "Unexpected key message")
_INVALID_KEY = ("m.invalid_message", "Invalid public key")
_NOTHING_TO_CONFIRM = ("m.unexpected_message", "No verification code to confirm yet")
_MISSING_DEVICE_MAC = ("m.key_mismatch", "The device key was not confirmed")
_KEY_MISMATCH = ("m.key_mismatch", "Mismatched verification keys")
MISMATCHED_SAS = ("m.mismatched_sas", "The verification codes did not match")
UNEXPECTED_MESSAGE = ("m.unexpected_message", "Unexpected verification message")


class VerificationCancelledError(RuntimeError):
    """The verification stopped; code and reason are sent to the other device."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class SasVerification:
    """One verification answered by this device, after the other device's request."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        user_id: str,
        device_id: str,
        device_key: str,
        their_device_id: str,
        their_device_key: str,
        transaction_id: str,
        master_key: str | None = None,
    ) -> None:
        self.user_id = user_id
        self.device_id = device_id
        self.device_key = device_key
        self.their_device_id = their_device_id
        self.their_device_key = their_device_key
        self.transaction_id = transaction_id
        self.master_key = master_key
        self.master_key_verified = False
        self._sas: vodozemac.Sas | None = vodozemac.Sas()
        self._public_key = self._sas.public_key.to_base64()
        self.accepted = False
        self._established: vodozemac.EstablishedSas | None = None
        self.short_authentication_strings: tuple[str, ...] = ()
        self.emoji: list[tuple[str, str]] = []
        self.decimals: tuple[int, int, int] | None = None
        self.confirmed = False
        self.their_mac_verified = False

    def ready(self) -> dict[str, Any]:
        return {
            "from_device": self.device_id,
            "methods": [SAS_METHOD],
            "transaction_id": self.transaction_id,
        }

    def receive_start(self, content: dict[str, Any]) -> dict[str, Any]:
        """Answer the other device's start with our accept message."""
        if self.accepted:
            raise VerificationCancelledError(*_UNEXPECTED_START)
        if (
            content.get("method") != SAS_METHOD
            or content.get("from_device") != self.their_device_id
        ):
            raise VerificationCancelledError(*_UNKNOWN_METHOD)
        offered = _list(content, "short_authentication_string")
        strings = [method for method in ("emoji", "decimal") if method in offered]
        if (
            _KEY_AGREEMENT not in _list(content, "key_agreement_protocols")
            or _HASH not in _list(content, "hashes")
            or _MAC_METHOD not in _list(content, "message_authentication_codes")
            or not strings
        ):
            raise VerificationCancelledError(*_UNKNOWN_METHOD)
        commitment = hashlib.sha256((self._public_key + canonical_json(content).decode()).encode())
        self.accepted = True
        self.short_authentication_strings = tuple(strings)
        return {
            "transaction_id": self.transaction_id,
            "key_agreement_protocol": _KEY_AGREEMENT,
            "hash": _HASH,
            "message_authentication_code": _MAC_METHOD,
            "short_authentication_string": strings,
            "commitment": unpadded_b64encode(commitment.digest()),
        }

    def receive_key(self, content: dict[str, Any]) -> dict[str, Any]:
        """Derive the short authentication string and answer with our public key."""
        their_key = content.get("key")
        if not self.accepted or self._sas is None or not isinstance(their_key, str):
            raise VerificationCancelledError(*_UNEXPECTED_KEY)
        sas, self._sas = self._sas, None
        try:
            established = sas.diffie_hellman(vodozemac.Curve25519PublicKey.from_base64(their_key))
        except Exception as exc:
            raise VerificationCancelledError(*_INVALID_KEY) from exc
        self._established = established
        info = (
            f"MATRIX_KEY_VERIFICATION_SAS|{self.user_id}|{self.their_device_id}|{their_key}"
            f"|{self.user_id}|{self.device_id}|{self._public_key}|{self.transaction_id}"
        )
        sas_bytes = established.bytes(info)
        if "emoji" in self.short_authentication_strings:
            self.emoji = [_EMOJI[index] for index in sas_bytes.emoji_indices]
        if "decimal" in self.short_authentication_strings:
            self.decimals = sas_bytes.decimals
        return {"transaction_id": self.transaction_id, "key": self._public_key}

    def confirm(self) -> dict[str, Any]:
        """The user saw the same verification code on both devices: send our MAC."""
        if self._established is None:
            raise VerificationCancelledError(*_NOTHING_TO_CONFIRM)
        self.confirmed = True
        info = self._mac_info(sender=self.device_id, receiver=self.their_device_id)
        key_id = f"ed25519:{self.device_id}"
        return {
            "transaction_id": self.transaction_id,
            "mac": {key_id: self._established.calculate_mac(self.device_key, info + key_id)},
            "keys": self._established.calculate_mac(key_id, info + "KEY_IDS"),
        }

    def receive_mac(self, content: dict[str, Any]) -> None:
        if self._established is None or self.their_mac_verified:
            raise VerificationCancelledError(*UNEXPECTED_MESSAGE)
        self._check_their_mac(self._established, content)

    @property
    def finished(self) -> bool:
        return self.confirmed and self.their_mac_verified

    def done(self) -> dict[str, Any]:
        return {"transaction_id": self.transaction_id}

    def _check_their_mac(
        self, established: vodozemac.EstablishedSas, content: dict[str, Any]
    ) -> None:
        macs, keys = content.get("mac"), content.get("keys")
        key_id = f"ed25519:{self.their_device_id}"
        device_mac = macs.get(key_id) if isinstance(macs, dict) else None
        if (
            not isinstance(macs, dict)
            or not isinstance(keys, str)
            or not isinstance(device_mac, str)
        ):
            raise VerificationCancelledError(*_MISSING_DEVICE_MAC)
        info = self._mac_info(sender=self.their_device_id, receiver=self.device_id)
        expected_keys = established.calculate_mac(",".join(sorted(macs)), info + "KEY_IDS")
        expected_device = established.calculate_mac(self.their_device_key, info + key_id)
        if not _mac_matches(keys, expected_keys) or not _mac_matches(device_mac, expected_device):
            raise VerificationCancelledError(*_KEY_MISMATCH)
        if self.master_key is not None:
            master_key_id = f"ed25519:{self.master_key}"
            if master_key_id in macs:
                master_mac = macs[master_key_id]
                if not isinstance(master_mac, str) or not _mac_matches(
                    master_mac, established.calculate_mac(self.master_key, info + master_key_id)
                ):
                    raise VerificationCancelledError(*_KEY_MISMATCH)
                self.master_key_verified = True
        self.their_mac_verified = True

    def _mac_info(self, *, sender: str, receiver: str) -> str:
        return (
            f"MATRIX_KEY_VERIFICATION_MAC{self.user_id}{sender}"
            f"{self.user_id}{receiver}{self.transaction_id}"
        )


def _list(content: dict[str, Any], key: str) -> list[Any]:
    value = content.get(key)
    return value if isinstance(value, list) else []


def _mac_matches(received: str, expected: str) -> bool:
    # compare_digest on str rejects non-ASCII input rather than returning False.
    return received.isascii() and hmac.compare_digest(received, expected)
