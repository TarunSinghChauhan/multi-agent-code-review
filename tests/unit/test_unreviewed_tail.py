"""Text that split_for_llm drops must be reported, not silently left unreviewed."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agents.chunking import split_for_llm, unreviewed_tail
from src.agents.security import security_agent
from src.agents.static_analysis import static_analysis_agent


def lines(n, width=99):
    return "".join(("x" * width) + "\n" for _ in range(n))   # width+1 chars per line


def test_nothing_dropped_means_none():
    code = lines(50)  # 5000 chars, 2 pieces
    assert unreviewed_tail(code, split_for_llm(code)) is None
    assert unreviewed_tail("short\n", split_for_llm("short\n")) is None


def test_default_limits_cover_the_default_max_code_chars():
    for width in (10, 99, 1000, 1499, 1500, 1501, 2000, 2999):
        code = ("a" * width + "\n") * (6000 // (width + 1))
        assert unreviewed_tail(code, split_for_llm(code)) is None, width


def test_dropped_tail_is_measured_and_located():
    code = lines(200)  # 20000 chars; 4 pieces of <=3000 cover 29 lines each = 11600 chars
    chunks = split_for_llm(code)
    covered = sum(len(t) for _, t in chunks)
    chars, first_line = unreviewed_tail(code, chunks)
    assert chars == len(code) - covered > 0
    assert first_line == covered // 100 + 1
    assert code.splitlines()[first_line - 1] == "x" * 99


def test_a_cut_inside_a_very_long_line_is_reported_on_that_line():
    code = "ok = 1\n" + "y" * 20000 + "\n"
    chunks = split_for_llm(code)
    chars, first_line = unreviewed_tail(code, chunks)
    assert chars > 0 and first_line == 2


def reply():
    r = MagicMock()
    r.choices = [MagicMock(message=MagicMock(content=json.dumps([])))]
    r.usage = MagicMock(prompt_tokens=1, completion_tokens=1)
    return r


def state(code):
    return {"job_id": "j", "filename": "a.py", "language": "python", "code": code, "total_cost_usd": 0.0}


CASES = [
    ("src.agents.security._get_client", security_agent, "security"),
    ("src.agents.static_analysis._get_client", static_analysis_agent, "static_analysis"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("target,agent,name", CASES)
async def test_agents_warn_when_part_of_the_file_is_not_reviewed(target, agent, name):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=reply())
    with patch(target, return_value=client):
        out = await agent(state(lines(200)))
    assert client.chat.completions.create.await_count == 4
    assert len(out["warnings"]) == 1
    assert out["warnings"][0].startswith(f"{name}: the file is too long")
    assert "were not analysed by the LLM" in out["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("target,agent,name", CASES)
async def test_no_warning_when_everything_was_reviewed(target, agent, name):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=reply())
    with patch(target, return_value=client):
        out = await agent(state(lines(50)))
    assert out["warnings"] == []
