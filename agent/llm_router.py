"""Rotate Gemini keys and models on quota, availability, and transport failures."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Any, Callable

from google import genai
from google.genai import errors, types
from google.genai._interactions import APIError as DecisionAPIError
from httpx2 import RequestError

from agent.config import get_config

MODEL_PRIORITY = (
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
)
DECISION_MODEL = "gemini-decision-1"
UNAVAILABLE_COOLDOWN_SECONDS = 600
KEY_NAMES = (
    ("PRIMARY", "GEMINI_API_KEY"),
    ("FB1", "GEMINI_FB1_API_KEY"),
    ("FB2", "GEMINI_FB2_API_KEY"),
)


@dataclass(frozen=True, repr=False)
class KeySlot:
    alias: str
    secret: str


@dataclass
class RoutedResponse:
    response: Any
    key_alias: str
    model_used: str
    retry_count: int
    attempts: list[dict[str, Any]]


def load_key_slots() -> list[KeySlot]:
    """Load configured keys and discard empty or duplicate fallback values."""
    slots = []
    seen = set()
    for alias, name in KEY_NAMES:
        value = get_config(name)
        if value and value not in seen:
            slots.append(KeySlot(alias, value))
            seen.add(value)
    if not slots:
        raise RuntimeError("No Gemini API key is configured")
    return slots


def _status(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(exc, "status_code", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _retryable(exc: BaseException) -> bool:
    return (_status(exc) in {429, 500, 502, 503, 504}
            or isinstance(exc, (RequestError, OSError, TimeoutError))
            or isinstance(exc, DecisionAPIError) and _status(exc) is None)


class LLMRouter:
    """Reuse clients and remember exhausted key/model pairs during a process run."""

    def __init__(
        self,
        slots: list[KeySlot] | None = None,
        *,
        client_factory: Callable[[str], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.slots = slots if slots is not None else load_key_slots()
        if not self.slots:
            raise ValueError("At least one nonempty Gemini API key is required")
        self._client_factory = client_factory or (
            lambda secret: genai.Client(api_key=secret, http_options=types.HttpOptions(api_version="v1beta", timeout=30000))
        )
        self._clients: dict[str, Any] = {}
        self._exhausted: set[tuple[str, str]] = set()
        self._unsupported_models: set[str] = set()
        self._unavailable_until: dict[tuple[str, str], float] = {}
        self._sleep = sleep
        self._jitter = jitter

    @classmethod
    def from_environment(cls) -> "LLMRouter":
        return cls()

    @classmethod
    def from_client(cls, client: Any) -> "LLMRouter":
        return cls([KeySlot("PRIMARY", "injected-test-client")], client_factory=lambda _: client)

    def _client(self, slot: KeySlot) -> Any:
        if slot.alias not in self._clients:
            self._clients[slot.alias] = self._client_factory(slot.secret)
        return self._clients[slot.alias]

    def _safe_error(self, exc: BaseException) -> str:
        message = str(exc)
        for slot in self.slots:
            message = message.replace(slot.secret, "[REDACTED]")
        return message

    def redact_error(self, exc: BaseException) -> str:
        """Return an exception message with every configured key masked."""
        return self._safe_error(exc)

    def _attempts(self, model: str, call: Callable[[Any], Any]) -> RoutedResponse:
        attempts: list[dict[str, Any]] = []
        last_error: BaseException | None = None
        for slot in self.slots:
            pair = (slot.alias, model)
            if pair in self._exhausted or model in self._unsupported_models or self._unavailable_until.get(pair, 0) > time.monotonic():
                continue
            started = time.perf_counter()
            try:
                response = call(self._client(slot))
                attempts.append({"key_alias": slot.alias, "model": model, "success": True,
                                 "latency_ms": round((time.perf_counter() - started) * 1000, 2)})
                return RoutedResponse(response, slot.alias, model, len([a for a in attempts if not a["success"]]), attempts)
            except (errors.APIError, DecisionAPIError, RequestError, OSError, TimeoutError) as exc:
                last_error = exc
                status = _status(exc)
                attempts.append({"key_alias": slot.alias, "model": model, "success": False,
                                 "status_code": status, "error_type": type(exc).__name__,
                                 "error": self._safe_error(exc),
                                 "latency_ms": round((time.perf_counter() - started) * 1000, 2)})
                if status == 429:
                    self._exhausted.add((slot.alias, model))
                elif status == 404:
                    self._unsupported_models.add(model)
                elif status in {401, 403}:
                    for candidate in MODEL_PRIORITY + (DECISION_MODEL,):
                        self._exhausted.add((slot.alias, candidate))
                elif status in {503, 504}:
                    self._unavailable_until[pair] = time.monotonic() + UNAVAILABLE_COOLDOWN_SECONDS
                    self._sleep(self._jitter(0.1, 0.5))
                if not _retryable(exc) and status not in {401, 403, 404}:
                    setattr(exc, "router_attempts", attempts)
                    raise
        if last_error is not None:
            setattr(last_error, "router_attempts", attempts)
            raise last_error
        raise RuntimeError(f"No available key for {model}")

    def generate(self, contents: Any, config: types.GenerateContentConfig) -> RoutedResponse:
        """Prefer each model in order, trying all configured keys before the next model."""
        all_attempts: list[dict[str, Any]] = []
        last_error: BaseException | None = None
        for model in MODEL_PRIORITY:
            if model in self._unsupported_models:
                continue
            try:
                routed = self._attempts(model, lambda client: client.models.generate_content(
                    model=model, contents=contents, config=config
                ))
                routed.attempts = all_attempts + routed.attempts
                routed.retry_count = sum(not a["success"] for a in routed.attempts)
                return routed
            except (errors.APIError, DecisionAPIError, RequestError, OSError, TimeoutError, RuntimeError) as exc:
                all_attempts.extend(getattr(exc, "router_attempts", []))
                last_error = exc
                if not _retryable(exc) and _status(exc) not in {401, 403, 404} and not isinstance(exc, RuntimeError):
                    setattr(exc, "router_attempts", all_attempts)
                    raise
        if last_error is not None:
            setattr(last_error, "router_attempts", all_attempts)
            raise last_error
        raise RuntimeError("No available Gemini model/key pair")

    def decide(self, *, input: str, questions: dict[str, Any], phase: str) -> RoutedResponse:
        """Rotate decision calls across keys without exposing their values."""
        routed = self._attempts(DECISION_MODEL, lambda client: client.decisions.create(
            model=DECISION_MODEL, input=input, questions=questions,
            api_version="v1beta", timeout=30,
        ))
        for attempt in routed.attempts:
            attempt["phase"] = phase
        return routed
