"""Environment-only configuration.

Nothing in this package reads a secret from code, a file or a default that looks like
one. The three values below are the whole configuration surface of the registry:

    DATABASE_URL                    sqlalchemy URL (SQLite for a laptop run,
                                    PostgreSQL 16 in the customer account)
    GATEWAY_SERVICE_CREDENTIALS     "name:token[:role1;role2],name:token[:role]"
                                    the S2-IAM stand-in: a credential carries the roles
                                    it was issued with, so a caller cannot promote
                                    itself by sending a header
    GATEWAY_ADMIN_ROLES             roles allowed to write the registry
                                    (default "gateway_admin")
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ServiceCredential:
    """One issued service credential and the roles it was issued with."""

    name: str
    token: str
    roles: tuple[str, ...] = ("gateway_service",)

    def has_any_role(self, allowed: tuple[str, ...]) -> bool:
        return any(role in allowed for role in self.roles)


def _parse_credentials(raw: str) -> dict[str, ServiceCredential]:
    """Parse "name:token[:role1;role2]" entries.

    A two-part entry keeps the historical shape and is issued the read-only
    `gateway_service` role; only an entry that names `gateway_admin` can write.
    """
    credentials: dict[str, ServiceCredential] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) < 2:
            raise ValueError("GATEWAY_SERVICE_CREDENTIALS entries must read name:token[:roles]")
        name, token = parts[0].strip(), parts[1].strip()
        roles = tuple(
            role.strip() for role in (parts[2] if len(parts) > 2 else "gateway_service").split(";") if role.strip()
        )
        credentials[name] = ServiceCredential(name=name, token=token, roles=roles or ("gateway_service",))
    return credentials


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./poc.db"
    service_credentials: dict[str, ServiceCredential] = field(default_factory=dict)
    admin_roles: tuple[str, ...] = ("gateway_admin",)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("DATABASE_URL", "sqlite:///./poc.db"),
            service_credentials=_parse_credentials(os.environ.get("GATEWAY_SERVICE_CREDENTIALS", "")),
            admin_roles=tuple(
                role.strip() for role in os.environ.get("GATEWAY_ADMIN_ROLES", "gateway_admin").split(",") if role.strip()
            ),
        )

    def authenticate(self, name: str | None, token: str | None) -> ServiceCredential | None:
        """Return the credential for this name/token pair, or None.

        Unknown names still perform a comparison so that a caller cannot tell an
        unknown name from a wrong token by timing.
        """
        if not name or not token:
            return None
        credential = self.service_credentials.get(name)
        if credential is None:
            hmac.compare_digest(token, "x" * 32)
            return None
        if hmac.compare_digest(token, credential.token):
            return credential
        return None

    def check_service(self, name: str | None, token: str | None) -> bool:
        return self.authenticate(name, token) is not None
