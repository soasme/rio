"""Rio's agent: one loop, one bash tool, an editable transcript, and a meter.

The model gets a short runtime description and a shell. It decides everything else:
how to approach the task, how long each command may run, and what stays in its
context. The context is ``transcript.json`` in the session directory; the model can
edit it with bash, and the edited version is what gets sent next. A reply without a
tool call ends the run.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import anyio
from pydantic import BaseModel, Field

from rio.ai.messages import AssistantMessage, TextContent, UserMessage, raw_tool_arguments
from rio.ai.provider import ModelProvider
from rio.ai.tools import AgentTool
from rio.coding.paths import atomic_write_text
from rio.coding.thinking import ThinkingLevel

PROMPT = """You are Rio, a coding agent. You run inside a minimal framework: one loop that \
sends this conversation to you, executes the tools you call, and appends their results. \
Nothing else is decided for you. How you approach the task and how you use your context are \
yours to manage. Complete the task as efficiently and accurately as you can.

Tool: bash. The working directory is {cwd}.

Your editable context is stored in {transcript}, a JSON array with one item per block you \
see. The framework writes it after every turn. You can edit it to remove, shorten or \
reorganize anything; if the file changes, your version is what gets sent next. Good context \
management removes irrelevant information so you stay focused and do better work.

After each turn the framework appends one item with the turn number, the current context \
size, tokens and cost so far, and elapsed time. When the task is done, reply without calling \
a tool: that reply ends the task, so say what was produced and where.
"""

BASH = AgentTool(
    name="bash",
    description=(
        "Run a bash command in the working directory. Returns combined stdout and stderr and "
        "the exit code; the process group is killed after timeout_s seconds (default "
        "120). For a job that should keep running, start it detached and log to a file: "
        "nohup CMD > LOG 2>&1 &  then read LOG later."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout_s": {"type": "integer", "description": "seconds before the command is killed"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
)

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 86_400
MAX_OUTPUT_BYTES = 40_000

type Item = dict[str, Any]
Status = Literal["running", "done", "error"]


class Meta(BaseModel):
    """A session's settings and meter, saved as ``meta.json``."""

    cwd: str
    provider: str
    model: str
    thinking: ThinkingLevel | None = None
    status: Status = "running"
    result: str = ""
    turn: int = 0
    context: int = 0
    input: int = 0
    cached: int = 0
    output: int = 0
    cost: float = 0.0
    started: float = Field(default_factory=time.time)

    def meter(self) -> str:
        minutes = (time.time() - self.started) / 60
        return (
            f"turn {self.turn} | context {self.context:,} tokens | in {self.input:,} "
            f"(cached {self.cached:,}) out {self.output:,} | ${self.cost:.2f} | "
            f"{minutes:.1f} min elapsed"
        )


class Session:
    """A session directory: ``meta.json``, ``transcript.json`` and command outputs."""

    def __init__(self, path: Path, meta: Meta, items: list[Item]) -> None:
        self.path = path
        self.meta = meta
        self.items = items
        self._saved = ""
        self._saved_len = 0

    @property
    def transcript(self) -> Path:
        return self.path / "transcript.json"

    @classmethod
    def create(cls, path: Path, meta: Meta) -> Session:
        (path / "out").mkdir(parents=True)
        session = cls(path, meta, [])
        session.save()
        return session

    @classmethod
    def open(cls, path: Path) -> Session:
        meta = Meta.model_validate_json((path / "meta.json").read_text(encoding="utf-8"))
        session = cls(path, meta, [])
        session.items = json.loads(session.transcript.read_text(encoding="utf-8"))
        session._saved = session.transcript.read_text(encoding="utf-8")
        session._saved_len = len(session.items)
        return session

    def save(self) -> None:
        text = json.dumps(self.items, ensure_ascii=False, indent=1)
        atomic_write_text(self.transcript, text)
        atomic_write_text(self.path / "meta.json", self.meta.model_dump_json(indent=1))
        self._saved, self._saved_len = text, len(self.items)

    def adopt(self) -> Item | None:
        """Take up the model's edit of the transcript; items added since the save follow it."""
        try:
            text = self.transcript.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        if text == self._saved:
            return None
        try:
            items = json.loads(text)
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise ValueError("expected a JSON array of objects")
        except ValueError as exc:
            self._saved = text  # report a broken edit once
            return {"harness": f"{self.transcript} could not be loaded ({exc}); kept the previous"}
        self.items = items + self.items[self._saved_len :]
        self._saved, self._saved_len = text, len(items)
        return None


