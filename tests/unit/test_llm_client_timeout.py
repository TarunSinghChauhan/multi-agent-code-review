"""The LLM clients honour AGENT_TIMEOUT_SECONDS instead of the SDK's 10 minute default."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from src.agents import security, static_analysis

MODULES = [security, static_analysis]
CASES = [(security, security.security_agent), (static_analysis, static_analysis.static_analysis_agent)]


@pytest.mark.parametrize("module", MODULES)
def test_client_uses_the_configured_timeout_and_one_retry(module, monkeypatch):
    monkeypatch.setattr(module, "_client", None)
    monkeypatch.setattr(module.settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(module.settings, "agent_timeout_seconds", 7)
    client = module._get_client()
    assert client.timeout == 7
    assert client.max_retries == 1


@pytest.mark.parametrize("module", MODULES)
def test_default_timeout_is_the_documented_sixty_seconds(module, monkeypatch):
    monkeypatch.setattr(module, "_client", None)
    monkeypatch.setattr(module.settings, "openrouter_api_key", "test-key")
    assert module.settings.agent_timeout_seconds == 60
    assert module._get_client().timeout == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("module,agent", CASES)
async def test_a_timed_out_call_is_a_warning_and_free_findings_are_kept(module, agent, monkeypatch):
    monkeypatch.setattr(module.settings, "llm_enabled", True)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=openai.APITimeoutError(request=httpx.Request("POST", "https://example.invalid"))
    )
    state = {"job_id": "t", "filename": "a.py", "language": "python", "total_cost_usd": 0.0,
             "code": 'password = "hunter2"\n\ndef f(a=[]):\n    pass\n'}
    with patch.object(module, "_get_client", return_value=client):
        result = await agent(state)
    assert len(result["warnings"]) == 1 and "starting at line 1" in result["warnings"][0]
    assert result["issues"]          # the pattern / AST findings did not depend on the LLM
