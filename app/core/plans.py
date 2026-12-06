from __future__ import annotations

from copy import deepcopy
from typing import Any

# price_monthly_rial is what ZarinPal charges (Iranian Rial).
_DEFAULT_PUBLIC_PLANS: list[dict[str, Any]] = [
    {
        "id": "starter",
        "name": "Starter",
        "name_key": "planStarter",
        "price_monthly_usd": 99,
        "price_monthly_rial": 4_200_000,
        "user_limit": 10,
        "department_limit": 3,
        "template_limit": 5,
        "storage_gb": 25,
        "featured": False,
    },
    {
        "id": "professional",
        "name": "Professional",
        "name_key": "planProfessional",
        "price_monthly_usd": 249,
        "price_monthly_rial": 10_500_000,
        "user_limit": 50,
        "department_limit": 15,
        "template_limit": 25,
        "storage_gb": 200,
        "featured": True,
    },
    {
        "id": "enterprise",
        "name": "Enterprise",
        "name_key": "planEnterprise",
        "price_monthly_usd": 799,
        "price_monthly_rial": 33_600_000,
        "user_limit": 500,
        "department_limit": 100,
        "template_limit": 200,
        "storage_gb": 2000,
        "featured": False,
    },
]

# Mutable runtime catalog (defaults + owner edits).
PUBLIC_PLANS: list[dict[str, Any]] = deepcopy(_DEFAULT_PUBLIC_PLANS)

_PLAN_OVERRIDE_KEY = "owner:plan_overrides"
_EDITABLE_FIELDS = (
    "price_monthly_usd",
    "price_monthly_rial",
    "user_limit",
    "department_limit",
    "template_limit",
    "storage_gb",
    "featured",
)


def get_plan(plan_id: str) -> dict[str, Any] | None:
    return next((plan for plan in PUBLIC_PLANS if plan["id"] == plan_id), None)


def is_plan_id(plan_id: str) -> bool:
    return plan_id in {"starter", "professional", "enterprise"}


def plan_amount_rial(plan_id: str) -> int:
    plan = get_plan(plan_id)
    if not plan:
        raise ValueError(f"Unknown plan: {plan_id}")
    return int(plan["price_monthly_rial"])


def _apply_override(plan_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    plan = get_plan(plan_id)
    if plan is None:
        return None
    for key in _EDITABLE_FIELDS:
        if key not in patch:
            continue
        value = patch[key]
        if key == "featured":
            plan[key] = bool(value)
        elif key in {"price_monthly_usd"}:
            plan[key] = float(value)
        else:
            plan[key] = int(value)
    return plan


def update_plan(plan_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Mutate runtime catalog for an editable plan field set."""
    if not is_plan_id(plan_id):
        return None
    return _apply_override(plan_id, patch)


def snapshot_overrides() -> dict[str, dict[str, Any]]:
    """Serializable owner overrides relative to code defaults."""
    defaults = {item["id"]: item for item in _DEFAULT_PUBLIC_PLANS}
    out: dict[str, dict[str, Any]] = {}
    for plan in PUBLIC_PLANS:
        base = defaults.get(plan["id"]) or {}
        diff = {
            key: plan[key]
            for key in _EDITABLE_FIELDS
            if plan.get(key) != base.get(key)
        }
        if diff:
            out[str(plan["id"])] = diff
    return out


async def load_plan_overrides() -> None:
    """Hydrate PUBLIC_PLANS from Redis (or memory store) after process start."""
    from app.core.redis import get_json

    stored = await get_json(_PLAN_OVERRIDE_KEY)
    if not stored or not isinstance(stored, dict):
        return
    for plan_id, patch in stored.items():
        if isinstance(patch, dict):
            _apply_override(str(plan_id), patch)


async def persist_plan_overrides() -> None:
    from app.core.redis import set_json

    # Long TTL — owner catalog should survive restarts without expiring soon.
    await set_json(_PLAN_OVERRIDE_KEY, snapshot_overrides(), ttl_seconds=60 * 60 * 24 * 365 * 5)
