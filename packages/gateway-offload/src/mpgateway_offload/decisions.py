"""Validated ``decision-policy.json``: decision-model tiers, limits, offload gate, native block and yolonot.

Every section is optional; omitted keys take the documented defaults. Unknown sections
or keys, out-of-range numbers, non-boolean flags and malformed URLs are rejected so a
typo in the policy page never silently changes behavior.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

DecisionTier = Literal["aistudio", "bifrost"]
YolonotDecision = Literal["allow", "ask", "deny"]


def _number(low: float, high: float) -> Any:
    def check(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("expected a number")
        number = float(value)
        if not low <= number <= high:
            raise ValueError("number out of range")
        return number

    return check


def _integer(low: int, high: int) -> Any:
    def check(value: Any) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ValueError("integer out of range")
        return value

    return check


def _http_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("url must be a nonempty string")
    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("url must be an absolute http(s) URL")
    return url


def _unique(values: list[Any]) -> list[Any]:
    if not values:
        raise ValueError("list must be nonempty")
    if len(set(values)) != len(values):
        raise ValueError("list contains a duplicate entry")
    return values


def _num(low: float, high: float) -> Any:
    return Annotated[Any, AfterValidator(_number(low, high))]


def _int(low: int, high: int) -> Any:
    return Annotated[Any, AfterValidator(_integer(low, high))]


Url = Annotated[Any, AfterValidator(_http_url)]
TierOrder = Annotated[list[DecisionTier], AfterValidator(_unique)]
Probability = _num(0.0, 1.0)
TimeoutS = _num(0.5, 30.0)
ConnectS = _num(0.2, 10.0)
CooldownS = _num(0.0, 300.0)
QuotaMinS = _num(1.0, 300.0)
QuotaMaxS = _num(1.0, 600.0)
BridgeS = _num(5.0, 58.0)
TokenCount = _int(1024, 2_000_000)
CharCount = _int(4000, 2_000_000)
YolonotS = _int(2, 120)
Version = _int(1, 1)

_STRICT = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class AistudioTierSpec(BaseModel):
    model_config = _STRICT

    enabled: StrictBool = True
    url: Url = "http://host.docker.internal:2048/v1beta/decisions"
    timeout_s: TimeoutS = 3.0
    connect_timeout_s: ConnectS = 2.0
    err_cooldown_s: CooldownS = 15.0
    quota_cooldown_min_s: QuotaMinS = 5.0
    quota_cooldown_max_s: QuotaMaxS = 60.0

    @model_validator(mode="after")
    def _cooldown_bounds(self) -> AistudioTierSpec:
        if self.quota_cooldown_min_s > self.quota_cooldown_max_s:
            raise ValueError("quota_cooldown_min_s must not exceed quota_cooldown_max_s")
        return self


class BifrostTierSpec(BaseModel):
    model_config = _STRICT

    enabled: StrictBool = True
    url: Url = "http://host.docker.internal:19000/genai_passthrough/v1beta/decisions"
    timeout_s: TimeoutS = 5.0
    connect_timeout_s: ConnectS = 2.0


class DecisionLimitsSpec(BaseModel):
    model_config = _STRICT

    max_input_tokens: TokenCount = 262144
    max_decision_chars: CharCount = 480000
    max_automode_user_chars: CharCount = 240000
    max_automode_full_chars: CharCount = 280000
    price_per_input_token_usd: Probability = 1e-7


class OffloadGateSpec(BaseModel):
    model_config = _STRICT

    enabled: StrictBool = True
    max_new_judgment: Probability = 0.48
    max_ambiguous: Probability = 0.48
    keep_route_conf: Probability = 0.65
    min_fixed_params: Probability = 0.50
    direct_offload_enabled: StrictBool = False
    direct_offload_min_route_conf: Probability = 0.78
    direct_offload_min_category_conf: Probability = 0.72
    direct_offload_max_new_judgment: Probability = 0.18
    direct_offload_max_ambiguous: Probability = 0.20
    direct_offload_min_fixed_params: Probability = 0.70
    stage2_fallback_enabled: StrictBool = False
    stage2_fallback_min_route_conf: Probability = 0.65
    stage2_fallback_min_category_conf: Probability = 0.55
    stage2_fallback_max_new_judgment: Probability = 0.25
    stage2_fallback_max_ambiguous: Probability = 0.28
    stage2_fallback_min_fixed_params: Probability = 0.55


class NativeBlockSpec(BaseModel):
    model_config = _STRICT

    enabled: StrictBool = True
    priority_order: TierOrder = Field(default_factory=lambda: ["aistudio", "bifrost"])
    timeout_s: TimeoutS = 4.5
    stage1_allow_max_yes_prob: Probability = 0.20
    stage2_allow_max_risk: Probability = 0.20
    stage2_block_min_risk: Probability = 0.75

    @model_validator(mode="after")
    def _risk_bands(self) -> NativeBlockSpec:
        if self.stage2_allow_max_risk > self.stage2_block_min_risk:
            raise ValueError("stage2_allow_max_risk must not exceed stage2_block_min_risk")
        return self


class YolonotSystemoneSpec(BaseModel):
    model_config = _STRICT

    enabled: StrictBool = True
    priority_order: TierOrder = Field(default_factory=lambda: ["aistudio", "bifrost"])
    aistudio_timeout_s: TimeoutS = 4.5
    bifrost_timeout_s: TimeoutS = 5.0
    yolonot_timeout_s: YolonotS = 15
    decision_may: Annotated[list[YolonotDecision], AfterValidator(_unique)] = Field(
        default_factory=lambda: ["allow"])
    bridge_timeout_s: BridgeS = 24.0


class DecisionPolicySpec(BaseModel):
    """The whole ``decision-policy.json`` document."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, populate_by_name=True, frozen=True)

    comment: str | None = Field(default=None, alias="_comment")
    version: Version = 1
    enabled: StrictBool = True
    model: str = "gemini-decision-1"
    priority_order: TierOrder = Field(default_factory=lambda: ["aistudio", "bifrost"])
    aistudio: AistudioTierSpec = Field(default_factory=AistudioTierSpec)
    bifrost: BifrostTierSpec = Field(default_factory=BifrostTierSpec)
    limits: DecisionLimitsSpec = Field(default_factory=DecisionLimitsSpec)
    offload_gate: OffloadGateSpec = Field(default_factory=OffloadGateSpec)
    native_block: NativeBlockSpec = Field(default_factory=NativeBlockSpec)
    yolonot_systemone: YolonotSystemoneSpec = Field(default_factory=YolonotSystemoneSpec)

    @field_validator("comment", mode="before")
    @classmethod
    def _comment_is_text(cls, value: Any) -> Any:
        if not isinstance(value, str):
            raise ValueError("_comment must be a string")
        return value

    @field_validator("model", mode="before")
    @classmethod
    def _model_name(cls, value: Any) -> Any:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("model must be a nonempty string")
        return value.strip()

    @field_validator("aistudio", "bifrost", "limits", "offload_gate", "native_block", "yolonot_systemone",
                     mode="before")
    @classmethod
    def _null_section_is_default(cls, value: Any) -> Any:
        return {} if value is None else value

    def to_config(self) -> dict[str, Any]:
        """The normalized policy dictionary (defaults filled, ``_comment`` dropped)."""
        return self.model_dump(exclude={"comment"})


DEFAULT_DECISION_POLICY: dict[str, Any] = DecisionPolicySpec().to_config()


def validate_decision_policy(doc: Any) -> dict[str, Any]:
    """Validate a raw policy document and return its normalized dictionary."""
    return DecisionPolicySpec.model_validate(doc).to_config()