def messages(items: list[Item]) -> list[UserMessage]:
    """The transcript as one cacheable user message, one text block per item."""
    blocks = [TextContent(text=json.dumps(item, ensure_ascii=False)) for item in items]
    return [UserMessage(content=blocks or "(empty transcript)", cache=True)]


def account(meta: Meta, response: AssistantMessage) -> None:
    usage = response.usage
    meta.context = usage.input + usage.cache_read + usage.cache_write
    meta.input += meta.context
    meta.cached += usage.cache_read
    meta.output += usage.output
    meta.cost += usage.cost.total


async def run(
    session: Session,
    provider: ModelProvider,
    system: str,
    publish: Callable[[Item], None],
) -> bool:
    """Call the model and run its commands until it replies without one."""
    meta = session.meta
    meta.status = "running"
    session.save()

    def append(item: Item) -> None:
        session.items.append(item)
        publish(item)

    while True:
        note = session.adopt()
        if note:
            append(note)
        meta.turn += 1
        response = await provider.complete(
            model=meta.model,
            system=system,
            messages=messages(session.items),
            tools=[BASH],
        )
        if response.stop_reason == "error":
            meta.status, meta.result = "error", response.error_message or "provider error"
            session.save()
            publish({"error": meta.result})
            return False
        account(meta, response)
        if response.text:
            append({"assistant": response.text})
        for k, call in enumerate(response.tool_calls, 1):
            item: Item = {"bash": call.arguments.get("command")}
            if "timeout_s" in call.arguments:
                item["timeout_s"] = call.arguments["timeout_s"]
            item["output"] = await _call(call.name, call.arguments, session, k)
            append(item)
        note = session.adopt()
        if note:
            append(note)
        if response.stop_reason == "length":
            append({"harness": "the response was cut off at the output token limit"})
        append({"meter": meta.meter()})
        session.save()
        if not response.tool_calls and response.stop_reason != "length":
            meta.status, meta.result = "done", response.text
            session.save()
            return True


async def _call(name: str, args: dict[str, Any], session: Session, k: int) -> str:
    if name != "bash":
        return f"unknown tool {name}"
    if raw_tool_arguments(args) is not None:
        return "bash: arguments are not valid JSON; the command was not run"
    command = args.get("command")
    if not isinstance(command, str):
        return "bash: command must be a string; the command was not run"
    timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_S:
        return f"bash: timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}; not run"
    out = session.path / "out" / f"t{session.meta.turn:03d}_c{k}.txt"
    return await bash(command, timeout, Path(session.meta.cwd), out)


async def bash(command: str, timeout: int, cwd: Path, out: Path) -> str:
    """Run one command in its own process group; the full output stays in ``out``."""
    started = time.monotonic()
    with out.open("wb") as file:
        process = await anyio.open_process(
            ["bash", "-c", command],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            with anyio.move_on_after(timeout) as scope:
                await process.wait()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                with anyio.CancelScope(shield=True):
                    await process.wait()
    seconds = time.monotonic() - started
    status = (
        f"[killed after {timeout}s timeout]"
        if scope.cancelled_caught
        else f"[exit {process.returncode}, {seconds:.1f}s]"
    )
    shown = truncate_middle(out, MAX_OUTPUT_BYTES)
    return (shown.rstrip("\n") + "\n" if shown.strip() else "") + status


def truncate_middle(path: Path, limit: int) -> str:
    """Return the file, or its head and tail with the omitted byte count and path."""
    size = path.stat().st_size
    with path.open("rb") as file:
        if size <= limit:
            return file.read().decode("utf-8", errors="replace")
        head = file.read(limit // 2)
        file.seek(size - limit // 2)
        tail = file.read()
    note = f"\n[{size - limit} bytes omitted; full output: {path}]\n"
    return head.decode("utf-8", errors="replace") + note + tail.decode("utf-8", errors="replace")
