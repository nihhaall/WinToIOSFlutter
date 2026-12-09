"""Pure-Python RFC 5054 2048-bit SRP-6a client matching Apple GrandSlam (`s2k` / `s2k_fo`)."""

from __future__ import annotations

import hashlib
import hmac
import plistlib
import secrets
from typing import Any

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# RFC 5054 Appendix A — 2048-bit Group N and g = 2
RFC5054_2048_N_HEX = (
    "AC6BDB41324A9A9BF166DE5E1389582FAF72B6651987EE07FC3192943DB56050"
    "A37329CBB4A099ED8193E0757767A13DD52312AB4B03310DCD7F48A9DA04FD50"
    "E8083969EDB767B0CF6095179A163AB3661A05FBD5FAAAE82918A9962F0B93B8"
    "55F97993EC975EEAA80D740ADBF4FF747359D041D5C33EA71D281E446B14773B"
    "CA97B43A23FB801676BD207A436C6481F1D2B9078717461A5B9D32E688F87748"
    "544523B524B0D57D5EA77A2775D2ECFA032CFBDBF52FB3786160279004E57AE6"
    "AF874E7303CE53299CCC041C7BC308D82A5698F3A8D0C38271AE35F8E9DBFBB6"
    "94B5C803D89F7AE435DE236D525F54759B65E372FCD68EF20FA7111F9E4AFF73"
)
SRP_N = int(RFC5054_2048_N_HEX, 16)
SRP_G = 2
SRP_N_BYTES = 256


class SRPError(RuntimeError):
    """Raised on invalid SRP parameters, challenge failure, or proof mismatch."""


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _pad_n(value: int) -> bytes:
    return value.to_bytes(SRP_N_BYTES, "big")


def _int_to_bytes(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    length = (value.bit_length() + 7) // 8
    return value.to_bytes(length, "big")


def derive_apple_password_key(
    password: str,
    salt: bytes,
    iterations: int,
    protocol: str,
) -> bytes:
    """Derive 32-byte Apple SRP password secret using `s2k` or `s2k_fo`."""
    if iterations <= 0:
        raise SRPError(f"Invalid PBKDF2 iteration count: {iterations}")
    digest = _sha256(password.encode("utf-8"))
    if protocol == "s2k_fo":
        pbkdf2_input = digest.hex().encode("ascii")
    elif protocol == "s2k":
        pbkdf2_input = digest
    else:
        raise SRPError(f"Unsupported Apple SRP password protocol: {protocol!r}")
    return hashlib.pbkdf2_hmac("sha256", pbkdf2_input, salt, iterations, dklen=32)


def compute_apple_x(salt: bytes, derived_password_key: bytes) -> int:
    """Compute SRP private key `x` matching Apple GSA (`no_username_in_x` + `H(b':' + p)`)."""
    inner = _sha256(b":" + derived_password_key)
    return int.from_bytes(_sha256(salt + inner), "big")


def compute_srp_multiplier_k() -> int:
    """Compute SRP-6a multiplier `k = H(PAD(N) || PAD(g))`."""
    return int.from_bytes(_sha256(_pad_n(SRP_N) + _pad_n(SRP_G)), "big")


class AppleSRPClient:
    """Stateful SRP-6a client implementing Apple's GrandSlam handshake & SPD decryption."""

    def __init__(self, username: str, password: str) -> None:
        self.username = username.strip().lower()
        self.password = password
        self._a: int | None = None
        self._A_bytes: bytes | None = None
        self._M1: bytes | None = None
        self._K: bytes | None = None

    @property
    def session_key(self) -> bytes:
        if self._K is None:
            raise SRPError("SRP session key has not been established yet.")
        return self._K

    def start_authentication(self) -> bytes:
        """Generate ephemeral secret `a` and return public key bytes `A` (`A2k`)."""
        self._a = secrets.randbelow(SRP_N - 2) + 1
        A = pow(SRP_G, self._a, SRP_N)
        self._A_bytes = _pad_n(A)
        return self._A_bytes

    def process_challenge(
        self,
        salt: bytes,
        server_B_bytes: bytes,
        iterations: int,
        protocol: str = "s2k",
    ) -> bytes:
        """Process server challenge `(salt, B, iterations, protocol)` and return client proof `M1`."""
        if self._a is None or self._A_bytes is None:
            raise SRPError("start_authentication() must be called before process_challenge().")

        B = int.from_bytes(server_B_bytes, "big")
        if B % SRP_N == 0:
            raise SRPError("Invalid SRP server public key B (congruent to 0 mod N).")

        A = int.from_bytes(self._A_bytes, "big")
        u = int.from_bytes(_sha256(_pad_n(A) + _pad_n(B)), "big")
        if u == 0:
            raise SRPError("Invalid SRP scrambling parameter u == 0.")

        p_key = derive_apple_password_key(self.password, salt, iterations, protocol)
        x = compute_apple_x(salt, p_key)
        k = compute_srp_multiplier_k()

        g_x = pow(SRP_G, x, SRP_N)
        base = (B - k * g_x) % SRP_N
        exp = self._a + u * x
        S = pow(base, exp, SRP_N)
        K = _sha256(_pad_n(S))

        h_n = _sha256(_pad_n(SRP_N))
        h_g = _sha256(_pad_n(SRP_G))
        xor_ng = bytes(x_byte ^ y_byte for x_byte, y_byte in zip(h_n, h_g))
        h_i = _sha256(self.username.encode("utf-8"))

        M1 = _sha256(
            xor_ng + h_i + salt + _int_to_bytes(A) + _int_to_bytes(B) + K
        )
        self._K = K
        self._M1 = M1
        return M1

    def expected_server_proof(self) -> bytes:
        """Compute expected server proof `M2 = H(A || M1 || K)`."""
        if self._A_bytes is None or self._M1 is None or self._K is None:
            raise SRPError("SRP challenge must be processed before computing M2.")
        A_unpadded = _int_to_bytes(int.from_bytes(self._A_bytes, "big"))
        return _sha256(A_unpadded + self._M1 + self._K)

    def verify_server_proof(self, server_M2: bytes) -> None:
        """Verify server proof `M2` in constant time."""
        expected = self.expected_server_proof()
        if not hmac.compare_digest(expected, server_M2):
            raise SRPError("Server SRP proof M2 verification failed.")

    def derive_hmac_key(self, label: bytes) -> bytes:
        """Derive subkey using `HMAC-SHA256(K, label)`."""
        return hmac.new(self.session_key, label, hashlib.sha256).digest()

    def decrypt_spd(self, encrypted_spd: bytes) -> dict[str, Any]:
        """Decrypt Apple GrandSlam `spd` payload using AES-256-CBC + PKCS7."""
        key = self.derive_hmac_key(b"extra data key:")
        iv = self.derive_hmac_key(b"extra data iv:")[:16]
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded_plain = decryptor.update(encrypted_spd) + decryptor.finalize()
        unpadder = sym_padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded_plain) + unpadder.finalize()
        parsed = plistlib.loads(plaintext)
        if not isinstance(parsed, dict):
            raise SRPError("Decrypted SPD payload is not a plist dictionary.")
        return parsed

    def make_app_token_checksum(self, adsid: str, app_name: str) -> bytes:
        """Compute `checksum` for `o='apptokens'` using session key."""
        sk = self.derive_hmac_key(b"apptokens")
        return hmac.new(
            sk,
            b"apptokens" + adsid.encode("utf-8") + app_name.encode("utf-8"),
            hashlib.sha256,
        ).digest()
