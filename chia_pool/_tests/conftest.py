from __future__ import annotations

import datetime as dt
import os
import pathlib
import tempfile
from collections.abc import Iterator

import pytest
from chia._tests.conftest import (  # ruff: ignore[import-private-name]
    blockchain_constants,  # ruff: ignore[unused-import]
    consensus_mode,  # ruff: ignore[unused-import]
    trusted_full_node,  # ruff: ignore[unused-import]
    tx_config,  # ruff: ignore[unused-import]
)
from chia._tests.environments.wallet import WalletTestFramework
from chia._tests.wallet.conftest import wallet_environments  # ruff: ignore[import-private-name, unused-import]
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from chia_pool._tests.node.conftest import *  # ruff: ignore[undefined-local-with-import-star]
from chia_pool._tests.server.conftest import *  # ruff: ignore[undefined-local-with-import-star]
from chia_pool._tests.service.conftest import *  # ruff: ignore[undefined-local-with-import-star]
from chia_pool._tests.store.conftest import *  # ruff: ignore[undefined-local-with-import-star]
from chia_pool._tests.wallet.conftest import *  # ruff: ignore[undefined-local-with-import-star]


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse]
def _isolated_filesystem() -> Iterator[None]:
    # Configs and store.sqlite are written relative to cwd; isolate each test so
    # leftover farmers/partials from other tests cannot leak into submit_payments.
    with tempfile.TemporaryDirectory() as tmp_dir:
        previous_cwd = pathlib.Path.cwd()
        os.chdir(tmp_dir)
        try:
            yield None
        finally:
            os.chdir(previous_cwd)


@pytest.fixture
async def wallet_envs(  # ruff: ignore[unused-async]
    wallet_environments: WalletTestFramework,  # ruff: ignore[redefined-while-unused]
) -> WalletTestFramework:
    return wallet_environments


@pytest.fixture
def root_path() -> pathlib.Path:
    return pathlib.Path.cwd()


@pytest.fixture
def generate_ssl_cert() -> tuple[pathlib.Path, pathlib.Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(dt.datetime.now(dt.timezone.utc))
        .not_valid_after(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = pathlib.Path.cwd() / "test.crt"
    key_path = pathlib.Path.cwd() / "test.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
    )
    return cert_path, key_path
