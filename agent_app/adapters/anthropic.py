"""Anthropic SDK request and streaming boundary."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from .common import anthropic_history, null_progress, scope_anthropic, visible_stream

DEEPSEEK_MESSAGES_URL = 'https://api.deepseek.com/anthropic'


def is_deepseek_messages_endpoint(origin: str) -> bool:
    provider, separator, url = origin.partition('@')
    # The adapter's replay origin can carry a provider prefix. Match the
    # endpoint itself because users can reach it through the Anthropic preset.
    endpoint = url if separator and '://' not in provider else origin
    return endpoint.rstrip('/') == DEEPSEEK_MESSAGES_URL


EPHEMERAL = {"type": "ephemeral"}


def _with_cache_control(block):
    return {**block, "cache_control": dict(EPHEMERAL)}


def cached_payload(system, history, tools):
    """Place cache_control breakpoints on tools, the stable system prefix and the conversation.

    A system prompt that separates stable and dynamic sections (core.prompt.SystemPrompt)
    sends the dynamic part as a reminder after the last cached message block, so
    per-call state such as todos or recent file evidence never invalidates the prefix.
    """
    tools = [*tools[:-1], _with_cache_control(tools[-1])] if tools else tools
    stable = getattr(system, "stable", None)
    dynamic = getattr(system, "dynamic", "") if stable is not None else ""
    if stable is None:
        stable = system
    history = [dict(message) for message in history]
    last = history[-1] if history else None
    if last is not None and last.get("role") == "user":
        content = last["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        if blocks:
            blocks[-1] = _with_cache_control(blocks[-1])
            if dynamic:
                blocks.append({"type": "text", "text": f"<system-reminder>\n{dynamic}\n</system-reminder>"})
                dynamic = ""
            last["content"] = blocks
    system_blocks = []
    if stable:
        system_blocks.append(_with_cache_control({"type": "text", "text": str(stable)}))
    if dynamic:
        system_blocks.append({"type": "text", "text": dynamic})
    return system_blocks or system, history, tools


@dataclass(frozen=True, slots=True)
class AnthropicAdapter:
    client: Any
    progress: Callable[[str], AbstractContextManager] = null_progress
    origin: str = ""
    prompt_cache: bool = False

    def _payload(self, system, messages, tools, model):
        history = anthropic_history(messages, origin=self.origin, model=model)
        if not self.prompt_cache:
            return system, history, tools
        return cached_payload(system, history, tools)

    def project_request(self, *, system, messages, tools, model):
        return {'system': system, 'messages': anthropic_history(messages, origin=self.origin, model=model), 'tools': tools}

    def _thinking(self, thinking):
        if thinking is None and is_deepseek_messages_endpoint(self.origin):
            return {'type': 'disabled'}
        return thinking

    def create(
        self,
        *,
        system,
        messages,
        model,
        max_tokens,
        tools,
        thinking=None,
    ):
        system, history, tools = self._payload(system, messages, tools, model)
        request = {
            "model": model,
            "messages": history,
            "max_tokens": max_tokens,
        }
        if system is not None:
            request["system"] = system
        if tools is not None:
            request["tools"] = tools
        thinking = self._thinking(thinking)
        if thinking is not None:
            request["thinking"] = thinking
        return scope_anthropic(self.client.messages.create(**request), self.origin, model)

    def create_streaming(
        self,
        *,
        system,
        messages,
        model,
        max_tokens,
        tools,
        thinking=None,
    ):
        system, history, tools = self._payload(system, messages, tools, model)
        request = {
            "model": model,
            "system": system,
            "messages": history,
            "tools": tools,
            "max_tokens": max_tokens,
        }
        thinking = self._thinking(thinking)
        if thinking is not None:
            request["thinking"] = thinking
        with visible_stream(self.progress) as emit, self.client.messages.stream(**request) as stream:
            for chunk in stream.text_stream:
                if chunk:
                    emit(chunk)
            return scope_anthropic(stream.get_final_message(), self.origin, model)
