from __future__ import annotations

import hashlib
import secrets
from typing import Literal

from typing_extensions import TypedDict

# ============================================================
# Permission Definitions
# ============================================================

# All available permissions in the system
PERMISSIONS: frozenset[str] = frozenset(
    {
        "stats.read",  # View dashboard stats
        "files.read",  # Browse files (no download)
        "files.download",  # Download files
        "files.delete",  # Delete files
        "catalog.read",  # Read catalog/KB list
        "catalog.write",  # Write catalog/KB
        "markdown.read",  # Read markdown content
        "markdown.write",  # Write markdown content
        "config.read",  # Read system config
        "config.write",  # Write system config
        "sites.write",  # Manage monitored site definitions and site-level crawl settings
        "schedule.write",  # Manage scheduled tasks
        "files.import.server",  # Use legacy server-side filesystem import helpers
        "tasks.view",  # View tasks (list/details)
        "tasks.run",  # Run/create tasks
        "tasks.stop",  # Stop tasks
        "logs.task.read",  # Read task logs
        "logs.system.read",  # Read system logs
        "export.read",  # Export data
        "export.full",  # Export deleted records or internal fields
        "tokens.manage",  # Manage API tokens
        "chat.view",  # View chat interface
        "ai.explain",
        "chat.query",  # Send chat messages
        "assistant.internal",  # Read configured staff KBs through the assistant
        "chat.conversations",  # Manage conversations
        "users.manage",  # Manage users
        "feedback.read",  # Read private feedback inbox
        "feedback.manage",  # Update feedback status
    }
)

# Permissions for anonymous users when the product is in public-browse mode.
# Anonymous visitors may browse the database/file detail surfaces and use the
# limited AI chat quota only; task, settings, logs, download, export, and any
# mutating API remain authenticated role capabilities.
PUBLIC_BROWSE_PERMISSIONS: frozenset[str] = frozenset(
    {
        "stats.read",
        "files.read",
        "catalog.read",
        "chat.view",
        "ai.explain",
        "chat.query",
    }
)

# Backwards-compatible alias for older imports/config references.
PUBLIC_PERMISSIONS_WHEN_AUTH_DISABLED: frozenset[str] = PUBLIC_BROWSE_PERMISSIONS

# ============================================================
# Group Permissions (new design)
# ============================================================

# Guest/anonymous: public browse + dashboard stats + 20 AI-chat messages. No task
# visibility, downloads, exports, logs, settings, or mutations.
GUEST_PERMISSIONS: frozenset[str] = frozenset(PUBLIC_BROWSE_PERMISSIONS)

# Registered: a signed-in reader. They may view read-only product surfaces,
# including task status/history, but cannot run/stop/schedule tasks or change
# catalog/markdown/config/user/token state.
REGISTERED_PERMISSIONS: frozenset[str] = frozenset(
    {
        "stats.read",
        "files.read",
        "files.download",
        "catalog.read",
        "markdown.read",
        "tasks.view",
        "logs.task.read",
        "chat.view",
        "ai.explain",
        "chat.query",
        "chat.conversations",
    }
)

# Premium is kept as a backwards-compatible reader tier. It intentionally has
# the same read-only permission shape as registered; product authorization is
# now organized around anonymous, registered, operator, and admin.
PREMIUM_PERMISSIONS: frozenset[str] = REGISTERED_PERMISSIONS

# Operator: can operate the ingestion/RAG task workflow, task settings, and
# monitored site definitions, but cannot edit important system settings,
# model/provider credentials, API tokens, users, server filesystem import, or
# global/system logs.
OPERATOR_PERMISSIONS: frozenset[str] = frozenset(
    {
        "assistant.internal",
        "stats.read",
        "files.read",
        "files.download",
        "files.delete",
        "catalog.read",
        "catalog.write",
        "markdown.read",
        "markdown.write",
        "sites.write",
        "schedule.write",
        "tasks.view",
        "tasks.run",
        "tasks.stop",
        "logs.task.read",
        "export.read",
        "chat.view",
        "ai.explain",
        "chat.query",
        "chat.conversations",
    }
)

# Admin: Full access to everything
ADMIN_PERMISSIONS: frozenset[str] = PERMISSIONS

# ============================================================
# Group Definitions
# ============================================================

GROUP_PERMISSIONS: dict[str, frozenset[str]] = {
    "guest": GUEST_PERMISSIONS,
    "registered": REGISTERED_PERMISSIONS,
    "premium": PREMIUM_PERMISSIONS,
    "operator": OPERATOR_PERMISSIONS,
    "admin": ADMIN_PERMISSIONS,
}

# Chat quota per user group (0 = no access, positive = limit, 999999 = unlimited)
AI_CHAT_QUOTA: dict[str, int] = {
    "guest": 20,
    "registered": 40,
    "premium": 50,  # 50 messages
    "operator": 200,  # 200 messages
    "admin": 999999,  # Unlimited (use large sentinel, not -1; storage treats <=0 as "no access")
    # Legacy role aliases for backwards compatibility
    "anonymous": 20,  # Alias for guest
    "reader": 40,  # Alias for registered
    "operator_ai": 200,  # Alias for operator
}

ASSIGNABLE_EMAIL_USER_ROLES: tuple[dict[str, str | bool], ...] = tuple(
    {
        "value": role,
        "name_key": f"users.role_{role}",
        "description_key": f"users.role_{role}_description",
        "legacy": False,
    }
    for role in ("registered", "premium", "operator", "admin")
)


def canonical_user_role(role: str) -> str:
    return {"operator_ai": "operator"}.get(role, role)


# ============================================================
# Token & Password Functions
# ============================================================


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260_000)
    return f"pbkdf2:sha256:260000:{salt}:{dk.hex()}"


def check_password(password: str, password_hash: str) -> bool:
    try:
        parts = password_hash.split(":")
        if len(parts) != 5 or parts[0] != "pbkdf2":
            return False
        _, algo, iterations, salt, stored = parts
        dk = hashlib.pbkdf2_hmac(algo, password.encode(), salt.encode(), int(iterations))
        return secrets.compare_digest(dk.hex(), stored)
    except Exception:
        return False


def permissions_for_group(group_name: str) -> frozenset[str]:
    normalized = (group_name or "").strip().lower()
    legacy_aliases = {
        "anonymous": "guest",
        "reader": "registered",
        "operator_ai": "operator",
    }
    return GROUP_PERMISSIONS.get(legacy_aliases.get(normalized, normalized), GUEST_PERMISSIONS)


DUMMY_PASSWORD_HASH: str = hash_password("__timing_sentinel__")


def canonical_token_group(group_name: str) -> str:
    """Project historical API-token aliases without changing stored permissions."""
    return {"reader": "registered", "operator_ai": "operator"}.get(group_name, group_name)


class AuthTokenRecord(TypedDict):
    """Canonical persisted token metadata; secrets never enter this projection."""

    id: int
    subject: str
    group_name: str
    token_type: Literal["standard", "service"]
    is_active: bool
    created_at: str | None
    last_used_at: str | None
    revoked_at: str | None
    expires_at: str | None


class AuthTokenMetadata(AuthTokenRecord):
    status: Literal["active", "revoked", "expired"]
