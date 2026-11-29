"""
tls.py
~~~~~~
HTTPS for the Skyfarer dashboard. On the first start a self-signed certificate
is made for the names in SKYFARER_TLS_NAMES (plus localhost); an admin can
upload their own under Settings > TLS. The files live in a certs volume, apart
from the database.

    python tls.py --ensure     # the entrypoint makes a certificate if there is none
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import logging
import os
import shutil
import signal
import ssl
import sys
import tempfile
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

log = logging.getLogger("skyfarer.tls")

CERT_DIR = os.getenv("SKYFARER_CERT_DIR", "/certs")
CERT_NAME = "cert.pem"
KEY_NAME = "key.pem"


def enabled() -> bool:
    return os.getenv("SKYFARER_TLS", "on").lower() not in ("off", "false", "0", "no")


def cert_path() -> str:
    return os.path.join(CERT_DIR, CERT_NAME)


def key_path() -> str:
    return os.path.join(CERT_DIR, KEY_NAME)


def names() -> list[str]:
    out = ["localhost", "127.0.0.1"]
    for item in os.getenv("SKYFARER_TLS_NAMES", "").split(","):
        item = item.strip()
        if item and item not in out:
            out.append(item)
    return out


def make_self_signed(days: int = 825, not_before: Optional[dt.datetime] = None) -> tuple[bytes, bytes]:
    """A P-256 certificate covering the configured names. `not_before` is for tests."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Skyfarer"),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Skyfarer (self-signed)")])
    start = not_before or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5))
    sans: list[x509.GeneralName] = []
    for name in dict.fromkeys(names()):
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(name)))
        except ValueError:
            sans.append(x509.DNSName(name))
    cert = (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start).not_valid_after(start + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


def _write(cert_pem: bytes, key_pem: bytes) -> None:
    os.makedirs(CERT_DIR, exist_ok=True)
    for path, content, mode in ((key_path(), key_pem, 0o600), (cert_path(), cert_pem, 0o644)):
        tmp = path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(tmp, path)


def ensure() -> bool:
    """Make a self-signed certificate if there isn't one. True if one was made."""
    if os.path.exists(cert_path()) and os.path.exists(key_path()):
        return False
    cert, key = make_self_signed()
    _write(cert, key)
    info = describe()
    log.warning("Made a self-signed certificate for %s (SHA-256 %s). Upload your own under Settings > TLS.",
                ", ".join(info["names"]), info["fingerprint"])
    return True


def describe(pem: Optional[bytes] = None) -> dict:
    if pem is None:
        with open(cert_path(), "rb") as handle:
            pem = handle.read()
    certs = x509.load_pem_x509_certificates(pem)
    leaf = certs[0]
    try:
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        san_names = [str(n) for n in san.get_values_for_type(x509.DNSName)] + \
                    [str(n) for n in san.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        san_names = []
    fingerprint = leaf.fingerprint(hashes.SHA256()).hex().upper()
    expires = leaf.not_valid_after_utc
    return {"subject": leaf.subject.rfc4514_string(), "issuer": leaf.issuer.rfc4514_string(),
            "self_signed": leaf.subject == leaf.issuer, "names": san_names,
            "not_before": leaf.not_valid_before_utc, "expires": expires,
            "days_left": (expires - dt.datetime.now(dt.timezone.utc)).days,
            "fingerprint": ":".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)),
            "chain": len(certs)}


def check(cert_pem: bytes, key_pem: bytes) -> Optional[str]:
    """Why this certificate and key can't be used, or None if they can."""
    try:
        info = describe(cert_pem)
    except (ValueError, IndexError):
        return "That isn't a PEM certificate."
    if info["days_left"] < 0:
        return "That certificate has expired."
    try:
        serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError):
        return "That isn't an unencrypted PEM private key."
    with tempfile.TemporaryDirectory() as directory:
        cert_file = os.path.join(directory, CERT_NAME)
        key_file = os.path.join(directory, KEY_NAME)
        with open(cert_file, "wb") as handle:
            handle.write(cert_pem)
        with open(key_file, "wb") as handle:
            handle.write(key_pem)
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_file, key_file)
        except ssl.SSLError:
            return "The private key doesn't match the certificate."
    return None


def has_previous() -> bool:
    return os.path.exists(cert_path() + ".previous") and os.path.exists(key_path() + ".previous")


def install(cert_pem: bytes, key_pem: bytes) -> None:
    """Keep the current pair as .previous, write the new one, and ask gunicorn to reload."""
    if os.path.exists(cert_path()) and os.path.exists(key_path()):
        shutil.copy2(cert_path(), cert_path() + ".previous")
        shutil.copy2(key_path(), key_path() + ".previous")
    _write(cert_pem, key_pem)
    reload()


def restore_previous() -> bool:
    if not has_previous():
        return False
    with open(cert_path() + ".previous", "rb") as handle:
        cert_pem = handle.read()
    with open(key_path() + ".previous", "rb") as handle:
        key_pem = handle.read()
    # Swap: the pair being retired becomes the new .previous, so the action
    # can be undone just like any other install.
    install(cert_pem, key_pem)
    return True


def regenerate_self_signed() -> None:
    install(*make_self_signed())


def reload() -> None:
    """Gunicorn's master (this worker's parent) starts fresh workers, which load the new files."""
    if os.getenv("SKYFARER_UNDER_GUNICORN"):
        os.kill(os.getppid(), signal.SIGHUP)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s  %(message)s")
    if "--ensure" in sys.argv:
        if enabled():
            ensure()
    else:
        print(__doc__)
