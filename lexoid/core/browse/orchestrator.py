"""Single-task browse orchestration with deterministic evidence handling."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from lexoid.core.browse.agents import (
    AssessorPriorContext,
    assess_page,
    extract_claims,
    navigate_with_tools,
    next_claim_number,
    synthesize_answer,
)
from lexoid.core.browse.collector import CaptureUnstableError, capture_page
from lexoid.core.browse.events import (
    BrowseEventListener,
    BrowseEventPublisher,
    VerificationHandler,
)
from lexoid.core.browse.evidence import validated_claims, verify_constraints
from lexoid.core.browse.model_provider import ChatClient
from lexoid.core.browse.policy import (
    SEARCH_PROVIDER_HOSTS,
    is_allowed_url,
    normalize_domain,
)
from lexoid.core.browse.profiles import find_profile
from lexoid.core.browse.schemas import (
    BlockedSource,
    BrowserActionTrace,
    BrowseResult,
    BrowseTask,
    BrowseTaskResult,
    BrowseTerminalState,
    BrowseUsage,
    CandidateAssessment,
    CoverageReport,
    EvidenceAssessment,
    EvidenceClaim,
    NavigationOutcome,
    OpenTab,
    PageArtifact,
    PlanOutcomeRecord,
    SynthesisAssessment,
)
from lexoid.core.browse.session import (
    BrowserDriverError,
    GhostBrowserSession,
    TabGoneError,
)
from lexoid.core.browse.tools import BrowserToolset
from lexoid.core.ghost import GhostConfig, ghost_get_html
from loguru import logger

HtmlFetcher = Callable[[str, GhostConfig], tuple[str | None, dict[str, int]]]
_MAX_CONSECUTIVE_BLOCKED_INVESTIGATIONS = 2
# Follow-ups one site may take before a multi-site task must move on.
_MAX_FOLLOWUPS_PER_SOURCE = 4
_DURATION_BUDGET_WARNING = (
    "Browse duration budget reached; stopped collecting to leave time for the answer."
)


def _add_usage(left: BrowseUsage, right: BrowseUsage) -> BrowseUsage:
    """Combine usage across model roles for per-run cost measurement."""
    return BrowseUsage(
        input=left.input + right.input,
        output=left.output + right.output,
        total=left.total + right.total,
    )


async def _attribute_block(
    session: GhostBrowserSession,
    toolset: BrowserToolset,
    outcome: NavigationOutcome,
    *,
    blocked_before: set[str],
) -> None:
    """Record the active tab's source when a blocked run named no source."""
    if set(toolset.blocked_sources) - blocked_before:
        return
    try:
        tab = await session.tab(toolset.tab_id)
    except (TabGoneError, *BrowserDriverError):
        return
    # A navigator's report alone is not proof that the site denied access.
    if not await toolset.shows_access_denial(toolset.tab_id):
        return
    toolset.record_blocked(tab.url, outcome.value)


def _assessor_context(
    artifacts: list[PageArtifact],
    attempted_objectives: list[str],
    toolset: BrowserToolset,
    task: BrowseTask,
    remaining_duration_s: float,
) -> AssessorPriorContext:
    return {
        "captured_urls": [item.url for item in artifacts],
        "attempted_objectives": list(attempted_objectives),
        "navigator_report": toolset.outcome_evidence,
        "blocked_sources": list(toolset.blocked_sources),
        "capped_sources": sorted(toolset.capped_sources),
        "remaining_duration_s": round(remaining_duration_s),
        "total_duration_s": task.limits.max_duration_s,
        "remaining_steps": toolset.remaining_task_actions,
        "total_steps": task.limits.max_steps,
        "remaining_pages": max(0, task.limits.max_pages - len(artifacts)),
    }


def _artifact_permitted(artifact: PageArtifact, task: BrowseTask) -> bool:
    """Return whether a captured page's own URL is still on the task allowlist."""
    if is_allowed_url(artifact.url, task.allowed_domains):
        return True
    logger.debug(
        "Browse task {} discarded capture of tab {}: URL {} is not permitted",
        task.task_id,
        artifact.tab_id,
        artifact.url,
    )
    return False


async def _assess_artifact(
    client: ChatClient,
    role_options: dict[str, Any] | None,
    task: BrowseTask,
    artifact: PageArtifact,
    artifacts: list[PageArtifact],
    claims: list[EvidenceClaim],
    gaps: list[str],
    prior_context: AssessorPriorContext,
    publisher: BrowseEventPublisher,
    *,
    decision_only: bool = False,
) -> tuple[EvidenceAssessment, list[EvidenceClaim], list[str], BrowseUsage]:
    """Assess one captured page and return the validated cumulative state."""
    assessment, new_claims, usage = await assess_page(
        client,
        task,
        artifact,
        claims,
        gaps,
        prior_context=prior_context,
        role_options=role_options,
    )
    if decision_only:
        new_claims = []
    validated_new_claims = validated_claims(new_claims, artifacts)
    claims = validated_claims(claims + new_claims, artifacts)
    assessment, assessment_warnings = _validate_assessment(
        assessment,
        task,
        claims,
        len(new_claims) - len(validated_new_claims),
    )
    await publisher.emit(
        BrowserActionTrace(
            event="decision",
            task_id=task.task_id,
            tab_id=artifact.tab_id,
            metadata={
                "role": "assessor",
                "question": "Is the evidence sufficient, what facts remain missing, and which candidate evidence supports each criterion?",
                "state_ref": {
                    "artifact_id": artifact.artifact_id,
                    "source_url": artifact.url,
                },
                "options": {
                    "answerability": ["sufficient", "partial", "insufficient"],
                    "next_action": ["paginate", "investigate", "stop"],
                },
                "selected": assessment.model_dump(mode="json"),
                "usage": usage.model_dump(mode="json"),
            },
        )
    )
    logger.debug(
        "Browse task {} assessment after page {}: {}",
        task.task_id,
        len(artifacts),
        assessment.model_dump(mode="json"),
    )
    return assessment, claims, assessment_warnings, usage


