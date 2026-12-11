"""rio-sandbox (`rio_sandbox.proxy`, `Policy.for_workspace`): host lists and repo grants.

With a `net` host list a command has no direct network: it connects only through
the proxy, and the proxy opens a tunnel only to a host on the user's list or in
the user's grant for this workspace. A repository's `.rio/sandbox.json` request
grants nothing by itself; only `sandbox-grant` (the user) copies it into a grant,
and editing the request afterwards does not widen the grant.

Expected:
    proxy_grants_model: PASS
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
    prime,
    spec,
)

Base = Literal["allow", "deny", "hosts"]
Hosts = Literal["none", "a", "b"]
Host = Literal["listed", "a", "b", "other"]


def _granted(grant: Hosts, host: Host) -> bool:
    return grant != "none" and grant == host


def _user_allows(base: Base, grant: Hosts, host: Host) -> bool:
    return base == "allow" or (base == "hosts" and host == "listed") or _granted(grant, host)


def _connects(base: Base, grant: Hosts, host: Host, via_proxy: bool) -> bool:
    """What the sandbox and proxy let through (`seatbelt_profile`, `bwrap_argv`, `_Handler`)."""
    if base == "allow":
        return True
    if not via_proxy:
        return False
    if base == "deny" and grant == "none":
        return False  # no proxy is started; the sandbox has no network
    return (base == "hosts" and host == "listed") or _granted(grant, host)


@spec(
    init=Init(
        lambda s: (
            s.base == "deny" and s.request == "none" and s.grant == "none" and s.unapproved == 0
        )
    ),
    only_user_approved_hosts=Invariant(lambda s: s.unapproved == 0),
)
class ProxyGrantsSpec(Protocol):
    base: State[Base]
    request: State[Hosts]
    grant: State[Hosts]
    unapproved: State[int]

    def configure(
        self, base: Base
    ) -> Annotated[
        None,
        Action(lambda s, base: prime(s.base) == base),
        Modifies("base"),
    ]: ...

    def edit_request(
        self, hosts: Hosts
    ) -> Annotated[
        None,
        Action(lambda s, hosts: prime(s.request) == hosts),
        Modifies("request"),
    ]: ...

    def user_grants(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.request != "none"),
        Action(lambda s: prime(s.grant) == s.request),
        Modifies("grant"),
    ]: ...

    def connect(
        self, host: Host, via_proxy: bool
    ) -> Annotated[
        None,
        Requires(lambda s, host, via_proxy: _connects(s.base, s.grant, host, via_proxy)),
        Action(
            lambda s, host, via_proxy: (
                prime(s.unapproved)
                == s.unapproved + (0 if _user_allows(s.base, s.grant, host) else 1)
            )
        ),
        Modifies("unapproved"),
    ]: ...


proxy_grants_model = Model(
    ProxyGrantsSpec,
    constants={},
    check_deadlock=False,
)
