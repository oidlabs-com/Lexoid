"""Tests for site profiles, navigator outcome gating, and orchestrator branching."""

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from lexoid.core.browse import agents as browse_agents
from lexoid.core.browse.profiles import SiteProfile, find_profile
from lexoid.core.browse.schemas import (
    BrowseErrorCode,
    BrowseLimits,
    BrowserAction,
    BrowserActionResult,
    BrowserActionTrace,
    BrowserSnapshot,
    BrowseTask,
    BrowseTerminalState,
    BrowseUsage,
    ElementRef,
    NavigationOutcome,
    OpenTab,
)
from lexoid.core.browse.tools import BrowserToolset


class _FinalTabsMixin:
    async def capture_open_tabs(self) -> list[OpenTab]:
        return []

    async def skip_ad(self, tab_id: str) -> bool:
        return False


def test_site_profile_matches_host_and_task_type():
    profile = SiteProfile(
        profile_id="example-search",
        hosts=["example.test"],
        task_types=["search"],
        guidance=["Prefer a field-scoped search builder when one exists."],
    )

    matched = find_profile("https://records.example.test/search", "search", [profile])

    assert matched is profile
    assert matched is not None
    assert matched.supports_export is False
    assert find_profile("https://other.test/search", "search", [profile]) is None
    assert find_profile("https://example.test/x", "capture", [profile]) is None


def test_no_site_is_special_cased_by_default():
    assert find_profile("https://tmsearch.uspto.gov/", "search") is None
    assert find_profile("https://example.test/search", "search") is None


