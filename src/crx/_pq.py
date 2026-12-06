"""ML-DSA-65 (FIPS 204), the post-quantum half of the seat's sign-in.

A seat that binds an ML-DSA-65 key to its wallet (``Client.bind_pq_key``) signs each REST sign-in twice: the
wallet's EIP-191 signature in ``x-crx-sig``, and ``x-crx-pq-sig: v1 kid=<kid> sig=<base64>``, the ML-DSA-65
signature of the 32-byte EIP-191 digest of the same login text, under the context ``crx/sign-in/v1``. The kid is
the first 16 hex digits of SHA-256 of the raw public key. The ML-DSA-65 code needs cryptography 48 or later, the
``pq`` extra; it loads on first use.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path
from typing import Any, NamedTuple

from eth_utils import keccak

from .errors import ConfigError

PACKAGE = "crx-python"
ALG = "ML-DSA-65"
PUBLIC_KEY_LEN = 1952
SIGNATURE_LEN = 3309
MIN_CRYPTOGRAPHY = 48
NEEDS_EXTRA = f'ML-DSA-65 needs cryptography {MIN_CRYPTOGRAPHY} or later: pip install "{PACKAGE}[pq]"'
CTX_SIGN_IN = b"crx/sign-in/v1"
CTX_KEY_BINDING = b"crx/key-binding/v1"
HEADER = "x-crx-pq-sig"
PQ_KEYS_PATH = "/v1/pq-keys"
BINDING_DAYS_MAX = 366


class PqKey(NamedTuple):
    """A new ML-DSA-65 key pair.

    Attributes:
        private_pem: The private key, a PKCS#8 PEM of its 32-byte seed. Keep it secret.
        public_key: Base64 of the 1952 raw public key bytes.
        kid: The first 16 hex digits of SHA-256 of the raw public key.
    """

    private_pem: bytes
    public_key: str
    kid: str


def mldsa() -> Any:
    """Return cryptography's ML-DSA module. Raise ConfigError naming the ``pq`` extra when cryptography is older
    than 48."""
    module = None
    try:
        import cryptography

        if int(cryptography.__version__.split(".")[0]) >= MIN_CRYPTOGRAPHY:
            from cryptography.hazmat.primitives.asymmetric import mldsa as module
    except (ImportError, ValueError):
        module = None
    if module is None:
        raise ConfigError(NEEDS_EXTRA)
    return module


def kid_of(*public_keys: bytes) -> str:
    """Return the first 16 lower-case hex digits of SHA-256 of the raw public keys, joined in order."""
    return hashlib.sha256(b"".join(public_keys)).hexdigest()[:16]


def pq_header(kid: str, signature: bytes) -> str:
    """Return a PQ header value: ``v1 kid=<kid> sig=<standard base64>``."""
    return f"v1 kid={kid} sig={base64.b64encode(signature).decode()}"


def eip191_digest(text: str) -> bytes:
    """Return the 32-byte EIP-191 (``personal_sign``) digest of ``text``: the bytes ``x-crx-pq-sig`` signs."""
    raw = text.encode()
    return keccak(b"\x19Ethereum Signed Message:\n" + str(len(raw)).encode() + raw)


def binding_text(address: str, chain_id: int, public_raw: bytes, expires_at: int) -> str:
    """Return the text a key binding signs twice: five lines, no final line feed, the address in lower case."""
    return "\n".join(["CRX PQ key binding v1", address.lower(), str(int(chain_id)),
                      hashlib.sha256(public_raw).hexdigest(), str(int(expires_at))])


def _no_ml_dsa(e: Exception) -> bool:
    from cryptography.exceptions import UnsupportedAlgorithm

    return isinstance(e, UnsupportedAlgorithm)


def generate_pq_key(path: str | os.PathLike | None = None) -> PqKey:
    """Make an ML-DSA-65 key pair. With ``path``, also write the private key there: mode 0600, never over an
    existing file."""
    from cryptography.hazmat.primitives import serialization

    m = mldsa()
    try:
        key = m.MLDSA65PrivateKey.generate()
    except Exception as e:  # noqa: BLE001 - an OpenSSL without ML-DSA-65
        if not _no_ml_dsa(e):
            raise
        key = None
    if key is None:
        raise ConfigError(NEEDS_EXTRA)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    raw = key.public_key().public_bytes_raw()
    if path is not None:
        write_new_file(path, pem)
    return PqKey(pem, base64.b64encode(raw).decode(), kid_of(raw))


def write_new_file(path: str | os.PathLike, data: bytes) -> None:
    """Write ``data`` to a new file at ``path``, mode 0600. Raise ConfigError when the file exists."""
    p = Path(path).expanduser()
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        raise ConfigError(f"{os.fspath(path)} exists; choose another path") from None
    except OSError as e:
        raise ConfigError(f"{os.fspath(path)} cannot be written ({e.strerror})") from None
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def load_pq_key(data: bytes) -> Any:
    """Return the ML-DSA-65 private key of ``data``: a PKCS#8 PEM, base64 of the PKCS#8 DER (the form the
    TypeScript SDK writes) or the 32-byte seed as 64 hex digits. Raise ConfigError for any other content."""
    from cryptography.hazmat.primitives import serialization

    m = mldsa()
    text = bytes(data).strip()
    key = None
    unsupported = False
    try:
        if text.startswith(b"-----"):
            key = serialization.load_pem_private_key(text, password=None)
        elif re.fullmatch(rb"[0-9a-fA-F]{64}", text):
            key = m.MLDSA65PrivateKey.from_seed_bytes(bytes.fromhex(text.decode()))
        else:
            key = serialization.load_der_private_key(base64.b64decode(text, validate=True), password=None)
    except Exception as e:  # noqa: BLE001 - the original exception can quote the file; it is dropped
        unsupported = _no_ml_dsa(e)
    text = b""
    if unsupported:
        raise ConfigError(NEEDS_EXTRA)
    if not isinstance(key, m.MLDSA65PrivateKey):
        raise ConfigError("the post-quantum key file holds no ML-DSA-65 private key: PKCS#8 PEM, base64 PKCS#8 "
                          "DER or a 64-hex seed")
    return key


class PqSigner:
    """An ML-DSA-65 private key and its kid. It signs; it never shows the key."""

    def __init__(self, key: Any) -> None:
        self._key = key
        self.public_raw: bytes = key.public_key().public_bytes_raw()
        self.kid = kid_of(self.public_raw)

    def __repr__(self) -> str:
        return f"PqSigner(kid={self.kid})"

    def __getstate__(self) -> Any:
        raise TypeError("a PqSigner holds a key and cannot be pickled or copied")

    def sign(self, message: bytes, ctx: bytes) -> bytes:
        """Return the ML-DSA-65 signature of ``message`` under the context ``ctx``."""
        return self._key.sign(message, ctx)

    def header(self, message: bytes, ctx: bytes) -> str:
        """Return the PQ header value of ``message`` under ``ctx``."""
        return pq_header(self.kid, self.sign(message, ctx))
