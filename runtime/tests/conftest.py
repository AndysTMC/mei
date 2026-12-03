"""Shared pytest setup: opt in to FakeProvider and classify live-model voice tests."""

import pytest


@pytest.fixture(autouse=True)
def _allow_fake_provider_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEI_ALLOW_FAKE_PROVIDER", "1")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Tag tests requesting the local ONNX `models` fixture with `voice_models` for selective runs."""
    for item in items:
        if "models" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.voice_models)
