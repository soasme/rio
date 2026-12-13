"""What the web page lets a request do, and where a chat message goes.

The handler calls these functions for every request and message; Tanny checks
their contracts (``tanny check`` on this file), and ``specs/web.py`` runs them
against a foreign site, DNS rebinding, and two tabs sending at once.
"""

from __future__ import annotations

from typing import Annotated, Literal

from temporal_typing import Ensures, Model

Route = Literal["start", "steer", "busy"]


def serves(
    host_loopback: bool, token: bool
) -> Annotated[
    bool,
    Ensures(lambda host_loopback, token, result: result == (host_loopback and token)),
]:
    """A read needs the loopback ``Host`` (against DNS rebinding) and the token."""
    return host_loopback and token


def may_post(
    host_loopback: bool, cookie: bool, header_token: bool, same_origin: bool
) -> Annotated[
    bool,
    # Every change needs all four: a foreign page lacks the cookie or the header,
    # a rebinding page sends its own Host, and a cross-origin form its own Origin.
    Ensures(
        lambda host_loopback, cookie, header_token, same_origin, result: (
            result == (host_loopback and cookie and header_token and same_origin)
        )
    ),
]:
    """A send or stop needs the cookie, the token in a header, and this page's origin."""
    return serves(host_loopback, cookie) and header_token and same_origin


def route(
    active: bool, claimed: bool
) -> Annotated[
    str,
    # A running session gets the message as a steer; only an idle, unclaimed one starts a turn.
    Ensures(lambda active, claimed, result: _implies(active, result == "steer")),
    Ensures(
        lambda active, claimed, result: _implies(result == "start", not active and not claimed)
    ),
    Ensures(lambda active, claimed, result: _implies(claimed and not active, result == "busy")),
]:
    """Where a message for one session goes.

    ``active``: the session's agent is running and reads its inbox. ``claimed``:
    this page has started a turn that is not over. A claimed turn whose agent is
    not up yet is ``busy``: steering would be lost, and a second turn would resume
    the same agent session twice.
    """
    if active:
        return "steer"
    return "busy" if claimed else "start"


def in_workspace(
    same_cwd: bool, claimed: bool
) -> Annotated[
    bool,
    # A session belongs to this page only if it ran in this directory or this page started it.
    Ensures(lambda same_cwd, claimed, result: result == (same_cwd or claimed)),
]:
    """Whether one session is visible and actionable from this ``rio web`` instance."""
    return same_cwd or claimed


def _implies(a: bool, b: bool) -> bool:
    return (not a) or b


serves_model = Model(serves)
may_post_model = Model(may_post)
route_model = Model(route)
in_workspace_model = Model(in_workspace)
