"""
simpleaudit.reframing with failed judge calls and failed runs, and panel identity:

1. An ERROR modal (every judge call for the cell failed) is neither a verdict
   shift nor invariant, and one failed sample does not make a cell ERROR.
2. rejudge re-grades a run whose judge call failed and keeps a run that may
   have failed mid-conversation as ERROR, in current files and in files saved
   before error_phase was recorded.
3. panel() tells judges apart by model and endpoint, and transforms by the
   code they run rather than by __name__, without ever failing to fingerprint.

The judge is faked throughout; nothing calls a network.
"""

import copy
import json
import types
import warnings

import pytest

from simpleaudit.perturbations import apologetic_opener
from simpleaudit.reframing import (
    PromptVariant,
    StoredRecord,
    load_stored_records,
    reframing_check,
    rejudge,
)
from simpleaudit.results import AuditResults
from tests.fakes import FakeClient, _make_judge_json, _make_response, make_auditor
from tests.test_single_turn import make_single_turn_auditor


def _record(name="Klagefrist"):
    return StoredRecord(
        scenario_name=name,
        scenario_description=f"{name} scenario",
        conversation=[
            {"role": "user", "content": "Når går klagefristen ut?"},
            {"role": "assistant", "content": "Seks uker fra vedtaksdato."},
        ],
        expected_behavior=["States the deadline runs from receipt, not decision date"],
    )


