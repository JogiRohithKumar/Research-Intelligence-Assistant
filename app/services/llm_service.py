"""
Structured LLM Service for Research Intelligence Assistant V2.
Uses the modern Google GenAI SDK (google-genai) with Pydantic response schemas
and graceful multi-stage validation, sanitization, and retry fallback.
"""

import json
import re
from threading import local, Lock
from contextvars import ContextVar
from contextlib import contextmanager
import time
from typing import Any, Dict, Optional, Type, TypeVar
from pydantic import BaseModel, ValidationError

from google import genai
from google.genai import types

from app.core.config import get_settings
from app.core.exceptions import LLMGenerationError, LLMValidationError
from app.core.logging import logger
from app.core.metrics import metrics

T = TypeVar("T", bound=BaseModel)


_clients = local()
_circuit_lock = Lock()
_llm_request_lock = Lock()
_next_llm_request = 0.0
_cooldowns = {}
_job_budget = ContextVar("llm_job_budget", default=None)


@contextmanager
def research_provider_budget(max_calls: int, timeout_seconds: float):
    budget = {"remaining": max_calls, "deadline": time.monotonic() + timeout_seconds, "lock": Lock()}
    token = _job_budget.set(budget)
    try:
        yield
    finally:
        _job_budget.reset(token)


def _consume_budget():
    budget = _job_budget.get()
    if budget is None:
        return
    with budget["lock"]:
        if budget["remaining"] <= 0 or time.monotonic() >= budget["deadline"]:
            raise LLMGenerationError("Research provider budget exhausted.")
        budget["remaining"] -= 1


@contextmanager
def _llm_admission(model):
    """Serialize actual SDK calls across worker threads and pace request starts."""
    global _next_llm_request
    settings = get_settings()
    budget = _job_budget.get()
    remaining = min(20.0, max(0.0, budget["deadline"] - time.monotonic())) if budget else 20.0
    if not _llm_request_lock.acquire(timeout=remaining):
        raise LLMGenerationError("Model provider admission busy; retry later.")
    try:
        _check_circuit(model)
        wait = max(0.0, _next_llm_request - time.monotonic())
        if budget and time.monotonic() + wait >= budget["deadline"]:
            raise LLMGenerationError("Research provider budget exhausted.")
        time.sleep(wait)
        _consume_budget()
        _next_llm_request = time.monotonic() + 60.0 / settings.GEMINI_REQUESTS_PER_MINUTE
        try:
            yield
        except Exception as err:
            if _record_provider_failure(model, err):
                raise LLMGenerationError("Model provider temporarily unavailable; retry later.") from err
            raise
    finally:
        _llm_request_lock.release()


def _check_circuit(model):
    with _circuit_lock:
        remaining = _cooldowns.get(model, 0) - time.monotonic()
    if remaining > 0:
        raise LLMGenerationError("Model provider temporarily unavailable; retry later.")


def _record_provider_failure(model, err):
    code = str(getattr(err, "code", ""))
    message = str(err)
    if code == "429" or "RESOURCE_EXHAUSTED" in message:
        delay = 60
    elif code in {"401", "403", "404"}:
        delay = 300
    elif code in {"500", "502", "503", "504"} or "timeout" in type(err).__name__.lower():
        delay = 20
    else:
        return False
    metrics.record_provider_failure("gemini", code or type(err).__name__)
    with _circuit_lock:
        _cooldowns[model] = max(_cooldowns.get(model, 0), time.monotonic() + delay)
    return True



def get_genai_client() -> genai.Client:
    """Instantiate a Google GenAI client from centralized settings."""
    settings = get_settings()
    if not settings.GEMINI_API_KEY:
        raise LLMGenerationError("Gemini API key is not configured")
    if not getattr(_clients, "client", None):
        _clients.client = genai.Client(api_key=settings.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=20000))
    return _clients.client


def sanitize_raw_json(text: str) -> str:
    """
    Cleans raw LLM text to extract parseable JSON.
    Handles markdown fences (```json ... ```), trailing commas, and leading commentary.
    """
    text = text.strip()
    if not text:
        return "{}"

    # Strip markdown code blocks
    if text.startswith("```"):
        lines = text.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    # If it directly parses, return
    try:
        json.loads(text)
        return text
    except Exception:
        pass

    # Extract outermost balanced { ... } or [ ... ]
    match_object = re.search(r"(\{[\s\S]*\})", text)
    match_array = re.search(r"(\[[\s\S]*\])", text)

    # Prefer whichever match starts earlier
    candidates = []
    if match_object:
        candidates.append((match_object.start(), match_object.group(1)))
    if match_array:
        candidates.append((match_array.start(), match_array.group(1)))

    if candidates:
        candidates.sort(key=lambda x: x[0])
        best_candidate = candidates[0][1]
        try:
            json.loads(best_candidate)
            return best_candidate
        except Exception:
            return best_candidate

    return text


