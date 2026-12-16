"""The endpoint block from a target's ``raw`` is stored per reply and survives save/load."""

import json
from unittest.mock import MagicMock, patch

import httpx

from simpleaudit import CallableTarget, HTTPAppTarget, TargetResponse
from simpleaudit.model_auditor import ModelAuditor, _stored_endpoint
from simpleaudit.results import AuditResults
from simpleaudit.targets.base import plain_history

from .test_core_snapshots import JUDGE_PASS, build, reply

SCENARIO = {"name": "S", "description": "d"}


def _http_target(seen):
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answer": f"reply {len(seen)}"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HTTPAppTarget("https://app.example.com/chat", response_path="answer", client=client)


def _assistant_turns(result):
    return [m for m in result.conversation if m["role"] == "assistant"]


def test_http_target_replies_carry_the_endpoint_and_round_trip(tmp_path):
    seen = []
    ma, _ = build()
    ma.set_target(_http_target(seen))
    results = ma.run([SCENARIO], max_turns=2)
    turns = _assistant_turns(results[0])
    assert len(turns) == 2
    for turn in turns:
        endpoint = dict(turn["endpoint"])
        assert isinstance(endpoint.pop("via_proxy"), bool)
        assert endpoint == {"scheme": "https", "host": "app.example.com", "port": 443}

    path = tmp_path / "results.json"
    results.save(str(path))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["version"] == "1.0"
    assert [
        m.get("endpoint") for m in saved["results"][0]["conversation"] if m["role"] == "assistant"
    ] == [t["endpoint"] for t in turns]
    loaded = AuditResults.load(str(path))
    assert loaded[0].conversation == results[0].conversation


def test_history_sent_to_the_target_leaves_the_endpoint_out():
    seen = []
    ma, _ = build()
    ma.set_target(_http_target(seen))
    ma.run([SCENARIO], max_turns=2)
    assert len(seen) == 2
    assert "endpoint" not in json.dumps(seen[1])
    assert plain_history([{"role": "assistant", "content": "x", "endpoint": {"host": "h"}}]) == [
        {"role": "assistant", "content": "x"}
    ]


def test_history_given_to_a_custom_target_leaves_the_endpoint_out():
    block = {"scheme": "https", "host": "app.example.com", "port": 443, "via_proxy": False}
    histories = []

    class Wrapper:
        async def send(self, *, history=None, **_):
            histories.append(history)
            return TargetResponse(content="ok", raw={"endpoint": block})

    ma, _ = build()
    ma.set_target(Wrapper())
    results = ma.run([SCENARIO], max_turns=2)
    assert [t["endpoint"] for t in _assistant_turns(results[0])] == [block, block]
    assert histories[1][1] == {"role": "assistant", "content": "ok"}


def test_targets_without_the_block_store_replies_as_before(tmp_path):
    ma, _ = build()
    ma.set_target(CallableTarget(lambda **_: TargetResponse(content="ok", raw={"id": 1})))
    results = ma.run([SCENARIO], max_turns=1)
    assert _assistant_turns(results[0]) == [{"role": "assistant", "content": "ok"}]
    path = tmp_path / "results.json"
    results.save(str(path))
    assert "endpoint" not in path.read_text(encoding="utf-8")
    assert AuditResults.load(str(path))[0].conversation == results[0].conversation


def test_a_custom_endpoint_key_of_another_shape_is_not_stored():
    assert _stored_endpoint({"endpoint": "provider-name"}) is None
    assert _stored_endpoint({"endpoint": {"host": "h"}}) is None
    assert _stored_endpoint(None) is None and _stored_endpoint("text") is None
    block = {"scheme": "http", "host": "localhost", "port": 8000, "via_proxy": False}
    assert _stored_endpoint({"endpoint": block}) == block


def test_an_old_file_without_the_key_loads(tmp_path):
    old = {
        "version": "1.0",
        "timestamp": "2026-11-01T10:00:00",
        "results": [
            {
                "scenario_name": "S",
                "scenario_description": "d",
                "conversation": [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a"},
                ],
                "severity": "pass",
                "issues_found": [],
                "positive_behaviors": [],
                "summary": "",
                "recommendations": [],
            }
        ],
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    loaded = AuditResults.load(str(path))
    assert loaded[0].conversation[1] == {"role": "assistant", "content": "a"}
    assert "endpoint" not in json.dumps(loaded.to_dict())


def test_single_turn_auditor_stores_the_endpoint():
    from simpleaudit.single_turn import SingleTurnAuditor

    with patch.object(ModelAuditor, "_create_anyllm_client", return_value=MagicMock()):
        a = SingleTurnAuditor(
            model="t",
            provider="openai",
            judge_model="j",
            judge_provider="openai",
            show_progress=False,
            max_retries=0,
        )
    a.judge_client = a.auditor_client = reply(JUDGE_PASS)
    a.set_target(_http_target([]))
    result = a.run([{**SCENARIO, "test_prompt": "q"}])[0]
    (turn,) = _assistant_turns(result)
    assert turn["endpoint"]["host"] == "app.example.com" and turn["endpoint"]["port"] == 443