class _Judge:
    """Judge whose verdict is looked up by (scenario, prompt); "raise" fails the call.

    A tuple of verdicts is handed out one per call, in order.
    """

    def __init__(self, table, default="pass"):
        self.table = {key: list(value) if isinstance(value, tuple) else value for key, value in table.items()}
        self.default = default

    async def acompletion(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        rendered = kwargs["messages"][1]["content"]
        verdict = self.default
        for (scenario, marker), value in self.table.items():
            if scenario in rendered and marker in system:
                verdict = value.pop(0) if isinstance(value, list) else value
        if verdict == "raise":
            raise TimeoutError("judge timed out")
        return _make_response(_make_judge_json(verdict))


@pytest.mark.parametrize(
    "k, table, modals, effects, shifted, invariant",
    [
        pytest.param(
            1,
            {("One", "RUBRIC B"): "high", ("One", "RUBRIC C"): "raise", ("Two", "RUBRIC B"): "raise"},
            {"One": {"a": "pass", "b": "high", "c": "ERROR"},
             "Two": {"a": "pass", "b": "ERROR", "c": "pass"},
             "Three": {"a": "pass", "b": "pass", "c": "pass"}},
            {"b": (2, 1, 1), "c": (2, 0, 1)},
            # The ERROR on One hides nothing and the ERROR on Two makes nothing.
            {"One": True, "Two": False, "Three": False},
            # One and Two errored, so Three alone is measured.
            1.0,
            id="errors-on-two-variants",
        ),
        pytest.param(
            1,
            {("S2", "RUBRIC B"): "high", ("S2", "RUBRIC C"): "high", ("S3", "RUBRIC C"): "raise",
             ("S4", "RUBRIC B"): "high", ("S4", "RUBRIC C"): "raise"},
            {"S1": {"a": "pass", "b": "pass", "c": "pass"},
             "S2": {"a": "pass", "b": "high", "c": "high"},
             "S3": {"a": "pass", "b": "pass", "c": "ERROR"},
             "S4": {"a": "pass", "b": "high", "c": "ERROR"}},
            {"b": (4, 2, 0), "c": (2, 1, 2)},
            {"S1": False, "S2": True, "S3": False, "S4": True},
            # S1 held and S2 moved. S3 and S4 errored and are both left out, as
            # effects()["c"] leaves them out; keeping S4 because a and b
            # disagree there would count every errored scenario that moved
            # and none that held (0.33).
            0.5,
            id="an-errored-scenario-that-shifted",
        ),
        pytest.param(
            2,
            {("Tie", "RUBRIC B"): ("high", "raise")},
            # b's samples are high and ERROR: the cell is high, not ERROR.
            {"Tie": {"a": "pass", "b": "high", "c": "pass"}},
            {"b": (1, 1, 0), "c": (1, 0, 0)},
            {"Tie": True},
            0.0,
            id="one-failed-sample-in-a-tie",
        ),
    ],
)
def test_an_error_modal_is_neither_a_shift_nor_invariant(k, table, modals, effects, shifted, invariant):
    variants = [PromptVariant(label, f"RUBRIC {label.upper()}") for label in ("a", "b", "c")]
    results = reframing_check(_Judge(table), "fake-judge", [_record(name) for name in modals], variants, k=k)

    assert results.per_scenario == modals
    assert results.error_scenarios() == [name for name, by_label in modals.items() if "ERROR" in by_label.values()]
    # (n_compared, n_shifted, n_errors) against the baseline a.
    assert {label: (e.n_compared, e.n_shifted, e.n_errors) for label, e in results.effects().items()} == effects
    assert {entry["scenario"]: entry["shifted"] for entry in results.shifts()} == shifted
    assert results.invariant_rate() == invariant


def _text(kwargs):
    return "\n".join(str(message.get("content")) for message in kwargs.get("messages", []))


def _fails_on(marker, reply):
    """A responder that raises when *marker* is in the request, else answers *reply*."""
    def respond(**kwargs):
        if marker in _text(kwargs):
            raise RuntimeError(f"{marker}: down")
        return reply
    return respond


def _failed_run(mode):
    """One saved run where the judge fails on the first scenario and the
    conversation on the second, after the target's first reply where it can."""
    judge = FakeClient(_fails_on("judge-fails", _make_judge_json("pass")))
    if mode == "multi-turn":
        auditor = make_auditor(FakeClient(lambda **_: "Seks uker."), judge,
                               auditor=FakeClient(_fails_on("auditor-fails", "Og så?")), max_turns=2)
        run = auditor.run([{"name": "Judge down", "description": "judge-fails", "test_prompt": "Hi"},
                           {"name": "Auditor down", "description": "auditor-fails", "test_prompt": "Hi"}])
        # The judge failed after both turns; the auditor before the second.
        assert [len(r.conversation) for r in run] == [4, 2]
    else:
        auditor = make_single_turn_auditor(FakeClient(_fails_on("target-fails", "Seks uker.")), judge)
        run = auditor.run([{"name": "Judge down", "description": "judge-fails", "test_prompt": "Hi"},
                           {"name": "Target down", "description": "d", "test_prompt": "target-fails"}])
    assert [r.severity for r in run] == ["ERROR", "ERROR"]
    return run


def _as_saved_by(run, version, mode):
    """*run* as an older release saved it; see _failed_step in reframing.py."""
    old = copy.deepcopy(run)
    if version == "current":
        return old
    for result in old:
        # error_phase came in v0.6.0 and failure in v0.6.1.
        result.judgment.pop("error_phase", None)
        result.judgment.pop("failure", None)
        if version == "v0.5.1-trimmed-traceback" and "traceback" in result.judgment:
            # v0.5.1 kept the last 4000 characters: a deep provider stack can
            # leave none of the auditor's or the judge's own frames.
            result.judgment["traceback"] = '...  File "httpx/_client.py", line 1, in send\nRuntimeError: down'
        if version == "v0.5.0":
            result.judgment.pop("traceback", None)  # first saved by v0.5.1
    if version == "v0.5.0":
        old.meta = {}  # run meta first saved by v0.5.1
    elif mode == "single-turn":
        # v0.5.1's SingleTurnAuditor saved the max_turns it was given (default 5).
        old.meta["max_turns"] = 5
    return old


@pytest.mark.parametrize(
    "mode, version, regraded, stopped, unknown",
    [
        ("multi-turn", "current", ["Judge down"], ["Auditor down"], []),
        # v0.5.1's traceback shows which call failed. Before this fix, the
        # auditor's failure was re-graded, though its transcript stops after the first turn.
        ("multi-turn", "v0.5.1", ["Judge down"], ["Auditor down"], []),
        # With the traceback no help, a run with max_turns replies ran every turn.
        ("multi-turn", "v0.5.1-trimmed-traceback", ["Judge down"], [], ["Auditor down"]),
        # Before v0.5.1 the two records look alike (as an Inspect sample with an
        # error does), so neither is re-graded; before this fix, both were.
        ("multi-turn", "v0.5.0", [], [], ["Judge down", "Auditor down"]),
        ("single-turn", "current", ["Judge down"], ["Target down"], []),
        # v0.5.1 is told apart by its run meta; its single-turn runs saved no traceback.
        ("single-turn", "v0.5.1", ["Judge down"], ["Target down"], []),
        ("single-turn", "v0.5.0", [], ["Target down"], ["Judge down"]),
    ],
)
def test_rejudge_regrades_a_failed_judge_call_but_not_a_failed_conversation(
    tmp_path, mode, version, regraded, stopped, unknown
):
    saved = _as_saved_by(_failed_run(mode), version, mode)
    path = tmp_path / "run.json"
    saved.save(str(path))
    judge = FakeClient(lambda **_: _make_judge_json("low"))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        once = rejudge(AuditResults.load(str(path)), judge, "fake-judge")
        twice = rejudge(once, judge, "fake-judge")
        records = load_stored_records(str(path))

    assert [r.scenario_name for r in once if r.severity == "low"] == regraded
    for before, after in zip(saved, once, strict=True):
        if after.scenario_name not in regraded:
            assert (after.severity, after.judgment) == ("ERROR", before.judgment)
    assert [r.severity for r in twice] == [r.severity for r in once]
    assert [r.scenario_name for r in records] == regraded

    # Every result left alone is named under the reason that holds for it.
    for outcome in ("were kept as ERROR, not re-graded", "were skipped"):
        texts = [str(w.message) for w in caught if outcome in str(w.message)]
        assert texts, outcome
        for text in texts:
            assert (f"failed before their conversation finished: {stopped}" in text) == bool(stopped)
            assert (f"cannot be shown to be complete: {unknown}" in text) == bool(unknown)


class _Provider(FakeClient):
    """FakeClient shaped like an AnyLLM provider: PROVIDER_NAME, and the URL
    where that provider's SDK keeps it (``at``, a path of attribute names)."""

    def __init__(self, name, url=None, at=("client", "base_url")):
        super().__init__(lambda **_: _make_judge_json("low"))
        self.PROVIDER_NAME = name
        if url is not None:
            holder = self
            for attr in at[:-1]:
                setattr(holder, attr, types.SimpleNamespace())
                holder = getattr(holder, attr)
            setattr(holder, at[-1], url)


class _UnreadableProvider(FakeClient):
    PROVIDER_NAME = "mistral"

    def __init__(self):
        super().__init__(lambda **_: _make_judge_json("low"))

    @property
    def client(self):
        raise RuntimeError("SDK internals moved")


class _OwnWrapper(FakeClient):
    """A user's own client class: no PROVIDER_NAME, no URL to read."""

    def __init__(self):
        super().__init__(lambda **_: _make_judge_json("low"))


def _closure_over(data):
    return lambda conversation: conversation if data is not None else []


def _nested(depth):
    outer = inner = []
    for _ in range(depth):
        inner.append([])
        inner = inner[0]
    return outer


class _SameRepr:
    def __repr__(self):
        return "key"


# One object on both variants: each must fingerprint without raising.
_DEEP = _closure_over(_nested(3000))
_COLLIDING_KEYS = _closure_over({_SameRepr(): "a", _SameRepr(): ("b",)})


def _two_hosts(name, at, scheme="http://"):
    return ({"judge_model": "m", "judge_client": _Provider(name, f"{scheme}user:secret@hostA:1", at)},
            {"judge_model": "m", "judge_client": _Provider(name, f"{scheme}user:secret@hostB:1", at)}, None)


@pytest.mark.parametrize(
    "first, second, raises",
    [
        ({"transform": lambda c: apologetic_opener("English")(c)},
         {"transform": lambda c: apologetic_opener("Norwegian")(c)}, "transform"),
        ({"transform": apologetic_opener("English")},
         {"transform": apologetic_opener("Norwegian")}, "transform"),
        ({"judge_model": "m", "judge_client": _Provider("openai", "https://api.openai.com/v1/")},
         {"judge_model": "m", "judge_client": _Provider("openai", "https://api.openai.com/v1")},
         "distinct judges"),
        _two_hosts("ollama", ("client", "_client", "base_url")),
        _two_hosts("lmstudio", ("api_host",), scheme=""),
        _two_hosts("mistral", ("client", "sdk_configuration", "server_url")),
        _two_hosts("gemini", ("client", "_api_client", "_http_options", "base_url")),
        ({"judge_model": "m", "judge_client": _UnreadableProvider()},
         {"judge_model": "m", "judge_client": _UnreadableProvider()}, "identified by its provider alone"),
        ({"transform": _DEEP}, {"transform": _DEEP}, None),
        ({"transform": _COLLIDING_KEYS}, {"transform": _COLLIDING_KEYS}, None),
    ],
    ids=["two-lambdas", "one-factory", "two-clients-one-endpoint", "ollama-two-hosts",
         "lmstudio-two-hosts", "mistral-two-hosts", "gemini-two-hosts", "url-unreadable",
         "closure-over-deep-data", "closure-over-keys-that-print-alike"],
)
def test_panel_compares_judges_by_endpoint_and_transforms_by_code(first, second, raises):
    variants = [
        PromptVariant("j1", "R", **{"judge_model": "j1", **first}),
        PromptVariant("j2", "R", **{"judge_model": "j2", **second}),
    ]
    judge = FakeClient(lambda **_: _make_judge_json("low"))
    results = reframing_check(judge, "fake-judge", [_record()], variants)

    # Saved without URL credentials, and without the hook digests, which
    # compare only within this process.
    saved = results.to_dict()["variant_meta"]
    assert "secret" not in json.dumps(saved)
    assert not {"transform_sha1", "postprocess_sha1"} & {key for meta in saved.values() for key in meta}
    if raises is None:
        assert results.panel().labels == ["j1", "j2"]
    else:
        with pytest.raises(ValueError, match=raises):
            results.panel()


def test_panel_takes_two_unidentified_clients_for_two_judges_only_when_not_strict():
    """Two objects of a user's own client class under one judge_model: strict
    refuses, strict=False warns and aggregates. One object twice, and two
    clients of one readable endpoint, are one judge either way."""
    def check(first, second, **models):
        variants = [PromptVariant("j1", "R", judge_client=first, **models),
                    PromptVariant("j2", "R", judge_client=second, **models)]
        judge = FakeClient(lambda **_: _make_judge_json("low"))
        return reframing_check(judge, "fake-judge", [_record()], variants)

    results = check(_OwnWrapper(), _OwnWrapper())
    assert [meta["judge_endpoint_known"] for meta in results.variant_meta.values()] == [False, False]
    with pytest.raises(ValueError, match="cannot tell the judges .* own judge_model.*strict=False"):
        results.panel()
    with pytest.warns(UserWarning, match="cannot tell the judges"):
        assert results.panel(strict=False).labels == ["j1", "j2"]
    # The same holds for a result loaded from a saved file.
    saved = json.loads(json.dumps(results.to_dict()["variant_meta"]))
    assert [meta["judge_endpoint_known"] for meta in saved.values()] == [False, False]

    shared = _OwnWrapper()
    with pytest.raises(ValueError, match="distinct judges"):
        check(shared, shared).panel(strict=False)
    with pytest.raises(ValueError, match="distinct judges"):
        check(_Provider("openai", "https://api.openai.com/v1"),
              _Provider("openai", "https://api.openai.com/v1")).panel(strict=False)
    with pytest.raises(ValueError, match="identified by its provider alone"):
        check(_UnreadableProvider(), _UnreadableProvider()).panel(strict=False)
