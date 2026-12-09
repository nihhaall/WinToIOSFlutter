"""RSA keypair, X.509 CSR generation, and PKCS#12 (.p12) helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID


@dataclass(slots=True)
class P12Info:
    subject: str
    serial_number: int
    not_valid_after_utc: datetime


def generate_key_and_csr(common_name: str = "winToIOSFlutter Dev") -> tuple[rsa.RSAPrivateKey, bytes]:
    """Generate a 2048-bit RSA private key and PEM-encoded X.509 CSR."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, common_name),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "winToIOSFlutter"),
                    x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
                ]
            )
        )
        .sign(private_key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM)
    return private_key, csr_pem


def save_certificate_bundle(
    *,
    private_key: rsa.RSAPrivateKey,
    cert_der: bytes,
    key_pem_path: Path,
    cert_pem_path: Path,
    p12_path: Path,
    p12_password: str = "wintoios",
) -> None:
    """Persist private key PEM, Apple certificate PEM, and PKCS#12 `.p12` bundle."""
    cert = x509.load_der_x509_certificate(cert_der)

    key_pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem_bytes = cert.public_bytes(serialization.Encoding.PEM)
    encryption = (
        serialization.BestAvailableEncryption(p12_password.encode("utf-8"))
        if p12_password
        else serialization.NoEncryption()
    )
    p12_bytes = pkcs12.serialize_key_and_certificates(
        name=b"winToIOSFlutter Development",
        key=private_key,
        cert=cert,
        cas=None,
        encryption_algorithm=encryption,
    )

    key_pem_path.parent.mkdir(parents=True, exist_ok=True)
    key_pem_path.write_bytes(key_pem_bytes)
    cert_pem_path.write_bytes(cert_pem_bytes)
    p12_path.write_bytes(p12_bytes)


def inspect_p12(p12_path: Path, password: str | None = None) -> P12Info:
    """Load and validate a `.p12` file and return certificate metadata."""
    if not p12_path.is_file():
        raise FileNotFoundError(f"PKCS#12 file not found: {p12_path}")
    pwd_bytes = password.encode("utf-8") if password else None
    key, cert, _ = pkcs12.load_key_and_certificates(p12_path.read_bytes(), pwd_bytes)
    if key is None or cert is None:
        raise ValueError(f"PKCS#12 file {p12_path} is missing a private key or certificate.")
    return P12Info(
        subject=cert.subject.rfc4514_string(),
        serial_number=cert.serial_number,
        not_valid_after_utc=cert.not_valid_after_utc,
    )
