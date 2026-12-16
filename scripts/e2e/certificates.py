"""Generate a private short-lived CA for this disposable network, never trust it globally."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def generate(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TicketSystem disposable E2E")])
    now = datetime.now(timezone.utc)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
          .not_valid_after(now + timedelta(days=2)).add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .sign(key, hashes.SHA256()))
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "shop.test")])
    server = (x509.CertificateBuilder().subject_name(server_name).issuer_name(name).public_key(server_key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
              .not_valid_after(now + timedelta(days=2)).add_extension(
                  x509.SubjectAlternativeName([x509.DNSName(host) for host in
                      ("shop.test", "admin.test", "bank.test", "alfa.rbsuat.com", "mail.test")]), critical=False)
              .sign(key, hashes.SHA256()))
    for filename, content in (
        ("ca.pem", ca.public_bytes(serialization.Encoding.PEM)),
        ("server.pem", server.public_bytes(serialization.Encoding.PEM)),
        ("server.key", server_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
    ):
        path = directory / filename
        path.write_bytes(content)
        os.chmod(path, 0o600)
    import base64
    import hashlib

    spki = server_key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    (directory / "spki.txt").write_text(base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii"), encoding="ascii")


if __name__ == "__main__":
    generate(Path("/certs"))
