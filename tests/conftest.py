"""
Fixtures shared by the tests.

The tracer provider is installed here, once, because OpenTelemetry accepts only the first
set_tracer_provider() call in a process. A test that installed its own would pass or fail
depending on which tests ran before it.
"""

import os

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine

_exporter = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_exporter))
trace.set_tracer_provider(_provider)

import main  # noqa: E402  (after the provider, so the app's tracers resolve to it)
import store as storage  # noqa: E402


@pytest.fixture
def spans():
    """The spans finished since this test began"""
    assert (
        trace.get_tracer_provider() is _provider
    ), "another tracer provider was installed first, so spans would not reach this exporter"
    _exporter.clear()
    return _exporter


@pytest.fixture
def dialect():
    """The database the tests run on: CI sets TEST_DATABASE_URL to repeat them on Postgres"""
    return "postgresql" if os.getenv("TEST_DATABASE_URL") else "sqlite"


@pytest.fixture
def store(tmp_path):
    engine = create_engine(
        os.getenv("TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'lamp.db'}")
    )
    storage.metadata.drop_all(engine)
    yield storage.Store(engine)
    engine.dispose()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "hub", main.Hub())
    monkeypatch.setattr(main, "TOGGLE_COOLDOWN_SECONDS", 0)
    with TestClient(main.app) as client:
        yield client
