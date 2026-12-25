"""Tests for how agent.run_procurement_cycle ends a run, with a fake Groq
client and a fresh SQLite database in tmp_path. No API key or network.

Run from backend/: python -m pytest tests
"""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import agent
import memory
import seed_data


def _reply(content=None, tool_calls=None, finish=None):
    finish = finish or ("tool_calls" if tool_calls else "stop")
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)])


def _tool_call(name, arguments):
    return SimpleNamespace(id="call_1", function=SimpleNamespace(name=name, arguments=arguments))


@pytest.fixture
def fake_groq(tmp_path, monkeypatch):
    """Point the agent at a fresh DB and a Groq client that plays back
    `replies` in order (an Exception in the list is raised instead)."""
    monkeypatch.setattr(memory, "DB_PATH", tmp_path / "test.db")
    memory.init_db()
    seed_data.seed()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    replies = []

    def create(**kwargs):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(agent, "Groq", lambda api_key: client)
    return replies


def _run_statuses():
    with memory.get_conn() as conn:
        return [row[0] for row in conn.execute("SELECT status FROM agent_runs ORDER BY id")]


def test_finished_run_is_marked_complete(fake_groq):
    fake_groq.append(_reply(content="Nothing to buy."))
    result = agent.run_procurement_cycle("Procure: nothing")
    assert result["summary"] == "Nothing to buy."
    assert _run_statuses() == ["complete"]


def test_provider_error_marks_run_failed(fake_groq):
    fake_groq.append(ConnectionError("groq unreachable"))
    with pytest.raises(RuntimeError, match="ConnectionError: groq unreachable"):
        agent.run_procurement_cycle("Procure: onions")
    assert _run_statuses() == ["failed"]


def test_malformed_tool_arguments_mark_run_failed(fake_groq):
    fake_groq.append(_reply(tool_calls=[_tool_call("check_vendor_prices", "{not json")]))
    with pytest.raises(RuntimeError, match="JSONDecodeError"):
        agent.run_procurement_cycle("Procure: onions")
    assert _run_statuses() == ["failed"]


@pytest.mark.parametrize("reply", [
    _reply(content="Bought 5 kg onions from", finish="length"),
    _reply(finish="length"),
    _reply(tool_calls=[_tool_call("place_order", '{"vendor_name": "Sri')], finish="length"),
])
def test_reply_cut_off_at_token_limit_is_incomplete(fake_groq, reply):
    fake_groq.append(reply)
    result = agent.run_procurement_cycle("Procure: onions")
    assert "cut off at the token limit" in result["summary"]
    assert _run_statuses() == ["incomplete"]


def test_empty_final_reply_is_not_blamed_on_max_turns(fake_groq):
    fake_groq.append(_reply(content="  "))
    result = agent.run_procurement_cycle("Procure: onions")
    assert result["summary"] == "Agent stopped without writing a final summary. Check the trace."
    assert result["trace"][-1]["content"]["event"] == "Agent stopped without a final summary"
    assert _run_statuses() == ["incomplete"]


def test_running_out_of_turns_is_reported_as_max_turns(fake_groq):
    fake_groq.append(_reply(tool_calls=[_tool_call("check_vendor_prices", '{"item": "onion"}')]))
    result = agent.run_procurement_cycle("Procure: onions", max_turns=1)
    assert "max_turns" in result["summary"]
    assert _run_statuses() == ["incomplete"]
