"""Strict SSE framing and provider-specific completion contracts."""
import json
from app.handler.error_handler import ProviderFailure

_MAX_EVENT_BYTES = 32 * 1024 * 1024
_UNSPECIFIED = {"", "FINISH_REASON_UNSPECIFIED", "BLOCK_REASON_UNSPECIFIED"}


def explicit_reason(value):
    return isinstance(value, str) and value not in _UNSPECIFIED


def gemini_prompt_blocked(chunk):
    feedback = chunk.get("promptFeedback")
    return (isinstance(feedback, dict) and explicit_reason(feedback.get("blockReason"))
            and not chunk.get("candidates"))


def gemini_terminal_chunk(chunk):
    return gemini_prompt_blocked(chunk) or any(
        isinstance(candidate, dict) and explicit_reason(candidate.get("finishReason"))
        for candidate in (chunk.get("candidates") or [])
    )


def gemini_finish_to_openai(reason, *, tool_called=False):
    if not explicit_reason(reason):
        return None
    if reason == "STOP":
        return "tool_calls" if tool_called else "stop"
    if reason == "MAX_TOKENS":
        return "length"
    if reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
                  "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION", "MODEL_ARMOR"}:
        return "content_filter"
    # Do not translate an unrelated/unknown termination as successful "stop".
    raise ProviderFailure(502)


def parse_provider_object(raw):
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        raise ProviderFailure(502) from None
    if not isinstance(obj, dict):
        raise ProviderFailure(502)
    if "error" in obj:
        error = obj["error"]
        code = error.get("code") if isinstance(error, dict) else None
        raise ProviderFailure(code if type(code) is int else 502)
    return obj


async def _events(lines):
    """Assemble complete SSE messages, including repeated data fields; EOF is not a separator."""
    data = []
    size = 0
    event = None
    async for line in lines:
        if not isinstance(line, str):
            raise ProviderFailure(502)
        if not line:
            if data:
                if event == "error":
                    parse_provider_object("\n".join(data))  # preserve a numeric provider status, if any
                    raise ProviderFailure(502)
                yield "\n".join(data)
            data, size, event = [], 0, None
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            size += len(value.encode("utf-8")) + 1
            if size > _MAX_EVENT_BYTES:
                raise ProviderFailure(502)
            data.append(value)
        elif field == "event":
            event = value
    if data:
        raise ProviderFailure(502)


class _GeminiCompletion:
    def __init__(self, expected):
        self.expected = expected
        self.seen = set()
        self.finished = set()
        self.blocked = False

    def observe(self, chunk):
        if gemini_prompt_blocked(chunk):
            if self.seen:
                raise ProviderFailure(502)
            self.blocked = True
        candidates = chunk.get("candidates", [])
        if not isinstance(candidates, list):
            raise ProviderFailure(502)
        for position, candidate in enumerate(candidates):
            if not isinstance(candidate, dict) or self.blocked:
                raise ProviderFailure(502)
            index = candidate.get("index", position)
            if type(index) is not int or index < 0:
                raise ProviderFailure(502)
            content = candidate.get("content") or {}
            if not isinstance(content, dict) or (index in self.finished and content.get("parts")):
                raise ProviderFailure(502)
            self.seen.add(index)
            if explicit_reason(candidate.get("finishReason")):
                self.finished.add(index)

    def complete(self):
        return self.blocked or (bool(self.seen) and self.seen == self.finished and len(self.seen) >= self.expected)


async def validated_sse(response, protocol, *, expected_candidates=1):
    """Yield canonical data lines only after validating framing, JSON and completion markers."""
    media = response.headers.get("content-type", "").lower().split(";")[0].strip()
    if media != "text/event-stream":
        raise ProviderFailure(502)
    completion = _GeminiCompletion(expected_candidates) if protocol == "gemini" else None
    seen_choice = False
    async for raw in _events(response.aiter_lines()):
        if not raw.strip():
            continue
        if raw.strip() == "[DONE]":
            if protocol != "openai" or not seen_choice:
                raise ProviderFailure(502)
            yield "data: [DONE]"
            return
        obj = parse_provider_object(raw)
        if completion is not None:
            completion.observe(obj)
        else:
            choices = obj.get("choices", [])
            if not isinstance(choices, list) or any(not isinstance(choice, dict) for choice in choices):
                raise ProviderFailure(502)
            if choices:
                seen_choice = True
        yield "data: " + json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    if completion is None or not completion.complete():
        raise ProviderFailure(502)


def expected_gemini_candidates(payload):
    config = payload.get("generationConfig") or payload.get("generation_config") or {}
    count = config.get("candidateCount", config.get("candidate_count", 1)) if isinstance(config, dict) else 1
    return count if type(count) is int and count > 0 else 1



def map_openai_finish(source, translated, tool_indices):
    """Translate actual Gemini finish reasons for each candidate; no synthetic successful stop."""
    if gemini_prompt_blocked(source):
        translated["choices"] = [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]
        return translated
    candidates = {candidate.get("index", i): candidate for i, candidate in enumerate(source.get("candidates", []))}
    for choice in translated.get("choices", []):
        index = choice.get("index", 0)
        delta = choice.get("delta") or choice.get("message") or {}
        if delta.get("tool_calls"):
            tool_indices.add(index)
        original = candidates.get(index, {})
        choice["finish_reason"] = gemini_finish_to_openai(original.get("finishReason"), tool_called=index in tool_indices)
    return translated

def can_optimize_gemini(chunk):
    """Only split a single plain-text content frame, never semantic metadata."""
    candidates = chunk.get("candidates")
    if set(chunk) != {"candidates"} or not isinstance(candidates, list) or len(candidates) != 1:
        return False
    candidate = candidates[0]
    if not isinstance(candidate, dict) or set(candidate) - {"index", "content"}:
        return False
    content = candidate.get("content")
    if not isinstance(content, dict) or set(content) - {"parts", "role"}:
        return False
    parts = content.get("parts")
    return (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
            and set(parts[0]) == {"text"} and isinstance(parts[0]["text"], str))
