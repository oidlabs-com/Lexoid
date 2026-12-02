"""Public, provider-neutral schemas for a single browse task."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BrowseTerminalState(str, Enum):
    """Terminal status for a browse task."""

    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"
    LIMIT_REACHED = "limit_reached"
    CANCELLED = "cancelled"
    CLARIFICATION_NEEDED = "clarification_needed"


class BrowseErrorCode(str, Enum):
    """Stable machine-readable executor errors."""

    STALE_REF = "stale_ref"
    TAB_GONE = "tab_gone"
    TARGET_COVERED = "target_covered"
    POLICY_DENIED = "policy_denied"
    CONFIRMATION_REQUIRED = "confirmation_required"
    NAVIGATION_TIMEOUT = "navigation_timeout"
    MODEL_UNSUPPORTED = "model_unsupported"
    VERIFICATION_REQUIRED = "human_verification_required"
    SOURCE_BLOCKED = "source_blocked"


class NavigationOutcome(str, Enum):
    """Verified state of the page after navigation, before any collection."""

    RESULTS_READY = "results_ready"
    NO_RESULTS = "no_results"
    BLOCKED = "blocked"
    TIMEOUT = "timeout"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNKNOWN = "unknown"


class TaskFilter(BaseModel):
    """One user-requested constraint expressed in the user's own terms."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=200)
    operator: Literal["equals", "contains", "unspecified"] = "unspecified"
    value: str = Field(min_length=1, max_length=1_000)


class TaskConstraints(BaseModel):
    """Site-independent description of what the user asked for."""

    model_config = ConfigDict(extra="forbid")

    filters: list[TaskFilter] = Field(default_factory=list, max_length=20)
    evaluation_criteria: list[str] = Field(default_factory=list, max_length=20)
    coverage: Literal["all_matches", "first_page", "count"] = "all_matches"
    max_records: int | None = Field(default=None, ge=1, le=100_000)


class CollectionPlan(BaseModel):
    """How results should be collected once navigation is verified."""

    model_config = ConfigDict(extra="forbid")

    preferred_method: Literal["auto", "export", "dom"] = "auto"
    fallback_method: Literal["dom", "none"] = "dom"
    discover_pagination: bool = True


class PlanStage(BaseModel):
    """One declared stage with a typed executor and gating condition."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    executor: Literal["navigator", "collector", "extractor", "synthesizer"]
    goal: str = Field(min_length=1, max_length=2_000)
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    run_if: NavigationOutcome | None = None


class PlanStrategy(BaseModel):
    """Inferred operational plan and conditional guidance from the planner."""

    model_config = ConfigDict(extra="forbid")

    intent: str = Field(default="", max_length=2_000)
    approach: list[str] = Field(default_factory=list, max_length=20)
    navigation_guidance: list[str] = Field(default_factory=list, max_length=20)
    assumptions: list[str] = Field(default_factory=list, max_length=20)


class ConstraintCheck(BaseModel):
    """Whether captured evidence shows a filter's value, not its semantic relationship."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=200)
    value: str = Field(min_length=1, max_length=1_000)
    value_present: bool = False
    supporting_claim_ids: list[str] = Field(default_factory=list, max_length=500)


class CandidateConstraintEvidence(BaseModel):
    """Per-candidate judgment for one hard constraint."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=200)
    status: Literal["supported", "missing", "contradicted"]
    claim_ids: list[str] = Field(default_factory=list, max_length=100)


class CandidateCriterionEvidence(BaseModel):
    """Evidence supporting an evaluative, non-filter criterion."""

    model_config = ConfigDict(extra="forbid")

    criterion: str = Field(min_length=1, max_length=1_000)
    assessment: Literal["supported", "mixed", "unsupported"]
    claim_ids: list[str] = Field(default_factory=list, max_length=100)


class CandidateAssessment(BaseModel):
    """Structured, claim-linked assessment of one candidate record."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=500)
    source_url: str = Field(min_length=1, max_length=8_192)
    hard_constraints: list[CandidateConstraintEvidence] = Field(default_factory=list, max_length=20)
    criteria_support: list[CandidateCriterionEvidence] = Field(default_factory=list, max_length=20)
    missing_facts: list[str] = Field(default_factory=list, max_length=20)


