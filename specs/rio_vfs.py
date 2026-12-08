"""Plan-9 virtual filesystem (`rio.vfs.RioVfs`, `open('/rio/...')`).

Models progressive disclosure, lazy MCP connection, read-only path gating, and
write-then-read RPC semantics:
- Reading `/rio/` or `/rio/mcp/` never opens an external MCP connection.
- Only `/rio/mcp/<server>/<tool>` is writable; `/rio/`, `/rio/fs/`, `/rio/mcp/`,
  `/rio/mcp/<server>/`, and `/rio/skills/` are strictly read-only.
- Reading `/rio/mcp/<server>/<tool>` in `"r+"` mode executes the buffered call
  once and caches the response until another write.

Expected:
    rio_vfs_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Init,
    Invariant,
    Model,
    Modifies,
    Requires,
    State,
    implies,
    prime,
    spec,
)

PathKind = Literal[
    "root",
    "fs",
    "cmd_submit",
    "cmd_ctl",
    "cmd_read",
    "mcp_index",
    "mcp_server",
    "mcp_tool",
    "skills",
    "docs",
]


@spec(
    init=Init(
        lambda s: (
            not s.mcp_connected
            and not s.buffered
            and s.executions == 0
            and not s.write_accepted
            and s.last_write_kind == "root"
        )
    ),
    lazy_until_server_accessed=Invariant(lambda s: implies(s.executions > 0, s.mcp_connected)),
    only_writable_paths=Invariant(
        lambda s: implies(
            s.write_accepted, s.last_write_kind in ("mcp_tool", "cmd_submit", "cmd_ctl")
        )
    ),
    buffered_implies_written=Invariant(lambda s: implies(s.buffered, s.write_accepted)),
)
class RioVfsSpec(Protocol):
    mcp_connected: State[bool]
    buffered: State[bool]
    executions: State[int]
    write_accepted: State[bool]
    last_write_kind: State[PathKind]

    def read_index(
        self, kind: Literal["root", "fs", "cmd_read", "mcp_index", "skills", "docs"]
    ) -> Annotated[
        None,
        Action(lambda s, kind: prime(s.mcp_connected) == s.mcp_connected),
        Modifies("mcp_connected"),
    ]: ...

    def read_mcp_server(
        self,
    ) -> Annotated[
        None,
        Action(lambda s: prime(s.mcp_connected) is True),
        Modifies("mcp_connected"),
    ]: ...

    def write_cmd(
        self, kind: Literal["cmd_submit", "cmd_ctl"]
    ) -> Annotated[
        None,
        Action(
            lambda s, kind: prime(s.write_accepted) is True and prime(s.last_write_kind) == kind
        ),
        Modifies("write_accepted", "last_write_kind"),
    ]: ...

    def write_mcp_tool(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.executions < 2),
        Action(
            lambda s: (
                prime(s.write_accepted) is True
                and prime(s.last_write_kind) == "mcp_tool"
                and prime(s.buffered) is True
            )
        ),
        Modifies("write_accepted", "last_write_kind", "buffered"),
    ]: ...

    def read_after_write(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.buffered and s.executions < 2),
        Action(
            lambda s: (
                prime(s.buffered) is False
                and prime(s.mcp_connected) is True
                and prime(s.executions) == s.executions + 1
            )
        ),
        Modifies("buffered", "mcp_connected", "executions"),
    ]: ...


rio_vfs_model = Model(
    RioVfsSpec,
    constants={},
    domains={},
    check_deadlock=False,
)
