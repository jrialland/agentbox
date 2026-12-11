import os
from typing import NoReturn

import httpx
import pytest
from pydantic_ai import Agent

from agentbox_models.tables.core import Provider
from agentbox_providers.resolver import resolve_model

pytestmark = pytest.mark.timeout(180)

OLLAMA_NATIVE_URL = "http://localhost:11434"
OLLAMA_OPENAI_URL = "http://localhost:11434/v1"
MODEL_NAME = "gemma4:e2b"
SKIP_INTEGRATION_ENV = "AGENTBOX_SKIP_INTEGRATION"


def _skip_or_fail(reason: str, hint: str) -> NoReturn:
    """Skip only when integration tests are opted out, otherwise fail.

    A real model run is the only check that proves the Ollama wiring produces
    tokens. Reporting it as "skipped" hides a broken local setup, so the
    default is a failure that names the missing prerequisite and its fix.
    """
    if os.environ.get(SKIP_INTEGRATION_ENV) == "1":
        pytest.skip(f"{SKIP_INTEGRATION_ENV}=1: {reason}")
    pytest.fail(f"{reason}. {hint}", pytrace=False)


@pytest.fixture
async def ollama_model():
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{OLLAMA_NATIVE_URL}/api/tags", timeout=2.0)
            r.raise_for_status()
            tags = r.json().get("models", [])
    except Exception as exc:
        _skip_or_fail(
            f"Ollama is not reachable at {OLLAMA_NATIVE_URL} ({exc})",
            "Start it with `ollama serve`.",
        )
    if MODEL_NAME not in [m["name"] for m in tags]:
        _skip_or_fail(
            f"Ollama model {MODEL_NAME} is not pulled",
            f"Run `ollama pull {MODEL_NAME}`.",
        )
    return resolve_model(
        Provider(id="p", name="ollama", kind="ollama", base_url=OLLAMA_OPENAI_URL),
        MODEL_NAME,
    )


async def test_ollama_real_model_responds(ollama_model):
    agent = Agent(ollama_model)
    result = await agent.run("Reply with the single word: pong")
    assert result.output is not None
    assert "pong" in result.output.lower()