class EvidenceAssessment(BaseModel):
    """One model judgement of whether captured evidence answers the task so far."""

    model_config = ConfigDict(extra="forbid")

    answerability: Literal["sufficient", "partial", "insufficient"] = "insufficient"
    gaps: list[str] = Field(default_factory=list, max_length=20)
    next_action: Literal["paginate", "investigate", "stop"] = "stop"
    next_action_reason: str = Field(default="", max_length=1_000)
    # Required when next_action is "investigate": what the navigator should do
    # next, e.g. "open the first record and confirm the attorney field".
    objective: str = Field(default="", max_length=2_000)
    # Captured results-page URL to advance when next_action is "paginate".
    paginate_url: str = Field(default="", max_length=8_192)
    candidates: list[CandidateAssessment] = Field(default_factory=list, max_length=100)


class SynthesisAssessment(BaseModel):
    """A non-verbatim judgment grounded in validated evidence claims."""

    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=1, max_length=2_000)
    based_on_claim_ids: list[str] = Field(default_factory=list, max_length=100)


VerificationProvider = Literal["hcaptcha", "recaptcha", "perimeterx", "turnstile", "datadome"]


class BlockedSource(BaseModel):
    """A source domain that stopped access during this task."""

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(min_length=1, max_length=253)
    url: str = Field(max_length=8_192)
    reason: Literal["verification_required", "blocked", "timeout"]
    provider: VerificationProvider | None = None
    detail: str = Field(default="", max_length=500)


class CoverageReport(BaseModel):
    """Deterministic account of what was captured and what stayed unverified."""

    model_config = ConfigDict(extra="forbid")

    pages_captured: int = Field(default=0, ge=0)
    stop_reason: Literal[
        "sufficient",
        "no_progress",
        "no_next_action",
        "budget_exhausted",
        "blocked",
        "verification_required",
    ] = "budget_exhausted"
    answerability: Literal["sufficient", "partial", "insufficient"] = "insufficient"
    gaps: list[str] = Field(default_factory=list, max_length=20)
    artifacts_truncated: bool = False
    validated_claims: int = Field(default=0, ge=0)
    constraint_checks: list[ConstraintCheck] = Field(default_factory=list, max_length=20)
    blocked_sources: list[BlockedSource] = Field(default_factory=list, max_length=20)


def is_reasoning_model(model: str) -> bool:
    """Return whether a model identifier represents an OpenAI reasoning model."""
    name = model.split("/")[-1].lower()
    return name.startswith(("gpt-5", "gpt-6"))


def _same_provider(left: str, right: str) -> bool:
    # Deferred: the provider resolver lives in a heavy module.
    from lexoid.core.utils import get_api_provider_for_model

    try:
        return get_api_provider_for_model(left) == get_api_provider_for_model(right)
    except ValueError:
        return left == right


