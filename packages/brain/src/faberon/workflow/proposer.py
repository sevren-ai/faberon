"""Pydantic AI proposer for multi-file experiments."""

import asyncio
import contextvars
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import ToolRetryError, UnexpectedModelBehavior
from pydantic_ai.models import Model, infer_model
from pydantic_ai.settings import ModelSettings

from .. import config
from ..schema.events import Event
from ..schema.plan import EditPolicy, ResearchPlan
from .edits import read_tracked_file, validate_replacements
from .models import Proposal


class CampaignEventReader(Protocol):
    """Source of campaign events for proposer context."""

    def get_campaign_events(self, campaign_id: UUID) -> list[Event]: ...


class ExperimentProposer(Protocol):
    """Produces validated replacements keyed by repository-relative path."""

    def propose(
        self,
        campaign_id: UUID,
        plan: ResearchPlan,
        repo_path: str,
    ) -> Proposal: ...


@dataclass
class ProposalContext:
    """Everything the proposer's tools need for one proposal."""

    events: CampaignEventReader
    campaign_id: UUID
    repo_path: str
    edit_policy: EditPolicy


class AgentProposer:
    """Runs the experiment proposer against the configured model.

    All agent runs execute on one dedicated worker loop. Creating the
    proposer starts the thread; call ``close()`` at shutdown.
    """

    _prompt = (
        "Propose one focused ML experiment. Read the tracked files you need "
        "and the campaign history before deciding. Return complete replacements "
        "for every changed file in files, keyed by repository-relative path, "
        "along with a title and a rationale. Every returned file must differ "
        "from its current contents and satisfy the edit policy. The title is "
        "a one-line summary of the change, at most 55 characters; it becomes "
        "the git commit message. The rationale is a paragraph explaining the "
        "hypothesis, what changed relative to prior runs, and what each outcome "
        "would tell us."
    )

    def __init__(
        self,
        events: CampaignEventReader,
        model: Model,
        *,
        timeout: float,
    ) -> None:
        self._events = events
        self._model = model
        self._timeout = timeout
        self._loop = _ProposerLoop()
        self._agent: Agent[ProposalContext, Proposal] = Agent(
            deps_type=ProposalContext,
            output_type=Proposal,
            instructions=self._prompt,
        )

        @self._agent.tool
        def read_file(ctx: RunContext[ProposalContext], path: str) -> str:
            """Return one tracked UTF-8 file from the experiment repository."""
            try:
                return read_tracked_file(Path(ctx.deps.repo_path), path)
            except ValueError as e:
                raise ModelRetry(str(e)) from e

        @self._agent.tool
        def read_experiment_history(ctx: RunContext[ProposalContext]) -> list[Event]:
            """Return every event of this campaign, oldest first."""
            return ctx.deps.events.get_campaign_events(ctx.deps.campaign_id)

        @self._agent.output_validator
        def validate_files(
            ctx: RunContext[ProposalContext], proposal: Proposal
        ) -> Proposal:
            try:
                validate_replacements(
                    Path(ctx.deps.repo_path), ctx.deps.edit_policy, proposal.files
                )
            except ValueError as e:
                raise ModelRetry(str(e)) from e
            return proposal

    @classmethod
    def from_config(cls, events: CampaignEventReader) -> AgentProposer:
        """Build a proposer from ``model`` in the config file, resolved at startup."""
        return cls(
            events,
            infer_model(config.model().strip()),
            timeout=config.proposer_timeout(),
        )

    def propose(
        self,
        campaign_id: UUID,
        plan: ResearchPlan,
        repo_path: str,
    ) -> Proposal:
        """Propose replacements using the plan and current campaign state.

        Raises ``TimeoutError`` after ``timeout`` seconds. When the model's
        output is rejected on every retry, raises ``UnexpectedModelBehavior``
        whose message names the last rejection reason.
        """
        prompt = (
            f"Goal: {plan.goal}\n"
            f"Metric: {plan.metric} (lower is better)\n"
            f"Edit policy: {plan.edit_policy.model_dump_json()}"
        )
        # Two layers of timeout.
        # 1. Via the model client's HTTP request (some providers ignore it)
        # 2. _run_with_timeout cancels the run and raises TimeoutError
        try:
            result = _run_with_timeout(
                self._loop,
                self._timeout,
                lambda: self._agent.run(
                    prompt,
                    model=self._model,
                    model_settings=ModelSettings(timeout=self._timeout),
                    deps=ProposalContext(
                        events=self._events,
                        campaign_id=campaign_id,
                        repo_path=repo_path,
                        edit_policy=plan.edit_policy,
                    ),
                ),
            )
        except UnexpectedModelBehavior as e:
            # Pydantic AI's retry-exhaustion message omits why the output was
            # rejected. The reason is only on the exception's cause.
            if e.__cause__ is None:
                raise
            reason = _describe_rejection(e.__cause__)
            raise UnexpectedModelBehavior(
                f"{e.message}. Cause: {reason}", e.body
            ) from e
        return result.output

    def close(self) -> None:
        """Shut the worker loop down. The proposer must not be used after."""
        self._loop.close()


def _describe_rejection(error: BaseException) -> str:
    """Return a one-line reason the model's output was rejected.

    ``error`` is a schema ``ValidationError``, a ``ToolRetryError`` wrapping
    one, or a ``ModelRetry`` from the output validator.
    """
    if isinstance(error, ToolRetryError) and error.__cause__ is not None:
        error = error.__cause__
    if not isinstance(error, ValidationError):
        return str(error)
    return "; ".join(
        f"invalid {'.'.join(map(str, d['loc']))}: {d['msg']}" if d["loc"] else d["msg"]
        for d in error.errors(include_url=False)
    )


class _ProposerLoop:
    """One event loop on one daemon thread, driving the agent's coroutines."""

    def __init__(self) -> None:
        self._ready = threading.Event()
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="faberon-proposer", daemon=True
        )
        self._thread.start()
        self._ready.wait()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()


def _run_with_timeout[T](
    loop: _ProposerLoop, timeout: float, call: Callable[[], Awaitable[T]]
) -> T:
    """Run the call on the worker loop, returning its result within the bound.

    ``call`` is invoked on the loop and its awaitable awaited there. On
    timeout the in-flight call is cancelled and ``TimeoutError`` is raised.
    """
    # Propagate context to the worker thread
    ctx = contextvars.copy_context()

    async def run() -> T:
        return await ctx.run(call)

    future = asyncio.run_coroutine_threadsafe(run(), loop.loop)
    try:
        return future.result(timeout)
    except FuturesTimeoutError:
        future.cancel()
        raise TimeoutError(f"proposer call exceeded {timeout} seconds") from None
