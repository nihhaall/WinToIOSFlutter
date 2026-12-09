"""Windows iOS IPA inspection, CSR/PKCS#12 helpers, provisioning profile parser, and zsign wrapper."""

from __future__ import annotations

from wintoios.signer.csr import generate_key_and_csr, inspect_p12, save_certificate_bundle
from wintoios.signer.mobileprovision import (
    MobileProvisionError,
    MobileProvisionInfo,
    parse_mobileprovision,
)
from wintoios.signer.zsign import (
    IpaInspection,
    SignerError,
    SignResult,
    canonical_signed_ipa_path,
    clean_dist_directory,
    find_latest_unsigned_ipa,
    find_rcodesign_binary,
    find_zsign_binary,
    inspect_ipa,
    sign_ipa,
)

__all__ = [
    "IpaInspection",
    "MobileProvisionError",
    "MobileProvisionInfo",
    "SignResult",
    "SignerError",
    "canonical_signed_ipa_path",
    "clean_dist_directory",
    "find_latest_unsigned_ipa",
    "find_rcodesign_binary",
    "find_zsign_binary",
    "generate_key_and_csr",
    "inspect_ipa",
    "inspect_p12",
    "parse_mobileprovision",
    "save_certificate_bundle",
    "sign_ipa",
]