class RoleModelConfig(BaseModel):
    """Model, reasoning settings, and provider options for one browse role."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=200)
    reasoning: dict[str, Any] | None = None
    options: dict[str, Any] = Field(default_factory=dict)

    def resolved_options(self, is_reasoning: bool = False) -> dict[str, Any]:
        """Compile effective agent default_options."""
        opts = dict(self.options)
        if self.reasoning is not None:
            opts["reasoning"] = dict(self.reasoning)
        elif is_reasoning:
            opts.setdefault("reasoning", {"effort": "medium"})
        return opts


class BrowseModelConfig(BaseModel):
    """Configure a shared default and per-role model, reasoning, and options.

    Roles inherit ``default`` unless explicitly configured. ``assessor`` inherits
    ``extractor`` when no assessor configuration is provided.
    """

    model_config = ConfigDict(extra="forbid")

    default: str | RoleModelConfig | None = None
    planner: str | RoleModelConfig | None = None
    navigator: str | RoleModelConfig | None = None
    assessor: str | RoleModelConfig | None = None
    extractor: str | RoleModelConfig | None = None
    synthesizer: str | RoleModelConfig | None = None

    @property
    def default_model(self) -> str | None:
        """Get the model name configured for default, if any."""
        if isinstance(self.default, RoleModelConfig):
            return self.default.model
        return self.default

    def for_role(self, role: str) -> str | None:
        """Resolve a role model, falling back from assessor to extractor, then default."""
        if role not in {"planner", "navigator", "assessor", "extractor", "synthesizer"}:
            raise ValueError(f"Unknown browse role: {role}")
        val = getattr(self, role)
        if val is None and role == "assessor":
            val = self.extractor
        if val is None:
            val = self.default
        if isinstance(val, RoleModelConfig):
            return val.model
        return val

    def options_for_role(self, role: str) -> dict[str, Any]:
        """Resolve shared and role-specific options for an agent role."""
        if role not in {"planner", "navigator", "assessor", "extractor", "synthesizer"}:
            raise ValueError(f"Unknown browse role: {role}")
        model = self.for_role(role)
        if not model:
            return {}
        is_reasoning = is_reasoning_model(model)
        default = self.default
        # Default options are provider-specific; a role on another provider ignores them.
        default_opts = (
            default.resolved_options(is_reasoning)
            if isinstance(default, RoleModelConfig) and _same_provider(default.model, model)
            else ({"reasoning": {"effort": "medium"}} if is_reasoning else {})
        )
        role_val = getattr(self, role)
        if role_val is None and role == "assessor":
            role_val = self.extractor
        if isinstance(role_val, RoleModelConfig):
            role_opts = role_val.resolved_options(is_reasoning)
            merged = {**default_opts, **role_opts}
            if "reasoning" in default_opts and "reasoning" in role_opts:
                merged["reasoning"] = {
                    **default_opts["reasoning"],
                    **role_opts["reasoning"],
                }
            return merged
        return default_opts

    def reasoning_effort_for_role(self, role: str) -> str | None:
        """Get the effective reasoning effort for a specific role."""
        opts = self.options_for_role(role)
        reasoning = opts.get("reasoning")
        if isinstance(reasoning, dict):
            return reasoning.get("effort")
        return None

    @classmethod
    def from_value(cls, value: str | BrowseModelConfig | dict[str, Any] | None) -> BrowseModelConfig:
        """Coerce a string, dict, or existing config into a BrowseModelConfig."""
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(default=value)
        if isinstance(value, dict):
            return cls.model_validate(value)
        raise TypeError(f"model_config must be str, dict, or BrowseModelConfig, got {type(value).__name__}")


class BrowseLimits(BaseModel):
    """Bounded resources available to one browse task."""

    model_config = ConfigDict(extra="forbid")

    max_steps: int = Field(default=50, ge=1, le=150)
    max_steps_per_run: int = Field(default=20, ge=1, le=150)
    max_pages: int = Field(default=10, ge=1, le=100)
    max_snapshot_chars: int = Field(default=20_000, ge=1_000, le=200_000)
    max_artifact_chars: int = Field(default=100_000, ge=1_000, le=2_000_000)
    max_duration_s: float = Field(default=600.0, gt=0, le=7_200.0)
    timeout_ms: int = Field(default=60_000, ge=1_000, le=300_000)
    verification_timeout_ms: int = Field(default=120_000, ge=1_000, le=300_000)


# Page geometry (element boxes, scroll offsets) can far exceed the viewport on long pages.
_MAX_PAGE_PX = 1_000_000


class ElementRef(BaseModel):
    """An element reference valid only for the originating snapshot and frame."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=128)
    tab_id: str = Field(min_length=1, max_length=128)
    frame_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=256)
    role: str | None = Field(default=None, max_length=128)
    name: str | None = Field(default=None, max_length=1_000)
    tag: str | None = Field(default=None, max_length=64)
    href: str | None = Field(default=None, max_length=8_192)
    ordinal: int | None = Field(default=None, ge=0)
    bbox_x: float | None = Field(default=None, ge=-_MAX_PAGE_PX, le=_MAX_PAGE_PX)
    bbox_y: float | None = Field(default=None, ge=-_MAX_PAGE_PX, le=_MAX_PAGE_PX)
    bbox_width: float | None = Field(default=None, gt=0, le=_MAX_PAGE_PX)
    bbox_height: float | None = Field(default=None, gt=0, le=_MAX_PAGE_PX)
    visible: bool = True
    enabled: bool = True
    checked: bool | None = None
    selected: bool | None = None
    expanded: bool | None = None
    input_type: str | None = Field(default=None, max_length=64)
    field_context: str | None = Field(default=None, max_length=500)
    in_modal: bool = False


class MediaState(BaseModel):
    """Observable playback state for one HTML media element."""

    model_config = ConfigDict(extra="forbid")

    media_type: Literal["audio", "video"]
    paused: bool
    current_time: float = Field(ge=0)
    duration: float | None = Field(default=None, ge=0)
    ended: bool
    ready_state: int = Field(ge=0, le=4)
    ad_showing: bool | None = None