class _OutcomeSession(_FinalTabsMixin):
    """Session fake exposing only the text used to verify a reported outcome."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def text_content(self, tab_id: str) -> str:
        return self.text

    async def list_tabs(self) -> list[OpenTab]:
        from lexoid.core.browse.schemas import OpenTab

        return [OpenTab(tab_id="tab-1", target_id="t1", url="https://example.test/")]

    async def tab(self, tab_id: str) -> OpenTab:
        from lexoid.core.browse.schemas import OpenTab

        return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")


def _toolset(page_text: str) -> BrowserToolset:
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )

    async def emit(_trace) -> None:
        return None

    return BrowserToolset(cast(Any, _OutcomeSession(page_text)), task, "tab-1", emit)


def test_browse_limits_default_to_task_and_run_budgets():
    limits = BrowseLimits()

    assert limits.max_steps == 50
    assert limits.max_steps_per_run == 20
    assert limits.max_duration_s == 600.0
    assert limits.verification_timeout_ms == 120_000


@pytest.mark.parametrize("timeout_ms", [999, 300_001])
def test_browse_verification_timeout_is_bounded(timeout_ms):
    with pytest.raises(ValueError):
        BrowseLimits(verification_timeout_ms=timeout_ms)


@pytest.mark.asyncio
async def test_reported_outcome_requires_visible_evidence():
    toolset = _toolset("Showing 1 - 10 of 42 results")

    rejected = json.loads(await toolset.report_outcome("results_ready", "Showing 900 results"))

    assert rejected["success"] is False
    assert toolset.outcome is NavigationOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_reported_outcome_accepts_quoted_page_text():
    toolset = _toolset("Showing 1 - 10 of 42 results")

    accepted = json.loads(await toolset.report_outcome("results_ready", "1 - 10 of 42 results"))

    assert accepted["success"] is True
    assert toolset.outcome is NavigationOutcome.RESULTS_READY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_text", "source_blocked"),
    [
        ("Access Denied. Reference #18.4f2", True),
        ("Contact seller about this 2024 Volkswagen Tiguan", False),
    ],
)
async def test_reported_block_records_source_only_on_denial_page(page_text, source_blocked):
    toolset = _toolset(page_text)

    reported = json.loads(await toolset.report_outcome("blocked", "Contact form button is unlabeled"))

    assert reported["success"] is True
    assert toolset.outcome is NavigationOutcome.BLOCKED
    assert ("example.test" in toolset.blocked_sources) is source_blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "tab_url", "href", "capped", "refused"),
    [
        ("refresh", "https://blocked.test/", None, False, True),
        ("click", "https://blocked.test/", None, False, True),
        ("click", "https://example.test/", "https://blocked.test/item", False, True),
        ("click", "https://example.test/", "https://capped.test/item", True, True),
        ("click", "https://blocked.test/", "https://example.test/next", False, False),
        ("refresh", "https://example.test/", None, False, False),
    ],
)
async def test_actions_do_not_revisit_blocked_or_capped_sources(kind, tab_url, href, capped, refused):
    executed: list[str] = []
    snapshot = BrowserSnapshot(
        snapshot_id="snapshot-1",
        tab_id="tab-1",
        page_revision=0,
        url=tab_url,
        viewport_width=1280,
        viewport_height=720,
        scroll_x=0,
        scroll_y=0,
        elements=[
            ElementRef(
                ref="e1",
                snapshot_id="snapshot-1",
                tab_id="tab-1",
                frame_id="main",
                node_id="0:1",
                role="link",
                name="Item",
                href=href,
            )
        ],
        content_hash="snapshot-hash",
    )

    class _Session(_OutcomeSession):
        async def tab(self, tab_id: str) -> OpenTab:
            return OpenTab(tab_id=tab_id, target_id="t1", url=tab_url)

        async def execute(self, action: BrowserAction) -> BrowserActionResult:
            executed.append(action.kind)
            return BrowserActionResult(success=True, outcome="ok", after_url=tab_url)

        async def snapshot(self, _tab_id: str) -> BrowserSnapshot:
            return snapshot

        async def verification_challenge(self, _tab_id: str) -> str | None:
            return None

    async def emit(_trace) -> None:
        return None

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test", "blocked.test", "capped.test"],
    )
    toolset = BrowserToolset(cast(Any, _Session("page")), task, "tab-1", emit)
    toolset._snapshot = snapshot
    toolset.record_blocked("https://blocked.test/", "blocked")
    if capped:
        toolset.capped_sources.add("capped.test")

    raw = await (toolset.refresh() if kind == "refresh" else toolset.click("e1"))

    assert (executed == []) is refused
    assert toolset.action_count == (0 if refused else 1)
    if refused:
        assert json.loads(raw)["error_code"] == BrowseErrorCode.SOURCE_BLOCKED.value


@pytest.mark.asyncio
async def test_reported_budget_exhaustion_is_a_distinct_outcome():
    toolset = _toolset("Showing 1 - 10 of 42 results")

    accepted = json.loads(await toolset.report_outcome("budget_exhausted", "No further action budget"))

    assert accepted["success"] is True
    assert toolset.outcome is NavigationOutcome.BUDGET_EXHAUSTED


def test_format_action_call_includes_role_name_context_and_ref():
    from lexoid.core.browse.tools import _format_action_call

    snapshot = BrowserSnapshot(
        snapshot_id="s1",
        tab_id="tab-1",
        page_revision=0,
        url="https://example.test/",
        viewport_width=1280,
        viewport_height=720,
        scroll_x=0,
        scroll_y=0,
        elements=[
            ElementRef(
                ref="e18393",
                snapshot_id="s1",
                tab_id="tab-1",
                frame_id="f1",
                node_id="1",
                role="button",
                name="Search",
            ),
            ElementRef(
                ref="e18252",
                snapshot_id="s1",
                tab_id="tab-1",
                frame_id="f1",
                node_id="2",
                role="textbox",
                name="Min SF",
                field_context="Space Size",
                in_modal=True,
            ),
        ],
        content_hash="h1",
    )

    click_call = _format_action_call(BrowserAction(kind="click", ref="e18393"), snapshot)
    assert click_call == 'click button "Search" (ref=e18393)'

    type_call = _format_action_call(BrowserAction(kind="type", ref="e18252", text="5000"), snapshot)
    assert type_call == 'type "5000" into textbox "Min SF" in "Space Size" (in dialog) (ref=e18252)'


@pytest.mark.asyncio
async def test_action_execution_logs_step_info_and_success(monkeypatch):
    from lexoid.core.browse import tools as tools_mod
    from lexoid.core.browse.tools import BrowserToolset

    logged_info: list[str] = []

    class _LoggerSpy:
        def info(self, msg: str, *args: Any) -> None:
            logged_info.append(msg.format(*args) if args else msg)

        def warning(self, *args, **kwargs) -> None:
            pass

        def debug(self, *args, **kwargs) -> None:
            pass

    monkeypatch.setattr(tools_mod, "logger", _LoggerSpy())

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )

    class _MockSession(_FinalTabsMixin):
        async def snapshot(self, tab_id: str):
            return BrowserSnapshot(
                snapshot_id="s1",
                tab_id=tab_id,
                page_revision=0,
                url="https://example.test/",
                viewport_width=1280,
                viewport_height=720,
                scroll_x=0,
                scroll_y=0,
                elements=[
                    ElementRef(
                        ref="e1",
                        snapshot_id="s1",
                        tab_id=tab_id,
                        frame_id="f1",
                        node_id="1",
                        role="button",
                        name="Search",
                    )
                ],
                content_hash="h1",
            )

        async def execute(self, action):
            return BrowserActionResult(
                success=True,
                outcome="ok",
                after_url="https://example.test/results",
            )

        async def tab(self, tab_id: str):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/results")

    emitted: list[BrowserActionTrace] = []

    async def emit(trace: BrowserActionTrace) -> None:
        emitted.append(trace)

    toolset = BrowserToolset(cast(Any, _MockSession()), task, "tab-1", emit)
    await toolset.click("e1")

    assert any("+-- Step 1 [run 1/20, task 1/50]" in line for line in logged_info)
    assert any('|   > click button "Search" (ref=e1)' in line for line in logged_info)
    assert any("|   [OK] Success (URL: https://example.test/results)" in line for line in logged_info)
    action_trace = next(t for t in emitted if t.event == "action")
    assert action_trace.metadata.get("description") == 'click button "Search" (ref=e1)'


@pytest.mark.asyncio
async def test_navigator_run_does_not_reuse_prior_outcome(monkeypatch):
    agent_runs = 0

    class _Agent:
        def __init__(self, *args, **kwargs):
            self.tools = kwargs["tools"]

        async def run(self, _prompt):
            nonlocal agent_runs
            agent_runs += 1
            if agent_runs == 1:
                report_outcome = next(tool for tool in self.tools if tool.__name__ == "report_outcome")
                await report_outcome("results_ready", "Showing 1 - 10 of 42 results")
            return SimpleNamespace(text="navigator finished")

    monkeypatch.setattr(browse_agents, "Agent", _Agent)
    monkeypatch.setattr(browse_agents, "browse_usage_from_response", lambda _response: BrowseUsage())

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        limits=BrowseLimits(max_steps=5),
    )

    async def emit(_trace):
        return None

    toolset = BrowserToolset(
        cast(Any, _OutcomeSession("Showing 1 - 10 of 42 results")),
        task,
        "tab-1",
        emit,
    )
    toolset.action_count = 2
    toolset.successful_action_count = 1

    first_outcome, _ = await browse_agents.navigate_with_tools(object(), toolset, task, "{}")
    assert first_outcome is NavigationOutcome.RESULTS_READY
    assert toolset.outcome_evidence == "Showing 1 - 10 of 42 results"

    toolset.last_error_code = BrowseErrorCode.POLICY_DENIED
    second_outcome, _ = await browse_agents.navigate_with_tools(
        object(), toolset, task, "{}", objective="inspect another result"
    )

    assert second_outcome is NavigationOutcome.UNKNOWN
    assert toolset.outcome is NavigationOutcome.UNKNOWN
    assert toolset.outcome_evidence == ""
    assert toolset.last_error_code is None
    assert toolset.action_count == 2
    assert toolset.successful_action_count == 1
    assert toolset.run_action_count == 0


@pytest.mark.asyncio
async def test_objective_run_sees_open_tabs_and_task_end_state(monkeypatch):
    prompts: list[str] = []

    class _Agent:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, prompt):
            prompts.append(prompt)
            return SimpleNamespace(text="")

    monkeypatch.setattr(browse_agents, "Agent", _Agent)
    monkeypatch.setattr(browse_agents, "browse_usage_from_response", lambda _response: BrowseUsage())
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        completion_criteria=["All pages remain open in separate tabs."],
        limits=BrowseLimits(max_steps=5),
    )
    task.strategy.assumptions = ["Use sample travel dates 2030-06-10 to 2030-06-11."]

    async def emit(_trace):
        return None

    toolset = BrowserToolset(cast(Any, _OutcomeSession("text")), task, "tab-1", emit)
    await browse_agents.navigate_with_tools(object(), toolset, task, "{}", objective="inspect a product page")

    payload = json.loads(prompts[0])
    assert payload["completion_criteria"] == ["inspect a product page"]
    assert payload["task_completion_criteria"] == ["All pages remain open in separate tabs."]
    assert [tab["tab_id"] for tab in payload["open_tabs"]] == ["tab-1"]
    assert payload["planner_assumptions"] == task.strategy.assumptions


@pytest.mark.asyncio
async def test_begin_run_preserves_quarantine_state():
    toolset = _toolset("some text")
    toolset._quarantined = True
    toolset.outcome = NavigationOutcome.BLOCKED
    toolset.outcome_evidence = "tab unavailable"
    toolset.last_error_code = BrowseErrorCode.TAB_GONE
    toolset.run_action_count = 3
    toolset.step_limit_reached = True

    toolset.begin_run()

    assert toolset.outcome is NavigationOutcome.BLOCKED
    assert toolset.outcome_evidence == "tab unavailable"
    assert toolset.last_error_code is BrowseErrorCode.TAB_GONE
    assert toolset.run_action_count == 3
    assert toolset.step_limit_reached is True


@pytest.mark.asyncio
async def test_browser_action_budget_resets_per_run_but_caps_the_whole_task():
    class _BudgetSession(_FinalTabsMixin):
        async def snapshot(self, tab_id: str):
            from lexoid.core.browse.schemas import BrowserSnapshot

            return BrowserSnapshot(
                snapshot_id=f"snapshot-{toolset.action_count}",
                tab_id=tab_id,
                page_revision=0,
                url="https://example.test/",
                viewport_width=1280,
                viewport_height=720,
                scroll_x=0,
                scroll_y=0,
                content_hash=f"hash-{toolset.action_count}",
            )

        async def execute(self, action):
            return BrowserActionResult(success=True, outcome="ok")

        async def tab(self, tab_id: str):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        limits=BrowseLimits(max_steps=3, max_steps_per_run=2),
    )

    async def emit(_trace):
        return None

    toolset = BrowserToolset(cast(Any, _BudgetSession()), task, "tab-1", emit)

    assert json.loads(await toolset.scroll())["result"]["success"] is True
    assert json.loads(await toolset.scroll())["result"]["success"] is True
    run_limit = json.loads(await toolset.scroll())
    assert run_limit["success"] is False
    assert toolset.action_count == 2
    assert toolset.run_action_count == 2
    assert toolset.step_limit_reached is True

    toolset.begin_run()
    assert toolset.remaining_actions == 1
    assert json.loads(await toolset.scroll())["result"]["success"] is True
    task_limit = json.loads(await toolset.scroll())
    assert task_limit["success"] is False
    assert toolset.action_count == 3
    assert toolset.run_action_count == 1
    assert toolset.step_limit_reached is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaustion_phase", ["initial", "investigation"])
async def test_budget_exhaustion_still_paginates(monkeypatch, exhaustion_phase):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment, PageArtifact

    class _PaginatingSession(_FinalTabsMixin):
        def __init__(self):
            self.advance_count = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            self.advance_count += 1
            return self.advance_count == 1

    session = _PaginatingSession()
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: session)

    async def fake_observe(self):
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", fake_observe)

    navigator_runs = 0

    async def exhausted_navigator(_client, toolset, *_args, **_kwargs):
        nonlocal navigator_runs
        navigator_runs += 1
        if exhaustion_phase == "initial":
            toolset.step_limit_reached = True
            return NavigationOutcome.BLOCKED, BrowseUsage()
        if navigator_runs == 1:
            toolset.successful_action_count = 1
            return NavigationOutcome.RESULTS_READY, BrowseUsage()
        return NavigationOutcome.BUDGET_EXHAUSTED, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", exhausted_navigator)

    async def capture(_session, _tab_id, index, _max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url="https://example.test/",
            tab_id="tab-1",
            content_hash=f"hash-{index}",
            text=f"Page {index} results",
        )

    monkeypatch.setattr(orchestrator, "capture_page", capture)

    first_assessment = (
        EvidenceAssessment(
            answerability="partial",
            next_action="investigate",
            objective="verify a requested result field",
        )
        if exhaustion_phase == "investigation"
        else EvidenceAssessment(answerability="partial", next_action="paginate")
    )
    assessments = iter([
        first_assessment,
        EvidenceAssessment(answerability="sufficient", next_action="stop"),
    ])

    async def assess(*_args, **_kwargs):
        return next(assessments), [], BrowseUsage()

    monkeypatch.setattr(orchestrator, "assess_page", assess)

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        limits=BrowseLimits(max_steps=3, max_steps_per_run=2, max_pages=2),
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, navigator_client=object(), assessor_client=object())

    task_result = result.task_results[0]
    assert task_result.status is BrowseTerminalState.COMPLETED
    assert task_result.coverage.pages_captured == 2
    assert session.advance_count == 1
    assert navigator_runs == (2 if exhaustion_phase == "investigation" else 1)


@pytest.mark.asyncio
async def test_tab_lost_while_paging_continues_on_another_tab(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment, PageArtifact
    from lexoid.core.browse.session import TabGoneError

    closed: set[str] = set()
    advance_calls = 0

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-1")

        async def tab(self, tab_id):
            if tab_id in closed:
                raise TabGoneError(tab_id)
            return OpenTab(tab_id=tab_id, target_id=tab_id, url="https://example.test/")

        async def list_tabs(self):
            # The second tab only exists once the first has crashed.
            return [await self.tab("tab-2")] if closed else [await self.tab("tab-1")]

        async def close_tab(self, tab_id):
            return None

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            nonlocal advance_calls
            advance_calls += 1
            closed.add("tab-1")
            raise TabGoneError(tab_id)

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def observe(self):
        return "{}"

    async def navigate(_client, toolset, *_args, **_kwargs):
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    async def capture(_session, tab_id, index, _max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url="https://example.test/",
            tab_id=tab_id,
            content_hash=f"hash-{index}",
            text=f"Page {index}",
        )

    assessments = iter([
        EvidenceAssessment(answerability="partial", next_action="paginate"),
        EvidenceAssessment(answerability="sufficient", next_action="stop"),
    ])

    async def assess(*_args, **_kwargs):
        return next(assessments), [], BrowseUsage()

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)
    monkeypatch.setattr(orchestrator, "capture_page", capture)
    monkeypatch.setattr(orchestrator, "assess_page", assess)

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, navigator_client=object(), assessor_client=object())

    task_result = result.task_results[0]
    assert advance_calls == 1
    assert [artifact.tab_id for artifact in task_result.artifacts] == [
        "tab-1",
        "tab-2",
    ]
    assert task_result.coverage.stop_reason == "sufficient"
    assert any("next results page (TabGoneError)" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_type_action_value_is_redacted_from_trace_and_tool_result():
    class _TypingSession(_OutcomeSession):
        def __init__(self) -> None:
            super().__init__("some text")
            self.executed_values: list[str | None] = []
            self.snapshot_value: BrowserSnapshot | None = None

        async def execute(self, action: BrowserAction) -> BrowserActionResult:
            self.executed_values.append(action.text)
            return BrowserActionResult(success=True, outcome="action executed")

        async def snapshot(self, _tab_id: str) -> BrowserSnapshot:
            assert self.snapshot_value is not None
            return self.snapshot_value

    traces: list[BrowserActionTrace] = []
    session = _TypingSession()

    async def emit(trace: BrowserActionTrace) -> None:
        traces.append(trace)

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )
    toolset = BrowserToolset(cast(Any, session), task, "tab-1", emit)
    snapshot = BrowserSnapshot(
        snapshot_id="snapshot-1",
        tab_id="tab-1",
        page_revision=0,
        url="https://example.test/",
        viewport_width=1280,
        viewport_height=720,
        scroll_x=0,
        scroll_y=0,
        elements=[
            ElementRef(
                ref="e0",
                snapshot_id="snapshot-1",
                tab_id="tab-1",
                frame_id="main",
                node_id="0:0",
                role="textbox",
                name="Password",
                input_type="password",
            )
        ],
        content_hash="snapshot-hash",
    )
    toolset._snapshot = snapshot
    session.snapshot_value = snapshot

    tool_result = await toolset._run(BrowserAction(kind="type", ref="e0", text="secret-value"))

    action_trace = next(trace for trace in traces if trace.event == "action")
    assert session.executed_values == ["secret-value"]
    assert action_trace.action is not None
    assert action_trace.action.text == "[redacted]"
    assert "secret-value" not in action_trace.model_dump_json()
    assert json.loads(tool_result)["action"]["text"] == "[redacted]"
    assert "secret-value" not in tool_result


@pytest.mark.asyncio
async def test_read_text_returns_bounded_rendered_text():
    emitted = []

    async def emit(trace):
        emitted.append(trace)

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )
    long_text = "Case #101: Pending approval.\n" * 200
    toolset = BrowserToolset(cast(Any, _OutcomeSession(long_text)), task, "tab-1", emit)

    raw = await toolset.read_text(max_chars=500)
    data = json.loads(raw)

    assert len(data["text"]) == 500
    assert data["total_chars"] == len(long_text)
    assert data["truncated"] is True
    assert toolset.action_count == 0
    assert toolset.successful_action_count == 0
    assert emitted[-1].event == "observation"
    assert emitted[-1].metadata["action"] == "read_text"


@pytest.mark.asyncio
async def test_read_text_available_in_toolset_functions():
    toolset = _toolset("some text")
    tool_names = [func.__name__ for func in toolset.functions()]
    assert "read_text" in tool_names
    assert "observe" in tool_names
    assert "list_tabs" in tool_names
    assert "switch_tab" in tool_names


@pytest.mark.asyncio
async def test_scroll_tool_supports_optional_ref():
    emitted = []

    async def emit(trace):
        emitted.append(trace)

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )

    class _ScrollSession(_FinalTabsMixin):
        async def snapshot(self, tab_id: str):
            from lexoid.core.browse.schemas import BrowserSnapshot

            return BrowserSnapshot(
                snapshot_id="s1",
                tab_id=tab_id,
                page_revision=0,
                url="https://example.test/",
                viewport_width=1280,
                viewport_height=720,
                scroll_x=0,
                scroll_y=0,
                content_hash="h1",
            )

        async def execute(self, action):
            from lexoid.core.browse.schemas import BrowserActionResult

            return BrowserActionResult(success=True, outcome="ok")

        async def tab(self, tab_id: str):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

    toolset = BrowserToolset(cast(Any, _ScrollSession()), task, "tab-1", emit)
    await toolset.scroll(direction="down", ref="e1")
    assert toolset.action_count == 1
    assert toolset.successful_action_count == 1
    action_trace = [e for e in emitted if e.event == "action"][-1]
    decision_trace = [e for e in emitted if e.event == "decision"][-1]
    assert decision_trace.metadata["role"] == "navigator"
    assert decision_trace.metadata["state_ref"]["snapshot_id"] == "s1"
    assert decision_trace.metadata["options"]["operations"]
    assert decision_trace.metadata["options"]["element_count"] == 0
    assert decision_trace.metadata["options"]["selected_ref"] == "e1"
    assert "elements" not in decision_trace.metadata["options"]
    assert decision_trace.metadata["selected"] == {"kind": "scroll", "ref": "e1"}
    assert action_trace.action is not None
    assert action_trace.action.kind == "scroll"
    assert action_trace.action.ref == "e1"
    assert action_trace.action.text == "down"


@pytest.mark.asyncio
async def test_action_is_denied_when_destination_cannot_be_verified():
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
    )

    class _UninspectableSession(_FinalTabsMixin):
        async def snapshot(self, tab_id: str):
            from lexoid.core.browse.schemas import BrowserSnapshot

            return BrowserSnapshot(
                snapshot_id="s1",
                tab_id=tab_id,
                page_revision=0,
                url="https://example.test/",
                viewport_width=1280,
                viewport_height=720,
                scroll_x=0,
                scroll_y=0,
                content_hash="h1",
            )

        async def execute(self, action):
            from lexoid.core.browse.schemas import BrowserActionResult

            return BrowserActionResult(success=True, outcome="ok")

        async def tab(self, tab_id: str):
            raise RuntimeError("tab metadata unavailable")

    async def emit(_trace):
        return None

    toolset = BrowserToolset(cast(Any, _UninspectableSession()), task, "tab-1", emit)

    result = json.loads(await toolset.scroll(direction="down"))

    assert result["result"]["success"] is False
    assert result["result"]["error_code"] == "policy_denied"
    assert toolset.successful_action_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_result", "challenges", "expected_status"),
    [
        (None, ["hcaptcha"], "required"),
        (True, ["hcaptcha", None], "completed_by_user"),
        (True, ["hcaptcha"], "required"),
        # The challenge disappears briefly, then returns after the page reloads.
        (True, ["hcaptcha", None, "hcaptcha"], "required"),
        (False, ["hcaptcha", None], "required"),
        ("timeout", ["hcaptcha"], "required"),
    ],
)
async def test_action_hands_blocking_verification_to_person_or_blocks(
    monkeypatch, handler_result, challenges, expected_status
):
    from lexoid.core.browse import tools as browse_tools
    from lexoid.core.browse.schemas import VerificationRequest

    monkeypatch.setattr(browse_tools, "_VERIFICATION_SETTLE_S", 0)
    monkeypatch.setattr(browse_tools, "_VERIFICATION_POLL_S", 0)
    monkeypatch.setattr(browse_tools, "_VERIFICATION_CLEAR_STABLE_S", 0.01)
    monkeypatch.setattr(browse_tools, "_VERIFICATION_CLEAR_MAX_S", 0.2)
    snapshot = BrowserSnapshot(
        snapshot_id="snapshot-1",
        tab_id="tab-1",
        page_revision=0,
        url="https://example.test/",
        viewport_width=1280,
        viewport_height=720,
        scroll_x=0,
        scroll_y=0,
        elements=[
            ElementRef(
                ref="e1",
                snapshot_id="snapshot-1",
                tab_id="tab-1",
                frame_id="main",
                node_id="0:1",
                role="button",
                name="Submit",
            )
        ],
        content_hash="snapshot-hash",
    )

    class _VerificationSession(_OutcomeSession):
        def __init__(self) -> None:
            super().__init__("Case details")
            self.challenges = list(challenges)

        async def execute(self, action: BrowserAction) -> BrowserActionResult:
            return BrowserActionResult(success=True, outcome="clicked")

        async def snapshot(self, _tab_id: str) -> BrowserSnapshot:
            return snapshot

        async def verification_challenge(self, _tab_id: str) -> str | None:
            return self.challenges.pop(0) if len(self.challenges) > 1 else self.challenges[0]

    requests: list[VerificationRequest] = []

    async def handler(request: VerificationRequest) -> bool:
        requests.append(request)
        if handler_result == "timeout":
            import asyncio

            await asyncio.Event().wait()
        return bool(handler_result)

    async def emit(_trace) -> None:
        return None

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        limits=(BrowseLimits(verification_timeout_ms=1_000) if handler_result == "timeout" else BrowseLimits()),
    )
    toolset = BrowserToolset(
        cast(Any, _VerificationSession()),
        task,
        "tab-1",
        emit,
        verification_handler=handler if handler_result is not None else None,
    )
    toolset._snapshot = snapshot

    payload = json.loads(await toolset.click("e1"))

    assert payload["verification"]["status"] == expected_status
    assert payload["verification"]["provider"] == "hcaptcha"
    assert len(requests) == (0 if handler_result is None else 1)
    if expected_status == "completed_by_user":
        assert "observation" in payload
        assert toolset.verification_required is None
        assert toolset.blocked_sources == {}
        assert toolset.outcome is NavigationOutcome.UNKNOWN
    else:
        assert "observation" not in payload
        assert toolset.verification_required == "hcaptcha"
        assert toolset.blocked_sources["example.test"].provider == "hcaptcha"
        assert toolset.outcome is NavigationOutcome.BLOCKED
        assert toolset.last_error_code is BrowseErrorCode.VERIFICATION_REQUIRED
        if handler_result == "timeout":
            assert "timed out after 1000 ms" in payload["verification"]["outcome"]
        actions_before = toolset.action_count
        retry = json.loads(await toolset.navigate("https://example.test/other"))
        assert retry["error_code"] == BrowseErrorCode.SOURCE_BLOCKED.value
        assert toolset.action_count == actions_before
        assert toolset.has_unblocked_source() is False
        # A verified result reached another way, e.g. a fallback provider, clears it.
        await toolset.report_outcome("results_ready", "Case details")
        assert toolset.verification_required is None
        # Progress elsewhere does not unblock the challenged source.
        assert "example.test" in toolset.blocked_sources
        prompts_before = len(requests)
        if challenges[-1] is not None:
            again = json.loads(await toolset.click("e1"))
            assert again["error_code"] == BrowseErrorCode.SOURCE_BLOCKED.value
            assert len(requests) == prompts_before


@pytest.mark.asyncio
@pytest.mark.parametrize("headless", [True, False])
async def test_uncompleted_verification_uses_verification_required_stop(monkeypatch, headless):
    from lexoid.core.browse import orchestrator

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

    async def observation(self):
        return "{}"

    seen_handlers = []

    async def navigate(_client, toolset, *_args, **_kwargs):
        seen_handlers.append(toolset._verification_handler)
        toolset.verification_required = "hcaptcha"
        return NavigationOutcome.BLOCKED, BrowseUsage()

    async def handler(_request) -> bool:
        return True

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())
    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observation)
    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="subject",
        allowed_domains=["example.test"],
        retain_final_page=False,
    )

    result = await orchestrator.run_task(
        task,
        headless=headless,
        navigator_client=object(),
        on_verification_required=handler,
    )

    task_result = result.task_results[0]
    assert task_result.status is BrowseTerminalState.BLOCKED
    assert task_result.coverage.stop_reason == "verification_required"
    assert task_result.plan_outcome.stop_reason == "verification_required"
    assert any("hcaptcha human verification" in w for w in result.warnings)
    assert seen_handlers == [None if headless else handler]
    assert any("needs a visible browser" in w for w in result.warnings) is headless


@pytest.mark.asyncio
async def test_blocked_navigation_skips_collection(monkeypatch):
    from lexoid.core.browse import orchestrator

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("collection ran despite blocked navigation")

    monkeypatch.setattr(orchestrator, "capture_page", fail_if_called)

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            from lexoid.core.browse.schemas import OpenTab

            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            from lexoid.core.browse.schemas import OpenTab

            return OpenTab(
                tab_id=tab_id,
                target_id="t1",
                url="https://tmsearch.uspto.gov/",
            )

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())
    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", lambda self: _observation())

    async def _observation():
        return "{}"

    async def navigate(*_args, **_kwargs):
        from lexoid.core.browse.schemas import BrowseUsage

        return NavigationOutcome.BLOCKED, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    task = BrowseTask(
        seed_urls=["https://tmsearch.uspto.gov/"],
        subject="Arash Samadani",
        allowed_domains=["tmsearch.uspto.gov"],
    )

    result = await orchestrator.run_task(task, navigator_client=object())

    task_result = result.task_results[0]
    assert task_result.status is BrowseTerminalState.BLOCKED
    assert task_result.navigation_outcome is NavigationOutcome.BLOCKED
    assert task_result.site_profile_id is None
    assert task_result.artifacts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "landing_url",
    ["https://evil.example/", "http://tmsearch.uspto.gov/"],
)
async def test_initial_redirect_outside_https_allowlist_is_blocked(monkeypatch, landing_url):
    from lexoid.core.browse import orchestrator

    class _Session(_FinalTabsMixin):
        def __init__(self):
            self.closed_tabs = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=landing_url)

        async def close_tab(self, tab_id):
            self.closed_tabs.append(tab_id)

    session = _Session()
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: session)

    async def fail_if_observed(self):
        raise AssertionError("redirected page was observed")

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", fail_if_observed)

    task = BrowseTask(
        seed_urls=["https://tmsearch.uspto.gov/"],
        subject="subject",
        allowed_domains=["tmsearch.uspto.gov"],
    )
    result = await orchestrator.run_task(task)

    assert result.task_results[0].status is BrowseTerminalState.BLOCKED
    assert session.closed_tabs == ["tab-1"]
    assert result.task_results[0].trace[-1].event == "terminal"


@pytest.mark.asyncio
async def test_initial_redirect_preserves_inferred_seed_warning(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import InferredSeed

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url="https://evil.example/")

        async def close_tab(self, tab_id):
            return None

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    task = BrowseTask(
        inferred_seeds=[
            InferredSeed(
                url="https://weather.gov/",
                source_text="NWS",
                rationale="official forecast",
            )
        ],
        subject="forecast",
        allowed_domains=["weather.gov"],
    )
    result = await orchestrator.run_task(task)

    assert result.task_results[0].status is BrowseTerminalState.BLOCKED
    assert any("inferred, not verified" in w for w in result.warnings)
    assert any("outside the HTTPS task allowlist" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_capture_is_skipped_if_active_tab_navigated_off_domain(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import BrowseUsage

    class _Session(_FinalTabsMixin):
        def __init__(self):
            self._tab_url = "https://tmsearch.uspto.gov/"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=self._tab_url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url=self._tab_url)

        async def settle(self, tab_id):
            return None

        async def retain_page(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url=self._tab_url)

    session = _Session()
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: session)

    async def observe(self):
        return "{}"

    async def fail_if_captured(*args, **kwargs):
        raise AssertionError("capture_page was called for an off-domain tab")

    async def fake_navigate(client, toolset, task, snapshot, profile, **kwargs):
        # Simulate an off-domain navigation that altered tab destination
        session._tab_url = "https://evil.example/phish"
        return NavigationOutcome.BLOCKED, BrowseUsage()

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    monkeypatch.setattr(orchestrator, "capture_page", fail_if_captured)
    monkeypatch.setattr(orchestrator, "navigate_with_tools", fake_navigate)

    task = BrowseTask(
        seed_urls=["https://tmsearch.uspto.gov/"],
        subject="search",
        allowed_domains=["tmsearch.uspto.gov"],
    )

    result = await orchestrator.run_task(task, navigator_client=object())

    assert result.task_results[0].status is BrowseTerminalState.BLOCKED
    assert result.task_results[0].artifacts == []
    assert any("current tab URL is outside the HTTPS task allowlist" in w for w in result.warnings)


def test_assessor_sufficiency_is_downgraded_when_a_claim_is_rejected():
    from lexoid.core.browse.orchestrator import _validate_assessment
    from lexoid.core.browse.schemas import (
        CandidateAssessment,
        CandidateConstraintEvidence,
        CandidateCriterionEvidence,
        EvidenceAssessment,
        EvidenceClaim,
        TaskConstraints,
        TaskFilter,
    )

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="restaurant property",
        allowed_domains=["example.test"],
        constraints=TaskConstraints(
            filters=[TaskFilter(field="Minimum Size", value="5,000 SF")],
            evaluation_criteria=["likely suited for Korean BBQ"],
        ),
    )
    claims = [
        EvidenceClaim(
            claim_id="claim-1",
            text="Listing is 5,200 SF.",
            quote="5,200 SF",
            artifact_id="artifact-1",
            source_url="https://example.test/listing/1",
        ),
        EvidenceClaim(
            claim_id="claim-2",
            text="Former restaurant use.",
            quote="Former restaurant use",
            artifact_id="artifact-1",
            source_url="https://example.test/listing/1",
        ),
    ]
    assessment = EvidenceAssessment(
        answerability="sufficient",
        candidates=[
            CandidateAssessment(
                label="Listing 1",
                source_url="https://example.test/listing/1",
                hard_constraints=[
                    CandidateConstraintEvidence(
                        field="Minimum Size",
                        status="supported",
                        claim_ids=["claim-1"],
                    )
                ],
                criteria_support=[
                    CandidateCriterionEvidence(
                        criterion="likely suited for Korean BBQ",
                        assessment="supported",
                        claim_ids=["claim-2"],
                    )
                ],
            )
        ],
    )

    checked, validation_warnings = _validate_assessment(assessment, task, claims, rejected_claim_count=1)

    assert checked.answerability == "partial"
    assert not any("validation" in gap for gap in checked.gaps)
    assert any("failed exact-quote validation" in warning for warning in validation_warnings)


def test_assessor_sufficiency_requires_candidate_evidence_for_each_criterion():
    from lexoid.core.browse.orchestrator import _validate_assessment
    from lexoid.core.browse.schemas import (
        CandidateAssessment,
        CandidateConstraintEvidence,
        CandidateCriterionEvidence,
        EvidenceAssessment,
        EvidenceClaim,
        TaskConstraints,
        TaskFilter,
    )

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="restaurant property",
        allowed_domains=["example.test"],
        constraints=TaskConstraints(
            filters=[TaskFilter(field="Minimum Size", value="5,000 SF")],
            evaluation_criteria=["likely suited for Korean BBQ"],
        ),
    )
    claims = [
        EvidenceClaim(
            claim_id="claim-1",
            text="Listing is 5,200 SF.",
            quote="5,200 SF",
            artifact_id="artifact-1",
            source_url="https://example.test/listing/1",
        )
    ]
    assessment = EvidenceAssessment(
        answerability="sufficient",
        candidates=[
            CandidateAssessment(
                label="Listing 1",
                source_url="https://example.test/listing/1",
                hard_constraints=[
                    CandidateConstraintEvidence(
                        field=" minimum   size ",
                        status="supported",
                        claim_ids=["claim-1"],
                    )
                ],
                criteria_support=[
                    CandidateCriterionEvidence(
                        criterion="LIKELY SUITED FOR KOREAN BBQ",
                        assessment="unsupported",
                        claim_ids=[],
                    )
                ],
            )
        ],
    )

    checked, _ = _validate_assessment(assessment, task, claims, rejected_claim_count=0)

    assert checked.answerability == "partial"
    assert checked.next_action == "paginate"
    assert any("Only 0 candidate(s)" in gap for gap in checked.gaps)


def test_requested_candidate_count_ignores_incomplete_extra_candidates():
    from lexoid.core.browse.orchestrator import _validate_assessment
    from lexoid.core.browse.schemas import (
        CandidateAssessment,
        CandidateConstraintEvidence,
        CandidateCriterionEvidence,
        EvidenceAssessment,
        EvidenceClaim,
        TaskConstraints,
        TaskFilter,
    )

    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="restaurant property",
        allowed_domains=["example.test"],
        constraints=TaskConstraints(
            filters=[TaskFilter(field="Minimum Size", value="5,000 SF")],
            evaluation_criteria=["Korean BBQ suitability"],
            max_records=2,
        ),
    )
    claims = [
        EvidenceClaim(
            claim_id=f"claim-{index}",
            text=f"Evidence {index}",
            quote=f"Evidence {index}",
            artifact_id=f"artifact-{index}",
            source_url=f"https://example.test/listing/{index}",
        )
        for index in range(1, 4)
    ]
    candidates = []
    for index in range(1, 4):
        qualifies = index < 3
        candidates.append(
            CandidateAssessment(
                label=f"Listing {index}",
                source_url=f"https://example.test/listing/{index}",
                hard_constraints=[
                    CandidateConstraintEvidence(
                        field="minimum size",
                        status="supported" if qualifies else "missing",
                        claim_ids=[f"claim-{index}"] if qualifies else [],
                    )
                ],
                criteria_support=[
                    CandidateCriterionEvidence(
                        criterion="korean bbq suitability",
                        assessment="supported" if qualifies else "unsupported",
                        claim_ids=[f"claim-{index}"] if qualifies else [],
                    )
                ],
            )
        )
    assessment = EvidenceAssessment(answerability="sufficient", candidates=candidates)

    checked, warnings = _validate_assessment(assessment, task, claims, rejected_claim_count=0)

    assert checked.answerability == "sufficient"
    assert len(checked.candidates) == 3
    assert warnings == []


def test_synthesis_assessments_require_valid_claim_references():
    from lexoid.core.browse.orchestrator import _validate_synthesis_assessments
    from lexoid.core.browse.schemas import EvidenceClaim, SynthesisAssessment

    claims = [
        EvidenceClaim(
            claim_id="claim-1",
            text="A quoted fact",
            quote="quoted fact",
            artifact_id="artifact-1",
            source_url="https://example.test/",
        )
    ]
    proposals = [
        SynthesisAssessment(statement="Assessment with support.", based_on_claim_ids=["claim-1"]),
        SynthesisAssessment(
            statement="Assessment with unknown support.",
            based_on_claim_ids=["claim-unknown"],
        ),
        SynthesisAssessment(statement="Assessment without support."),
    ]

    accepted, rejected = _validate_synthesis_assessments(proposals, claims)

    assert [item.statement for item in accepted] == ["Assessment with support."]
    assert len(rejected) == 2


@pytest.mark.asyncio
async def test_orchestrator_keeps_only_valid_synthesis_assessments(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        BrowseUsage,
        EvidenceAssessment,
        EvidenceClaim,
        PageArtifact,
        SynthesisAssessment,
    )

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

        async def settle(self, tab_id):
            return None

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def observe(self):
        return "{}"

    async def capture(*args, **kwargs):
        return PageArtifact(
            artifact_id="artifact-1",
            url="https://example.test/",
            tab_id="tab-1",
            content_hash="hash-1",
            text="Verified listing fact",
        )

    async def assess(*args, **kwargs):
        return (
            EvidenceAssessment(answerability="sufficient"),
            [
                EvidenceClaim(
                    claim_id="claim-1",
                    text="A listing fact.",
                    quote="Verified listing fact",
                    artifact_id="artifact-1",
                    source_url="https://example.test/",
                )
            ],
            BrowseUsage(),
        )

    async def synthesize(*args, **kwargs):
        return (
            "A verified listing fact.",
            ["claim-1"],
            [
                SynthesisAssessment(
                    statement="Likely relevant based on the listing fact.",
                    based_on_claim_ids=["claim-1"],
                ),
                SynthesisAssessment(
                    statement="Unsupported speculation.",
                    based_on_claim_ids=["claim-unknown"],
                ),
            ],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    monkeypatch.setattr(orchestrator, "capture_page", capture)
    monkeypatch.setattr(orchestrator, "assess_page", assess)
    monkeypatch.setattr(orchestrator, "synthesize_answer", synthesize)
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="listing",
        allowed_domains=["example.test"],
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, extractor_client=object(), synthesizer_client=object())

    task_result = result.task_results[0]
    assert [item.statement for item in task_result.assessments] == ["Likely relevant based on the listing fact."]
    assert "Unsupported speculation." not in result.answer
    assert any("Dropped unsupported assessment" in item for item in result.warnings)
    assert "[example.test](https://example.test/)" in result.answer
    assert '"Verified listing fact" -' not in result.answer


def test_render_assessments_deduplicates_sources_and_precedes_coverage():
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceClaim, SynthesisAssessment

    flights_url = "https://www.google.com/travel/flights/search?tfs=longparam"
    claims = [
        EvidenceClaim(
            claim_id="claim-1",
            text="Outbound nonstop flight.",
            quote="6:10 PM",
            artifact_id="artifact-1",
            source_url=flights_url,
        ),
        EvidenceClaim(
            claim_id="claim-2",
            text="Return nonstop flight.",
            quote="10:30 AM",
            artifact_id="artifact-1",
            source_url=flights_url,
        ),
    ]
    assessments = [
        SynthesisAssessment(
            statement="Mar 16 to 23 is the only verified nonstop itinerary.",
            based_on_claim_ids=["claim-1", "claim-2"],
        )
    ]

    rendered = orchestrator._render_assessments(
        "## Flights\n\nTAP nonstop.\n\n## Coverage & Gaps\n\n- Budget reached.",
        assessments,
        claims,
    )

    assert rendered.count(f"[google.com/travel/flights]({flights_url})") == 1
    assert rendered.index("### Assessment") < rendered.index("## Coverage & Gaps")

    with_note = orchestrator._render_assessments(
        "## Flights\n\n**Note:** Prices include taxes.\n\nTAP nonstop.\n\n"
        "**Note:** Only one nonstop date pair was checked.",
        assessments,
        claims,
    )
    assert with_note.index("TAP nonstop.") < with_note.index("### Assessment")
    assert with_note.index("### Assessment") < with_note.index("**Note:** Only one nonstop")
    assert with_note.rstrip().endswith("Only one nonstop date pair was checked.")


@pytest.mark.asyncio
async def test_orchestrator_routes_explicit_assessor_client_and_options(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        BrowseUsage,
        EvidenceAssessment,
        EvidenceClaim,
        OpenTab,
        PageArtifact,
    )

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            return False

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def fake_observe(self):
        return '{"elements": []}'

    async def fake_capture(*args, **kwargs):
        return PageArtifact(
            artifact_id="art-1",
            url="https://example.test/",
            tab_id="tab-1",
            content_hash="hash-1",
            text="Verified text",
        )

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", fake_observe)
    monkeypatch.setattr(orchestrator, "capture_page", fake_capture)

    seen_client = []
    seen_options = []

    async def fake_assess(client, task, artifact, claims, gaps, *, prior_context=None, role_options=None):
        seen_client.append(client)
        seen_options.append(role_options)
        return (
            EvidenceAssessment(
                answerability="sufficient",
                gaps=[],
                next_action="stop",
                next_action_reason="Sufficient",
            ),
            [
                EvidenceClaim(
                    claim_id="claim-1",
                    text="Verified text",
                    quote="Verified text",
                    artifact_id="art-1",
                    source_url="https://example.test/",
                )
            ],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess)

    custom_assessor = object()
    custom_options = {"reasoning": {"effort": "high"}}
    fallback_extractor = object()
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="listing",
        allowed_domains=["example.test"],
        retain_final_page=False,
    )

    await orchestrator.run_task(
        task,
        assessor_client=custom_assessor,
        assessor_options=custom_options,
        extractor_client=fallback_extractor,
        extractor_options={"reasoning": {"effort": "low"}},
    )

    assert seen_client == [custom_assessor]
    assert seen_options == [custom_options]


@pytest.mark.asyncio
async def test_orchestrator_assessor_falls_back_to_extractor(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        BrowseUsage,
        EvidenceAssessment,
        EvidenceClaim,
        OpenTab,
        PageArtifact,
    )

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            return False

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def fake_observe(self):
        return '{"elements": []}'

    async def fake_capture(*args, **kwargs):
        return PageArtifact(
            artifact_id="art-1",
            url="https://example.test/",
            tab_id="tab-1",
            content_hash="hash-1",
            text="Verified text",
        )

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", fake_observe)
    monkeypatch.setattr(orchestrator, "capture_page", fake_capture)

    seen_client = []
    seen_options = []

    async def fake_assess(client, task, artifact, claims, gaps, *, prior_context=None, role_options=None):
        seen_client.append(client)
        seen_options.append(role_options)
        return (
            EvidenceAssessment(
                answerability="sufficient",
                gaps=[],
                next_action="stop",
                next_action_reason="Sufficient",
            ),
            [
                EvidenceClaim(
                    claim_id="claim-1",
                    text="Verified text",
                    quote="Verified text",
                    artifact_id="art-1",
                    source_url="https://example.test/",
                )
            ],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess)

    extractor_client = object()
    extractor_options = {"reasoning": {"effort": "low"}}
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="listing",
        allowed_domains=["example.test"],
        retain_final_page=False,
    )

    await orchestrator.run_task(
        task,
        extractor_client=extractor_client,
        extractor_options=extractor_options,
    )

    assert seen_client == [extractor_client]
    assert seen_options == [extractor_options]


@pytest.mark.asyncio
async def test_allowed_subdomain_landing_is_observed(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import PageArtifact

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return OpenTab(tab_id="tab-1", target_id="t1", url="https://api.tmsearch.uspto.gov/")

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://api.tmsearch.uspto.gov/")

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            return False

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())
    observed = []

    async def observe(self):
        observed.append(True)
        return "{}"

    async def capture(*args, **kwargs):
        return PageArtifact(
            artifact_id="artifact-1",
            url="https://api.tmsearch.uspto.gov/",
            tab_id="tab-1",
            content_hash="hash",
            text="page",
        )

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    monkeypatch.setattr(orchestrator, "capture_page", capture)
    task = BrowseTask(
        seed_urls=["https://tmsearch.uspto.gov/"],
        subject="subject",
        allowed_domains=["tmsearch.uspto.gov"],
    )

    await orchestrator.run_task(task)

    assert observed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_stop,expected_captures,expected_runs",
    [
        ("recover", "sufficient", 2, 2),
        ("stop", "no_next_action", 1, 1),
        ("no_assessor", "no_next_action", 1, 1),
        ("task_limit", "budget_exhausted", 1, 1),
        ("page_limit", "budget_exhausted", 1, 1),
        ("blocked", "blocked", 1, 2),
        ("no_progress", "no_progress", 1, 2),
        ("no_next_page", "no_next_action", 1, 1),
        ("missing_objective", "no_next_action", 1, 1),
    ],
)
async def test_no_results_respects_assessment_and_actual_limits(
    monkeypatch, scenario, expected_stop, expected_captures, expected_runs
):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment, PageArtifact

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-1")

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url="https://example.test/")

        async def settle(self, tab_id):
            return None

        async def text_content(self, tab_id):
            return "Access Denied" if scenario == "blocked" else "Transcript"

        async def advance_to_next_result_page(self, tab_id):
            if scenario == "no_next_page":
                return False
            pytest.fail("A no-results investigation must not fall through to pagination")

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def observe(self):
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    objectives = []

    async def navigate(_client, toolset, *_args, objective=None, **_kwargs):
        objectives.append(objective)
        toolset.begin_run()
        toolset.action_count += 1
        toolset.successful_action_count += 1
        if objective and scenario == "blocked":
            return NavigationOutcome.BLOCKED, BrowseUsage()
        return NavigationOutcome.NO_RESULTS, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def capture(_session, tab_id, index, _max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url="https://example.test/",
            tab_id=tab_id,
            content_hash="unchanged" if scenario == "no_progress" else f"hash-{index}",
            text=f"Page {index}",
        )

    monkeypatch.setattr(orchestrator, "capture_page", capture)
    assessed = []

    async def assess(_client, _task, artifact, *_args, **_kwargs):
        assessed.append(artifact.artifact_id)
        if len(assessed) == 2:
            return EvidenceAssessment(answerability="sufficient"), [], BrowseUsage()
        return (
            EvidenceAssessment(
                answerability="partial",
                next_action=(
                    "stop" if scenario == "stop" else "paginate" if scenario == "no_next_page" else "investigate"
                ),
                objective=("" if scenario == "missing_objective" else "Reveal the transcript"),
            ),
            [],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", assess)
    task = BrowseTask(
        seed_urls=["https://example.test/"],
        subject="Read the transcript",
        allowed_domains=["example.test"],
        limits=BrowseLimits(
            max_steps=1 if scenario == "task_limit" else 4,
            max_pages=1 if scenario == "page_limit" else 3,
        ),
        retain_final_page=False,
    )

    result = await orchestrator.run_task(
        task,
        navigator_client=object(),
        assessor_client=None if scenario == "no_assessor" else object(),
    )

    task_result = result.task_results[0]
    assert task_result.coverage.stop_reason == expected_stop
    assert task_result.coverage.pages_captured == expected_captures
    assert len(objectives) == expected_runs
    assert assessed == ([] if scenario == "no_assessor" else [f"artifact-{i + 1}" for i in range(expected_captures)])
    if expected_runs == 2:
        assert objectives == [None, "Reveal the transcript"]
    assert task_result.status is (
        BrowseTerminalState.COMPLETED if scenario == "recover" else BrowseTerminalState.LIMIT_REACHED
    )
    assert task_result.plan_outcome.stop_reason == expected_stop


@pytest.mark.asyncio
async def test_leave_blocked_tab_switches_to_unblocked_allowlisted_tab():
    class _Session(_FinalTabsMixin):
        async def list_tabs(self):
            return [
                OpenTab(tab_id="tab-1", target_id="t1", url="https://b.test/blocked"),
                OpenTab(tab_id="tab-2", target_id="t2", url="https://outside.test/"),
                OpenTab(tab_id="tab-3", target_id="t3", url="https://a.test/item"),
            ]

        async def tab(self, tab_id):
            return next(t for t in await self.list_tabs() if t.tab_id == tab_id)

    async def emit(_trace):
        return None

    task = BrowseTask(
        seed_urls=["https://a.test/"],
        subject="subject",
        allowed_domains=["a.test", "b.test"],
    )
    toolset = BrowserToolset(cast(Any, _Session()), task, "tab-1", emit)
    await toolset.leave_blocked_tab()
    assert toolset.tab_id == "tab-1"

    toolset.record_blocked("https://b.test/blocked", "blocked")
    await toolset.leave_blocked_tab()
    assert toolset.tab_id == "tab-3"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_objectives,expected_blocked,expected_stop,warning",
    [
        (
            "continue",
            [None, "Check B", "Check A detail"],
            ["b.test"],
            "blocked",
            "skipping that source",
        ),
        (
            "cap",
            [None, "Check B", "Check C"],
            ["b.test", "c.test"],
            "blocked",
            "continuing with evidence captured so far",
        ),
        (
            "repeat",
            [None, "Check B"],
            ["b.test"],
            "blocked",
            "repeated an investigation objective",
        ),
        (
            "repeat_success",
            [None, "Check A detail"],
            [],
            "no_next_action",
            "repeated an investigation objective",
        ),
        (
            "unchanged",
            [None, "Check B", "Check C detail"],
            ["b.test"],
            "blocked",
            "skipping that source",
        ),
    ],
)
async def test_blocked_source_does_not_end_multi_site_task(
    monkeypatch, scenario, expected_objectives, expected_blocked, expected_stop, warning
):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        EvidenceAssessment,
        EvidenceClaim,
        PageArtifact,
    )

    class _Session(_FinalTabsMixin):
        current_url = "https://a.test/"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-1")

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url=self.current_url)

        async def text_content(self, tab_id):
            return "Access Denied" if "/blocked" in self.current_url else "Details"

        async def settle(self, tab_id):
            return None

    session = _Session()
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: session)

    async def observe(self):
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    objectives: list[str | None] = []
    destinations = {
        "Check B": "https://b.test/blocked",
        "Check C": "https://c.test/blocked",
        "Check C detail": "https://c.test/detail",
        "Check A detail": "https://a.test/detail",
    }

    async def navigate(_client, toolset, *_args, objective=None, **_kwargs):
        objectives.append(objective)
        toolset.begin_run()
        toolset.action_count += 1
        toolset.successful_action_count += 1
        if objective is None:
            return NavigationOutcome.RESULTS_READY, BrowseUsage()
        session.current_url = destinations[objective]
        if "/blocked" in session.current_url:
            return NavigationOutcome.BLOCKED, BrowseUsage()
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def capture(_session, tab_id, index, _max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url=session.current_url,
            tab_id=tab_id,
            content_hash=("stable" if scenario == "unchanged" else f"hash-{index}"),
            text=("Page" if scenario == "unchanged" else f"Page {index}"),
        )

    monkeypatch.setattr(orchestrator, "capture_page", capture)
    next_objectives = {
        "continue": ["Check B", "Check A detail", None],
        "cap": ["Check B", "Check C", "Check A detail"],
        "repeat": ["Check B", "Check B"],
        "repeat_success": ["Check A detail", "Check A detail"],
        "unchanged": ["Check B", "Check C detail"],
    }[scenario]
    seen_blocked: list[list[str]] = []
    seen_attempted: list[list[str]] = []

    async def assess(_client, _task, artifact, *_args, prior_context, **_kwargs):
        seen_blocked.append(prior_context["blocked_sources"])
        seen_attempted.append(prior_context["attempted_objectives"])
        objective = next_objectives.pop(0)
        is_replan = scenario == "unchanged" and len(seen_blocked) == 2
        new_claims = (
            [
                EvidenceClaim(
                    claim_id=f"claim-{len(seen_blocked)}",
                    text="The page contains Page.",
                    quote="Not on the page" if is_replan else "Page",
                    artifact_id=artifact.artifact_id,
                    source_url=artifact.url,
                )
            ]
            if scenario == "unchanged"
            else []
        )
        return (
            EvidenceAssessment(
                answerability="sufficient" if is_replan else "partial",
                next_action="investigate" if objective else "stop",
                objective=objective or "",
            ),
            new_claims,
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", assess)
    task = BrowseTask(
        seed_urls=["https://a.test/"],
        subject="Compare items across sites",
        allowed_domains=["a.test", "b.test", "c.test"],
        limits=BrowseLimits(max_steps=10, max_pages=5),
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, navigator_client=object(), assessor_client=object())

    task_result = result.task_results[0]
    assert objectives == expected_objectives
    assert [source.domain for source in task_result.coverage.blocked_sources] == expected_blocked
    assert task_result.coverage.stop_reason == expected_stop
    assert task_result.status is BrowseTerminalState.LIMIT_REACHED
    assert seen_blocked[0] == []
    assert seen_blocked[1] == (["b.test"] if expected_blocked else [])
    if scenario == "unchanged":
        assert len(seen_blocked) == 2
        assert "Check B -> blocked" in seen_attempted[1]
        assert task_result.coverage.pages_captured == 1
        assert task_result.coverage.answerability == "partial"
        assert len(task_result.claims) == 1
    assert any(warning in w for w in result.warnings)
    assert any("Source b.test was not covered" in w for w in result.warnings) is bool(expected_blocked)


@pytest.mark.asyncio
async def test_background_tab_redirected_during_settle_is_not_captured(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment

    class _Session(_FinalTabsMixin):
        urls = {"tab-1": "https://a.test/", "tab-2": "https://a.test/item"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-1")

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id=tab_id, url=self.urls[tab_id])

        async def list_tabs(self):
            return [await self.tab(tab_id) for tab_id in self.urls]

        async def settle(self, tab_id):
            if tab_id == "tab-2":
                self.urls["tab-2"] = "https://evil.test/landing"

        async def content(self, tab_id):
            content_reads.append(self.urls[tab_id])
            return f"<html><body>{self.urls[tab_id]}</body></html>"

        async def media_state(self, tab_id):
            return None

    content_reads: list[str] = []
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def observe(self):
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)

    async def navigate(_client, toolset, *_args, **_kwargs):
        toolset.begin_run()
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)
    assessed: list[str] = []

    async def assess(_client, _task, artifact, *_args, **_kwargs):
        assessed.append(artifact.url)
        return EvidenceAssessment(answerability="partial"), [], BrowseUsage()

    monkeypatch.setattr(orchestrator, "assess_page", assess)
    task = BrowseTask(
        seed_urls=["https://a.test/"],
        subject="Item details",
        allowed_domains=["a.test"],
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, navigator_client=object(), assessor_client=object())

    assert content_reads == ["https://a.test/"]
    assert assessed == ["https://a.test/"]
    assert [a.url for a in result.task_results[0].artifacts] == ["https://a.test/"]


@pytest.mark.asyncio
async def test_multi_site_follow_ups_are_capped_per_source(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment, PageArtifact

    class _Session(_FinalTabsMixin):
        current_url = "https://a.test/"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-1")

        async def tab(self, tab_id):
            return OpenTab(tab_id=tab_id, target_id="t1", url=self.current_url)

        async def settle(self, tab_id):
            return None

    session = _Session()
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: session)

    async def observe(self):
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", observe)
    objectives: list[str | None] = []
    toolsets = []

    async def navigate(_client, toolset, *_args, objective=None, **_kwargs):
        objectives.append(objective)
        toolsets.append(toolset)
        toolset.begin_run()
        toolset.action_count += 1
        toolset.successful_action_count += 1
        if objective:
            session.current_url = f"https://b.test/{objective}"
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def capture(_session, tab_id, index, _max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url=session.current_url,
            tab_id=tab_id,
            content_hash=f"hash-{index}",
            text=f"Page {index}",
        )

    monkeypatch.setattr(orchestrator, "capture_page", capture)
    seen_capped: list[list[str]] = []
    seen_followups: list[dict[str, int]] = []

    async def assess(_client, _task, _artifact, *_args, prior_context, **_kwargs):
        seen_capped.append(prior_context["capped_sources"])
        seen_followups.append(prior_context["followups_left"])
        round_number = len(seen_capped)
        return (
            EvidenceAssessment(
                answerability="partial",
                next_action="investigate" if round_number <= 4 else "stop",
                objective=f"b{round_number}" if round_number <= 4 else "",
            ),
            [],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", assess)
    task = BrowseTask(
        seed_urls=["https://a.test/", "https://b.test/"],
        subject="Compare items across sites",
        allowed_domains=["a.test", "b.test"],
        limits=BrowseLimits(max_steps=20, max_pages=10),
        retain_final_page=False,
    )

    result = await orchestrator.run_task(task, navigator_client=object(), assessor_client=object())

    assert objectives == [None, "b1", "b2", "b3", "b4"]
    assert seen_capped[:4] == [[], [], [], []]
    assert seen_capped[4] == ["b.test"]
    assert seen_followups == [{"a.test": 4, "b.test": remaining} for remaining in (4, 3, 2, 1, 0)]
    assert any("Follow-up budget for b.test" in w for w in result.warnings)
    refused = json.loads(await toolsets[-1].navigate("https://b.test/other"))
    assert refused["error_code"] == BrowseErrorCode.SOURCE_BLOCKED.value


@pytest.mark.asyncio
async def test_investigate_objective_reruns_navigator_and_continues(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import BrowseUsage, EvidenceAssessment, PageArtifact

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            from lexoid.core.browse.schemas import OpenTab

            return OpenTab(tab_id="tab-1", target_id="t1", url=url)

        async def tab(self, tab_id):
            from lexoid.core.browse.schemas import OpenTab

            return OpenTab(
                tab_id=tab_id,
                target_id="t1",
                url="https://tmsearch.uspto.gov/",
            )

        async def settle(self, tab_id):
            return None

        async def retain_page(self, tab_id):
            from lexoid.core.browse.schemas import OpenTab

            return OpenTab(tab_id=tab_id, target_id="t1", url="https://tmsearch.uspto.gov/")

        async def advance_to_next_result_page(self, tab_id):
            return False

        async def list_tabs(self):
            return [await self.tab("tab-1")]

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())

    async def _observation():
        return "{}"

    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", lambda self: _observation())

    navigate_calls: list[tuple[str | None, list[str] | None, str | None]] = []

    async def navigate(
        client,
        toolset,
        task,
        observation,
        profile=None,
        objective=None,
        prior_attempts=None,
        gaps=None,
        reason=None,
        **kwargs,
    ):
        navigate_calls.append((objective, gaps, reason))
        toolset.outcome_evidence = f"report {len(navigate_calls)}"
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def fake_capture_page(session, tab_id, index, max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url="https://tmsearch.uspto.gov/",
            tab_id=tab_id,
            content_hash=f"hash-{index}",
            text=f"page {index} text",
        )

    monkeypatch.setattr(orchestrator, "capture_page", fake_capture_page)

    assess_calls: list[str] = []
    assess_reports: list[str] = []

    async def fake_assess_page(client, task, artifact, prior_claims, prior_gaps, **kwargs):
        assess_calls.append(artifact.artifact_id)
        assess_reports.append(kwargs["prior_context"]["navigator_report"])
        if len(assess_calls) == 1:
            assessment = EvidenceAssessment(
                answerability="partial",
                gaps=["record detail unverified"],
                next_action="investigate",
                next_action_reason="need to open the first record",
                objective="open the first record and confirm the attorney field",
            )
        else:
            assessment = EvidenceAssessment(answerability="sufficient")
        return assessment, [], BrowseUsage()

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess_page)

    task = BrowseTask(
        seed_urls=["https://tmsearch.uspto.gov/"],
        subject="Arash Samadani",
        allowed_domains=["tmsearch.uspto.gov"],
    )

    result = await orchestrator.run_task(task, navigator_client=object(), extractor_client=object())

    task_result = result.task_results[0]
    assert assess_calls == ["artifact-1", "artifact-2"]
    assert assess_reports == ["report 1", "report 2"]
    assert navigate_calls == [
        (None, None, None),
        (
            "open the first record and confirm the attorney field",
            ["record detail unverified"],
            "need to open the first record",
        ),
    ]
    assert task_result.coverage.stop_reason == "sufficient"
    assert task_result.status is BrowseTerminalState.COMPLETED


@pytest.mark.asyncio
async def test_duration_budget_stops_collection_and_keeps_evidence(monkeypatch):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import EvidenceAssessment, PageArtifact

    clock = [0.0]
    assessed_tab_ids: list[str] = []
    extracted_tab_ids: list[str] = []
    objectives: list[str] = []

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab("tab-detail")

        async def tab(self, tab_id):
            return OpenTab(
                tab_id=tab_id,
                target_id=tab_id,
                url=f"https://example.com/{tab_id.replace('tab-', '')}",
            )

        async def list_tabs(self):
            return [await self.tab("tab-detail"), await self.tab("tab-listing")]

        async def settle(self, tab_id):
            return None

    # Patch only the orchestrator's clock; asyncio keeps the real one.
    monkeypatch.setattr(orchestrator, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())
    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", lambda self: _dummy_obs())

    async def _dummy_obs():
        return "{}"

    async def navigate(client, toolset, task, obs, profile=None, **kwargs):
        if kwargs.get("objective"):
            objectives.append(kwargs["objective"])
        toolset._tab_id = "tab-detail"
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def fake_capture(session, tab_id, index, max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url=f"https://example.com/{tab_id.replace('tab-', '')}",
            tab_id=tab_id,
            content_hash=f"hash-{index}-{tab_id}",
            text=f"{tab_id} evidence",
        )

    monkeypatch.setattr(orchestrator, "capture_page", fake_capture)

    async def fake_extract(client, artifacts, task, **kwargs):
        extracted_tab_ids.extend(artifact.tab_id for artifact in artifacts)
        return [], BrowseUsage()

    monkeypatch.setattr(orchestrator, "extract_claims", fake_extract)

    async def fake_assess(client, task, artifact, prior_claims, prior_gaps, **kwargs):
        assessed_tab_ids.append(artifact.tab_id)
        # A slow assessment pushes the run into the synthesis reserve.
        clock[0] = 500.0
        return (
            EvidenceAssessment(
                answerability="partial",
                next_action="investigate",
                objective="Open the next listing",
            ),
            [],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess)

    task = BrowseTask(
        seed_urls=["https://example.com/detail"],
        subject="Find matching listings",
        allowed_domains=["example.com"],
        limits=BrowseLimits(max_duration_s=600.0),
    )

    result = await orchestrator.run_task(
        task,
        navigator_client=object(),
        extractor_client=object(),
    )

    task_result = result.task_results[0]
    assert assessed_tab_ids == ["tab-detail"]
    assert extracted_tab_ids == ["tab-listing"]
    assert objectives == []
    assert task_result.coverage.stop_reason == "budget_exhausted"
    assert [artifact.tab_id for artifact in task_result.artifacts] == [
        "tab-detail",
        "tab-listing",
    ]
    assert orchestrator._DURATION_BUDGET_WARNING in result.warnings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_advanced"),
    [
        ("listing_open", ["tab-listing"]),
        ("listing_closed", ["tab-detail"]),
        ("listing_capped", ["tab-detail"]),
    ],
)
async def test_round_assesses_once_and_paginates_named_tab(monkeypatch, scenario, expected_advanced):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        EvidenceAssessment,
        EvidenceClaim,
        PageArtifact,
    )
    from lexoid.core.browse.session import TabGoneError

    advanced_tab_ids: list[str] = []
    assessed: list[tuple[str, list[str]]] = []
    closed: set[str] = set()
    capped: set[str] = set()
    active_tab = "tab-detail"
    listing_url = "https://example.com/results"

    class _Session(_FinalTabsMixin):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def open_page(self, url):
            return await self.tab(active_tab)

        async def tab(self, tab_id):
            if tab_id in closed:
                raise TabGoneError(tab_id)
            url = listing_url if tab_id == "tab-listing" else "https://example.com/detail"
            return OpenTab(tab_id=tab_id, target_id=tab_id, url=url)

        async def list_tabs(self):
            tab_ids = [active_tab] + [tab_id for tab_id in ("tab-detail", "tab-listing") if tab_id != active_tab]
            return [await self.tab(tab_id) for tab_id in tab_ids if tab_id not in closed]

        async def settle(self, tab_id):
            return None

        async def advance_to_next_result_page(self, tab_id):
            advanced_tab_ids.append(tab_id)
            return False

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _Session())
    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", lambda self: _dummy_obs())
    monkeypatch.setattr(orchestrator.BrowserToolset, "is_capped_url", lambda self, url: url in capped)

    async def _dummy_obs():
        return "{}"

    async def navigate(client, toolset, task, obs, profile=None, **kwargs):
        toolset._tab_id = active_tab
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate)

    async def fake_capture(session, tab_id, index, max_chars):
        return PageArtifact(
            artifact_id=f"artifact-{index}",
            url=(await session.tab(tab_id)).url,
            tab_id=tab_id,
            content_hash=f"hash-{index}-{tab_id}",
            text="listing evidence" if tab_id == "tab-listing" else "detail evidence",
        )

    monkeypatch.setattr(orchestrator, "capture_page", fake_capture)

    async def fake_extract(client, artifacts, task, **kwargs):
        # Extractors number from claim-1; the orchestrator must renumber.
        return [
            EvidenceClaim(
                claim_id="claim-1",
                text="Listing shown",
                quote="listing evidence",
                artifact_id=artifacts[0].artifact_id,
                source_url=artifacts[0].url,
            )
        ], BrowseUsage()

    monkeypatch.setattr(orchestrator, "extract_claims", fake_extract)

    async def fake_assess(client, task, artifact, prior_claims, prior_gaps, **kwargs):
        assessed.append((artifact.tab_id, [c.claim_id for c in prior_claims]))
        if scenario == "listing_closed":
            closed.add("tab-listing")
        elif scenario == "listing_capped":
            capped.add(listing_url)
        return (
            EvidenceAssessment(next_action="paginate", paginate_url=listing_url),
            [],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess)

    task = BrowseTask(
        seed_urls=["https://example.com/results"],
        subject="Find matching listings",
        allowed_domains=["example.com"],
    )

    await orchestrator.run_task(
        task,
        navigator_client=object(),
        extractor_client=object(),
    )

    assert assessed == [("tab-detail", ["claim-1"])]
    assert advanced_tab_ids == expected_advanced


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "revisit_outcome",
    ["not_needed", "restored", "redirected", "playwright", "patchright"],
)
async def test_orchestrator_paginates_after_switching_active_tab(monkeypatch, revisit_outcome):
    from lexoid.core.browse import orchestrator
    from lexoid.core.browse.schemas import (
        BrowseUsage,
        EvidenceAssessment,
        MediaState,
        OpenTab,
        PageArtifact,
    )

    captured_tab_ids: list[str] = []
    advanced_tab_ids: list[str] = []
    settled_tab_ids: list[str] = []
    retained_tab_ids: list[str] = []
    revisits: list[tuple[str, str]] = []
    listing_url = "https://example.com/tab-listing"
    offsite_url = "https://outside.test/redirect"
    playback = [MediaState(media_type="video", current_time=0, paused=True, ended=False, ready_state=4)]

    class _MultiTabSession(_FinalTabsMixin):
        current_listing_url = listing_url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def capture_open_tabs(self):
            if revisit_outcome != "not_needed":
                self.current_listing_url = offsite_url
            return await self.list_tabs()

        async def restore_page(self, tab_id, url):
            revisits.append((tab_id, url))
            if revisit_outcome in {"playwright", "patchright"}:
                driver = pytest.importorskip(f"{revisit_outcome}.async_api")
                raise driver.Error("navigation failed")
            self.current_listing_url = url
            return await self.tab(tab_id)

        async def media_state(self, tab_id):
            if revisit_outcome == "redirected":
                self.current_listing_url = offsite_url
            return playback

        async def open_page(self, url):
            return OpenTab(tab_id="tab-seed", target_id="t1", url=url)

        async def tab(self, tab_id):
            url = self.current_listing_url if tab_id == "tab-listing" else f"https://example.com/{tab_id}"
            return OpenTab(tab_id=tab_id, target_id=tab_id, url=url)

        async def list_tabs(self):
            return [
                OpenTab(tab_id="tab-seed", target_id="t1", url="https://example.com/search"),
                OpenTab(
                    tab_id="tab-listing",
                    target_id="t2",
                    url=self.current_listing_url,
                ),
                OpenTab(tab_id="tab-popup", target_id="t3", url=offsite_url),
            ]

        async def settle(self, tab_id):
            settled_tab_ids.append(tab_id)

        async def retain_page(self, tab_id):
            retained_tab_ids.append(tab_id)
            return OpenTab(tab_id=tab_id, target_id=tab_id, url=f"https://example.com/{tab_id}")

        async def advance_to_next_result_page(self, tab_id):
            advanced_tab_ids.append(tab_id)
            return False

    monkeypatch.setattr(orchestrator, "GhostBrowserSession", lambda cfg: _MultiTabSession())
    monkeypatch.setattr(orchestrator.BrowserToolset, "observe", lambda self: _dummy_obs())

    async def _dummy_obs():
        return "{}"

    async def navigate_and_switch(client, toolset, task, obs, profile=None, **kwargs):
        toolset._tab_id = "tab-listing"
        toolset.successful_action_count = 1
        return NavigationOutcome.RESULTS_READY, BrowseUsage()

    monkeypatch.setattr(orchestrator, "navigate_with_tools", navigate_and_switch)

    async def fake_capture(session, tab_id, index, max_chars):
        captured_tab_ids.append(tab_id)
        return PageArtifact(
            artifact_id=f"art-{index}",
            url=f"https://example.com/{tab_id}",
            tab_id=tab_id,
            content_hash=f"hash-{index}",
            text="evidence text",
        )

    monkeypatch.setattr(orchestrator, "capture_page", fake_capture)

    async def fake_extract(client, artifacts, task, **kwargs):
        return [], BrowseUsage()

    monkeypatch.setattr(orchestrator, "extract_claims", fake_extract)

    async def fake_assess(client, task, artifact, prior_claims, prior_gaps, **kwargs):
        return (
            EvidenceAssessment(answerability="partial", next_action="paginate"),
            [],
            BrowseUsage(),
        )

    monkeypatch.setattr(orchestrator, "assess_page", fake_assess)

    task = BrowseTask(
        seed_urls=["https://example.com/search"],
        subject="test",
        allowed_domains=["example.com"],
        retain_final_page=True,
    )

    result = await orchestrator.run_task(
        task,
        cdp_url="http://localhost:9222",
        navigator_client=object(),
        extractor_client=object(),
    )

    assert captured_tab_ids == ["tab-listing", "tab-seed"]
    assert advanced_tab_ids == ["tab-listing"]
    assert settled_tab_ids == ["tab-listing", "tab-seed"]
    task_result = result.task_results[0]
    expected_tabs = ["tab-seed"]
    if revisit_outcome in {"not_needed", "restored"}:
        expected_tabs.append("tab-listing")
    assert retained_tab_ids == expected_tabs
    assert [tab.tab_id for tab in task_result.open_tabs_at_end] == expected_tabs
    assert [tab.tab_id for tab in task_result.retained_tabs] == expected_tabs
    assert revisits == ([] if revisit_outcome == "not_needed" else [("tab-listing", listing_url)])
    assert any("Excluded tab tab-popup on outside.test" in warning for warning in result.warnings)
    if revisit_outcome == "restored":
        assert task_result.open_tabs_at_end[-1].url == listing_url
        assert task_result.open_tabs_at_end[-1].media_state == playback
        assert any("Restored tab tab-listing" in warning for warning in result.warnings)
    assert task_result.status is BrowseTerminalState.LIMIT_REACHED
