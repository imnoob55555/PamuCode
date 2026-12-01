"""Rewind the conversation, and optionally file tool edits, to before a user message.

Each user message carries its turn id (``_pamu_id``), which also names that
turn's file checkpoint, so both can be cut at the same point. Shell commands,
background work, teammates and memory notes are never undone.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

from ..adapters.common import generic_blocks
from ..core.context_history import user_text
from ..working_mode import PLAN_TOOLS
from .sessions import checkpoint

FILE_TOOLS = frozenset({"write_file", "edit_file"})
TODO_SNAPSHOTS_KEPT = 50
_GENERATED = ("[Compacted", "[Reactive compact]", "<reminder>", "[Scheduled:", "[Team inbox]",
              "<task_notification>", "Output token limit hit.")


@dataclass(frozen=True)
class RewindPoint:
    index: int
    text: str
    id: str | None
    later_ids: tuple[str, ...]
    untracked: bool


@dataclass(frozen=True)
class RewindPlan:
    point: RewindPoint
    turns: tuple
    files: tuple[str, ...]
    conflicts: tuple[str, ...]
    incomplete: bool
    side_effects: tuple[str, ...]


def remember_turn_start(session, request_id: str) -> None:
    """Keep the todo list a turn started with, so a rewind can put it back."""
    snapshots = session.context_state.setdefault("turn_todos", {})
    if session.todos:
        snapshots[request_id] = copy.deepcopy(session.todos)
    for stale in list(snapshots)[:-TODO_SNAPSHOTS_KEPT]:
        del snapshots[stale]
    if not snapshots:
        del session.context_state["turn_todos"]


def _blocks(message, kind):
    return [block for block in generic_blocks(message["content"]) if block["type"] == kind]


def rewind_points(history) -> list[RewindPoint]:
    """User messages the conversation can be cut before, newest first."""
    points, later, untracked = [], [], False
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        text = user_text(message)
        if not text or text.startswith(_GENERATED) or _blocks(message, "tool_result"):
            continue
        identifier = message.get("_pamu_id")
        if identifier:
            later.append(identifier)
        else:
            untracked = True
        previous = history[index - 1] if index else None
        if previous is not None and previous["role"] == "assistant" and _blocks(previous, "tool_use"):
            continue
        points.append(RewindPoint(index, text, identifier, tuple(later), untracked))
    return points


def plan_rewind(runtime, point: RewindPoint) -> RewindPlan:
    checkpoints = getattr(runtime, "checkpoints", None)
    retained = checkpoints.turns() if checkpoints is not None else []
    turns = [directory for directory in retained if directory.name in set(point.later_ids)]
    pruned = checkpoints is not None and len(retained) >= checkpoints.keep and bool(turns) and retained[-1] in turns
    calls = [block["name"] for message in runtime.session.history[point.index:]
             if message["role"] == "assistant" for block in _blocks(message, "tool_use")]
    return RewindPlan(
        point=point, turns=tuple(turns),
        files=tuple(checkpoints.files(*turns)) if turns else (),
        conflicts=tuple(checkpoints.conflicts(*turns)) if turns else (),
        incomplete=checkpoints is not None and (pruned or point.untracked),
        side_effects=tuple(sorted(set(calls) - PLAN_TOOLS)),
    )


def rewind(runtime, plan: RewindPlan, *, conversation: bool, files: bool) -> list[str]:
    """Apply the plan; files are restored first so a failure leaves the conversation intact."""
    restored = runtime.checkpoints.restore(*plan.turns) if files and plan.turns else []
    session, point = runtime.session, plan.point
    if conversation:
        del session.history[point.index:]
        state = session.context_state
        snapshots = state.get("turn_todos", {})
        if point.id is not None:
            session.todos[:] = copy.deepcopy(snapshots.get(point.id, []))
            session.rounds_since_todo = 0
        for identifier in point.later_ids:
            snapshots.pop(identifier, None)
        if not snapshots:
            state.pop("turn_todos", None)
        remaining = rewind_points(session.history)
        if remaining:
            state["current_request"] = {"text": remaining[0].text, **({"id": remaining[0].id} if remaining[0].id else {})}
        else:
            state.pop("current_request", None)
    uncovered = [name for name in plan.side_effects if not (files and name in FILE_TOOLS)]
    note = None
    if not conversation:
        note = f"[用户执行了 /rewind] 以下文件已恢复到消息「{point.text[:80]}」之前的状态：" + "、".join(restored)
    elif uncovered:
        undone = "并恢复了文件工具修改过的文件；" if restored else ""
        note = (f"[用户执行了 /rewind] 用户撤回了这里之后的对话，{undone}被撤回的对话里 "
                f"{', '.join(uncovered)} 造成的改动没有撤销。继续之前先核实工作区的实际状态。")
    if note:
        session.history.append({"role": "user", "_pamu_source": "system", "content": note})
    checkpoint(runtime)
    return restored
