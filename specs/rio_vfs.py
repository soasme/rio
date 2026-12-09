"""Plan 9 Open Agent File System (`rio.vfs.RioVfs`, `open('/...')`).

Models progressive disclosure, lazy MCP connection, read-only path gating across
all OAFS namespaces (including rejected writes), and write-then-read RPC semantics.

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
    "dev_read",
    "dev_null_write",
    "env_read",
    "cmd_submit",
    "cmd_ctl",
    "cmd_read",
    "proc_read",
    "proc_ctl",
    "proc_note",
    "net_read",
    "net_write",
    "srv_read",
    "mnt_index",
    "mcp_index",
    "mcp_server",
    "mcp_tool",
    "skills",
    "doc",
    "inbox_read",
    "inbox_write",
    "ext_read",
    "ext_write",
]

WRITABLE_KINDS = (
    "dev_null_write",
    "cmd_submit",
    "cmd_ctl",
    "proc_ctl",
    "proc_note",
    "net_write",
    "mcp_tool",
    "inbox_write",
    "ext_write",
)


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
        lambda s: implies(s.write_accepted, s.last_write_kind in WRITABLE_KINDS)
    ),
    buffered_implies_mcp_tool=Invariant(
        lambda s: implies(s.buffered, s.write_accepted and s.last_write_kind == "mcp_tool")
    ),
)
class RioVfsSpec(Protocol):
    mcp_connected: State[bool]
    buffered: State[bool]
    executions: State[int]
    write_accepted: State[bool]
    last_write_kind: State[PathKind]

    def read_index(
        self,
        kind: Literal[
            "root",
            "fs",
            "dev_read",
            "env_read",
            "cmd_read",
            "proc_read",
            "net_read",
            "srv_read",
            "mnt_index",
            "mcp_index",
            "skills",
            "doc",
            "inbox_read",
            "ext_read",
        ],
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

    def attempt_write(
        self, kind: PathKind
    ) -> Annotated[
        None,
        Requires(lambda s, kind: not s.buffered),
        Action(
            lambda s, kind: (
                prime(s.last_write_kind) == kind
                and prime(s.write_accepted) == (kind in WRITABLE_KINDS)
                and prime(s.buffered) == (kind == "mcp_tool" and s.executions < 2)
            )
        ),
        Modifies("last_write_kind", "write_accepted", "buffered"),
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