async def _extract_round_claims(
    client: ChatClient,
    role_options: dict[str, Any] | None,
    task: BrowseTask,
    round_artifacts: list[PageArtifact],
    artifacts: list[PageArtifact],
    claims: list[EvidenceClaim],
    gaps: list[str],
    publisher: BrowseEventPublisher,
) -> tuple[list[EvidenceClaim], BrowseUsage]:
    """Extract claims from several new pages concurrently and add them to ``claims``."""
    results = await asyncio.gather(
        *(
            extract_claims(
                client,
                [artifact],
                task,
                prior_gaps=gaps,
                role_options=role_options,
            )
            for artifact in round_artifacts
        )
    )
    usage = BrowseUsage()
    claim_number = next_claim_number(claims)
    new_claims: list[EvidenceClaim] = []
    for page_claims, page_usage in results:
        usage = _add_usage(usage, page_usage)
        for claim in page_claims:
            # Each extraction numbers from claim-1; IDs must stay unique per task.
            new_claims.append(
                claim.model_copy(update={"claim_id": f"claim-{claim_number}"})
            )
            claim_number += 1
    claims = validated_claims(claims + new_claims, artifacts)
    await publisher.emit(
        BrowserActionTrace(
            event="decision",
            task_id=task.task_id,
            metadata={
                "role": "extractor",
                "state_ref": {
                    "artifact_ids": [item.artifact_id for item in round_artifacts]
                },
                "selected": {"claims_proposed": len(new_claims)},
                "usage": usage.model_dump(mode="json"),
            },
        )
    )
    return claims, usage


def _validate_assessment(
    assessment: EvidenceAssessment,
    task: BrowseTask,
    claims: list[EvidenceClaim],
    rejected_claim_count: int,
) -> tuple[EvidenceAssessment, list[str]]:
    valid_claim_ids = {claim.claim_id for claim in claims}
    valid_source_urls = {claim.source_url for claim in claims}
    validation_warnings: list[str] = []
    candidates: list[CandidateAssessment] = []
    gaps = list(assessment.gaps)

    def normalized_key(value: str) -> str:
        return " ".join(value.split()).casefold()

    for candidate in assessment.candidates:
        if candidate.source_url not in valid_source_urls:
            validation_warnings.append(
                f"Dropped candidate assessment with no validated claim from {candidate.source_url}."
            )
            continue
        hard_constraints = []
        for item in candidate.hard_constraints:
            claim_ids = [
                claim_id for claim_id in item.claim_ids if claim_id in valid_claim_ids
            ]
            if len(claim_ids) != len(item.claim_ids):
                validation_warnings.append(
                    f"Dropped invalid claim references for candidate filter {item.field}."
                )
            status = item.status
            if status == "supported" and not claim_ids:
                status = "missing"
            hard_constraints.append(
                item.model_copy(update={"status": status, "claim_ids": claim_ids})
            )
        criteria_support = []
        for item in candidate.criteria_support:
            claim_ids = [
                claim_id for claim_id in item.claim_ids if claim_id in valid_claim_ids
            ]
            if len(claim_ids) != len(item.claim_ids):
                validation_warnings.append(
                    f"Dropped invalid claim references for criterion {item.criterion}."
                )
            status = item.assessment
            if status in {"supported", "mixed"} and not claim_ids:
                status = "unsupported"
            criteria_support.append(
                item.model_copy(update={"assessment": status, "claim_ids": claim_ids})
            )
        candidates.append(
            candidate.model_copy(
                update={
                    "hard_constraints": hard_constraints,
                    "criteria_support": criteria_support,
                }
            )
        )

    answerability = assessment.answerability
    next_action = assessment.next_action
    next_action_reason = assessment.next_action_reason
    if rejected_claim_count and answerability == "sufficient":
        answerability = "partial"
    if rejected_claim_count:
        validation_warnings.append(
            f"Rejected {rejected_claim_count} claim(s) that failed exact-quote validation."
        )
    needs_candidate_evidence = bool(
        task.constraints.filters
        or task.constraints.evaluation_criteria
        or task.constraints.max_records
    )
    if answerability == "sufficient" and needs_candidate_evidence:
        expected_filters = {
            normalized_key(item.field) for item in task.constraints.filters
        }
        expected_criteria = {
            normalized_key(item) for item in task.constraints.evaluation_criteria
        }
        qualifying_candidates = 0
        for candidate in candidates:
            constraints_by_field = {
                normalized_key(item.field): item for item in candidate.hard_constraints
            }
            criteria_by_name = {
                normalized_key(item.criterion): item
                for item in candidate.criteria_support
            }
            has_constraints = all(
                field in constraints_by_field
                and constraints_by_field[field].status == "supported"
                and bool(constraints_by_field[field].claim_ids)
                for field in expected_filters
            )
            has_criteria = all(
                criterion in criteria_by_name
                and criteria_by_name[criterion].assessment == "supported"
                and bool(criteria_by_name[criterion].claim_ids)
                for criterion in expected_criteria
            )
            if has_constraints and has_criteria:
                qualifying_candidates += 1
        required_candidates = task.constraints.max_records or 1
        if qualifying_candidates < required_candidates:
            gaps.append(
                f"Only {qualifying_candidates} candidate(s) have claim-supported evidence for the requested filters and criteria; {required_candidates} are needed."
            )
            if answerability == "sufficient":
                answerability = "partial"
            if next_action == "stop":
                next_action = "paginate"
                next_action_reason = (
                    "Continue to another reachable result page to find enough "
                    "candidates with claim-supported filters and criteria."
                )
    return assessment.model_copy(
        update={
            "answerability": answerability,
            "next_action": next_action,
            "next_action_reason": next_action_reason,
            "gaps": list(dict.fromkeys(gaps))[:20],
            "candidates": candidates,
        }
    ), validation_warnings


def _render_assessments(
    answer: str,
    assessments: list[SynthesisAssessment],
    claims: list[EvidenceClaim],
) -> str:
    if not assessments:
        return answer
    section = ["### Assessment"]
    claims_by_id = {claim.claim_id: claim for claim in claims}
    for item in assessments:
        citations = [
            f'"{claims_by_id[claim_id].quote}" - {claims_by_id[claim_id].source_url}'
            for claim_id in item.based_on_claim_ids
            if claim_id in claims_by_id
        ]
        section.append(f"- {item.statement} ({'; '.join(citations)})")
    section_text = "\n".join(section)
    if "### Coverage & Gaps" in answer:
        body, coverage = answer.split("### Coverage & Gaps", maxsplit=1)
        return f"{body.rstrip()}\n\n{section_text}\n\n### Coverage & Gaps{coverage}"
    return f"{answer.rstrip()}\n\n{section_text}".strip()


