import asyncio
import copy
import json
import logging
import time
from typing import Any, Awaitable, Callable

import httpx
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from pydantic import ValidationError

from mini_agent_os.config import LLMConfig
from mini_agent_os.drivers.llm_network import diagnose, network_route
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.ports import BaseLLMDriver, ConnectivityReport, Event, LLMNetworkError, LLMResponse

logger = logging.getLogger(__name__)
NETWORK_ERRORS = (APIConnectionError, APIStatusError, httpx.TransportError, asyncio.TimeoutError, TimeoutError)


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
                keys = node.pop("propertyNames", {}).get("enum")
                if keys and isinstance(node.get("additionalProperties"), dict):
                    node["properties"] = {key: copy.deepcopy(node["additionalProperties"]) for key in keys}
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
        self.endpoint, self.proxy_used = network_route(config)
        self.client = client if client is not None else AsyncOpenAI(
            base_url=config.base_url, api_key=config.api_key.get_secret_value(),
            timeout=config.timeout_sec, max_retries=0,
            http_client=httpx.AsyncClient(
                proxy=config.proxy_url.get_secret_value() if config.proxy_url else None,
                trust_env=config.trust_env, timeout=config.timeout_sec,
            ),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.close()

    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        return await self.step_with_events(messages, available_syscalls, self._log_event)

    @staticmethod
    async def _log_event(event: Event) -> None:
        logger.info("%s %s", event.event_type, event.summary)

    async def check_connectivity(self) -> ConnectivityReport:
        started = time.perf_counter()
        timeout = min(5.0, self.config.timeout_sec)
        try:
            await asyncio.wait_for(self.client.models.list(timeout=timeout), timeout=timeout)
        except NETWORK_ERRORS as exc:
            diagnostic, _ = diagnose(exc, self.endpoint, self.proxy_used)
            return ConnectivityReport(ok=False, latency_ms=(time.perf_counter() - started) * 1000,
                                      **diagnostic.model_dump())
        return ConnectivityReport(ok=True, latency_ms=(time.perf_counter() - started) * 1000,
                                  sanitized_message="Model endpoint is reachable.",
                                  endpoint=self.endpoint, proxy_used=self.proxy_used)

    async def _completion(self, kwargs: dict, emit: Callable[[Event], Awaitable[None]]):
        for attempt in range(1, self.config.max_retries + 2):
            try:
                return await asyncio.wait_for(self.client.chat.completions.create(**kwargs),
                                              timeout=self.config.timeout_sec)
            except NETWORK_ERRORS as exc:
                diagnostic, retry = diagnose(exc, self.endpoint, self.proxy_used)
                if not retry or attempt > self.config.max_retries:
                    raise LLMNetworkError(diagnostic) from None
                delay = self.config.retry_delay(attempt)
                detail = dict(diagnostic.model_dump(), failed_attempt=attempt, next_attempt=attempt + 1,
                              delay_sec=delay)
                await emit(Event("LLM_RETRY", f"{diagnostic.category}: retry {attempt} in {delay:g}s",
                                 json.dumps(detail)))
                await asyncio.sleep(delay)

    async def step_with_events(self, messages: list[dict], available_syscalls: list[dict],
                               emit: Callable[[Event], Awaitable[None]]) -> LLMResponse:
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
        response = await self._completion(kwargs, emit)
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
