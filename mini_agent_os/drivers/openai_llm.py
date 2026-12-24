import copy
import json
import logging
from typing import Any

from openai import AsyncOpenAI
from pydantic import ValidationError

from mini_agent_os.config import LLMConfig
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.ports import BaseLLMDriver, LLMResponse

logger = logging.getLogger(__name__)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def parse_syscall(content: str) -> SyscallRequest:
    # Decode one outer object, tolerating fences or prose around it. Do not
    # scan nested fragments of a malformed object and accidentally execute them.
    start = content.find("{")
    if start < 0:
        raise ValueError("No JSON object")
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    data, end = decoder.raw_decode(content, start)
    if "{" in content[end:]:
        raise ValueError("Ambiguous multiple JSON objects")
    return SyscallRequest.model_validate(data)


def strict_response_schema(syscalls: list[dict]) -> dict:
    def strict(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("default", None)
            if node.get("type") == "object":
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}))
            for child in node.values():
                strict(child)
        elif isinstance(node, list):
            for child in node:
                strict(child)

    schemas = [copy.deepcopy(spec["parameters"]) for spec in syscalls]
    for schema in schemas:
        strict(schema)
    return {
        "type": "object", "additionalProperties": False, "required": ["thought", "syscall", "args"],
        "properties": {
            "thought": {"type": "string", "description": "Leave empty or give a brief public action label."},
            "syscall": {"type": "string", "enum": [spec["name"] for spec in syscalls]},
            "args": {"anyOf": schemas},
        },
    }


class OpenAICompatibleDriver(BaseLLMDriver):
    def __init__(self, config: LLMConfig, *, client: Any = None) -> None:
        self.config = config
        self._owns_client = client is None
        self.client = client if client is not None else AsyncOpenAI(
            base_url=config.base_url, api_key=config.api_key.get_secret_value(),
            timeout=config.timeout_sec, max_retries=0,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.close()

    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        instruction = (
            'Return exactly one JSON object: {"thought":"", "syscall":"name", "args":{}}. '
            "Use only the registered syscalls and obey their argument schemas. "
            "Keep thought empty; do not include reasoning traces. "
            "Tool results arrive as kernel_observation. Correct errors on your next step. "
            "Use sys_exit with a string result when done. Registered syscalls: "
            + json.dumps(available_syscalls, ensure_ascii=False)
        )
        wire_messages = [{"role": "system", "content": instruction}, *messages]
        kwargs: dict[str, Any] = {
            "model": self.config.model, "messages": wire_messages,
            "max_tokens": self.config.max_tokens, "timeout": self.config.timeout_sec,
        }
        if self.config.json_mode == "json_object":
            kwargs["response_format"] = {"type": "json_object"}
        elif self.config.json_mode == "json_schema":
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "agent_syscall", "strict": True, "schema": strict_response_schema(available_syscalls),
            }}
        response = await self.client.chat.completions.create(**kwargs)
        content = response.choices[0].message.content if response.choices else ""
        content = content if isinstance(content, str) else ""
        usage = getattr(response, "usage", None)
        tokens = getattr(usage, "total_tokens", None)
        estimated = type(tokens) is not int or tokens < 0
        if estimated:
            tokens = len(json.dumps(wire_messages, ensure_ascii=False).encode("utf-8")) + len(content.encode("utf-8")) + 32
            logger.warning("LLM usage missing; conservative UTF-8-size estimate used (%s tokens)", tokens)
        try:
            request = parse_syscall(content)
        except (ValueError, ValidationError):
            return LLMResponse(tokens_used=tokens, format_error="INVALID_SYSCALL_JSON", raw_content=content[:4000], tokens_estimated=estimated)
        return LLMResponse(request=request, tokens_used=tokens, tokens_estimated=estimated)
