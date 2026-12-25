"""Who is asking: Platform_Core's identity, handed to the routes as the string they already take.

Every route used to read the `X-Candidate-Id` header itself. Behind the shell that header is
stripped from browsers, but anyone who could reach this port directly could send it and be any
student. `caller` resolves the request through `ai_core.identity.principal_from_headers`:
with `IDENTITY_SECRET` set (the shell's) only the shell's signed `X-Identity` names a person;
on a laptop with no secret the old header still works (Deployment_Analysis FINDINGS B2).

The routes keep their `x_candidate_id` parameter and their `who(...)` check, so a missing or
unverified caller is still the same 401.
"""

from __future__ import annotations

from ai_core.identity import Principal, principal_from_headers
from ai_core.signed_identity import install_from_env
from fastapi import Request

__all__ = ["caller", "calling", "install_from_env"]


def calling(request: Request) -> Principal | None:
    """The calling person with their role, or None for nobody."""
    return principal_from_headers(dict(request.headers))


def caller(request: Request) -> str | None:
    """The calling person's id, or None for nobody."""
    principal = calling(request)
    return principal.subject if principal is not None else None
