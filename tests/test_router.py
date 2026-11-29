"""Key/model rotation without live Gemini calls or secret disclosure."""

from types import SimpleNamespace

from google.genai import errors
from google.genai._interactions import APIError as DecisionAPIError

from agent import llm_router


def _api_error(code):
    return errors.ClientError(code, {"error": {"code": code, "message": f"simulated {code}", "status": "TEST"}})


def test_load_keys_skips_empty_and_duplicate_fallbacks(monkeypatch):
    values = {"GEMINI_API_KEY": "primary-secret", "GEMINI_FB1_API_KEY": "", "GEMINI_FB2_API_KEY": "primary-secret"}
    monkeypatch.setattr(llm_router, "get_config", lambda key: values.get(key, ""))
    assert [slot.alias for slot in llm_router.load_key_slots()] == ["PRIMARY"]


def test_429_and_503_rotate_keys_then_models():
    calls = []
    sleeps = []

    class FakeModels:
        def __init__(self, alias):
            self.alias = alias

        def generate_content(self, *, model, contents, config):
            calls.append((self.alias, model))
            if model == "gemini-3.6-flash":
                raise _api_error(429)
            if self.alias == "PRIMARY" and model == "gemini-3.7-flash":
                raise errors.ServerError(503, {"error": {"code": 503, "message": "unavailable", "status": "UNAVAILABLE"}})
            return SimpleNamespace(text="ok", usage_metadata=None)

    router = llm_router.LLMRouter(
        [llm_router.KeySlot("PRIMARY", "secret-1"), llm_router.KeySlot("FB1", "secret-2")],
        client_factory=lambda key: SimpleNamespace(models=FakeModels("PRIMARY" if key == "secret-1" else "FB1")),
        sleep=sleeps.append, jitter=lambda low, high: 0.2,
    )
    result = router.generate("prompt", None)
    assert result.key_alias == "FB1"
    assert result.model_used == "gemini-3.7-flash"
    assert result.retry_count == 3
    assert calls == [("PRIMARY", "gemini-3.6-flash"), ("FB1", "gemini-3.6-flash"),
                     ("PRIMARY", "gemini-3.7-flash"), ("FB1", "gemini-3.7-flash")]
    assert sleeps == [0.2]
    assert "secret-1" not in str(result.attempts)
    calls.clear()
    router.generate("another prompt", None)
    assert all(model != "gemini-3.6-flash" for _, model in calls)
    assert ("PRIMARY", "gemini-3.7-flash") not in calls  # 503 pair is cooling down


def test_decision_429_rotates_key():
    calls = []

    class FakeDecisions:
        def __init__(self, alias):
            self.alias = alias

        def create(self, **kwargs):
            calls.append((self.alias, kwargs["model"]))
            if self.alias == "PRIMARY":
                error = DecisionAPIError("simulated decision quota", None, body={})
                error.status_code = 429
                raise error
            return SimpleNamespace(answers={}, usage=None)

    router = llm_router.LLMRouter(
        [llm_router.KeySlot("PRIMARY", "one"), llm_router.KeySlot("FB1", "two")],
        client_factory=lambda key: SimpleNamespace(decisions=FakeDecisions("PRIMARY" if key == "one" else "FB1")),
        sleep=lambda _: None,
    )
    result = router.decide(input="case", questions={"x": {"type": "noul", "instructions": "yes?"}}, phase="gatekeeper")
    assert result.key_alias == "FB1"
    assert result.retry_count == 1
    assert calls == [("PRIMARY", "gemini-decision-1"), ("FB1", "gemini-decision-1")]
    assert all(attempt["phase"] == "gatekeeper" for attempt in result.attempts)
