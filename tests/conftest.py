from __future__ import annotations

import pytest

from fake_s3 import AK, SK, FakeR2
from r2cli.client import R2Client
from r2cli.config import Settings
from r2cli.signer import Credentials
from r2cli.transport import Endpoint


@pytest.fixture()
def fake_s3():
    server = FakeR2().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def settings(fake_s3):
    return Settings(
        endpoint=Endpoint.parse(fake_s3.url),
        creds=Credentials(AK, SK),
        bucket="demo",
        timeout=10.0,
        retries=1,
        proxy="none",
    )


@pytest.fixture()
def client(settings):
    instance = R2Client(settings)
    try:
        yield instance
    finally:
        instance.close()