class BrowserSnapshot(BaseModel):
    """Bounded accessibility-first page and media observation."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str = Field(min_length=1, max_length=128)
    tab_id: str = Field(min_length=1, max_length=128)
    page_revision: int = Field(ge=0)
    url: str = Field(min_length=1, max_length=8_192)
    title: str = Field(default="", max_length=2_000)
    viewport_width: int = Field(ge=1, le=20_000)
    viewport_height: int = Field(ge=1, le=20_000)
    scroll_x: float = Field(ge=-_MAX_PAGE_PX, le=_MAX_PAGE_PX)
    scroll_y: float = Field(ge=-_MAX_PAGE_PX, le=_MAX_PAGE_PX)
    elements: list[ElementRef] = Field(default_factory=list, max_length=500)
    media_state: list[MediaState] = Field(default_factory=list, max_length=5)
    truncated: bool = False
    content_hash: str = Field(min_length=1, max_length=128)


class BrowserAction(BaseModel):
    """A proposed browser operation validated before execution."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "click",
        "type",
        "select",
        "keypress",
        "hover",
        "scroll",
        "navigate",
        "open_tab",
        "back",
        "refresh",
        "wait",
        "done",
        "visual_target",
        "accept_terms",
    ]
    snapshot_id: str | None = Field(default=None, max_length=128)
    ref: str | None = Field(default=None, max_length=128)
    text: str | None = Field(default=None, max_length=10_000)
    url: str | None = Field(default=None, max_length=8_192)
    reason: str | None = Field(default=None, max_length=1_000)
    screenshot_artifact_id: str | None = Field(default=None, max_length=128)
    viewport_width: int | None = Field(default=None, ge=1, le=20_000)
    viewport_height: int | None = Field(default=None, ge=1, le=20_000)
    x: int | None = Field(default=None, ge=0, le=20_000)
    y: int | None = Field(default=None, ge=0, le=20_000)
    uncertainty: float | None = Field(default=None, ge=0, le=1)


class BrowseUsage(BaseModel):
    """Normalized provider usage for browse work."""

    model_config = ConfigDict(extra="forbid")

    input: int = Field(default=0, ge=0)
    output: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)


class PageArtifact(BaseModel):
    """Captured, provenance-bearing page and media state."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=8_192)
    tab_id: str = Field(min_length=1, max_length=128)
    captured_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    content_hash: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=2_000_000)
    media_state: list[MediaState] | None = Field(
        default=None,
        max_length=5,
        description="HTML audio/video state; None when it could not be captured.",
    )
    truncated: bool = False


class EvidenceClaim(BaseModel):
    """A claim with an exact quote anchored in a captured artifact."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=10_000)
    quote: str = Field(min_length=1, max_length=20_000)
    artifact_id: str = Field(min_length=1, max_length=128)
    source_url: str = Field(min_length=1, max_length=8_192)


class OpenTab(BaseModel):
    """Metadata and captured media state for one owned page."""

    model_config = ConfigDict(extra="forbid")

    tab_id: str = Field(min_length=1, max_length=128)
    target_id: str = Field(min_length=1, max_length=256)
    url: str = Field(min_length=1, max_length=8_192)
    title: str = Field(default="", max_length=2_000)
    media_state: list[MediaState] | None = Field(
        default=None,
        max_length=5,
        description="HTML audio/video state; None when it was not captured.",
    )


class BrowserActionResult(BaseModel):
    """Typed result of a browser action."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    outcome: str = Field(max_length=1_000)
    error_code: BrowseErrorCode | None = None
    before_url: str = ""
    after_url: str = ""
    warnings: list[str] = Field(default_factory=list, max_length=100)
    usage: BrowseUsage = Field(default_factory=BrowseUsage)
    # Snapshot-time element bounds, surfaced so a trace can show what was acted on.
    target_bbox_x: float | None = None
    target_bbox_y: float | None = None
    target_bbox_width: float | None = None
    target_bbox_height: float | None = None
    opened_tab_id: str | None = None


class VerificationRequest(BaseModel):
    """A site challenge that only a person in the visible browser can complete."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    tab_id: str = Field(min_length=1, max_length=128)
    url: str = Field(max_length=8_192)
    provider: VerificationProvider


class BrowserActionTrace(BaseModel):
    """Safe, structured record of one observation or action lifecycle event."""

    model_config = ConfigDict(extra="forbid")

    event: Literal["plan", "observation", "action", "decision", "artifact", "warning", "terminal"]
    task_id: str = Field(min_length=1, max_length=128)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    tab_id: str | None = None
    snapshot_id: str | None = None
    action: BrowserAction | None = None
    result: BrowserActionResult | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class InferredSeed(BaseModel):
    """A destination seed inferred from user-named organizations or sites."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=8_192)
    source_text: str = Field(min_length=1, max_length=500)
    rationale: str = Field(default="", max_length=1_000)


class SourceScope(BaseModel):
    """Enforced source restriction and the user wording that justifies it."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["unrestricted", "search_provider_only", "domain_only"] = "unrestricted"
    evidence: str | None = Field(default=None, max_length=500)

    @property
    def restricted(self) -> bool:
        return self.mode != "unrestricted"

    @model_validator(mode="after")
    def _validate_evidence(self) -> Self:
        if not self.restricted and self.evidence is not None:
            raise ValueError("unrestricted source scope cannot cite restriction text")
        return self


