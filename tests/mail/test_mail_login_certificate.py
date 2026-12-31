"""The mail password only goes to a server whose certificate is checked."""

from __future__ import annotations

import ast
import datetime
import ipaddress
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path
from socket import create_server
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src.brain.doctor import checks
from src.brain.mcp.tools import _icloud, _mail_providers

SOURCE = Path(__file__).parents[2]


def _self_signed(folder: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    path = folder / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    return path


@pytest.fixture
def server(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """A mail server on this Mac with a certificate nobody vouches for; it keeps what it is sent."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(_self_signed(tmp_path))
    listener = create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    received: list[bytes] = []

    def answer() -> None:
        try:
            raw, _ = listener.accept()
            raw.settimeout(5)
            with context.wrap_socket(raw, server_side=True) as client:
                client.sendall(b"* OK ready\r\n")
                while line := client.recv(4096):
                    received.append(line)
                    tag = line.split(b" ", 1)[0]
                    if b"CAPABILITY" in line:
                        client.sendall(b"* CAPABILITY IMAP4rev1\r\n")
                    client.sendall(tag + b" OK done\r\n")
        except OSError:
            return

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    yield SimpleNamespace(port=listener.getsockname()[1], received=received)
    listener.close()
    thread.join(5)


def _redirected(monkeypatch: pytest.MonkeyPatch, module: object, port: int) -> None:
    """Send the module's IMAP connection to the local server and leave everything else as it is."""
    real = module.imaplib.IMAP4_SSL  # type: ignore[attr-defined]

    def connect(host: str, _port: int, **kwargs: object) -> object:
        return real("127.0.0.1", port, **kwargs)

    monkeypatch.setattr(module.imaplib, "IMAP4_SSL", connect)  # type: ignore[attr-defined]


def test_icloud_does_not_log_in_to_an_unproven_server(
    server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_icloud, "_keychain_password", lambda apple_id: "top-secret")
    _redirected(monkeypatch, _icloud, server.port)

    with pytest.raises(ssl.SSLCertVerificationError), _icloud.imap_session("sam@example.com"):
        pass

    assert not any(b"LOGIN" in line for line in server.received)


def test_gmail_does_not_log_in_to_an_unproven_server(
    server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_mail_providers, "GMAIL_ADDRESS", "me@example.com")
    monkeypatch.setattr(_mail_providers, "GMAIL_APP_PASSWORD", "top-secret")
    provider = _mail_providers.get_provider("gmail")
    _redirected(monkeypatch, _icloud, server.port)

    with (
        pytest.raises(ssl.SSLCertVerificationError),
        _mail_providers.imap_session(provider),
    ):
        pass

    assert not any(b"LOGIN" in line for line in server.received)


@pytest.mark.parametrize("check", ["check_icloud_imap_reachable", "check_gmail_imap_reachable"])
def test_doctor_reports_an_unproven_server_and_sends_no_password(
    check: str, server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(checks, "_icloud_creds", lambda: ("me@example.com", "top-secret"))
    monkeypatch.setenv("GMAIL_ADDRESS", "me@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "top-secret")
    _redirected(monkeypatch, _icloud, server.port)

    (issue,) = getattr(checks, check)(None, tmp_path)

    assert "certificate" in issue.message.lower()
    assert not any(b"LOGIN" in line for line in server.received)


#: Calls that open an encrypted connection, and the argument that switches the certificate check on.
_NEEDS_CONTEXT = {"IMAP4_SSL": "ssl_context", "SMTP_SSL": "context", "POP3_SSL": "context", "starttls": "context"}
_SWITCHES_CHECKS_OFF = {"_create_unverified_context", "CERT_NONE"}


def _unchecked_connections(tree: ast.AST) -> list[int]:
    found = []
    for node in ast.walk(tree):
        name = getattr(node, "attr", None) or getattr(node, "id", None)
        if name in _SWITCHES_CHECKS_OFF:
            found.append(node.lineno)  # type: ignore[attr-defined]
        if not isinstance(node, ast.Call):
            continue
        called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        given = {keyword.arg for keyword in node.keywords}
        if called in _NEEDS_CONTEXT and _NEEDS_CONTEXT[called] not in given:
            found.append(node.lineno)
        if any(
            keyword.arg == "verify"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is False
            for keyword in node.keywords
        ):
            found.append(node.lineno)
    return found


def test_no_code_opens_a_connection_without_a_certificate_check() -> None:
    """Python's mail clients check no certificate unless they are given an SSL context."""
    found = [
        f"{path.relative_to(SOURCE)}:{line}"
        for folder in ("src", "scripts", "tools")
        for path in sorted((SOURCE / folder).rglob("*.py"))
        for line in _unchecked_connections(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert found == []


@pytest.mark.parametrize(
    "code",
    [
        "imaplib.IMAP4_SSL('h', 993, timeout=5)",
        "server.starttls()",
        "requests.get(url, verify=False)",
        "ssl._create_unverified_context()",
        "context.verify_mode = ssl.CERT_NONE",
    ],
)
def test_the_scan_finds_each_kind(code: str) -> None:
    assert _unchecked_connections(ast.parse(code))
