"""Verified MCP identity data used by memory ownership checks."""

from dataclasses import dataclass
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class Identity:
    """Canonical identity and administrator-managed legacy usernames."""

    username: str
    agent_id: str
    aliases: tuple[str, ...] = ()

    @classmethod
    def from_agent_record(cls, agent_record: dict[str, Any]) -> "Identity":
        agent_name = str(agent_record.get("agent_name") or "").strip()
        agent_id = str(agent_record.get("agent_id") or agent_name).strip()
        aliases = _clean_names(agent_record.get("aliases", ()))
        if not agent_name:
            raise ValueError("agent identity record is missing agent_name")
        return cls(username=agent_name, agent_id=agent_id, aliases=aliases)

    def matches_username(self, candidate: Optional[str]) -> bool:
        """Return whether a stored username is canonical or a verified alias."""
        if not candidate:
            return False
        normalized = candidate.strip().casefold()
        return normalized in {
            name.casefold() for name in (self.username, *self.aliases)
        }


    def allowed_usernames(self) -> tuple[str, ...]:
        """Every username this identity may act as: the canonical name, then its aliases."""
        return (self.username, *self.aliases)

    def resolve_username(self, requested: Optional[str]) -> str:
        """The username a call may act as.

        Omitted means the canonical name. A requested name must be the canonical name or one of
        this agent's aliases, otherwise the call is refused. The token's own identity is never
        widened by a name the caller supplies.
        """
        if requested is None or not str(requested).strip():
            return self.username
        wanted = str(requested).strip().casefold()
        for name in self.allowed_usernames():
            if name.casefold() == wanted:
                return name
        raise PermissionError(f"username '{requested}' is not an alias of this agent")


IMPERSONATE_SCOPE = "verified_impersonate"
"""Held only by the webui's agent record. A caller with it may name any user it acts for."""

MAX_IMPERSONATED_NAME = 256


def username_for(
    requested: Optional[str],
    *,
    canonical: str,
    aliases: Iterable[str] = (),
    impersonate: bool = False,
) -> Optional[str]:
    """The username a call acts as, decided from the caller's verified record.

    - A caller with ``verified_impersonate`` must name the user it acts for. Any well-formed
      name is accepted, because that caller (the webui) has already verified the user.
    - Any other caller may name only its canonical name or one of its configured aliases.
    - Omitting the name uses the canonical name, except for an impersonating caller, which
      must always say who it acts for.
    """
    identity = Identity(username=canonical or "", agent_id=canonical or "", aliases=tuple(aliases or ()))
    if requested is None or not str(requested).strip():
        if impersonate:
            raise PermissionError("verified_impersonate calls must name the user they act for")
        return identity.resolve_username(None) or None
    if not impersonate:
        return identity.resolve_username(requested)
    name = str(requested).strip()
    if len(name) > MAX_IMPERSONATED_NAME or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise PermissionError("impersonated username is too long or contains control characters")
    if "$" in name or "*" in name:
        raise PermissionError("impersonated username may not contain '$' or '*'")
    return name


def _clean_names(names: Iterable[Any]) -> tuple[str, ...]:
    """Normalize configured names and remove duplicates and the canonical name."""
    if isinstance(names, (str, bytes)):
        names = (names,)
    cleaned: list[str] = []
    seen: set[str] = set()
    for name in names or ():
        value = str(name).strip()
        key = value.casefold()
        if value and key not in seen:
            cleaned.append(value)
            seen.add(key)
    return tuple(cleaned)