def _validate_synthesis_assessments(
    assessments: list[SynthesisAssessment], claims: list[EvidenceClaim]
) -> tuple[list[SynthesisAssessment], list[SynthesisAssessment]]:
    valid_claim_ids = {claim.claim_id for claim in claims}
    accepted = [
        item
        for item in assessments
        if item.based_on_claim_ids
        and set(item.based_on_claim_ids).issubset(valid_claim_ids)
    ]
    rejected = [item for item in assessments if item not in accepted]
    return accepted, rejected


async def _blocked_result(
    task: BrowseTask,
    publisher: BrowseEventPublisher,
    reason: str,
    warning: str,
    warnings: list[str] | None = None,
) -> BrowseResult:
    """Return a terminal BLOCKED task result with a recorded plan outcome."""
    task.status = BrowseTerminalState.BLOCKED
    plan_outcome = PlanOutcomeRecord(
        task_id=task.task_id,
        intent=task.strategy.intent or task.subject,
        assumptions=task.strategy.assumptions,
        navigation_guidance=task.strategy.navigation_guidance,
        coverage_requested=task.constraints.coverage,
        stop_reason="blocked",
        answerability="insufficient",
        unresolved_gaps=[reason],
        validated_claims_count=0,
        pages_captured=0,
    )
    await publisher.emit(
        BrowserActionTrace(
            event="terminal",
            task_id=task.task_id,
            metadata={"plan_outcome": plan_outcome.model_dump(mode="json")},
        )
    )
    combined_warnings = list(warnings or [])
    if warning not in combined_warnings:
        combined_warnings.append(warning)
    return BrowseResult(
        task_results=[
            BrowseTaskResult(
                task=task,
                status=task.status,
                trace=publisher.events,
                plan_outcome=plan_outcome,
            )
        ],
        warnings=combined_warnings,
    )