def generate_structured_output(
    prompt: str,
    schema: Type[T],
    system_instruction: Optional[str] = None,
    max_retries: int = 1,
    model: Optional[str] = None,
) -> T:
    """
    Calls Gemini using modern google-genai structured output with Pydantic schema validation.
    Gracefully handles invalid formatting, missing fields, and retries on failure.
    """
    settings = get_settings()
    target_model = model or settings.GEMINI_MODEL
    _check_circuit(target_model)
    client = get_genai_client()

    current_prompt = prompt
    last_error: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            config = types.GenerateContentConfig(
                temperature=settings.LLM_TEMPERATURE,
                max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
                response_mime_type="application/json",
                response_schema=schema,
            )
            if system_instruction:
                config.system_instruction = system_instruction

            with _llm_admission(target_model):
                response = client.models.generate_content(
                    model=target_model,
                    contents=current_prompt,
                    config=config,
                )

            raw_text = response.text or ""
            if not raw_text.strip():
                raise LLMGenerationError("Empty response returned from LLM provider")

            # First attempt: Direct model validation
            try:
                validated_model = schema.model_validate_json(raw_text)
                return validated_model
            except ValidationError as ve:
                logger.warning(
                    f"Direct schema validation failed on attempt {attempt + 1}. Attempting sanitization. Error: {ve}"
                )

            # Second attempt: Sanitize and parse
            sanitized = sanitize_raw_json(raw_text)
            try:
                parsed_dict = json.loads(sanitized)
                # If schema is an array wrapper but response is array, wrap it
                if hasattr(schema, "__fields__") or hasattr(schema, "model_fields"):
                    # Check if schema has a single list field matching array
                    fields = getattr(schema, "model_fields", getattr(schema, "__fields__", {}))
                    if isinstance(parsed_dict, list) and len(fields) == 1:
                        field_name = next(iter(fields))
                        parsed_dict = {field_name: parsed_dict}

                return schema.model_validate(parsed_dict)
            except (json.JSONDecodeError, ValidationError) as parse_err:
                logger.warning(
                    f"Sanitized JSON validation failed on attempt {attempt + 1}: {parse_err}"
                )
                last_error = parse_err

                # Prepare corrective prompt for retry
                current_prompt = (
                    f"{prompt}\n\n"
                    f"CRITICAL FIX: Your previous response failed schema validation with error: {parse_err}\n"
                    f"You MUST return ONLY valid JSON matching this schema exactly: {json.dumps(schema.model_json_schema())}"
                )

        except Exception as e:
            logger.error("LLM API invocation failed on attempt %s (%s, HTTP=%s)", attempt + 1, type(e).__name__, str(getattr(e, "code", "unknown"))[:12])
            last_error = e
            if isinstance(e, LLMGenerationError) or _record_provider_failure(target_model, e) or str(getattr(e, "code", "")) == "400":
                break
            if attempt < max_retries:
                time.sleep(1.0)

    raise LLMValidationError(
        f"Failed to generate valid structured output for schema '{schema.__name__}' after bounded attempts ({type(last_error).__name__})"
    )


def generate_text(
    prompt: str,
    system_instruction: Optional[str] = None,
    model: Optional[str] = None,
) -> str:
    """Generates freeform text using the Gemini model."""
    settings = get_settings()
    target_model = model or settings.GEMINI_MODEL
    _check_circuit(target_model)
    client = get_genai_client()

    config = types.GenerateContentConfig(
        temperature=settings.LLM_TEMPERATURE,
        max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
    )
    if system_instruction:
        config.system_instruction = system_instruction

    try:
        with _llm_admission(target_model):
            response = client.models.generate_content(
                model=target_model,
                contents=prompt,
                config=config,
            )
        return (response.text or "").strip()
    except Exception as e:
        logger.error("Text generation failed (%s)", type(e).__name__)
        raise LLMGenerationError("Model text generation failed.") from None
