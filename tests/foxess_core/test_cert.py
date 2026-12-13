"""Verify the listener's generated TLS certificate and context."""

import ssl

from cryptography import x509
from cryptography.x509.oid import NameOID

from custom_components.foxess_local.foxess_core.cert import (
    build_server_ssl_context,
    generate_self_signed_cert_pem,
)


def test_self_signed_certificate() -> None:
    certificate, key = generate_self_signed_cert_pem()
    parsed = x509.load_pem_x509_certificate(certificate.encode("ascii"))
    assert parsed.subject == parsed.issuer
    assert (
        parsed.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "monitor"
    )
    assert parsed.public_key().key_size == 2048
    context = build_server_ssl_context(certificate, key)
    assert context.minimum_version == context.maximum_version == ssl.TLSVersion.TLSv1_2