async def run_task(
    task: BrowseTask,
    *,
    cdp_url: str | None = None,
    user_data_dir: str | os.PathLike[str] | None = None,
    channel: str | None = None,
    headless: bool = True,
    mute_audio: bool = True,
    event_listener: BrowseEventListener | None = None,
    on_verification_required: VerificationHandler | None = None,
    html_fetcher: HtmlFetcher | None = None,
    navigator_client: ChatClient | None = None,
    navigator_options: dict[str, Any] | None = None,
    assessor_client: ChatClient | None = None,
    assessor_options: dict[str, Any] | None = None,
    extractor_client: ChatClient | None = None,
    extractor_options: dict[str, Any] | None = None,
    synthesizer_client: ChatClient | None = None,
    synthesizer_options: dict[str, Any] | None = None,
    started_monotonic: float | None = None,
) -> BrowseResult:
    """Capture one allowlisted page and return a typed, grounded task result.

    ``extractor_client`` drives the non-interactive ``html_fetcher`` path's
    end-of-capture ``extract_claims`` call. In the live browser-session path,
    ``assessor_client`` (falling back to ``extractor_client``) drives
    ``assess_page`` once per captured page inside a capture/assess/act loop that
    judges cumulative answerability and proposes the next action.

    ``on_verification_required`` is awaited when a hCaptcha or reCAPTCHA challenge
    blocks a visible browser; without it, or when headless, the task is blocked.

    ``started_monotonic`` lets callers count work done before this call, such as
    planning, against ``limits.max_duration_s``.
    """
    task = task.model_copy(deep=True)
    deadline_monotonic = (
        started_monotonic if started_monotonic is not None else time.monotonic()
    ) + task.limits.max_duration_s
    synthesis_reserve_s = min(180.0, task.limits.max_duration_s * 0.20)

    def remaining_duration_s() -> float:
        return max(0.0, deadline_monotonic - time.monotonic())

    def in_synthesis_reserve() -> bool:
        return remaining_duration_s() <= synthesis_reserve_s

    publisher = BrowseEventPublisher(event_listener)
    await publisher.emit(
        BrowserActionTrace(
            event="plan",
            task_id=task.task_id,
            metadata={
                "subject": task.subject,
                "intent": task.strategy.intent,
                "approach": task.strategy.approach,
                "navigation_guidance": task.strategy.navigation_guidance,
                "assumptions": task.strategy.assumptions,
                "seed_urls": task.seed_urls,
                "inferred_seeds": [s.model_dump() for s in task.inferred_seeds],
                "allowed_domains": task.allowed_domains,
                "source_scope": task.source_scope.model_dump(),
                "requested_facts": task.requested_facts,
                "completion_criteria": task.completion_criteria,
                "filters": [
                    {"field": f.field, "operator": f.operator, "value": f.value}
                    for f in task.constraints.filters
                ],
                "evaluation_criteria": task.constraints.evaluation_criteria,
                "coverage": task.constraints.coverage,
            },
        )
    )
    fetcher = html_fetcher or ghost_get_html
    agent_usage = BrowseUsage()
    effective_assessor_client = assessor_client or extractor_client
    effective_assessor_options = (
        assessor_options if assessor_options is not None else extractor_options
    )
    warnings: list[str] = list(task.warnings)
    navigation_outcome = NavigationOutcome.UNKNOWN
    claims: list[EvidenceClaim] = []
    gaps: list[str] = []
    attempted_objectives: list[str] = []
    candidate_assessments: list[CandidateAssessment] = []
    accepted_assessments: list[SynthesisAssessment] = []
    open_tabs_at_end: list[OpenTab] = []
    retained_tabs: list[OpenTab] = []
    assessment: EvidenceAssessment | None = None
    verification_provider: str | None = None
    blocked_sources: list[BlockedSource] = []
    url = task.seed_urls[0] if task.seed_urls else task.inferred_seeds[0].url
    if not task.seed_urls and task.inferred_seeds:
        warnings.append(
            f"Starting seed URL was inferred from {task.inferred_seeds[0].source_text!r} "
            "(inferred, not verified)."
        )
    profile = find_profile(url, task.task_type)
    logger.debug(
        "Browse task {} started for {} (profile={})",
        task.task_id,
        url,
        profile.profile_id if profile else None,
    )
    if not is_allowed_url(url, task.allowed_domains):
        logger.debug(
            "Browse task {} blocked: seed URL is outside allowlist", task.task_id
        )
        return await _blocked_result(
            task,
            publisher,
            "Seed URL outside HTTPS allowlist",
            "Seed URL is outside the HTTPS task allowlist.",
            warnings=warnings,
        )

    ghost_kwargs: dict[str, Any] = {
        "headless": headless,
        "mute_audio": mute_audio,
        "auto_scroll": False,
        "timeout_ms": task.limits.timeout_ms,
    }
    if cdp_url is not None:
        ghost_kwargs["cdp_url"] = cdp_url
    if user_data_dir is not None:
        ghost_kwargs["user_data_dir"] = str(user_data_dir)
    if channel is not None:
        ghost_kwargs["channel"] = channel
    cfg = GhostConfig.from_kwargs(ghost_kwargs)
    if not cfg.enabled:
        cfg.enabled = True
    if task.collection.preferred_method == "export" and not (
        profile and profile.supports_export
    ):
        warnings.append(
            "Export collection is not supported for this site; using page collection."
        )
    # A person can only complete a challenge in a browser they can see.
    verification_handler = (
        on_verification_required if not cfg.headless or cfg.cdp_url else None
    )
    if on_verification_required is not None and verification_handler is None:
        warnings.append(
            "on_verification_required needs a visible browser (headless=False or "
            "cdp_url); verification challenges will be reported as blocked."
        )
    if task.retain_final_page and not cfg.cdp_url:
        warnings.append(
            "Page retention requires an attached browser via cdp_url; the locally "
            "launched browser is closed when the task ends."
        )
    try:
        if html_fetcher is not None:
            logger.debug(
                "Browse task {} fetching seed URL without navigation", task.task_id
            )
            html, usage = await asyncio.to_thread(fetcher, url, cfg)
            artifacts = []
            # A single non-interactive fetch has no further pages to reach.
            stop_reason = "sufficient"
        else:
            async with GhostBrowserSession(cfg) as session:
                tab = await session.open_page(url)
                if not is_allowed_url(tab.url, task.allowed_domains):
                    logger.debug(
                        "Browse task {} blocked: initial landing URL {} is outside allowlist",
                        task.task_id,
                        tab.url,
                    )
                    await session.close_tab(tab.tab_id)
                    return await _blocked_result(
                        task,
                        publisher,
                        "Initial landing URL outside HTTPS allowlist",
                        "Initial navigation landed outside the HTTPS task allowlist.",
                        warnings=warnings,
                    )
                toolset = BrowserToolset(
                    session,
                    task,
                    tab.tab_id,
                    publisher.emit,
                    verification_handler=verification_handler,
                )
                snapshot = await toolset.observe()
                logger.debug(
                    "Browse task {} captured initial observation on tab {}",
                    task.task_id,
                    tab.tab_id,
                )
                if navigator_client is not None and not toolset.is_quarantined:
                    navigation_outcome, navigator_usage = await navigate_with_tools(
                        navigator_client,
                        toolset,
                        task,
                        snapshot,
                        profile,
                        role_options=navigator_options,
                    )
                    agent_usage = _add_usage(agent_usage, navigator_usage)
                    if navigation_outcome is NavigationOutcome.UNKNOWN:
                        warnings.append(
                            "Navigator did not report a verified outcome; collected "
                            "page state may not reflect the requested search."
                        )
                if toolset.is_quarantined or not await toolset.ensure_live_tab():
                    navigation_outcome = NavigationOutcome.BLOCKED
                    current_tab = None
                else:
                    current_tab = await session.tab(toolset.tab_id)
                page_reached = current_tab is not None and (
                    current_tab.url != url or toolset.successful_action_count > 0
                )
                navigator_budget_exhausted = (
                    toolset.step_limit_reached and not toolset.is_quarantined
                )
                artifacts: list[PageArtifact] = []
                seen_hashes: set[str] = set()
                if toolset.is_quarantined:
                    stop_reason = "blocked"
                    warnings.append(
                        "Active tab was quarantined after an allowlist verification failure."
                    )
                elif (
                    navigation_outcome
                    in {
                        NavigationOutcome.BLOCKED,
                        NavigationOutcome.TIMEOUT,
                    }
                    and not page_reached
                    and not navigator_budget_exhausted
                ):
                    stop_reason = "blocked"
                else:
                    await session.settle(toolset.tab_id)
                    if (
                        navigation_outcome
                        in {
                            NavigationOutcome.BLOCKED,
                            NavigationOutcome.TIMEOUT,
                        }
                        and not navigator_budget_exhausted
                    ):
                        # Navigation self-reported blocked/timeout, but the page was
                        # reached; capture the reached page as evidence rather than
                        # discarding it based solely on model self-report.
                        await _attribute_block(
                            session, toolset, navigation_outcome, blocked_before=set()
                        )
                        stop_reason = "blocked"
                        warnings.append(
                            f"Navigation reported {navigation_outcome.value}, but reached "
                            "page was captured for evidence assessment."
                        )
                        if toolset.has_unblocked_source():
                            max_iterations = task.limits.max_pages
                            warnings.append(
                                "Continuing with permitted sources that did not block "
                                "access."
                            )
                        else:
                            max_iterations = 1
                    else:
                        max_iterations = task.limits.max_pages
                        stop_reason = "budget_exhausted"

                    capture_outcome = navigation_outcome
                    consecutive_blocked = 0
                    blocked_objectives: set[str] = set()
                    attempted_objective_keys: set[str] = set()
                    followups_by_source: dict[str, int] = {}
                    seed_sources = {
                        toolset.source_domain(seed)
                        for seed in task.seed_urls
                        + [item.url for item in task.inferred_seeds]
                        if normalize_domain(seed) not in SEARCH_PROVIDER_HOSTS
                    }
                    multi_site = len(seed_sources) > 1
                    captured_tab_urls: dict[str, str] = {}
                    replan_pending = False
                    for index in range(max_iterations):
                        if not await toolset.ensure_live_tab():
                            stop_reason = "blocked"
                            warnings.append("No open browser tab remained to capture.")
                            break
                        current_tab = await session.tab(toolset.tab_id)
                        if not is_allowed_url(current_tab.url, task.allowed_domains):
                            logger.debug(
                                "Browse task {} capture blocked: tab {} URL {} outside allowlist",
                                task.task_id,
                                toolset.tab_id,
                                current_tab.url,
                            )
                            await toolset.quarantine()
                            navigation_outcome = NavigationOutcome.BLOCKED
                            stop_reason = "blocked"
                            warnings.append(
                                "Page capture skipped: current tab URL is outside the HTTPS task allowlist."
                            )
                            break
                        # Pages the navigator left in other tabs are evidence too.
                        capture_targets = [current_tab]
                        if hasattr(session, "list_tabs"):
                            capture_targets += [
                                tab
                                for tab in await session.list_tabs()
                                if tab.tab_id != current_tab.tab_id
                                and captured_tab_urls.get(tab.tab_id) != tab.url
                                and is_allowed_url(tab.url, task.allowed_domains)
                                and not toolset.is_blocked_url(tab.url)
                            ]
                        new_pages = 0
                        assessed_sufficient = False
                        replanned_from_evidence = False
                        round_artifacts: list[PageArtifact] = []
                        decision_artifact: PageArtifact | None = None
                        for target in capture_targets:
                            if len(artifacts) >= task.limits.max_pages:
                                break
                            is_active = target.tab_id == current_tab.tab_id
                            try:
                                if not is_active:
                                    await session.settle(target.tab_id)
                                    settled_url = (await session.tab(target.tab_id)).url
                                    if not is_allowed_url(
                                        settled_url, task.allowed_domains
                                    ):
                                        logger.debug(
                                            "Browse task {} skipped background tab {}: redirected to {}",
                                            task.task_id,
                                            target.tab_id,
                                            settled_url,
                                        )
                                        continue
                                artifact = await capture_page(
                                    session,
                                    target.tab_id,
                                    len(artifacts) + 1,
                                    task.limits.max_artifact_chars,
                                )
                            except CaptureUnstableError:
                                continue
                            except (TabGoneError, *BrowserDriverError):
                                if is_active:
                                    raise
                                continue
                            # Capture may still observe a redirect after the URL check.
                            if not _artifact_permitted(artifact, task):
                                continue
                            captured_tab_urls[target.tab_id] = artifact.url
                            # A repeated page means capture stopped progressing, not
                            # that it finished.
                            if artifact.content_hash in seen_hashes:
                                continue
                            seen_hashes.add(artifact.content_hash)
                            artifacts.append(artifact)
                            new_pages += 1
                            round_artifacts.append(artifact)
                            if is_active:
                                decision_artifact = artifact
                        # One full assessment per round; other new pages only add claims.
                        # Pages captured too late to assess still stay evidence.
                        replan_from_existing = (
                            not round_artifacts and replan_pending and bool(artifacts)
                        )
                        if (
                            (round_artifacts or replan_from_existing)
                            and effective_assessor_client is not None
                            and not in_synthesis_reserve()
                        ):
                            decision_artifact = decision_artifact or (
                                round_artifacts[-1]
                                if round_artifacts
                                else artifacts[-1]
                            )
                            replan_pending = False
                            replanned_from_evidence = replan_from_existing
                            previous_assessment = assessment
                            other_artifacts = [
                                item
                                for item in round_artifacts
                                if item is not decision_artifact
                            ]
                            if other_artifacts:
                                claims, extract_usage = await _extract_round_claims(
                                    extractor_client or effective_assessor_client,
                                    (
                                        extractor_options
                                        if extractor_client is not None
                                        else effective_assessor_options
                                    ),
                                    task,
                                    other_artifacts,
                                    artifacts,
                                    claims,
                                    gaps,
                                    publisher,
                                )
                                agent_usage = _add_usage(agent_usage, extract_usage)
                            (
                                assessment,
                                claims,
                                assessment_warnings,
                                assess_usage,
                            ) = await _assess_artifact(
                                effective_assessor_client,
                                effective_assessor_options,
                                task,
                                decision_artifact,
                                artifacts,
                                claims,
                                gaps,
                                _assessor_context(
                                    artifacts,
                                    attempted_objectives,
                                    toolset,
                                    task,
                                    remaining_duration_s(),
                                ),
                                publisher,
                                decision_only=replan_from_existing,
                            )
                            agent_usage = _add_usage(agent_usage, assess_usage)
                            warnings.extend(assessment_warnings)
                            # A replan picks the next step; it cannot change what is proven.
                            if replan_from_existing and previous_assessment is not None:
                                replanned: EvidenceAssessment = assessment.model_copy(
                                    update={
                                        "answerability": previous_assessment.answerability,
                                        "candidates": previous_assessment.candidates,
                                        "gaps": list(
                                            dict.fromkeys(
                                                previous_assessment.gaps
                                                + assessment.gaps
                                            )
                                        )[:20],
                                    }
                                )
                                assessment = replanned
                            candidate_assessments = assessment.candidates
                            gaps = assessment.gaps
                            assessed_sufficient = (
                                assessment.answerability == "sufficient"
                            )
                        if assessed_sufficient:
                            stop_reason = "sufficient"
                            break
                        if in_synthesis_reserve():
                            stop_reason = "budget_exhausted"
                            warnings.append(_DURATION_BUDGET_WARNING)
                            break
                        if new_pages == 0 and not replanned_from_evidence:
                            stop_reason = "no_progress"
                            break
                        if assessment is not None and assessment.next_action == "stop":
                            stop_reason = "no_next_action"
                            break
                        if (
                            assessment is None
                            and capture_outcome is NavigationOutcome.NO_RESULTS
                        ):
                            stop_reason = "no_next_action"
                            break
                        if (
                            index == max_iterations - 1
                            or len(artifacts) >= task.limits.max_pages
                        ):
                            if stop_reason != "blocked":
                                stop_reason = "budget_exhausted"
                            break
                        if (
                            assessment is not None
                            and assessment.next_action == "investigate"
                        ):
                            if not assessment.objective:
                                warnings.append(
                                    "Assessor requested investigation without an "
                                    "objective; stopping."
                                )
                                stop_reason = "no_next_action"
                                break
                            if toolset.remaining_task_actions == 0:
                                stop_reason = "budget_exhausted"
                                break
                            if navigator_client is None:
                                warnings.append(
                                    "Assessor proposed an investigation objective, but "
                                    "no navigator client is configured; stopping."
                                )
                                stop_reason = "no_next_action"
                                break
                            objective_key = " ".join(
                                assessment.objective.lower().split()
                            )
                            if objective_key in attempted_objective_keys:
                                warnings.append(
                                    "Assessor repeated an investigation objective; "
                                    "stopping further follow-up."
                                )
                                stop_reason = (
                                    "blocked"
                                    if objective_key in blocked_objectives
                                    else "no_next_action"
                                )
                                break
                            blocked_before = set(toolset.blocked_sources)
                            if hasattr(session, "list_tabs"):
                                await toolset.leave_blocked_tab()
                            fresh_observation = await toolset.observe()
                            (
                                investigate_outcome,
                                investigate_usage,
                            ) = await navigate_with_tools(
                                navigator_client,
                                toolset,
                                task,
                                fresh_observation,
                                profile,
                                objective=assessment.objective,
                                prior_attempts=list(attempted_objectives),
                                gaps=list(gaps),
                                reason=assessment.next_action_reason,
                                role_options=navigator_options,
                            )
                            agent_usage = _add_usage(agent_usage, investigate_usage)
                            capture_outcome = investigate_outcome
                            if multi_site:
                                try:
                                    landed = (await session.tab(toolset.tab_id)).url
                                except (TabGoneError, *BrowserDriverError):
                                    landed = ""
                                source = toolset.source_domain(landed) if landed else ""
                                if (
                                    source
                                    and normalize_domain(landed)
                                    not in SEARCH_PROVIDER_HOSTS
                                ):
                                    followups_by_source[source] = (
                                        followups_by_source.get(source, 0) + 1
                                    )
                                    if (
                                        followups_by_source[source]
                                        >= _MAX_FOLLOWUPS_PER_SOURCE
                                        and source not in toolset.capped_sources
                                    ):
                                        toolset.capped_sources.add(source)
                                        warnings.append(
                                            f"Follow-up budget for {source} used; "
                                            "moving on to other requested sites."
                                        )
                            # A run cut off by its action budget may resume the same objective.
                            if not (
                                toolset.step_limit_reached
                                or investigate_outcome
                                is NavigationOutcome.BUDGET_EXHAUSTED
                            ):
                                attempted_objective_keys.add(objective_key)
                            attempted_objectives.append(
                                f"{assessment.objective} -> {investigate_outcome.value}"
                            )
                            investigation_budget_exhausted = (
                                toolset.step_limit_reached
                                and not toolset.is_quarantined
                            )
                            if toolset.is_quarantined or (
                                investigate_outcome
                                in {
                                    NavigationOutcome.BLOCKED,
                                    NavigationOutcome.TIMEOUT,
                                }
                                and not investigation_budget_exhausted
                            ):
                                # Investigation failed, but evidence captured so
                                # far remains valid and must not be discarded.
                                stop_reason = "blocked"
                                if not toolset.is_quarantined:
                                    await _attribute_block(
                                        session,
                                        toolset,
                                        investigate_outcome,
                                        blocked_before=blocked_before,
                                    )
                                    blocked_objectives.add(objective_key)
                                    consecutive_blocked += 1
                                if (
                                    toolset.is_quarantined
                                    or consecutive_blocked
                                    >= _MAX_CONSECUTIVE_BLOCKED_INVESTIGATIONS
                                    or not toolset.has_unblocked_source()
                                ):
                                    warnings.append(
                                        f"Investigation objective reported {investigate_outcome.value}; "
                                        "continuing with evidence captured so far."
                                    )
                                    break
                                warnings.append(
                                    f"Investigation objective reported {investigate_outcome.value}; "
                                    "skipping that source and continuing with other "
                                    "permitted sources."
                                )
                                replan_pending = True
                                continue
                            consecutive_blocked = 0
                            if (
                                investigate_outcome
                                is NavigationOutcome.BUDGET_EXHAUSTED
                                and not toolset.is_quarantined
                            ):
                                investigation_budget_exhausted = True
                            if investigate_outcome is NavigationOutcome.UNKNOWN:
                                warnings.append(
                                    "Navigator did not verifiably complete the "
                                    "investigation objective; continuing with "
                                    "evidence captured so far."
                                )
                            if investigation_budget_exhausted:
                                warnings.append(
                                    "Investigation used its navigator action budget; "
                                    "trying deterministic pagination."
                                )
                            else:
                                await session.settle(toolset.tab_id)
                                continue
                        if (
                            assessment is not None
                            and assessment.next_action == "paginate"
                            and assessment.paginate_url
                        ):
                            listing_tab_id = next(
                                (
                                    tab_id
                                    for tab_id, captured_url in captured_tab_urls.items()
                                    if captured_url == assessment.paginate_url
                                ),
                                None,
                            )
                            if listing_tab_id is not None:
                                await toolset.activate_tab(listing_tab_id)
                        try:
                            advanced = await session.advance_to_next_result_page(
                                toolset.tab_id
                            )
                        except (TabGoneError, *BrowserDriverError) as error:
                            logger.debug(
                                "Browse task {} pagination failed on tab {}: {}",
                                task.task_id,
                                toolset.tab_id,
                                type(error).__name__,
                            )
                            # The next round's ensure_live_tab moves to a live tab.
                            warnings.append(
                                "Could not open the next results page "
                                f"({type(error).__name__}); continuing with "
                                "other open tabs."
                            )
                            continue
                        if not advanced:
                            stop_reason = "no_next_action"
                            break

                # Retain evidence already opened in other allowlisted tabs. A
                # blocked or exhausted active-tab loop must not discard those pages.
                captured_tab_ids = {artifact.tab_id for artifact in artifacts}
                tabs = (
                    await session.list_tabs()
                    if not toolset.is_quarantined
                    and stop_reason != "sufficient"
                    and hasattr(session, "list_tabs")
                    else []
                )
                for tab in tabs:
                    if len(artifacts) >= task.limits.max_pages:
                        break
                    if tab.tab_id in captured_tab_ids:
                        continue
                    if not is_allowed_url(
                        tab.url, task.allowed_domains
                    ) or toolset.is_blocked_url(tab.url):
                        continue
                    try:
                        await session.settle(tab.tab_id)
                        settled_url = (await session.tab(tab.tab_id)).url
                        if not is_allowed_url(settled_url, task.allowed_domains):
                            logger.debug(
                                "Browse task {} skipped background tab {}: redirected to {}",
                                task.task_id,
                                tab.tab_id,
                                settled_url,
                            )
                            continue
                        artifact = await capture_page(
                            session,
                            tab.tab_id,
                            len(artifacts) + 1,
                            task.limits.max_artifact_chars,
                        )
                    except (CaptureUnstableError, TabGoneError, *BrowserDriverError):
                        continue
                    if not _artifact_permitted(artifact, task):
                        continue
                    if artifact.content_hash in seen_hashes:
                        continue
                    seen_hashes.add(artifact.content_hash)
                    captured_tab_ids.add(tab.tab_id)
                    artifacts.append(artifact)
                    if (
                        effective_assessor_client is not None
                        and not in_synthesis_reserve()
                    ):
                        (
                            assessment,
                            claims,
                            assessment_warnings,
                            assess_usage,
                        ) = await _assess_artifact(
                            effective_assessor_client,
                            effective_assessor_options,
                            task,
                            artifact,
                            artifacts,
                            claims,
                            gaps,
                            _assessor_context(
                                artifacts,
                                attempted_objectives,
                                toolset,
                                task,
                                remaining_duration_s(),
                            ),
                            publisher,
                        )
                        agent_usage = _add_usage(agent_usage, assess_usage)
                        warnings.extend(assessment_warnings)
                        candidate_assessments = assessment.candidates
                        gaps = assessment.gaps
                        if assessment.answerability == "sufficient":
                            stop_reason = "sufficient"
                            break
                        if assessment.next_action == "stop":
                            stop_reason = "no_next_action"
                            break

                html = artifacts[0].text if artifacts else None
                captured_urls = {
                    artifact.tab_id: artifact.url for artifact in artifacts
                }
                for tab in await session.capture_open_tabs():
                    if is_allowed_url(tab.url, task.allowed_domains):
                        open_tabs_at_end.append(tab)
                        continue

                    host = urlparse(tab.url).hostname or "unknown host"
                    revisit_url = captured_urls.get(tab.tab_id)
                    if (
                        not toolset.is_quarantined
                        and revisit_url
                        and is_allowed_url(revisit_url, task.allowed_domains)
                    ):
                        try:
                            restored = await session.restore_page(
                                tab.tab_id, revisit_url
                            )
                            if is_allowed_url(restored.url, task.allowed_domains):
                                media = await session.media_state(tab.tab_id)
                                restored = await session.tab(tab.tab_id)
                                if is_allowed_url(restored.url, task.allowed_domains):
                                    open_tabs_at_end.append(
                                        restored.model_copy(
                                            update={"media_state": media}
                                        )
                                    )
                                    warnings.append(
                                        f"Restored tab {tab.tab_id} from {host} "
                                        "to its last captured page."
                                    )
                                    continue
                        except (TabGoneError, *BrowserDriverError) as error:
                            logger.debug(
                                "Could not revisit tab {}: {}",
                                tab.tab_id,
                                type(error).__name__,
                            )
                    warning = (
                        f"Excluded tab {tab.tab_id} on {host}: "
                        "outside the HTTPS task allowlist at final capture."
                    )
                    logger.warning(warning)
                    warnings.append(warning)
                if (
                    task.retain_final_page
                    and cfg.cdp_url
                    and not toolset.is_quarantined
                ):
                    for tab in open_tabs_at_end:
                        await session.retain_page(tab.tab_id)
                    retained_tabs = open_tabs_at_end
                else:
                    retained_tabs = []
                verification_provider = toolset.verification_required
                blocked_sources = list(toolset.blocked_sources.values())[:20]
                usage = {"input": 0, "output": 0, "total": 0}
    except asyncio.CancelledError:
        logger.debug("Browse task {} cancelled", task.task_id)
        task.status = BrowseTerminalState.CANCELLED
        await publisher.emit(BrowserActionTrace(event="terminal", task_id=task.task_id))
        raise

    normalized_usage = BrowseUsage.model_validate(usage or {})
    if (
        navigation_outcome
        in {
            NavigationOutcome.BLOCKED,
            NavigationOutcome.TIMEOUT,
        }
        and not artifacts
    ):
        logger.debug(
            "Browse task {} stopped before collection: navigation reported {}",
            task.task_id,
            navigation_outcome.value,
        )
        task.status = (
            BrowseTerminalState.BLOCKED
            if navigation_outcome is NavigationOutcome.BLOCKED
            else BrowseTerminalState.FAILED
        )
        warnings.append(
            f"Navigation reported {navigation_outcome.value}; no results were "
            "collected and no completeness conclusion is supported."
        )
        early_stop = "blocked"
        if verification_provider is not None:
            early_stop = "verification_required"
            warnings.append(
                f"The site required {verification_provider} human verification that "
                "was not completed; the requested lookup was not verified."
            )
        blocked_usage = _add_usage(normalized_usage, agent_usage)
        plan_outcome = PlanOutcomeRecord(
            task_id=task.task_id,
            intent=task.strategy.intent or task.subject,
            assumptions=task.strategy.assumptions,
            navigation_guidance=task.strategy.navigation_guidance,
            coverage_requested=task.constraints.coverage,
            stop_reason=early_stop,
            answerability="insufficient",
            unresolved_gaps=[f"Navigation reported {navigation_outcome.value}"],
            validated_claims_count=0,
            pages_captured=0,
        )
        await publisher.emit(
            BrowserActionTrace(
                event="terminal",
                task_id=task.task_id,
                metadata={"plan_outcome": plan_outcome.model_dump(mode="json")},
            )
        )
        return BrowseResult(
            task_results=[
                BrowseTaskResult(
                    task=task,
                    status=task.status,
                    navigation_outcome=navigation_outcome,
                    site_profile_id=profile.profile_id if profile else None,
                    coverage=CoverageReport(
                        stop_reason=early_stop, blocked_sources=blocked_sources
                    ),
                    trace=publisher.events,
                    usage=blocked_usage,
                    plan_outcome=plan_outcome,
                )
            ],
            warnings=warnings,
            usage=blocked_usage,
        )
    if html is None:
        logger.debug(
            "Browse task {} failed: page capture returned no HTML", task.task_id
        )
        task.status = BrowseTerminalState.FAILED
        plan_outcome = PlanOutcomeRecord(
            task_id=task.task_id,
            intent=task.strategy.intent or task.subject,
            assumptions=task.strategy.assumptions,
            navigation_guidance=task.strategy.navigation_guidance,
            coverage_requested=task.constraints.coverage,
            stop_reason="blocked",
            answerability="insufficient",
            unresolved_gaps=["Page capture failed to return HTML"],
            validated_claims_count=0,
            pages_captured=0,
        )
        result = BrowseTaskResult(
            task=task,
            status=task.status,
            usage=normalized_usage,
            plan_outcome=plan_outcome,
        )
        await publisher.emit(
            BrowserActionTrace(
                event="terminal",
                task_id=task.task_id,
                metadata={"plan_outcome": plan_outcome.model_dump(mode="json")},
            )
        )
        return BrowseResult(
            task_results=[result],
            warnings=["Page capture failed."],
            usage=normalized_usage,
        )
    if not artifacts:
        text = html[: task.limits.max_artifact_chars]
        artifacts = [
            PageArtifact(
                artifact_id="artifact-1",
                url=url,
                tab_id=retained_tabs[0].tab_id if retained_tabs else "ephemeral-1",
                content_hash=hashlib.sha256(html.encode("utf-8")).hexdigest(),
                text=text,
                truncated=len(text) < len(html),
            )
        ]
    logger.debug(
        "Browse task {} captured {} artifact(s); latest chars={} truncated={}",
        task.task_id,
        len(artifacts),
        len(artifacts[-1].text),
        artifacts[-1].truncated,
    )
    answer = ""
    if html_fetcher is not None and extractor_client is not None:
        claims, extractor_usage = await extract_claims(
            extractor_client, artifacts, task, role_options=extractor_options
        )
        agent_usage = _add_usage(agent_usage, extractor_usage)
        claims = validated_claims(claims, artifacts)
        logger.debug(
            "Browse task {} validated {} evidence claims", task.task_id, len(claims)
        )
    if verification_provider is not None:
        if stop_reason != "sufficient":
            stop_reason = "verification_required"
        warnings.append(
            f"The site required {verification_provider} human verification that was "
            "not completed; the requested lookup was not verified."
        )
    for source in blocked_sources:
        cause = (
            f"{source.provider} human verification was not completed"
            if source.provider
            else f"navigation reported {source.reason}"
        )
        warnings.append(f"Source {source.domain} was not covered: {cause}.")
    # A blocked source leaves the task incomplete unless the evidence suffices.
    if blocked_sources and stop_reason != "sufficient":
        stop_reason = (
            "verification_required"
            if any(source.provider for source in blocked_sources)
            else "blocked"
        )
    # Completeness must follow the executor's stop reason, never model narration.
    capture_complete = stop_reason == "sufficient" and not any(
        artifact.truncated for artifact in artifacts
    )
    coverage = CoverageReport(
        pages_captured=len(artifacts),
        stop_reason=stop_reason,
        answerability=assessment.answerability if assessment else "insufficient",
        gaps=gaps,
        artifacts_truncated=any(item.truncated for item in artifacts),
        validated_claims=len(claims),
        constraint_checks=verify_constraints(task.constraints.filters, claims),
        blocked_sources=blocked_sources,
    )
    for check in coverage.constraint_checks:
        if not check.value_present:
            warnings.append(
                f"Constraint {check.field}={check.value!r} is not shown by any "
                "captured evidence quote."
            )
    logger.debug(
        "Browse task {} coverage {}", task.task_id, coverage.model_dump(mode="json")
    )
    if synthesizer_client is not None:
        (
            answer,
            cited_claim_ids,
            proposed_assessments,
            synthesizer_usage,
        ) = await synthesize_answer(
            synthesizer_client,
            claims,
            capture_complete,
            task,
            coverage,
            candidate_assessments=candidate_assessments,
            role_options=synthesizer_options,
        )
        agent_usage = _add_usage(agent_usage, synthesizer_usage)
        valid_claim_ids = {claim.claim_id for claim in claims}
        if not set(cited_claim_ids).issubset(valid_claim_ids):
            raise ValueError("synthesizer cited an unknown evidence claim")
        if answer and not cited_claim_ids:
            warnings.append("Answer is not supported by validated evidence claims.")
        accepted_assessments, rejected_assessments = _validate_synthesis_assessments(
            proposed_assessments, claims
        )
        for item in rejected_assessments:
            warnings.append(f"Dropped unsupported assessment: {item.statement[:160]}")
        valid_claim_ids = {claim.claim_id for claim in claims}
        await publisher.emit(
            BrowserActionTrace(
                event="decision",
                task_id=task.task_id,
                metadata={
                    "role": "synthesizer",
                    "question": "Which conclusions are directly stated facts and which are evidence-based assessments?",
                    "state_ref": {"claim_ids": sorted(valid_claim_ids)},
                    "options": {"claim_ids": sorted(valid_claim_ids)},
                    "selected": {
                        "claim_ids": cited_claim_ids,
                        "assessments": [
                            item.model_dump(mode="json")
                            for item in accepted_assessments
                        ],
                    },
                },
            )
        )
        answer = _render_assessments(answer, accepted_assessments, claims)
    if capture_complete:
        task.status = BrowseTerminalState.COMPLETED
    else:
        task.status = (
            BrowseTerminalState.BLOCKED
            if not claims and navigation_outcome is NavigationOutcome.BLOCKED
            else BrowseTerminalState.LIMIT_REACHED
        )
        warnings.append(
            f"Capture stopped ({stop_reason}); results are not exhaustive and no "
            "absence or completeness conclusion is supported."
        )
    normalized_usage = _add_usage(normalized_usage, agent_usage)
    logger.debug(
        "Browse task {} completed with status {} outcome {} and usage {}",
        task.task_id,
        task.status.value,
        navigation_outcome.value,
        normalized_usage.model_dump(),
    )
    plan_outcome = PlanOutcomeRecord(
        task_id=task.task_id,
        intent=task.strategy.intent or task.subject,
        assumptions=task.strategy.assumptions,
        navigation_guidance=task.strategy.navigation_guidance,
        coverage_requested=task.constraints.coverage,
        stop_reason=stop_reason,
        answerability=coverage.answerability,
        unresolved_gaps=coverage.gaps,
        validated_claims_count=len(claims),
        pages_captured=len(artifacts),
    )
    result = BrowseTaskResult(
        task=task,
        status=task.status,
        navigation_outcome=navigation_outcome,
        site_profile_id=profile.profile_id if profile else None,
        coverage=coverage,
        artifacts=artifacts,
        claims=claims,
        candidate_assessments=candidate_assessments,
        assessments=accepted_assessments,
        trace=publisher.events,
        retained_tabs=retained_tabs,
        open_tabs_at_end=open_tabs_at_end,
        usage=normalized_usage,
        plan_outcome=plan_outcome,
    )
    await publisher.emit(BrowserActionTrace(event="artifact", task_id=task.task_id))
    await publisher.emit(
        BrowserActionTrace(
            event="terminal",
            task_id=task.task_id,
            metadata={"plan_outcome": plan_outcome.model_dump(mode="json")},
        )
    )
    result.trace = publisher.events
    return BrowseResult(
        answer=answer,
        task_results=[result],
        warnings=warnings,
        usage=normalized_usage,
    )
