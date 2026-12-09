"""Generic inspect -> plan -> apply -> verify reconciler."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


class ResourceItem(BaseModel):
    """Comparable unit of desired or observed state."""

    model_config = ConfigDict(frozen=True)

    id: str
    desired_state: Any
    managed: bool = True


class PlanAction(BaseModel):
    """Single reconciliation operation produced by planning."""

    model_config = ConfigDict(frozen=True)

    op: Literal["add", "update", "remove", "noop"]
    id: str
    reason: str
    privileged: bool = False
    payload: Any = None


class ReconcilePlan(BaseModel):
    """Read-only diff between observed and desired items."""

    model_config = ConfigDict(frozen=True)

    adapter_name: str
    actions: list[PlanAction] = Field(default_factory=list)
    pruned_skipped: list[str] = Field(default_factory=list)
    has_changes: bool = False


class ApplyReport(BaseModel):
    """Outcome of executing a reconciliation plan."""

    model_config = ConfigDict(frozen=True)

    adapter_name: str
    applied: list[PlanAction] = Field(default_factory=list)
    verified: bool
    errors: list[str] = Field(default_factory=list)
    dry_run: bool = False


@runtime_checkable
class ResourceAdapter(Protocol):
    """Boundary between the generic reconciler and a concrete resource domain."""

    name: str

    def inspect(self) -> Iterable[ResourceItem]:
        """Observe existing resources without side effects."""
        ...

    def apply_action(self, action: PlanAction) -> None:
        """Apply one non-noop reconciliation action."""
        ...

    def verify(self, desired: Sequence[ResourceItem]) -> bool:
        """Verify live state converges to desired items."""
        ...


def _index_unique(items: Iterable[ResourceItem], label: str) -> dict[str, ResourceItem]:
    indexed: dict[str, ResourceItem] = {}
    for item in items:
        if not item.id:
            raise ValueError(f"{label} resource id must not be empty")
        if item.id in indexed:
            raise ValueError(f"duplicate {label} resource id: {item.id!r}")
        indexed[item.id] = item
    return indexed


class Reconciler:
    """Declarative resource reconciler with ownership-gated pruning."""

    def plan(
        self,
        adapter: ResourceAdapter,
        desired: Sequence[ResourceItem],
        *,
        allow_prune: bool = False,
    ) -> ReconcilePlan:
        observed_map = _index_unique(adapter.inspect(), "observed")
        desired_map = _index_unique(desired, "desired")

        actions: list[PlanAction] = []
        pruned_skipped: list[str] = []

        for item_id, want in desired_map.items():
            if not want.managed:
                actions.append(
                    PlanAction(
                        op="noop",
                        id=item_id,
                        reason="unmanaged desired item skipped",
                        payload=want.desired_state,
                    )
                )
                continue
            current = observed_map.get(item_id)
            if current is None:
                actions.append(
                    PlanAction(
                        op="add",
                        id=item_id,
                        reason="missing resource",
                        payload=want.desired_state,
                    )
                )
            elif not current.managed:
                actions.append(
                    PlanAction(
                        op="noop",
                        id=item_id,
                        reason="existing resource is unmanaged",
                        payload=want.desired_state,
                    )
                )
            elif current.desired_state != want.desired_state:
                actions.append(
                    PlanAction(
                        op="update",
                        id=item_id,
                        reason="state drifted",
                        payload=want.desired_state,
                    )
                )
            else:
                actions.append(
                    PlanAction(
                        op="noop",
                        id=item_id,
                        reason="already converged",
                        payload=want.desired_state,
                    )
                )

        for item_id in sorted(observed_map):
            if item_id in desired_map:
                continue
            extra = observed_map[item_id]
            if allow_prune and extra.managed:
                actions.append(
                    PlanAction(
                        op="remove",
                        id=item_id,
                        reason="extra managed resource",
                        payload=extra.desired_state,
                    )
                )
            else:
                pruned_skipped.append(item_id)

        has_changes = any(action.op != "noop" for action in actions)
        return ReconcilePlan(
            adapter_name=adapter.name,
            actions=actions,
            pruned_skipped=pruned_skipped,
            has_changes=has_changes,
        )

    def apply(
        self,
        adapter: ResourceAdapter,
        desired: Sequence[ResourceItem],
        *,
        dry_run: bool = False,
        allow_prune: bool = False,
    ) -> ApplyReport:
        plan = self.plan(adapter, desired, allow_prune=allow_prune)
        if dry_run:
            return ApplyReport(
                adapter_name=adapter.name,
                applied=[],
                verified=not plan.has_changes,
                errors=[],
                dry_run=True,
            )

        applied: list[PlanAction] = []
        errors: list[str] = []
        for action in plan.actions:
            if action.op == "noop":
                continue
            try:
                adapter.apply_action(action)
            except Exception as exc:
                errors.append(f"{action.op} {action.id}: {exc}")
                break
            applied.append(action)

        if errors:
            return ApplyReport(
                adapter_name=adapter.name,
                applied=applied,
                verified=False,
                errors=errors,
                dry_run=False,
            )

        try:
            verified = bool(adapter.verify(desired))
        except Exception as exc:
            return ApplyReport(
                adapter_name=adapter.name,
                applied=applied,
                verified=False,
                errors=[f"verify: {exc}"],
                dry_run=False,
            )

        return ApplyReport(
            adapter_name=adapter.name,
            applied=applied,
            verified=verified,
            errors=[] if verified else ["post-apply verification returned false"],
            dry_run=False,
        )