class BrowseTask(BaseModel):
    """Validated single-task input and execution state."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(default="task-1", min_length=1, max_length=128)
    schema_version: int = Field(default=1, ge=1)
    task_type: Literal["search", "navigate", "capture"] = "search"
    seed_urls: list[str] = Field(default_factory=list, max_length=20)
    inferred_seeds: list[InferredSeed] = Field(default_factory=list, max_length=10)
    subject: str = Field(min_length=1, max_length=4_000)
    requested_facts: list[str] = Field(default_factory=list, max_length=100)
    completion_criteria: list[str] = Field(default_factory=list, max_length=20)
    constraints: TaskConstraints = Field(default_factory=TaskConstraints)
    strategy: PlanStrategy = Field(default_factory=PlanStrategy)
    collection: CollectionPlan = Field(default_factory=CollectionPlan)
    stages: list[PlanStage] = Field(default_factory=list, max_length=20)
    allowed_domains: list[str] = Field(min_length=1, max_length=100)
    source_scope: SourceScope = Field(default_factory=SourceScope)
    limits: BrowseLimits = Field(default_factory=BrowseLimits)
    retain_final_page: bool = True
    status: BrowseTerminalState | None = None
    warnings: list[str] = Field(default_factory=list, max_length=100)
    unanswered_questions: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _validate_has_seeds(self) -> Self:
        if not self.seed_urls and not self.inferred_seeds:
            raise ValueError("browse task requires at least one explicit or inferred seed URL")
        return self


class BrowseRequest(BaseModel):
    """Public request shape used by adapters and future MCP tools."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=20_000)
    limits: BrowseLimits = Field(default_factory=BrowseLimits)


class PlanOutcomeRecord(BaseModel):
    """Durable plan-to-outcome record for audit trails and self-improvement evaluation."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    intent: str = Field(default="", max_length=2_000)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    navigation_guidance: list[str] = Field(default_factory=list, max_length=20)
    coverage_requested: str = Field(default="all_matches", max_length=64)
    stop_reason: str = Field(max_length=64)
    answerability: str = Field(max_length=64)
    unresolved_gaps: list[str] = Field(default_factory=list, max_length=20)
    validated_claims_count: int = Field(default=0, ge=0)
    pages_captured: int = Field(default=0, ge=0)


class BrowseTaskResult(BaseModel):
    """Result for a single task, shaped for Slice 2 expansion."""

    model_config = ConfigDict(extra="forbid")

    task: BrowseTask
    status: BrowseTerminalState
    navigation_outcome: NavigationOutcome = NavigationOutcome.UNKNOWN
    site_profile_id: str | None = Field(default=None, max_length=128)
    coverage: CoverageReport = Field(default_factory=CoverageReport)
    artifacts: list[PageArtifact] = Field(default_factory=list)
    claims: list[EvidenceClaim] = Field(default_factory=list)
    candidate_assessments: list[CandidateAssessment] = Field(default_factory=list)
    assessments: list[SynthesisAssessment] = Field(default_factory=list)
    trace: list[BrowserActionTrace] = Field(default_factory=list)
    retained_tabs: list[OpenTab] = Field(default_factory=list)
    open_tabs_at_end: list[OpenTab] = Field(
        default_factory=list,
        description=(
            "Allowlisted owned-tab state before cleanup. A drifted tab may revisit "
            "its last captured URL once before being excluded."
        ),
    )
    usage: BrowseUsage = Field(default_factory=BrowseUsage)
    plan_outcome: PlanOutcomeRecord | None = None


class BrowseResult(BaseModel):
    """Grounded browse response, evidence, and task-level detail."""

    model_config = ConfigDict(extra="forbid")

    answer: str = ""
    task_results: list[BrowseTaskResult] = Field(default_factory=list, max_length=1)
    warnings: list[str] = Field(default_factory=list, max_length=100)
    usage: BrowseUsage = Field(default_factory=BrowseUsage)
