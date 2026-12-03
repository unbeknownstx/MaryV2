"""MaryV2 13.3 unified authoritative core service.

This is the host-independent ownership boundary for one live Mary runtime.
Clients and transports talk to this service; they do not construct their own
Mary coordinator.  The underlying MaryApplication remains the persistence-aware
composition root, so 13.3 consolidates ownership without rewriting Mary's
existing cognition, memory, relationship, growth, routing, or realtime systems.
"""
from __future__ import annotations

from copy import deepcopy
from collections import OrderedDict, deque
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import inspect
import json
from pathlib import Path
import secrets
from threading import RLock, Timer
from time import monotonic, time
import os
from typing import Any
from uuid import uuid4

from mary.core.creator_surface import CreatorSurfaceCoordinator
from mary.integrations.everwork import DATA_ACTIONS as EVERWORK_DATA_ACTIONS
from mary.distributed import CapabilityDescriptor, DeviceTaskBroker, NodeDescriptor, preview_capability_task
from mary.llm.interface import (
    GenerationCost,
    GenerationOperation,
    GenerationPrivacy,
    GenerationRequest,
    LLMMessage,
    generation_correlation_id,
)
from mary.llm.output_quality import inspect_output_quality
from mary.perception import PerceptionAssetRegistry
from mary.llm.model_fabric import build_model_execution_fabric
from mary.llm.providers.device_local import DeviceLocalProvider
from mary.llm.providers.device_ollama import DeviceOllamaProvider
from mary.llm.providers.device_llama_cpp import DeviceLlamaCppProvider
from mary.protocol.models import (
    CapabilityRouteRequest,
    CapabilityTaskDispatchRequest,
    CapabilityTaskPreviewRequest,
    CreatorOfflineRequest,
    CreatorSurfaceRequest,
    NodeHeartbeatRequest,
    NodeRegistrationRequest,
    NodeTaskCompletionRequest,
    NodeTaskPollRequest,
    RuntimeActionRequest,
    TurnRequest,
    TurnResponse,
    WorkspaceActionRequest,
)
from mary.runtime.application import MaryApplication, create_application
from mary.runtime.backup import (
    backup_public_report,
    create_backup,
    durable_fingerprint,
    durable_public_report,
    inspect_backup,
    validate_json_state_payload,
)
from mary.runtime.continuity_recovery import (
    RECOVERY_FORMAT,
    apply_recovery_payload,
    build_recovery_plan,
    capture_continuity_state,
    normalize_recovery_payload,
    restore_continuity_state,
)
from mary.runtime.persistence import atomic_write_json, load_json_recovering
from mary.runtime.session_handshake import build_connected_session_handshake
from mary.runtime.turn_observability import (
    current_turn_trace,
    emit_core_started,
    observe_turn_stage,
)


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


@dataclass(frozen=True)
class CoreIdentity:
    service: str = "mary-core"
    protocol_version: str = "1"
    mary_architecture: str = "13.3"


@dataclass
class _EnrollmentGrant:
    node_id: str
    digest: str
    expires_monotonic: float
    expires_at_epoch: float
    expires_at: str
    remaining_uses: int
    issued_at: str
    grant_id: str


@dataclass
class _TrustedDevice:
    """Durable, node-scoped proof retained by the Core (never the raw proof)."""

    node_id: str
    credential_digest: str
    enrolled_at: str


class MaryCoreService:
    """Own exactly one long-lived canonical ``MaryApplication``.

    The lock intentionally serializes creator turns. Mary is currently a
    single-user evolving character whose state-changing turn pipeline was not
    designed for concurrent writes. Serializing here makes that invariant
    explicit and keeps every transport on one turn pipeline.
    """

    def __init__(
        self,
        application: MaryApplication | None = None,
        *,
        instance_id: str | None = None,
        enrollment_state_path: str | Path | None = None,
        creator_idle_seconds: float = 60.0,
        creator_sleep_seconds: float = 300.0,
        creator_lease_ttl_seconds: float = 90.0,
        creator_surface_coordinator: CreatorSurfaceCoordinator | None = None,
        mobile_speech_service: Any | None = None,
    ) -> None:
        self.application = application or create_application(name="mary_core")
        self.mary = self.application.mary
        self.identity = CoreIdentity()
        self.instance_id = str(instance_id or uuid4())
        self.started_monotonic = monotonic()
        self._turn_lock = RLock()
        self._turn_replays: OrderedDict[str, tuple[str, TurnResponse]] = OrderedDict()
        self._turn_replay_capacity = 256
        self._recent_turn_traces: deque[dict[str, Any]] = deque(maxlen=40)
        self._turn_trace_lock = RLock()
        # Presentation/privacy modes are scoped to the creator device that set
        # them. Mary remains one canonical identity; only the ephemeral social
        # projection changes per surface. The turn lock serializes temporary
        # projection changes so one surface can never leak another's context.
        self._surface_performance_modes: dict[str, str] = {}
        # Lazily constructed so Core does not require voice dependencies unless
        # an authenticated voice endpoint is actually used. Tests may inject a
        # bounded fake through ``mobile_speech_service``.
        self._mobile_speech_service = mobile_speech_service
        self.creator_surfaces = creator_surface_coordinator or CreatorSurfaceCoordinator(
            idle_seconds=creator_idle_seconds,
            sleep_seconds=creator_sleep_seconds,
            lease_ttl_seconds=creator_lease_ttl_seconds,
        )
        self._creator_lifecycle_lock = RLock()
        self._creator_lifecycle_timer: Timer | None = None
        self._autonomy_paused_by_sleep = False
        self._closed = False
        emit_core_started(self.instance_id)
        registry = getattr(self.mary, "node_registry", None)
        if registry is None:
            raise RuntimeError("Mary Core requires a canonical node registry.")
        # Compatibility for narrow non-node test doubles; production registry
        # always provides this canonical shared lifecycle lock.
        self._node_lifecycle_lock = getattr(registry, "lifecycle_lock", RLock())
        self._node_live_validator = getattr(registry, "is_live", lambda _node_id: False)
        # Digests share the registry/broker lifecycle lock. Raw credentials
        # never enter registry descriptors, serialized state, or task payloads.
        self._node_token_digests: dict[str, str] = {}
        self._node_session_generations: dict[str, int] = {}
        self._enrollment_grants: dict[str, _EnrollmentGrant] = {}
        self._enrollment_audit: list[dict[str, Any]] = []
        self._trusted_devices: dict[str, _TrustedDevice] = {}
        configured_path = enrollment_state_path
        if configured_path is None:
            paths = getattr(getattr(self.mary, "config", None), "paths", None)
            runtime_path = getattr(paths, "runtime", None)
            if runtime_path is not None:
                configured_path = Path(runtime_path) / "node_enrollment.json"
        self._enrollment_state_path = (
            Path(configured_path) if configured_path is not None else None
        )
        self._load_enrollment_state()
        broker_kwargs = {
            "lifecycle_lock": self._node_lifecycle_lock,
            "live_node": self._node_live_validator,
        }
        broker_signature = inspect.signature(DeviceTaskBroker).parameters
        if "execution_policy" in broker_signature:
            broker_kwargs["execution_policy"] = self.enforce_execution_policy
        if "competence" in broker_signature:
            broker_kwargs["competence"] = getattr(self.mary, "competence", None)
        self.device_tasks = DeviceTaskBroker(**broker_kwargs)
        # Creator-supplied visual bytes stay inside bounded device tasks. Core
        # retains only ephemeral asset metadata + grounded description evidence.
        self.perception_assets = PerceptionAssetRegistry(capacity=128)
        self._perception_asset_tasks: dict[str, str] = {}
        # Explicit model trials keep only task→experiment linkage in process.
        # Durable experiment lineage stores content-free dispatch/outcome events;
        # prompts and generated trial text never enter that ledger.
        self._model_experiment_tasks: dict[str, str] = {}
        self._model_experiment_terminal_recorded: set[str] = set()
        # Ephemeral links bind process-local device tasks back to durable plan
        # and skill records. Device tasks themselves intentionally do not
        # survive Core restarts.
        self._continuity_task_links: dict[str, dict[str, str]] = {}
        try:
            if int(self.mary.executive_plans.status().get("running_steps", 0) or 0) > 0:
                self.mary.executive_plans.recover_running_steps()
        except Exception:
            # Plan recovery is subordinate to Core startup.
            pass
        self._last_engineering_task_id = ""
        self._last_engineering_proposal_id = ""
        self._last_engineering_node_id = ""
        self._last_engineering_validation_ok = False
        self._last_engineering_commit_sha = ""
        self.mary.engineering_dispatcher = self._engineering_action
        self._install_execution_policy()
        self._device_local_provider: DeviceLocalProvider | None = None
        self._device_ollama_provider: DeviceOllamaProvider | None = None
        self._device_llama_cpp_provider: DeviceLlamaCppProvider | None = None
        self._attach_device_local_provider()
        self._attach_device_ollama_provider()
        self._attach_device_llama_cpp_provider()
        self._sync_creator_lifecycle()

    def _engineering_route_ready(
        self,
        capability: str,
        *,
        preferred_node_id: str | None = None,
    ) -> tuple[bool, str]:
        preferred = str(preferred_node_id or "").strip()
        if preferred:
            candidates_fn = getattr(
                self.mary.node_registry,
                "executable_candidates",
                None,
            )
            candidates = (
                list(candidates_fn(capability))
                if callable(candidates_fn)
                else []
            )
            selected = next(
                (
                    node for node in candidates
                    if str(getattr(node, "node_id", "")) == preferred
                ),
                None,
            )
            if selected is None:
                return (
                    False,
                    f"The original engineering node {preferred} is not live/authorized for {capability}.",
                )
            return True, preferred

        route = dict(
            self.mary.node_registry.route_preview(
                capability,
                prefer_private=True,
                prefer_local=True,
            )
            or {}
        )
        if not route.get("available"):
            return False, f"No connected node advertises {capability}."
        if not route.get("execution_authorized"):
            node_id = str(route.get("selected_node_id") or "selected node")
            return (
                False,
                f"{node_id} has {capability} but local device permission is not enabled.",
            )
        return True, str(route.get("selected_node_id") or "")

    def _engineering_task_report(self, task: Any | None) -> str:
        if task is None:
            return "I do not have an active bounded engineering task."
        status = str(getattr(task, "status", "") or "unknown")
        capability = str(getattr(task, "capability", "") or "engineering")
        if status not in {"completed", "failed", "rejected", "expired"}:
            return (
                f"My engineering task {task.task_id} is {status} on "
                f"{task.selected_node_id}. I have not changed the repository."
            )
        if status != "completed":
            error = str(getattr(task, "error", "") or "no further detail")
            return f"Engineering task {task.task_id} ended as {status}: {error}"

        result = dict(getattr(task, "result", {}) or {})
        proposal_id = str(result.get("proposal_id") or "")
        if proposal_id:
            self._last_engineering_proposal_id = proposal_id
        summary = str(result.get("summary") or f"{capability} completed.")
        diff = str(result.get("diff") or "")
        if len(diff) > 6000:
            diff = diff[:6000].rstrip() + "\n...[diff truncated]"
        if capability == "engineering.repair.plan":
            if proposal_id:
                self._last_engineering_node_id = str(
                    getattr(task, "selected_node_id", "") or ""
                )
                self._last_engineering_validation_ok = False
                self._last_engineering_commit_sha = ""
                return (
                    f"{summary}\n\n{diff}\n\n"
                    "This is a proposal only; nothing has been written. "
                    "If you want me to apply this exact node-local proposal, say: apply that fix."
                )
            return summary
        if capability == "engineering.repo.apply":
            self._last_engineering_validation_ok = False
            self._last_engineering_commit_sha = ""
            return (
                f"{summary} The repository changed only on the selected engineering node. "
                "I did not commit, push, merge, or deploy anything. "
                "Verify it before committing by saying: verify that fix."
            )
        if capability in {
            "engineering.tests.targeted",
            "engineering.tests.full",
            "engineering.structure.verify",
        }:
            ok = bool(result.get("ok"))
            self._last_engineering_validation_ok = ok
            if ok:
                return (
                    f"{summary} Validation passed. "
                    "If you want one local commit containing only this verified repair, "
                    "say: commit that fix."
                )
            return f"{summary} Validation failed. I will not offer a commit for this repair."
        if capability == "engineering.git.commit":
            commit_sha = str(result.get("commit_sha") or "")
            if commit_sha:
                self._last_engineering_commit_sha = commit_sha
            return (
                f"{summary} Commit {commit_sha[:12] if commit_sha else 'created'} is local only. "
                "If you explicitly want me to publish this exact commit to main, say: push that fix. "
                "Pushing may trigger connected CI or production deployment."
            )
        if capability == "engineering.git.push":
            self._last_engineering_commit_sha = ""
            return (
                f"{summary} I did not force-push, merge, or run a separate deployment command."
            )
        return summary

    def _engineering_action(self, action: str, query: str = "") -> str:
        """Bridge Mary chat intent to typed node engineering tasks.

        Planning is non-mutating. Repository apply requires both an explicit
        creator phrase and the node-local engineering.repo.apply permission.
        """

        action = str(action or "").strip().lower()
        query = str(query or "").strip()

        if action == "status":
            task = (
                self.device_tasks.get(self._last_engineering_task_id)
                if self._last_engineering_task_id
                else None
            )
            return self._engineering_task_report(task)

        if action == "plan":
            ready, detail = self._engineering_route_ready("engineering.repair.plan")
            if not ready:
                return (
                    detail
                    + " Start the home node from the MaryV2 checkout, load a local model, "
                    "and allow engineering.repair.plan on that device."
                )
            task = self.device_tasks.enqueue(
                self.mary.node_registry,
                capability="engineering.repair.plan",
                intent=query or "Creator requested a bounded MaryV2 self-repair plan.",
                args={
                    "task": query or "Inspect MaryV2 for the issue the creator just described and propose the smallest cohesive fix.",
                    "max_files": 6,
                },
                requester_device_id="creator-chat",
            )
            self._last_engineering_task_id = task.task_id
            self._last_engineering_proposal_id = ""
            self._last_engineering_node_id = str(task.selected_node_id or "")
            self._last_engineering_validation_ok = False
            self._last_engineering_commit_sha = ""
            return (
                f"I queued bounded engineering task {task.task_id} on {task.selected_node_id}. "
                "The local model may inspect only the bounded repository workspace and return a proposal. "
                "Nothing can be written, committed, pushed, or deployed by this planning step. "
                "Ask me for engineering status when you want the result."
            )

        if action == "apply":
            plan_task = (
                self.device_tasks.get(self._last_engineering_task_id)
                if self._last_engineering_task_id
                else None
            )
            if plan_task is not None and getattr(plan_task, "status", "") == "completed":
                self._engineering_task_report(plan_task)
            proposal_id = self._last_engineering_proposal_id
            if not proposal_id:
                return (
                    "I do not have a completed engineering proposal to apply. "
                    "Ask me to fix myself first, then check engineering status."
                )
            ready, detail = self._engineering_route_ready(
                "engineering.repo.apply",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            if not ready:
                return (
                    detail
                    + " Repository writes stay disabled until you explicitly allow "
                    "engineering.repo.apply on that device."
                )
            task = self.device_tasks.enqueue(
                self.mary.node_registry,
                capability="engineering.repo.apply",
                intent="Creator explicitly approved the exact last engineering proposal in chat.",
                args={"proposal_id": proposal_id},
                requester_device_id="creator-chat",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            self._last_engineering_task_id = task.task_id
            # Proposal IDs are one-shot from Core's perspective. The node also
            # deletes the stored exact proposal after a successful apply.
            self._last_engineering_proposal_id = ""
            return (
                f"I queued the exact approved proposal as {task.task_id} on {task.selected_node_id}. "
                "The node will reject it if the source changed since the proposal. "
                "This does not commit, push, merge, or deploy."
            )

        if action == "test":
            full = "full" in query.casefold()
            capability = (
                "engineering.tests.full"
                if full
                else "engineering.structure.verify"
            )
            ready, detail = self._engineering_route_ready(
                capability,
                preferred_node_id=self._last_engineering_node_id or None,
            )
            if not ready:
                return (
                    detail
                    + f" Enable {capability} on the same engineering node to run this verification."
                )
            task = self.device_tasks.enqueue(
                self.mary.node_registry,
                capability=capability,
                intent=query or "Creator requested verification of the last engineering change.",
                args={},
                requester_device_id="creator-chat",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            self._last_engineering_task_id = task.task_id
            return (
                f"I queued {'the full deterministic test suite' if full else 'repository-structure verification'} "
                f"as {task.task_id} on {task.selected_node_id}. "
                "The node uses a typed runner in a disposable copied workspace, not a Core-supplied shell command."
            )

        if action == "commit":
            if not self._last_engineering_validation_ok:
                return (
                    "I will not create an engineering commit until the last applied repair "
                    "has passed verification. Say: verify that fix."
                )
            ready, detail = self._engineering_route_ready(
                "engineering.git.commit",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            if not ready:
                return (
                    detail
                    + " Enable engineering.git.commit on the same node if you want Mary "
                    "to create a local commit from the verified repair."
                )
            task = self.device_tasks.enqueue(
                self.mary.node_registry,
                capability="engineering.git.commit",
                intent="Creator explicitly requested one commit for the verified bounded repair.",
                args={"message": "MaryV2 bounded verified repair"},
                requester_device_id="creator-chat",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            self._last_engineering_task_id = task.task_id
            return (
                f"I queued a local commit as {task.task_id} on {task.selected_node_id}. "
                "It may include only the exact applied repair files and will refuse unrelated changes. "
                "Nothing is pushed yet."
            )

        if action == "push":
            commit_sha = self._last_engineering_commit_sha
            if not commit_sha:
                commit_task = (
                    self.device_tasks.get(self._last_engineering_task_id)
                    if self._last_engineering_task_id
                    else None
                )
                if commit_task is not None and getattr(commit_task, "status", "") == "completed":
                    self._engineering_task_report(commit_task)
                    commit_sha = self._last_engineering_commit_sha
            if not commit_sha:
                return (
                    "I do not have an immediately verified Mary engineering commit ready to publish. "
                    "Check engineering status after the commit finishes."
                )
            ready, detail = self._engineering_route_ready(
                "engineering.git.push",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            if not ready:
                return (
                    detail
                    + " Publishing also requires engineering.git.push permission and "
                    "MARY_ENGINEERING_PUSH_ENABLED=true on that same node."
                )
            task = self.device_tasks.enqueue(
                self.mary.node_registry,
                capability="engineering.git.push",
                intent=(
                    "Creator explicitly authorized publishing the exact last Mary engineering "
                    "commit to the node-controlled main remote."
                ),
                args={"commit_sha": commit_sha},
                requester_device_id="creator-chat",
                preferred_node_id=self._last_engineering_node_id or None,
            )
            self._last_engineering_task_id = task.task_id
            return (
                f"I queued publishing commit {commit_sha[:12]} as {task.task_id} on {task.selected_node_id}. "
                "The node allows only its configured remote/branch, never force-pushes, and requires a clean tree. "
                "A successful push may trigger connected CI or Railway deployment."
            )

        return "I do not recognize that bounded engineering action."

    def _attach_device_local_provider(self) -> None:
        """Expose one replaceable host-local runtime through provider local_device.

        The Core owns routing and Mary state. The connected device owns the
        runtime choice, concrete model, and local permission. Until a node
        advertises llm.local this provider simply reports unavailable, allowing
        the normal free-cloud fallback order to continue.
        """

        router = getattr(self.mary, "llm", None)
        registry = getattr(self.mary, "node_registry", None)
        register = getattr(router, "register_provider", None)
        if registry is None or not callable(register):
            return
        existing = None
        getter = getattr(router, "get_provider", None)
        if callable(getter):
            try:
                existing = getter("local_device")
            except Exception:
                existing = None
        self._device_local_provider = DeviceLocalProvider(
            registry,
            self.device_tasks,
            fallback_provider=existing,
        )
        register("local_device", self._device_local_provider)

    def _attach_device_ollama_provider(self) -> None:
        """Let remote Core treat a connected Ollama node as provider ``ollama``.

        The router remains the single LLM policy owner. This adapter only makes
        the already-existing Ollama route executable on a replaceable device
        node when the cloud host itself has no Ollama server.
        """

        router = getattr(self.mary, "llm", None)
        registry = getattr(self.mary, "node_registry", None)
        register = getattr(router, "register_provider", None)
        if registry is None or not callable(register):
            return
        existing = None
        getter = getattr(router, "get_provider", None)
        if callable(getter):
            try:
                existing = getter("ollama")
            except Exception:
                existing = None
        self._device_ollama_provider = DeviceOllamaProvider(
            registry,
            self.device_tasks,
            fallback_provider=existing,
        )
        register("ollama", self._device_ollama_provider)

    def _attach_device_llama_cpp_provider(self) -> None:
        """Expose a connected llama.cpp node through the existing provider route.

        The adapter is registered only when llama_cpp is an explicitly configured
        route member or MARY_DEVICE_LLAMA_CPP_ENABLED is true. This avoids
        replacing a local Core's direct llama.cpp provider accidentally.
        """
        router = getattr(self.mary, "llm", None)
        registry = getattr(self.mary, "node_registry", None)
        register = getattr(router, "register_provider", None)
        if registry is None or not callable(register):
            return
        route_text = " ".join([
            str(getattr(getattr(getattr(self.mary, "config", None), "llm", None), "provider", "")),
            *[str(x) for x in list(getattr(getattr(getattr(self.mary, "config", None), "llm", None), "fallback_providers", []) or [])],
        ]).casefold()
        explicit = os.getenv("MARY_DEVICE_LLAMA_CPP_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on", "enabled"}
        if not explicit and "llama_cpp" not in route_text:
            return
        self._device_llama_cpp_provider = DeviceLlamaCppProvider(registry, self.device_tasks)
        register("llama_cpp", self._device_llama_cpp_provider)

    def process_turn(self, request: TurnRequest | dict[str, Any]) -> TurnResponse:
        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        turn = request if isinstance(request, TurnRequest) else TurnRequest.from_dict(request)
        trace = current_turn_trace()
        if trace is not None:
            trace.set_turn_id(turn.turn_id)
            trace.set_conversation_id(turn.conversation_id)
        with observe_turn_stage("lifecycle_gate"):
            lifecycle = self.creator_lifecycle_status()
            if lifecycle.get("state") == "SLEEPING" and not lifecycle.get("offline"):
                # A creator-authenticated turn may wake only an already known
                # creator surface. Explicit OFFLINE remains a stronger hard gate.
                candidates = [
                    str(turn.surface_id or "").strip(),
                    str(turn.device_id or "").strip(),
                    str(turn.surface or "").strip(),
                ]
                active_surface_ids = [
                    str(item.get("surface_id") or "")
                    for item in list(lifecycle.get("surfaces") or [])
                    if str(item.get("surface_id") or "")
                ]
                if len(active_surface_ids) == 1:
                    candidates.append(active_surface_ids[0])
                for surface_id in candidates:
                    if not surface_id:
                        continue
                    try:
                        self.creator_surfaces.wake(surface_id)
                        lifecycle = self.creator_lifecycle_status()
                        break
                    except (KeyError, RuntimeError):
                        continue
            if lifecycle.get("state") not in {"ACTIVE", "IDLE"}:
                raise RuntimeError(
                    "Mary Core is sleeping or offline; an active authenticated creator surface is required."
                )

        with observe_turn_stage(
            "turn_lock_acquisition",
            failure_kind="lock_failure",
        ):
            self._turn_lock.acquire()
        try:
            # A lease can expire while a turn waits for the canonical writer
            # lock, so re-check at the actual application execution boundary.
            with observe_turn_stage("lifecycle_gate"):
                self.enforce_execution_policy("turn.execute")
            replay_digest = hashlib.sha256(
                json.dumps(
                    {
                        "text": turn.text,
                        "conversation_id": turn.conversation_id,
                        "device_id": turn.device_id,
                        "surface": turn.surface,
                        "surface_id": turn.surface_id,
                        "voice_input": turn.voice_input,
                        "requested_mode": turn.requested_mode,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            replay = self._turn_replays.get(turn.turn_id)
            if replay is not None:
                previous_digest, previous_response = replay
                if previous_digest != replay_digest:
                    raise ValueError(
                        "turn_id was already used for a different turn request."
                    )
                self._turn_replays.move_to_end(turn.turn_id)
                if trace is not None:
                    trace.mark_replayed()
                    trace.record(
                        "application_turn",
                        status="skipped",
                        elapsed_ms=0.0,
                        outcome="replayed",
                    )
                payload = previous_response.to_dict()
                payload["request_id"] = trace.request_id if trace is not None else ""
                return TurnResponse(**payload)

            before = self._state_fingerprint()
            if turn.requested_mode:
                self.mary.engagement.set_mode(turn.requested_mode)

            pipeline_started = monotonic()
            with observe_turn_stage("application_turn"):
                lifecycle = self.creator_lifecycle_status()
                active_surface = {}
                requested_surface_id = str(turn.surface_id or "").strip()
                if requested_surface_id:
                    active_surface = next(
                        (
                            dict(item)
                            for item in list(lifecycle.get("surfaces") or [])
                            if str(item.get("surface_id") or "") == requested_surface_id
                        ),
                        {},
                    )
                presentation_capabilities = dict(
                    active_surface.get("presentation_capabilities") or {}
                )
                application_metadata = {
                        "surface": turn.surface or "client",
                        "surface_id": requested_surface_id or None,
                        "presentation_capabilities": presentation_capabilities,
                        "transport": "core",
                        "conversation_id": turn.conversation_id,
                        "device_id": turn.device_id,
                        "requested_mode": turn.requested_mode,
                        "voice_input": bool(turn.voice_input),
                        "client_local_time": turn.client_local_time,
                }
                application_run = self.application.run
                manager = getattr(self.mary, "performance_context", None)
                previous_performance_mode = str(
                    getattr(manager, "mode", "private") or "private"
                )
                scoped_performance_mode = self._surface_performance_modes.get(
                    str(turn.device_id or "")
                )
                if scoped_performance_mode and callable(getattr(manager, "set_mode", None)):
                    manager.set_mode(scoped_performance_mode)
                try:
                    if "turn_id" in inspect.signature(application_run).parameters:
                        result = application_run(
                            turn.text,
                            turn_id=turn.turn_id,
                            metadata=application_metadata,
                        )
                    else:
                        result = application_run(
                            turn.text,
                            metadata=application_metadata,
                        )
                finally:
                    if scoped_performance_mode and callable(getattr(manager, "set_mode", None)):
                        manager.set_mode(previous_performance_mode)
            if trace is not None:
                trace.set_turn_id(result.turn_id)
            pipeline_ms = (monotonic() - pipeline_started) * 1000.0
            if not result.success:
                raise RuntimeError(result.error or "Mary's canonical turn pipeline failed.")

            after = self._state_fingerprint()
            if trace is not None:
                trace.record(
                    "persistence",
                    status="success",
                    elapsed_ms=0.0,
                    outcome=(
                        "durable_state_changed"
                        if before != after
                        else "durable_state_unchanged"
                    ),
                )
            conversation = self.conversation_status()
            engagement = dict(conversation.get("engagement", {}) or {})
            last_plan = dict(engagement.get("last_plan", {}) or {})
            response_text = str(result.output or "")

            response = TurnResponse(
                response=response_text,
                conversation_id=turn.conversation_id,
                turn_id=str(result.turn_id or ""),
                request_id=trace.request_id if trace is not None else "",
                effective_mode=str(last_plan.get("effective_mode") or engagement.get("mode") or "adaptive"),
                provenance=self._provenance(result),
                state_changes=self._state_changes(before, after),
                conversation_state=conversation,
                display_hints=self._display_hints(
                    result,
                    pipeline_ms=pipeline_ms,
                ),
            )
            self._turn_replays[turn.turn_id] = (replay_digest, response)
            self._turn_replays.move_to_end(turn.turn_id)
            while len(self._turn_replays) > self._turn_replay_capacity:
                self._turn_replays.popitem(last=False)
            return response
        finally:
            self._turn_lock.release()

    def record_turn_trace(self, trace: dict[str, Any]) -> None:
        """Retain a small content-free diagnostic window for this Core process."""

        with self._turn_trace_lock:
            self._recent_turn_traces.append(_json_safe(trace))

    def recent_turn_traces(self, limit: int = 40) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(40, int(limit)))
        with self._turn_trace_lock:
            items = list(self._recent_turn_traces)[-bounded_limit:]
        return [deepcopy(item) for item in items]

    def query_turn_traces(
        self,
        *,
        request_id: str | None = None,
        turn_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Query the bounded in-memory trace window by safe causal IDs."""

        from mary.runtime.turn_observability import trace_correlation_id

        safe_request_id = (
            trace_correlation_id(request_id, prefix="request")
            if request_id not in (None, "")
            else ""
        )
        safe_turn_id = (
            trace_correlation_id(turn_id, prefix="turn")
            if turn_id not in (None, "")
            else ""
        )
        bounded_limit = max(1, min(40, int(limit)))
        with self._turn_trace_lock:
            matches = [
                item for item in reversed(self._recent_turn_traces)
                if (not safe_request_id or item.get("request_id") == safe_request_id)
                and (not safe_turn_id or item.get("turn_id") == safe_turn_id)
            ][:bounded_limit]
        return [deepcopy(item) for item in matches]

    def health(self) -> dict[str, Any]:
        return {
            "ok": not self._closed,
            "service": self.identity.service,
            "protocol_version": self.identity.protocol_version,
            "architecture": self.identity.mary_architecture,
            "instance_id": self.instance_id,
            "uptime_seconds": round(max(0.0, monotonic() - self.started_monotonic), 2),
        }

    def create_durable_backup(self) -> dict[str, Any]:
        """Create and verify one protected, allowlisted durable-state snapshot."""
        configured = str(os.getenv("MARY_BACKUP_DIR", "") or "").strip()
        if not configured:
            raise RuntimeError(
                "MARY_BACKUP_DIR must identify a protected backup location."
            )
        paths = getattr(getattr(self.mary, "config", None), "paths", None)
        data_root = getattr(paths, "data", None)
        if data_root is None:
            raise RuntimeError("Canonical Mary data root is unavailable.")
        sourcebook = getattr(self.mary, "character_sourcebook", None)
        if sourcebook is None:
            sourcebook = getattr(self.mary, "sourcebook", None)

        # Turns, lifecycle changes, and node enrollment writes are the durable
        # writers owned by this service. Holding all three locks makes the file
        # set stable without mutating canonical state merely to take a backup.
        with self._turn_lock:
            with self._creator_lifecycle_lock:
                with self._node_lifecycle_lock:
                    archive = create_backup(
                        Path(data_root),
                        Path(configured),
                        sourcebook=sourcebook,
                    )
                    if archive is None:
                        raise RuntimeError("No canonical durable state exists to back up.")
                    manifest = inspect_backup(archive)
        return backup_public_report(archive, manifest)

    def durable_state_status(self) -> dict[str, Any]:
        """Return content-free durable fingerprints for pre/post operations."""
        paths = getattr(getattr(self.mary, "config", None), "paths", None)
        data_root = getattr(paths, "data", None)
        if data_root is None:
            raise RuntimeError("Canonical Mary data root is unavailable.")
        sourcebook = getattr(self.mary, "character_sourcebook", None)
        with self._turn_lock:
            with self._creator_lifecycle_lock:
                with self._node_lifecycle_lock:
                    fingerprint = durable_fingerprint(
                        Path(data_root),
                        sourcebook=sourcebook,
                    )
        return {
            **durable_public_report(fingerprint),
            "core_instance_id": self.instance_id,
            "uptime_seconds": round(
                max(0.0, monotonic() - self.started_monotonic),
                2,
            ),
        }

    @staticmethod
    def _validate_continuity_recovery_payload(
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Validate imported continuity without returning or logging its prose."""

        normalized = normalize_recovery_payload(payload)
        for name in ("memory", "relationship"):
            encoded = (
                json.dumps(
                    normalized[name],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                )
                + "\n"
            ).encode("utf-8")
            # Reuse canonical durable-state validation, including recursive
            # credential-like key rejection. Recovery is continuity only.
            validate_json_state_payload(encoded)
        return normalized

    def preview_continuity_recovery(
        self,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Return a content-free merge plan for older creator-owned continuity."""

        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        normalized = self._validate_continuity_recovery_payload(payload)
        paths = getattr(getattr(self.mary, "config", None), "paths", None)
        data_root = getattr(paths, "data", None)
        if data_root is None:
            raise RuntimeError("Canonical Mary data root is unavailable.")
        sourcebook = getattr(self.mary, "character_sourcebook", None)

        with self._turn_lock:
            fingerprint = durable_fingerprint(
                Path(data_root),
                sourcebook=sourcebook,
            )
            plan = build_recovery_plan(self.mary, normalized)

        return _json_safe({
            "ok": True,
            "format": RECOVERY_FORMAT,
            "plan": plan,
            "expected_durable_state_fingerprint": fingerprint[
                "durable_state_fingerprint"
            ],
            "core_instance_id": self.instance_id,
            "backup_ready": bool(str(os.getenv("MARY_BACKUP_DIR", "") or "").strip()),
            "apply_confirmation": "MERGE_LOCAL_CONTINUITY",
            "mutated": False,
        })

    def apply_continuity_recovery(
        self,
        payload: dict[str, Any] | None,
        *,
        expected_fingerprint: str,
        confirmation: str,
    ) -> dict[str, Any]:
        """Merge reviewed local continuity after backup and optimistic locking."""

        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        if str(confirmation or "") != "MERGE_LOCAL_CONTINUITY":
            raise PermissionError(
                "Continuity recovery requires the exact creator confirmation."
            )
        expected = str(expected_fingerprint or "").strip()
        if len(expected) != 64:
            raise ValueError("expected durable-state fingerprint is invalid")

        normalized = self._validate_continuity_recovery_payload(payload)
        paths = getattr(getattr(self.mary, "config", None), "paths", None)
        data_root = getattr(paths, "data", None)
        if data_root is None:
            raise RuntimeError("Canonical Mary data root is unavailable.")
        if getattr(self.mary.memory, "storage_path", None) is None:
            raise RuntimeError("Canonical memory persistence is unavailable.")
        if getattr(self.mary.relationship, "path", None) is None:
            raise RuntimeError("Canonical relationship persistence is unavailable.")
        sourcebook = getattr(self.mary, "character_sourcebook", None)

        with self._turn_lock:
            current = durable_fingerprint(
                Path(data_root),
                sourcebook=sourcebook,
            )
            if current["durable_state_fingerprint"] != expected:
                raise RuntimeError(
                    "Canonical durable state changed after preview; run preview again."
                )

            # Refuse to mutate unless the normal protected canonical backup
            # policy succeeds first.
            backup = self.create_durable_backup()
            snapshot = capture_continuity_state(self.mary)

            try:
                result = apply_recovery_payload(self.mary, normalized)
                memory_saved = bool(self.mary.memory.save())
                if not memory_saved:
                    raise RuntimeError(
                        "Canonical memory refused the recovery write."
                    )
                self.mary.relationship.save()
            except Exception:
                # Roll back live objects and rewrite the pre-merge state. The
                # protected backup remains available even if rollback itself
                # encounters an infrastructure failure.
                restore_continuity_state(self.mary, snapshot)
                try:
                    self.mary.memory.save()
                finally:
                    self.mary.relationship.save()
                raise

            post = durable_fingerprint(
                Path(data_root),
                sourcebook=sourcebook,
            )
            residual = build_recovery_plan(self.mary, normalized)
            if int(residual.get("total_additions", 0) or 0) != 0:
                raise RuntimeError(
                    "Continuity recovery persisted but post-merge verification "
                    "still reports unapplied additions."
                )
            return _json_safe({
                "ok": True,
                "format": RECOVERY_FORMAT,
                "mutated": True,
                "merge": result,
                "post_merge_verification": {
                    "total_additions": 0,
                    "total_duplicates": int(
                        residual.get("total_duplicates", 0) or 0
                    ),
                    "total_id_collisions": int(
                        residual.get("total_id_collisions", 0) or 0
                    ),
                    "conflicts": dict(residual.get("conflicts", {}) or {}),
                },
                "backup": backup,
                "before_durable_state_fingerprint": expected,
                "after_durable_state_fingerprint": post[
                    "durable_state_fingerprint"
                ],
                "core_instance_id": self.instance_id,
            })

    def execution_allowed(self, *_args: Any, **_kwargs: Any) -> bool:
        """Policy callback for optional execution owners; identity stays in Core."""
        return not self._closed and self.creator_lifecycle_status()["state"] in {"ACTIVE", "IDLE"}

    def enforce_execution_policy(self, *_args: Any, **_kwargs: Any) -> None:
        """Raise at optional LLM/tool/task execution boundaries when gated."""
        if not self.execution_allowed():
            raise RuntimeError("Mary Core is sleeping or offline; wake a creator surface first.")

    def _install_execution_policy(self) -> None:
        tools = getattr(self.mary, "tools", None)
        for owner in (
            getattr(self.mary, "llm", None),
            getattr(tools, "registry", tools),
        ):
            for name in ("set_execution_policy", "set_execution_policy_callback"):
                setter = getattr(owner, name, None)
                if callable(setter):
                    setter(self.enforce_execution_policy)
                    break

    def _sync_creator_lifecycle(self) -> dict[str, Any]:
        with self._creator_lifecycle_lock:
            lifecycle = self.creator_surfaces.status()
            autonomy = getattr(self.mary, "autonomy", None)
            autonomy_status = getattr(autonomy, "status", None)
            autonomy_status_value = str(
                getattr(autonomy_status, "value", autonomy_status or "")
            ).lower()
            realtime = getattr(self.mary, "realtime", None)
            attention = getattr(realtime, "attention", None)
            gated = lifecycle["state"] in {"SLEEPING", "OFFLINE"}
            if gated:
                pause_attention = getattr(attention, "pause", None)
                if callable(pause_attention):
                    pause_attention("creator_lifecycle")
            else:
                wake_attention = getattr(attention, "wake", None)
                if callable(wake_attention):
                    wake_attention()
            if (
                gated
                and not self._autonomy_paused_by_sleep
                and autonomy_status_value == "running"
            ):
                pause = getattr(autonomy, "pause", None)
                if callable(pause):
                    pause()
                    self._autonomy_paused_by_sleep = True
            elif not gated and self._autonomy_paused_by_sleep:
                resume = getattr(autonomy, "resume", None)
                if callable(resume) and autonomy_status_value == "paused":
                    resume()
                self._autonomy_paused_by_sleep = False
            lifecycle["autonomy_paused_by_sleep"] = self._autonomy_paused_by_sleep
            attention_snapshot = getattr(attention, "snapshot", None)
            if callable(attention_snapshot):
                try:
                    lifecycle["attention_paused_by_sleep"] = bool(
                        attention_snapshot().get("paused")
                    )
                except Exception:
                    lifecycle["attention_paused_by_sleep"] = gated
            self._schedule_creator_lifecycle_check_locked(
                lifecycle.get("next_transition_seconds")
            )
            return lifecycle

    def _schedule_creator_lifecycle_check_locked(
        self,
        delay_seconds: float | None,
    ) -> None:
        current = self._creator_lifecycle_timer
        if current is not None:
            current.cancel()
            self._creator_lifecycle_timer = None
        if self._closed or delay_seconds is None:
            return
        timer = Timer(
            max(0.01, float(delay_seconds) + 0.005),
            self._scheduled_creator_lifecycle_check,
        )
        timer.daemon = True
        self._creator_lifecycle_timer = timer
        timer.start()

    def _scheduled_creator_lifecycle_check(self) -> None:
        try:
            self._sync_creator_lifecycle()
        except Exception:
            # The timer is a best-effort state observer. Execution boundaries
            # still synchronously enforce the same lifecycle policy.
            return

    def creator_lifecycle_status(self) -> dict[str, Any]:
        return _json_safe(self._sync_creator_lifecycle())

    def register_creator_surface(self, request: CreatorSurfaceRequest | dict[str, Any]) -> dict[str, Any]:
        model = request if isinstance(request, CreatorSurfaceRequest) else CreatorSurfaceRequest.from_dict(request)
        self.creator_surfaces.register(
            model.surface_id,
            visible=True if model.visible is None else model.visible,
            foreground=True if model.foreground is None else model.foreground,
            lease_seconds=model.lease_seconds,
            presentation_capabilities=model.presentation_capabilities,
        )
        return {
            **self.creator_lifecycle_status(),
            "surface_id": model.surface_id,
            "handshake": build_connected_session_handshake(
                self,
                peer_id=model.surface_id,
                peer_kind="creator_surface",
            ),
        }

    def renew_creator_surface(self, request: CreatorSurfaceRequest | dict[str, Any]) -> dict[str, Any]:
        model = request if isinstance(request, CreatorSurfaceRequest) else CreatorSurfaceRequest.from_dict(request)
        self.creator_surfaces.renew(
            model.surface_id,
            visible=model.visible,
            foreground=model.foreground,
            activity=model.activity,
            lease_seconds=model.lease_seconds,
            presentation_capabilities=model.presentation_capabilities,
        )
        return {**self.creator_lifecycle_status(), "surface_id": model.surface_id}

    def update_creator_visibility(self, request: CreatorSurfaceRequest | dict[str, Any]) -> dict[str, Any]:
        model = request if isinstance(request, CreatorSurfaceRequest) else CreatorSurfaceRequest.from_dict(request)
        if model.visible is None:
            raise ValueError("visible is required.")
        self.creator_surfaces.update_visibility(
            model.surface_id,
            model.visible,
            foreground=model.foreground,
        )
        return {**self.creator_lifecycle_status(), "surface_id": model.surface_id}

    def disconnect_creator_surface(self, request: CreatorSurfaceRequest | dict[str, Any]) -> dict[str, Any]:
        model = request if isinstance(request, CreatorSurfaceRequest) else CreatorSurfaceRequest.from_dict(request)
        self.creator_surfaces.disconnect(model.surface_id)
        return {**self.creator_lifecycle_status(), "surface_id": model.surface_id}

    def wake_creator_surfaces(self, request: CreatorSurfaceRequest | dict[str, Any]) -> dict[str, Any]:
        model = request if isinstance(request, CreatorSurfaceRequest) else CreatorSurfaceRequest.from_dict(request)
        self.creator_surfaces.wake(model.surface_id)
        return {**self.creator_lifecycle_status(), "surface_id": model.surface_id}

    def set_creator_offline(self, request: CreatorOfflineRequest | dict[str, Any] | bool = True) -> dict[str, Any]:
        if isinstance(request, bool):
            offline = request
        else:
            model = request if isinstance(request, CreatorOfflineRequest) else CreatorOfflineRequest.from_dict(request)
            offline = model.offline
        self.creator_surfaces.set_offline(offline)
        return self.creator_lifecycle_status()

    def state(self) -> dict[str, Any]:
        mind = getattr(self.mary, "mind", None)
        retrieval = getattr(mind, "retrieval", None)
        perception = getattr(self.mary, "perception_director", None)

        compute_fabric = self.compute_fabric_status()
        return _json_safe({
            "core": self.health(),
            "mary_lifecycle": self.creator_lifecycle_status(),
            "creator_lifecycle": self.creator_lifecycle_status(),
            "mary": self.mary.live_state(runtime_status="idle"),
            "runtime": self.application.state.to_dict(),
            "environment": self.mary.runtime_environment.snapshot(),
            "nodes": compute_fabric.get("nodes", {}),
            "compute_fabric": compute_fabric,
            "mind": (
                mind.status()
                if callable(getattr(mind, "status", None))
                else {"enabled": False}
            ),
            "retrieval": (
                retrieval.status()
                if callable(getattr(retrieval, "status", None))
                else {"enabled": False}
            ),
            "perception": (
                perception.snapshot()
                if callable(getattr(perception, "snapshot", None))
                else {"enabled": False}
            ),
            "performance_context": (
                self.mary.performance_context.status()
                if callable(getattr(getattr(self.mary, "performance_context", None), "status", None))
                else {"mode": "private", "enabled": False}
            ),
            "performance_hardening": (
                self.mary.performance_hardening.snapshot()
                if callable(getattr(getattr(self.mary, "performance_hardening", None), "snapshot", None))
                else {"enabled": False}
            ),
            "character": {
                "sourcebook": (
                    self.mary.character_sourcebook.snapshot()
                    if callable(getattr(getattr(self.mary, "character_sourcebook", None), "snapshot", None))
                    else {"enabled": False}
                ),
                "evaluation": (
                    self.mary.character_evaluation.snapshot()
                    if callable(getattr(getattr(self.mary, "character_evaluation", None), "snapshot", None))
                    else {"enabled": False}
                ),
            },
            "root_authority": (
                self.mary.root_authority.snapshot(self.mary)
                if callable(getattr(getattr(self.mary, "root_authority", None), "snapshot", None))
                else {}
            ),
            "training": self.mary.training_feedback.status() if hasattr(self.mary, "training_feedback") else {},
            "experiential_continuity": (
                self.mary.experiential_continuity.status()
                if callable(getattr(getattr(self.mary, "experiential_continuity", None), "status", None))
                else {"enabled": False}
            ),
            "creative_services": (
                self.mary.creative_services.snapshot()
                if callable(getattr(getattr(self.mary, "creative_services", None), "snapshot", None))
                else {}
            ),
            "production": (
                self.application.ecosystem.production.snapshot()
                if hasattr(getattr(self.application, "ecosystem", None), "production")
                else {}
            ),
            "integration": self.integration_status(),
        })

    def integration_status(self) -> dict[str, Any]:
        """Return identity wiring plus executable runtime readiness."""
        from mary.runtime.integration_graph import build_integration_graph
        from mary.runtime.wiring_audit import build_runtime_wiring_audit

        graph = build_integration_graph(
            application=self.application,
            service=self,
        )
        runtime = build_runtime_wiring_audit(
            application=self.application,
            service=self,
        )
        return _json_safe({
            **graph,
            "runtime": runtime,
            "healthy": bool(graph.get("healthy")) and bool(runtime.get("healthy")),
            "operational": bool(runtime.get("operational")),
        })

    def production_jobs(self, production_id: str) -> dict[str, Any]:
        """Compile a canonical production project into non-executing capability jobs."""
        return _json_safe(self.application.ecosystem.production.jobs(
            str(production_id or ""),
            node_registry=getattr(self.mary, "node_registry", None),
            service_registry=getattr(self.mary, "creative_services", None),
        ))

    def compute_fabric_status(self) -> dict[str, Any]:
        """Return one display-safe view of engines, routes, nodes, and task flow.

        The view deliberately combines observability without combining
        authority: Core still owns Mary state, the LLM router owns model policy,
        and device nodes remain permission-bounded executors.
        """

        router = getattr(self.mary, "llm", None)
        routing_status = getattr(router, "routing_status", None)
        routing = routing_status() if callable(routing_status) else {}
        registry = getattr(self.mary, "node_registry", None)
        nodes = registry.snapshot() if callable(getattr(registry, "snapshot", None)) else {}
        tasks = self.device_tasks.snapshot()
        local_route = {}
        ollama_route = {}
        llama_cpp_route = {}
        if registry is not None:
            preview = getattr(registry, "route_preview", None)
            if callable(preview):
                def _safe_preview(capability: str) -> dict[str, Any]:
                    try:
                        return dict(preview(capability) or {})
                    except Exception:
                        # Capability-route diagnostics are advisory. Older
                        # registries/test doubles may know only llm.ollama;
                        # a missing newer route must never break Core state.
                        return {}

                local_route = _safe_preview("llm.local")
                ollama_route = _safe_preview("llm.ollama")
                llama_cpp_route = _safe_preview("llm.llama_cpp")
        capability_routes = {
            "llm.local": local_route,
            "llm.ollama": ollama_route,
            "llm.llama_cpp": llama_cpp_route,
        }
        try:
            model_execution = build_model_execution_fabric(
                router,
                capability_routes=capability_routes,
            )
        except Exception as exc:
            # Model-execution suitability is advisory observability only. It
            # must never make canonical Core state unavailable.
            model_execution = {
                "version": "13.35",
                "status": "degraded",
                "error_type": type(exc).__name__,
                "authority": "planning_and_observability_only",
                "policy": (
                    "Advisory model-fabric diagnostics failed; canonical Core "
                    "state, routing, memory, relationship, and node authority "
                    "remain available."
                ),
            }
        return _json_safe({
            "routing": routing,
            "nodes": nodes,
            "tasks": tasks,
            "capability_routes": capability_routes,
            "model_execution": model_execution,
            "private_route_ready": bool(ollama_route.get("available")),
            "authority": "mary_core",
            "policy": (
                "Capability availability is not execution authorization and never "
                "transfers Mary identity, relationship, memory, or agency ownership."
            ),
        })

    def dashboard_status(self) -> dict[str, Any]:
        """Return the existing display-safe dashboard from canonical Mary."""

        from mary.desktop.dashboard import build_desktop_dashboard_state

        try:
            payload = build_desktop_dashboard_state(
                self.mary,
                runtime_status="idle",
            )
        except Exception:
            payload = {"live": self.mary.live_state(runtime_status="idle")}

        ecosystem = getattr(self.application, "ecosystem", None)
        workspace_snapshot = getattr(ecosystem, "workspace_snapshot", None)
        payload["ecosystem"] = (
            workspace_snapshot()
            if callable(workspace_snapshot)
            else {}
        )
        state = self.state()
        payload["mind"] = state.get("mind", {})
        payload["realtime"] = self.conversation_status().get("realtime", {})
        payload["nodes"] = state.get("nodes", {})
        payload["compute_fabric"] = state.get("compute_fabric", {})
        payload["retrieval"] = state.get("retrieval", {})
        payload["perception"] = state.get("perception", {})
        payload["performance_context"] = state.get("performance_context", {})
        payload["performance_hardening"] = state.get("performance_hardening", {})
        payload["training"] = state.get("training", {})
        payload["experiential_continuity"] = state.get("experiential_continuity", {})
        try:
            from mary.runtime.system_fabric import build_system_fabric_projection
            payload["system_fabric"] = build_system_fabric_projection(
                self.application,
                service=self,
            )
        except Exception as exc:
            payload["system_fabric"] = {
                "version": "1",
                "available": False,
                "error_type": type(exc).__name__,
                "authority": {"projection": "read_only"},
            }
        payload["production"] = state.get("production", {})
        payload["integration"] = state.get("integration", {})
        payload["mary_lifecycle"] = state.get("mary_lifecycle", {})
        payload["creator_lifecycle"] = state.get("creator_lifecycle", {})
        return _json_safe(payload)

    def memory_status(self) -> dict[str, Any]:
        lifecycle = getattr(self.mary, "memory_lifecycle_status", None)
        if callable(lifecycle):
            return _json_safe(lifecycle())
        return _json_safe(self.mary.memory.status())

    def conversation_status(self) -> dict[str, Any]:
        dialogue = getattr(
            self.mary,
            "dialogue",
            None,
        )
        session_status = getattr(
            dialogue,
            "session_status",
            None,
        )

        return _json_safe({
            "engagement": self.mary.engagement.status(),
            "dialogue": (
                session_status()
                if callable(session_status)
                else {}
            ),
            "realtime": self.mary.realtime.status(),
        })

    def growth_status(self) -> dict[str, Any]:
        return _json_safe(self.mary.growth.status())

    def _observe_node_world_state(
        self,
        node: Any,
        *,
        connected: bool,
        source: str,
    ) -> None:
        """Project verified node/runtime state into Mary's evidence world model.

        The node registry remains the operational owner. WorldModel receives a
        durable evidence projection so Mary can reason across restarts without
        pretending that a stale node is currently live.
        """

        if node is None:
            return
        try:
            node_id = str(getattr(node, "node_id", "") or "").strip()
            if not node_id:
                return
            display_name = str(getattr(node, "display_name", "") or node_id)
            self.mary.world_model.upsert_entity(
                label=node_id,
                entity_type="compute_node",
                aliases=(display_name,),
                source=source,
                authority="runtime",
                confidence=1.0,
                metadata={
                    "host_type": str(getattr(node, "host_type", "") or ""),
                    "platform": str(getattr(node, "platform", "") or ""),
                    "local": bool(getattr(node, "local", False)),
                },
            )
            self._observe_runtime_belief(
                subject=node_id,
                predicate="connected",
                value=bool(connected),
                source=source,
            )
            capabilities = sorted(
                str(name)
                for name, descriptor in dict(getattr(node, "capabilities", {}) or {}).items()
                if bool(getattr(descriptor, "available", True))
            )
            self._observe_runtime_belief(
                subject=node_id,
                predicate="available_capabilities",
                value=capabilities,
                source=source,
            )
        except Exception:
            # World-model projection must never break node enrollment/liveness.
            return

    def _observe_runtime_belief(
        self,
        *,
        subject: str,
        predicate: str,
        value: Any,
        source: str,
    ) -> None:
        try:
            current = list(
                self.mary.world_model.current_beliefs(
                    subject=subject,
                    predicate=predicate,
                )
            )
            if current and any(
                self.mary.world_model._value_key(item.value)
                == self.mary.world_model._value_key(value)
                for item in current
            ):
                return
            self.mary.world_model.observe(
                subject=subject,
                predicate=predicate,
                value=value,
                source=source,
                belief_type="observation",
                confidence=1.0,
                authority="runtime",
                verification="verified",
                supersede_current=bool(current),
                evidence_ids=(f"runtime:{subject}:{predicate}",),
            )
        except Exception:
            return

    def _record_task_replay(self, task: Any) -> None:
        """Capture structural device-task outcome for replay/skill learning."""

        try:
            capability = str(getattr(task, "capability", "") or "").strip()
            status = str(getattr(task, "status", "") or "").strip().lower()
            result = dict(getattr(task, "result", {}) or {})
            success = bool(
                status == "completed"
                and result.get("ok", True) is not False
            )
            summary = str(
                result.get("summary")
                or result.get("finish_reason")
                or (
                    f"{capability} completed"
                    if success
                    else f"{capability} ended as {status}"
                )
            )
            public_steps = [
                f"dispatch typed capability {capability}",
                f"receive terminal node status {status}",
            ]
            verification = ["node-scoped task completion received by Mary Core"]
            if capability.startswith("engineering.tests.") or capability == "engineering.structure.verify":
                verification.append("typed repository validation result")
            if capability.startswith("engineering."):
                public_steps.append("preserve repository authority/permission boundary")

            self.mary.experience_replay.record_episode(
                source_task_id=str(getattr(task, "task_id", "") or ""),
                root_task_id=str(getattr(task, "root_task_id", "") or ""),
                capability=capability,
                operation=str(getattr(task, "operation", "") or "general"),
                objective=f"Typed capability task: {capability}",
                node_id=str(getattr(task, "selected_node_id", "") or ""),
                status=status,
                success=success,
                # A typed terminal result verifies the structural procedure,
                # not the truth/content of a model answer.
                verified=success,
                public_steps=public_steps,
                verification=verification,
                evidence_ids=(str(getattr(task, "task_id", "") or ""),),
                tags=(
                    capability.split(".", 1)[0] if capability else "capability",
                    str(getattr(task, "operation", "") or "general"),
                ),
                outcome_summary=summary,
                attempt=int(getattr(task, "attempt", 1) or 1),
            )
            self.mary.experience.record(
                kind="capability_outcome",
                summary=(
                    f"{capability} on {getattr(task, 'selected_node_id', '')} "
                    f"ended as {status}."
                ),
                source="device_task_broker",
                importance=0.72 if success else 0.82,
                tags=(
                    "capability_task",
                    "success" if success else "failure",
                    capability.split(".", 1)[0] if capability else "capability",
                ),
                task_id=str(getattr(task, "task_id", "") or ""),
            )
            competence_node_id = str(
                getattr(task, "selected_node_id", "") or ""
            )
            implementation_fingerprint = str(
                getattr(task, "implementation_fingerprint", "") or ""
            ).strip().lower()[:64]
            if not implementation_fingerprint:
                try:
                    from mary.distributed.capabilities import (
                        capability_implementation_fingerprint,
                    )

                    node = self.mary.node_registry.get(competence_node_id)
                    descriptor = (
                        node.capabilities.get(capability.casefold())
                        if node is not None
                        else None
                    )
                    implementation_fingerprint = (
                        capability_implementation_fingerprint(descriptor)
                    )
                except Exception:
                    implementation_fingerprint = ""
            self.mary.competence.record(
                capability=capability,
                operation=str(getattr(task, "operation", "") or "general"),
                node_id=competence_node_id,
                success=success,
                verified=success,
                evidence_ids=(str(getattr(task, "task_id", "") or ""),),
                result=summary,
                implementation_fingerprint=implementation_fingerprint,
            )
            # Terminal capability work is the natural low-frequency trigger
            # for replay consolidation. It may create review candidates, never
            # approve a skill or grant new execution permission automatically.
            self.mary.experiential_continuity.maintenance()
        except Exception:
            # Learning evidence is subordinate to the completed task protocol.
            return

    def _settle_continuity_task_link(self, task: Any) -> None:
        """Close durable plan/skill evidence linked to one terminal device task.

        DeviceTaskBroker remains the execution owner. This method only projects
        terminal evidence into durable continuity owners and must never change
        the task protocol's success/failure result.
        """

        task_id = str(getattr(task, "task_id", "") or "")
        if not task_id:
            return
        link = self._continuity_task_links.pop(task_id, None)
        if not link:
            return

        status = str(getattr(task, "status", "") or "").strip().lower()
        result = dict(getattr(task, "result", {}) or {})
        success = bool(status == "completed" and result.get("ok", True) is not False)
        capability = str(getattr(task, "capability", "") or "").strip()
        operation = str(getattr(task, "operation", "") or "general").strip().lower()
        node_id = str(getattr(task, "selected_node_id", "") or "")
        summary = str(
            result.get("summary")
            or result.get("finish_reason")
            or getattr(task, "error", "")
            or (f"{capability} completed" if success else f"{capability} ended as {status}")
        )[:1200]
        review_id = str(link.get("review_id") or "").strip()
        evidence = tuple(
            item for item in (task_id, review_id)
            if item
        )
        implementation_fingerprint = str(
            getattr(task, "implementation_fingerprint", "") or ""
        ).strip().lower()[:64]
        if not implementation_fingerprint:
            try:
                from mary.distributed.capabilities import (
                    capability_implementation_fingerprint,
                )

                node = self.mary.node_registry.get(node_id)
                descriptor = (
                    node.capabilities.get(capability.casefold())
                    if node is not None
                    else None
                )
                implementation_fingerprint = (
                    capability_implementation_fingerprint(descriptor)
                )
            except Exception:
                implementation_fingerprint = ""

        plan_id = str(link.get("plan_id") or "")
        step_id = str(link.get("step_id") or "")
        verification_required = False
        if plan_id and step_id:
            try:
                linked_step = self.mary.executive_plans.get_step(plan_id, step_id)
                verification_required = bool(
                    list(getattr(linked_step, "verification", ()) or ())
                )
            except Exception:
                verification_required = False

        explicit_verification = result.get("verification_passed")
        if not isinstance(explicit_verification, bool):
            explicit_verification = result.get("verified")
        if not isinstance(explicit_verification, bool):
            raw_verification = result.get("verification")
            if isinstance(raw_verification, dict):
                verdict = str(
                    raw_verification.get("verdict")
                    or raw_verification.get("status")
                    or ""
                ).strip().casefold()
                if verdict in {"confirmed", "verified", "passed", "pass"}:
                    explicit_verification = True
                elif verdict in {"failed", "rejected", "uncertain"}:
                    explicit_verification = False
        verification_confirmed = bool(
            success
            and (
                explicit_verification is True
                or (not verification_required and explicit_verification is not False)
            )
        )

        skill_id = str(link.get("skill_id") or "")
        if review_id:
            record_adoption = getattr(
                self.mary.procedural_skills,
                "record_revision_adoption_outcome",
                None,
            )
            if callable(record_adoption):
                try:
                    record_adoption(
                        review_id,
                        success=success,
                        verified=verification_confirmed,
                        evidence_id=task_id,
                    )
                except Exception:
                    pass
        if skill_id:
            try:
                self.mary.procedural_skills.record_outcome(
                    skill_id,
                    success=success,
                    result=summary,
                    evidence_ids=evidence,
                )
            except Exception:
                pass
            try:
                self.mary.competence.record(
                    capability=capability,
                    operation=operation,
                    node_id=node_id,
                    skill_id=skill_id,
                    success=success,
                    verified=verification_confirmed,
                    evidence_ids=evidence,
                    result=summary,
                    implementation_fingerprint=implementation_fingerprint,
                )
            except Exception:
                pass

        if plan_id and step_id:
            try:
                if success:
                    self.mary.executive_plans.complete_step(
                        plan_id,
                        step_id,
                        result=summary,
                        evidence_ids=evidence,
                    )
                else:
                    self.mary.executive_plans.wait_step(
                        plan_id,
                        step_id,
                        reason=summary or f"task ended as {status}",
                        evidence_ids=evidence,
                    )
            except Exception:
                pass

    def _settle_terminal_continuity_links(self) -> int:
        """Settle links whose process-local task has become terminal/expired."""

        settled = 0
        for task_id in list(self._continuity_task_links):
            try:
                task = self.device_tasks.get(task_id)
            except Exception:
                task = None
            if task is None:
                continue
            if str(getattr(task, "status", "") or "") not in {
                "completed", "rejected", "failed", "expired"
            }:
                continue
            before = task_id in self._continuity_task_links
            self._settle_continuity_task_link(task)
            if before and task_id not in self._continuity_task_links:
                settled += 1
        return settled

    def _plan_capabilities(self) -> set[str]:
        """Return currently live advertised capabilities for plan readiness."""

        try:
            snapshot = dict(self.mary.node_registry.snapshot() or {})
        except Exception:
            return set()
        output: set[str] = set()
        for node in list(snapshot.get("nodes") or []):
            if not isinstance(node, dict) or not bool(node.get("connected")):
                continue
            for name, raw in dict(node.get("capabilities") or {}).items():
                info = dict(raw or {}) if isinstance(raw, dict) else {}
                if bool(info.get("available", True)):
                    output.add(str(name))
        return output

    @staticmethod
    def _plan_step_view(step: Any) -> dict[str, Any]:
        return {
            "id": str(getattr(step, "id", "") or ""),
            "title": str(getattr(step, "title", "") or ""),
            "status": str(getattr(step, "status", "") or ""),
            "order": int(getattr(step, "order", 0) or 0),
            "depends_on": list(getattr(step, "depends_on", ()) or ()),
            "blockers": list(getattr(step, "blockers", ()) or ()),
            "required_capabilities": list(
                getattr(step, "required_capabilities", ()) or ()
            ),
            "required_approvals": list(
                getattr(step, "required_approvals", ()) or ()
            ),
            "verification": list(getattr(step, "verification", ()) or ()),
            "evidence_ids": list(getattr(step, "evidence_ids", ()) or ()),
            "assigned_node_id": str(
                getattr(step, "assigned_node_id", "") or ""
            ),
            "skill_id": str(getattr(step, "skill_id", "") or ""),
            "last_result": str(getattr(step, "last_result", "") or "")[:1200],
            "created_at": str(getattr(step, "created_at", "") or ""),
            "updated_at": str(getattr(step, "updated_at", "") or ""),
        }

    @staticmethod
    def _skill_view(skill: Any) -> dict[str, Any]:
        return {
            "id": str(getattr(skill, "id", "") or ""),
            "name": str(getattr(skill, "name", "") or "")[:240],
            "version": int(getattr(skill, "version", 0) or 0),
            "status": str(getattr(skill, "status", "") or ""),
            "description": str(getattr(skill, "description", "") or "")[:1200],
            "confidence": float(getattr(skill, "confidence", 0.0) or 0.0),
            "success_count": int(getattr(skill, "success_count", 0) or 0),
            "failure_count": int(getattr(skill, "failure_count", 0) or 0),
            "required_capabilities": list(
                getattr(skill, "required_capabilities", ()) or ()
            ),
            "required_permissions": list(
                getattr(skill, "required_permissions", ()) or ()
            ),
            "preconditions": list(getattr(skill, "preconditions", ()) or ()),
            "steps": list(getattr(skill, "steps", ()) or ()),
            "verification": list(getattr(skill, "verification", ()) or ()),
            "failure_recovery": list(
                getattr(skill, "failure_recovery", ()) or ()
            ),
            "supersedes": str(getattr(skill, "supersedes", "") or ""),
            "superseded_by": str(getattr(skill, "superseded_by", "") or ""),
            "revision_reason": str(getattr(skill, "revision_reason", "") or "")[:600],
            "authority": (
                "approved procedural guidance only; capability/tool permission "
                "and explicit dispatch remain separate"
            ),
        }

    def _recommend_skills_for_plan_step(
        self,
        plan: Any,
        step: Any,
        *,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Recommend approved procedures using retrieval plus demonstrated evidence.

        This is advisory ranking only. Competence evidence may change ordering,
        but it cannot approve a skill, bind it to a plan, choose a node, or
        authorize execution.
        """

        capabilities = tuple(getattr(step, "required_capabilities", ()) or ())
        if len(capabilities) != 1:
            return []
        capability = str(capabilities[0] or "").strip()
        if not capability:
            return []
        query = " ".join((
            str(getattr(plan, "objective", "") or ""),
            str(getattr(step, "title", "") or ""),
        )).strip()
        bounded_limit = max(1, min(8, int(limit)))
        pool_limit = max(8, min(24, bounded_limit * 4))
        try:
            records = self.mary.procedural_skills.retrieve(
                query,
                capabilities=(capability,),
                # This is matching-only. The device broker still enforces actual
                # local permission at dispatch/execution time.
                permissions=(capability,),
                limit=pool_limit,
                approved_only=True,
            )
        except Exception:
            return []

        connected_node_ids: list[str] = []
        try:
            snapshot = dict(self.mary.node_registry.snapshot() or {})
            connected_node_ids = [
                str(item.get("node_id") or "")
                for item in list(snapshot.get("nodes") or [])
                if isinstance(item, dict)
                and bool(item.get("connected"))
                and str(item.get("node_id") or "")
            ]
        except Exception:
            connected_node_ids = []

        revision_pressure: dict[str, dict[str, Any]] = {}
        try:
            revision_pressure = {
                str(item.get("skill_id") or ""): dict(item)
                for item in self.mary.procedural_skills.revision_queue(limit=200)
                if isinstance(item, dict) and item.get("skill_id")
            }
        except Exception:
            revision_pressure = {}

        competence_owner = getattr(self.mary, "competence", None)
        skill_summary = getattr(competence_owner, "skill_summary", None)
        ranked: list[tuple[float, int, dict[str, Any]]] = []
        count = max(1, len(records))
        for index, skill in enumerate(records):
            view = self._skill_view(skill)
            skill_id = str(view.get("id") or "")
            evidence: dict[str, Any] = {}
            if callable(skill_summary):
                try:
                    evidence = dict(skill_summary(
                        skill_id,
                        capability=capability,
                        node_ids=connected_node_ids,
                    ) or {})
                except Exception:
                    evidence = {}

            attempts = int(evidence.get("attempts") or 0)
            verified_successes = int(evidence.get("verified_successes") or 0)
            reliability = float(evidence.get("reliability") or 0.5)
            evidence_strength = float(evidence.get("evidence_strength") or 0.0)
            demonstrated = bool(evidence.get("demonstrated"))
            verified_ratio = (
                min(1.0, verified_successes / max(1, attempts))
                if attempts
                else 0.0
            )
            pressure_row = revision_pressure.get(skill_id, {})
            pressure = float(pressure_row.get("revision_pressure") or 0.0)
            retrieval_strength = (count - index) / count
            demonstrated_quality = (
                reliability * evidence_strength
                if demonstrated
                else 0.0
            )
            recommendation_score = round(
                max(
                    0.0,
                    min(
                        1.0,
                        retrieval_strength * 0.40
                        + demonstrated_quality * 0.35
                        + verified_ratio * 0.25
                        - pressure * 0.40,
                    ),
                ),
                4,
            )

            evidence_needed: list[str] = []
            if attempts == 0:
                evidence_needed.append(
                    "run this approved procedure through a bounded typed task and record its terminal outcome"
                )
            elif verified_successes == 0:
                evidence_needed.append(
                    "record at least one verified successful terminal outcome for this procedure"
                )
            if attempts < 4 or evidence_strength < 0.35:
                evidence_needed.append(
                    "collect additional independent terminal outcomes to strengthen the competence estimate"
                )
            if pressure > 0.0:
                evidence_needed.append(
                    "review the recorded failure evidence and, if warranted, create a creator-reviewed revision candidate"
                )

            view.update({
                "demonstrated": demonstrated,
                "degrading": bool(pressure > 0.0),
                "recommendation_score": recommendation_score,
                "competence": {
                    "attempts": attempts,
                    "successes": int(evidence.get("successes") or 0),
                    "failures": int(evidence.get("failures") or 0),
                    "verified_successes": verified_successes,
                    "reliability": reliability,
                    "evidence_strength": evidence_strength,
                    "last_success": evidence.get("last_success"),
                    "last_observed_at": str(evidence.get("last_observed_at") or ""),
                    "nodes": list(evidence.get("nodes") or [])[:16],
                },
                "revision_pressure": pressure,
                "evidence_needed": evidence_needed,
                "selection_policy": (
                    "advisory only; lexical fit, demonstrated competence and "
                    "revision pressure affect ranking without binding or execution authority"
                ),
            })
            ranked.append((recommendation_score, -index, view))

        ranked.sort(
            key=lambda item: (
                item[0],
                bool(item[2].get("demonstrated")),
                int(dict(item[2].get("competence") or {}).get("verified_successes") or 0),
                item[1],
            ),
            reverse=True,
        )
        return [item[2] for item in ranked[:bounded_limit]]

    def _select_skill_for_plan_step(
        self,
        plan: Any,
        step: Any,
    ) -> dict[str, Any]:
        """Select one already-approved procedure from demonstrated evidence.

        Selection is intentionally conservative and ephemeral. It never approves
        a candidate, changes the durable plan binding, chooses a node, widens a
        permission, or dispatches work. The explicit plan dispatch remains the
        execution boundary. A selection is made only when a procedure has at
        least one verified success, is not under revision pressure, has enough
        evidence to clear a minimum score, and is not effectively tied with an
        alternative.
        """

        rows = self._recommend_skills_for_plan_step(plan, step, limit=4)
        eligible = [
            row for row in rows
            if bool(row.get("demonstrated"))
            and not bool(row.get("degrading"))
            and int(dict(row.get("competence") or {}).get("verified_successes") or 0) > 0
            and float(row.get("recommendation_score") or 0.0) >= 0.55
        ]
        if not eligible:
            return {
                "selected": False,
                "skill_id": "",
                "reason": "no approved demonstrated non-degrading procedure clears the evidence gate",
                "candidates": rows[:3],
                "authority": (
                    "selection evidence only; explicit dispatch and node-local permission remain required"
                ),
            }

        top = eligible[0]
        runner = eligible[1] if len(eligible) > 1 else None
        score = float(top.get("recommendation_score") or 0.0)
        runner_score = (
            float(runner.get("recommendation_score") or 0.0)
            if runner is not None
            else 0.0
        )
        margin = round(score - runner_score, 4)
        if runner is not None and margin < 0.05:
            return {
                "selected": False,
                "skill_id": "",
                "reason": "top demonstrated procedures are too close to choose automatically",
                "margin": margin,
                "candidates": rows[:3],
                "authority": (
                    "selection evidence only; creator may bind a procedure explicitly"
                ),
            }

        selected_skill_id = str(top.get("id") or "")
        review_provenance: dict[str, Any] = {}
        latest_review = getattr(
            self.mary.procedural_skills,
            "latest_revision_review",
            None,
        )
        if selected_skill_id and callable(latest_review):
            try:
                review_provenance = dict(
                    latest_review(selected_skill_id) or {}
                )
            except Exception:
                review_provenance = {}

        return {
            "selected": True,
            "skill_id": selected_skill_id,
            "procedure": top,
            "score": round(score, 4),
            "margin": margin,
            "creator_review_provenance": review_provenance,
            "reason": (
                "highest approved demonstrated non-degrading procedure under the bounded competence policy"
            ),
            "authority": (
                "ephemeral procedure choice for an explicit dispatch only; durable plan binding and permissions are unchanged"
            ),
        }

    @classmethod
    def _plan_view(cls, plan: Any) -> dict[str, Any]:
        steps = list(getattr(plan, "steps", ()) or ())
        return {
            "id": str(getattr(plan, "id", "") or ""),
            "objective": str(getattr(plan, "objective", "") or ""),
            "source": str(getattr(plan, "source", "") or ""),
            "status": str(getattr(plan, "status", "") or ""),
            "priority": float(getattr(plan, "priority", 0.0) or 0.0),
            "goal_id": str(getattr(plan, "goal_id", "") or ""),
            "workflow_id": str(getattr(plan, "workflow_id", "") or ""),
            "parent_plan_id": str(getattr(plan, "parent_plan_id", "") or ""),
            "tags": list(getattr(plan, "tags", ()) or ()),
            "created_at": str(getattr(plan, "created_at", "") or ""),
            "updated_at": str(getattr(plan, "updated_at", "") or ""),
            "progress": {
                "completed": sum(
                    1 for step in steps
                    if str(getattr(step, "status", "") or "") == "completed"
                ),
                "total": len(steps),
            },
            "steps": [cls._plan_step_view(step) for step in steps],
        }

    def node_status(self) -> dict[str, Any]:
        return _json_safe(self.mary.node_registry.snapshot())

    def register_node(
        self,
        request: NodeRegistrationRequest | dict[str, Any],
        *,
        node_token: str | None = None,
        enrollment_grant: str | None = None,
        device_credential: str | None = None,
        creator_authorized: bool = True,
    ) -> dict[str, Any]:
        """Register or refresh one replaceable device capability node.

        Registration is an authenticated capability advertisement. It does not
        transfer Mary identity/state ownership and it does not authorize task
        execution on the device.
        """

        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        model = (
            request
            if isinstance(request, NodeRegistrationRequest)
            else NodeRegistrationRequest.from_dict(request)
        )
        capabilities = [CapabilityDescriptor.from_dict(item) for item in model.capabilities]
        registry = self.mary.node_registry
        descriptor = NodeDescriptor(
            node_id=model.node_id,
            display_name=model.display_name,
            role="capability_node",
            host_type=model.host_type,
            platform=model.platform,
            surface=model.surface,
            transport="mary_protocol",
            capabilities={item.name: item for item in capabilities},
            local=bool(model.local),
            trusted=True,
            execution_policy="authorization_required",
        )
        with self._node_lifecycle_lock:
            previous_grants = deepcopy(self._enrollment_grants)
            previous_audit = list(self._enrollment_audit)
            previous_generations = dict(self._node_session_generations)
            previous_trusted = dict(self._trusted_devices)
            digest = self._node_token_digests.get(model.node_id)
            valid_existing_token = digest is not None and self._valid_node_token(
                model.node_id, node_token
            )
            node_is_live = registry.is_live(model.node_id)
            continuing_live_session = bool(
                digest is not None and valid_existing_token and node_is_live
            )
            if digest is not None and node_is_live and not valid_existing_token:
                self._audit_rejected_live_grant(
                    model.node_id,
                    enrollment_grant,
                )
                raise PermissionError(
                    "Existing live capability node registration requires its current node token."
                )
            trusted = self._trusted_devices.get(model.node_id)
            valid_durable_proof = self._valid_device_credential(
                model.node_id, device_credential
            )
            explicit_enrollment = False
            if not continuing_live_session and not (
                creator_authorized or valid_durable_proof
            ):
                if enrollment_grant is None:
                    raise PermissionError(
                        "Valid scoped enrollment grant or device credential required."
                    )
                self._consume_enrollment_grant(
                    model.node_id,
                    enrollment_grant,
                    persist=False,
                )
                explicit_enrollment = True
            elif (
                not continuing_live_session
                and creator_authorized
                and not valid_durable_proof
            ):
                explicit_enrollment = True
            raw_token = (
                None if continuing_live_session
                else secrets.token_urlsafe(32)
            )
            if raw_token is not None:
                self._node_session_generations[model.node_id] = (
                    self._node_session_generations.get(model.node_id, 0) + 1
                )
            raw_device_credential = None
            if (
                trusted is None
                and not continuing_live_session
            ) or explicit_enrollment:
                # Initial enrollment and deliberate creator/grant re-enrollment
                # issue a replacement durable proof. Automatic restart recovery
                # with the current proof leaves it stable.
                raw_device_credential = secrets.token_urlsafe(32)
                self._trusted_devices[model.node_id] = _TrustedDevice(
                    node_id=model.node_id,
                    credential_digest=self._node_token_digest(raw_device_credential),
                    enrolled_at=datetime.now(timezone.utc).isoformat(),
                )
                self._record_trust_audit(
                    "trusted" if trusted is None else "reenrolled",
                    model.node_id,
                )
            elif raw_token is not None and valid_durable_proof:
                self._record_trust_audit(
                    "reconnected",
                    model.node_id,
                )
            if raw_token is not None or raw_device_credential is not None:
                try:
                    self._save_enrollment_state()
                except Exception:
                    self._enrollment_grants = previous_grants
                    self._enrollment_audit = previous_audit
                    self._node_session_generations = previous_generations
                    self._trusted_devices = previous_trusted
                    raise
                # A disconnected/stale descriptor is not an active identity.
                # Durable state commits first; only then may process-local work,
                # credentials, and liveness transition to the new session.
                if digest is not None and not continuing_live_session:
                    self.device_tasks.expire_pending_for_node(
                        model.node_id,
                        reason=(
                            "Capability task expired because node enrollment/session "
                            "was replaced."
                        ),
                    )
                if raw_token is not None:
                    self._node_token_digests[model.node_id] = (
                        self._node_token_digest(raw_token)
                    )
            registered = registry.register(descriptor)
        self._observe_node_world_state(
            registered,
            connected=True,
            source="node_registration",
        )
        session_generation = self._node_session_generations.get(model.node_id, 0)
        response = {
            "ok": True,
            "node": registered.to_dict(stale_after=self.mary.node_registry.stale_after),
            "registry": self.mary.node_registry.snapshot(),
            "session_generation": session_generation,
            "handshake": build_connected_session_handshake(
                self,
                peer_id=model.node_id,
                peer_kind="capability_node",
                session_generation=session_generation,
            ),
        }
        # This is the sole disclosure point. It is deliberately not embedded in
        # node/registry objects, diagnostics, tasks, or persisted application state.
        if raw_token is not None:
            response["node_token"] = raw_token
        if raw_device_credential is not None:
            response["device_credential"] = raw_device_credential
        return _json_safe(response)

    def issue_enrollment_grant(
        self,
        node_id: str,
        *,
        expires_in_seconds: float = 900.0,
        max_uses: int = 10,
    ) -> dict[str, Any]:
        """Mint a narrow bearer usable only to enroll one named capability node."""
        clean_node_id = NodeRegistrationRequest.from_dict({
            "node_id": node_id,
            "capabilities": [],
        }).node_id
        ttl = max(30.0, min(86400.0, float(expires_in_seconds)))
        uses = max(1, min(20, int(max_uses)))
        raw = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        grant = _EnrollmentGrant(
            node_id=clean_node_id,
            digest=self._node_token_digest(raw),
            expires_monotonic=monotonic() + ttl,
            expires_at_epoch=time() + ttl,
            expires_at=datetime.fromtimestamp(now.timestamp() + ttl, timezone.utc).isoformat(),
            remaining_uses=uses,
            issued_at=now.isoformat(),
            grant_id=f"enroll_{uuid4().hex[:16]}",
        )
        with self._node_lifecycle_lock:
            self._enrollment_grants[grant.grant_id] = grant
            self._record_enrollment_audit("issued", grant)
            self._save_enrollment_state()
        return _json_safe({
            "ok": True,
            "enrollment_grant": raw,
            "grant": self._grant_public(grant),
        })

    def enrollment_grant_status(self) -> dict[str, Any]:
        with self._node_lifecycle_lock:
            self._prune_enrollment_grants()
            grants = [self._grant_public(item) for item in self._enrollment_grants.values()]
            audit = list(self._enrollment_audit)
            trusted_devices = [
                self._trusted_device_public(item)
                for item in self._trusted_devices.values()
            ]
        return _json_safe({
            "grants": grants, "audit": audit, "trusted_devices": trusted_devices,
        })

    def _consume_enrollment_grant(
        self,
        node_id: str,
        raw: str | None,
        *,
        persist: bool = True,
    ) -> None:
        self._prune_enrollment_grants(persist=persist)
        matched = self._matching_enrollment_grant(node_id, raw)
        if matched is None:
            raise PermissionError("Valid scoped enrollment grant required.")
        # Preserve active-ID takeover protection without burning the grant.
        if self.mary.node_registry.is_live(node_id):
            self._record_enrollment_audit("rejected_live_node", matched)
            self._save_enrollment_state()
            raise PermissionError("Existing live capability node registration requires its current node token.")
        matched.remaining_uses -= 1
        self._record_enrollment_audit("consumed", matched)
        if matched.remaining_uses <= 0:
            self._enrollment_grants.pop(matched.grant_id, None)
        if persist:
            self._save_enrollment_state()

    def _audit_rejected_live_grant(
        self,
        node_id: str,
        raw: str | None,
    ) -> None:
        if raw is None:
            return
        self._prune_enrollment_grants()
        matched = self._matching_enrollment_grant(node_id, raw)
        if matched is None:
            return
        self._record_enrollment_audit("rejected_live_node", matched)
        self._save_enrollment_state()

    def _matching_enrollment_grant(
        self,
        node_id: str,
        raw: str | None,
    ) -> _EnrollmentGrant | None:
        supplied_digest = self._node_token_digest(str(raw or ""))
        return next((
            item for item in self._enrollment_grants.values()
            if item.node_id == str(node_id)
            and secrets.compare_digest(item.digest, supplied_digest)
        ), None)

    def _prune_enrollment_grants(self, *, persist: bool = True) -> None:
        now = monotonic()
        changed = False
        for grant_id, grant in list(self._enrollment_grants.items()):
            if grant.expires_monotonic <= now or grant.expires_at_epoch <= time():
                self._record_enrollment_audit("expired", grant)
                self._enrollment_grants.pop(grant_id, None)
                changed = True
        if changed and persist:
            self._save_enrollment_state()

    def _record_enrollment_audit(self, event: str, grant: _EnrollmentGrant) -> None:
        self._enrollment_audit.append({
            "event": event,
            "grant_id": grant.grant_id,
            "node_id": grant.node_id,
            "at": datetime.now(timezone.utc).isoformat(),
            "remaining_uses": grant.remaining_uses,
        })
        del self._enrollment_audit[:-200]

    def _load_enrollment_state(self) -> None:
        path = self._enrollment_state_path
        if path is None:
            return
        payload, _ = load_json_recovering(path, backup_generations=3)
        if not isinstance(payload, dict):
            return
        now_epoch = time()
        now_monotonic = monotonic()
        for item in list(payload.get("grants") or []):
            if not isinstance(item, dict):
                continue
            try:
                node_id = NodeRegistrationRequest.from_dict({
                    "node_id": item["node_id"], "capabilities": [],
                }).node_id
                digest = str(item["digest"])
                expires_epoch = float(item["expires_at_epoch"])
                if expires_epoch <= now_epoch:
                    continue
                if len(digest) != 64 or any(
                    char not in "0123456789abcdef"
                    for char in digest
                ):
                    continue
                grant = _EnrollmentGrant(
                    node_id=node_id,
                    digest=digest,
                    expires_monotonic=now_monotonic + (expires_epoch - now_epoch),
                    expires_at_epoch=expires_epoch,
                    expires_at=str(item["expires_at"]),
                    remaining_uses=max(1, int(item["remaining_uses"])),
                    issued_at=str(item["issued_at"])[:64],
                    grant_id=str(item["grant_id"])[:40],
                )
            except (KeyError, TypeError, ValueError):
                continue
            self._enrollment_grants[grant.grant_id] = grant
        self._enrollment_audit = []
        for item in list(payload.get("audit") or [])[-200:]:
            if not isinstance(item, dict):
                continue
            event = str(item.get("event") or "")[:40]
            if event not in {
                "issued",
                "consumed",
                "expired",
                "rejected_live_node",
                "trusted",
                "reconnected",
                "reenrolled",
                "revoked",
            }:
                continue
            try:
                node_id = NodeRegistrationRequest.from_dict({
                    "node_id": item.get("node_id"), "capabilities": [],
                }).node_id
            except (TypeError, ValueError):
                continue
            safe = {
                "event": event,
                "node_id": node_id,
                "at": str(item.get("at") or "")[:64],
            }
            if item.get("grant_id") is not None:
                safe["grant_id"] = str(item.get("grant_id") or "")[:40]
            if item.get("remaining_uses") is not None:
                try:
                    safe["remaining_uses"] = max(
                        0,
                        min(20, int(item.get("remaining_uses"))),
                    )
                except (TypeError, ValueError):
                    continue
            self._enrollment_audit.append(safe)
        generations = payload.get("session_generations")
        if isinstance(generations, dict):
            for node_id, generation in generations.items():
                try:
                    clean_node_id = NodeRegistrationRequest.from_dict({
                        "node_id": node_id, "capabilities": [],
                    }).node_id
                    clean_generation = max(
                        0,
                        min(1_000_000_000, int(generation)),
                    )
                except (TypeError, ValueError):
                    continue
                self._node_session_generations[clean_node_id] = clean_generation
        # v1 persistence deliberately has no durable trust.  Treat malformed
        # records as untrusted rather than inferring trust from a historical ID.
        if payload.get("version") != 2:
            return
        for item in list(payload.get("trusted_devices") or []):
            if not isinstance(item, dict):
                continue
            try:
                node_id = NodeRegistrationRequest.from_dict({
                    "node_id": item["node_id"], "capabilities": [],
                }).node_id
                digest = str(item["credential_digest"])
                enrolled_at = str(item["enrolled_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                continue
            if len(enrolled_at) > 64:
                continue
            try:
                datetime.fromisoformat(enrolled_at)
            except ValueError:
                continue
            self._trusted_devices[node_id] = _TrustedDevice(
                node_id=node_id, credential_digest=digest, enrolled_at=enrolled_at,
            )

    def _save_enrollment_state(self) -> None:
        path = self._enrollment_state_path
        if path is None:
            return
        payload = {
            "version": 2,
            "grants": [
                {
                    "grant_id": item.grant_id,
                    "node_id": item.node_id,
                    "digest": item.digest,
                    "issued_at": item.issued_at,
                    "expires_at": item.expires_at,
                    "expires_at_epoch": item.expires_at_epoch,
                    "remaining_uses": item.remaining_uses,
                    "scope": ["node.enroll"],
                }
                for item in self._enrollment_grants.values()
            ],
            "audit": list(self._enrollment_audit),
            "session_generations": dict(self._node_session_generations),
            "trusted_devices": [
                {
                    "node_id": item.node_id,
                    "credential_digest": item.credential_digest,
                    "enrolled_at": item.enrolled_at,
                }
                for item in self._trusted_devices.values()
            ],
        }
        if not atomic_write_json(path, payload, backup_generations=3, indent=2):
            raise RuntimeError("Could not persist node enrollment grant state.")

    @staticmethod
    def _grant_public(grant: _EnrollmentGrant) -> dict[str, Any]:
        return {
            "grant_id": grant.grant_id,
            "node_id": grant.node_id,
            "issued_at": grant.issued_at,
            "expires_at": grant.expires_at,
            "remaining_uses": grant.remaining_uses,
            "scope": ["node.enroll"],
        }

    @staticmethod
    def _trusted_device_public(device: _TrustedDevice) -> dict[str, Any]:
        return {"node_id": device.node_id, "enrolled_at": device.enrolled_at}

    def _valid_device_credential(self, node_id: str, credential: str | None) -> bool:
        trusted = self._trusted_devices.get(str(node_id))
        supplied = str(credential or "")
        return bool(trusted and supplied) and secrets.compare_digest(
            self._node_token_digest(supplied), trusted.credential_digest
        )

    def _record_trust_audit(self, event: str, node_id: str) -> None:
        self._enrollment_audit.append({
            "event": str(event)[:40],
            "node_id": str(node_id)[:160],
            "at": datetime.now(timezone.utc).isoformat(),
        })
        del self._enrollment_audit[:-200]

    def revoke_node(self, node_id: str) -> dict[str, Any]:
        """Forget a device's durable and live enrollment under one lifecycle lock."""
        clean_node_id = NodeRegistrationRequest.from_dict({
            "node_id": node_id, "capabilities": [],
        }).node_id
        with self._node_lifecycle_lock:
            previous_trusted = self._trusted_devices.get(clean_node_id)
            previous_grants = dict(self._enrollment_grants)
            previous_audit = list(self._enrollment_audit)
            self._trusted_devices.pop(clean_node_id, None)
            self._enrollment_grants = {
                grant_id: grant for grant_id, grant in self._enrollment_grants.items()
                if grant.node_id != clean_node_id
            }
            self._record_trust_audit("revoked", clean_node_id)
            try:
                # Durable removal commits before the process-local session and
                # registry are torn down. A failed save does not pretend that a
                # revoked device will remain revoked after restart.
                self._save_enrollment_state()
            except Exception:
                if previous_trusted is not None:
                    self._trusted_devices[clean_node_id] = previous_trusted
                self._enrollment_grants = previous_grants
                self._enrollment_audit = previous_audit
                raise
            self._node_token_digests.pop(clean_node_id, None)
            self.device_tasks.expire_pending_for_node(
                clean_node_id,
                reason="Capability task expired because node enrollment was revoked.",
            )
            self.mary.node_registry.disconnect(clean_node_id)
            self.mary.node_registry.remove(clean_node_id)
        return _json_safe({"ok": True, "node_id": clean_node_id, "revoked": True})

    def heartbeat_node(
        self,
        request: NodeHeartbeatRequest | dict[str, Any],
        *,
        node_token: str | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        model = (
            request
            if isinstance(request, NodeHeartbeatRequest)
            else NodeHeartbeatRequest.from_dict(request)
        )
        with self._node_lifecycle_lock:
            self.require_node_token(model.node_id, node_token)
            if not self.mary.node_registry.is_live(model.node_id):
                raise RuntimeError(
                    "Capability node lease is stale or disconnected; re-enrollment is required."
                )
            if not self.mary.node_registry.heartbeat(model.node_id):
                raise KeyError(f"Unknown capability node: {model.node_id}")
            node = self.mary.node_registry.get(model.node_id)
        self._observe_node_world_state(
            node,
            connected=True,
            source="node_heartbeat",
        )
        return _json_safe({
            "ok": True,
            "node": node.to_dict(stale_after=self.mary.node_registry.stale_after) if node else {},
        })

    def disconnect_node(
        self,
        request: NodeHeartbeatRequest | dict[str, Any],
        *,
        node_token: str | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        model = (
            request
            if isinstance(request, NodeHeartbeatRequest)
            else NodeHeartbeatRequest.from_dict(request)
        )
        with self._node_lifecycle_lock:
            self.require_node_token(model.node_id, node_token)
            changed = self.mary.node_registry.disconnect(model.node_id)
            self.device_tasks.expire_pending_for_node(
                model.node_id, reason="Capability node disconnected before task completion."
            )
            node = self.mary.node_registry.get(model.node_id)
        self._observe_node_world_state(
            node,
            connected=False,
            source="node_disconnect",
        )
        return _json_safe({
            "ok": changed,
            "node_id": model.node_id,
            "connected": False,
        })

    def route_capability(
        self,
        request: CapabilityRouteRequest | dict[str, Any],
    ) -> dict[str, Any]:
        model = (
            request
            if isinstance(request, CapabilityRouteRequest)
            else CapabilityRouteRequest.from_dict(request)
        )
        return _json_safe(
            self.mary.node_registry.route_preview(
                model.capability,
                prefer_private=model.prefer_private,
                prefer_local=model.prefer_local,
            )
        )

    def preview_capability_task(
        self,
        request: CapabilityTaskPreviewRequest | dict[str, Any],
    ) -> dict[str, Any]:
        """Return a non-executing dispatch plan for a capability request."""

        model = (
            request
            if isinstance(request, CapabilityTaskPreviewRequest)
            else CapabilityTaskPreviewRequest.from_dict(request)
        )
        plan = preview_capability_task(
            self.mary.node_registry,
            capability=model.capability,
            intent=model.intent,
            requester_device_id=model.device_id,
        )
        return _json_safe({
            "ok": True,
            "plan": plan.to_dict(),
            "execution": {
                "authorized": False,
                "endpoint": None,
                "policy": "preview only; no device task was executed",
            },
        })

    def _model_experiment_trial_nodes(
        self,
        experiment_id: str = "",
    ) -> list[dict[str, Any]]:
        """Return live experiment nodes only when Core and node evidence agree.

        A replaceable node may advertise locally reviewed benchmark evidence, but
        advertisement is never sufficient to make an experiment runnable. The
        canonical Core ledger must contain the same deterministic experiment,
        exact artifact/runtime/model and the benchmarked node identity.
        """
        requested = str(experiment_id or "").strip()[:160]
        registry = getattr(self.mary, "node_registry", None)
        available = getattr(registry, "available", None)
        if not callable(available):
            return []
        try:
            canonical_ledger = self._model_experiment_ledger()
        except Exception:
            canonical_ledger = None
        output: list[dict[str, Any]] = []
        for node in list(available() or [])[:64]:
            node_id = str(getattr(node, "node_id", "") or "")[:180]
            for capability_name in ("llm.llama_cpp", "llm.mlx_lm"):
                capability = dict(getattr(node, "capabilities", {}) or {}).get(capability_name)
                if capability is None:
                    continue
                metadata = dict(getattr(capability, "metadata", {}) or {})
                advertised_id = str(metadata.get("model_experiment_id") or "")[:160]
                if not advertised_id or (requested and advertised_id != requested):
                    continue
                node_qualified = all((
                    bool(metadata.get("model_experiment_trial_ready")),
                    bool(metadata.get("model_experiment_benchmark_verified")),
                    bool(metadata.get("model_experiment_runtime_match")),
                    bool(metadata.get("model_experiment_artifact_match")),
                    bool(metadata.get("model_experiment_node_match")),
                ))
                execution_authorized = metadata.get("execution_authorized") is True
                runtime = str(metadata.get("runtime") or "")[:80]
                model = str(metadata.get("configured_model") or metadata.get("model") or "")[:300]
                artifact_fingerprint = str(metadata.get("artifact_fingerprint") or "")[:64].lower()
                node_benchmark_fingerprint = str(
                    metadata.get("model_experiment_benchmark_fingerprint") or ""
                )[:160]
                node_bundle_lineage = str(
                    metadata.get("model_experiment_bundle_lineage_fingerprint") or ""
                ).strip().lower()[:64]
                try:
                    node_benchmark_case_count = max(
                        0,
                        int(metadata.get("model_experiment_benchmark_case_count") or 0),
                    )
                except (TypeError, ValueError):
                    node_benchmark_case_count = 0

                canonical = None
                if canonical_ledger is not None:
                    try:
                        canonical = canonical_ledger.get(advertised_id)
                    except Exception:
                        canonical = None
                core_registered = canonical is not None
                core_runtime_match = bool(
                    canonical is not None and canonical.runtime == runtime.casefold()
                )
                core_model_match = bool(
                    canonical is not None and canonical.model == model
                )
                core_artifact_match = bool(
                    canonical is not None
                    and bool(artifact_fingerprint)
                    and canonical.artifact_fingerprint.lower() == artifact_fingerprint
                )
                core_node_match = bool(
                    canonical is not None
                    and bool(node_id)
                    and bool(canonical.node_id)
                    and canonical.node_id == node_id
                )
                core_benchmark_match = bool(
                    canonical is not None
                    and bool(node_benchmark_fingerprint)
                    and canonical.benchmark_fingerprint == node_benchmark_fingerprint
                    and canonical.benchmark_case_count > 0
                    and canonical.benchmark_case_count == node_benchmark_case_count
                )
                canonical_bundle_lineage = str(
                    getattr(canonical, "bundle_lineage_fingerprint", "") or ""
                ).strip().lower()
                core_bundle_lineage_match = bool(
                    canonical is not None
                    and (
                        (
                            not canonical_bundle_lineage
                            and not node_bundle_lineage
                        )
                        or (
                            bool(canonical_bundle_lineage)
                            and canonical_bundle_lineage == node_bundle_lineage
                        )
                    )
                )
                core_trial_ready = bool(
                    canonical is not None
                    and canonical.trial_ready
                    and canonical.benchmark_verified
                    and core_runtime_match
                    and core_model_match
                    and core_artifact_match
                    and core_node_match
                    and core_benchmark_match
                    and core_bundle_lineage_match
                )
                qualified = bool(node_qualified and core_trial_ready)
                try:
                    latency = float(metadata.get("model_experiment_latency_ms"))
                except (TypeError, ValueError):
                    latency = None
                output.append({
                    "node_id": node_id,
                    "capability": capability_name,
                    "runtime": runtime,
                    "experiment_id": advertised_id,
                    "model": model,
                    "artifact_fingerprint": artifact_fingerprint,
                    "mary_fit": metadata.get("model_experiment_mary_fit"),
                    "latency_ms": latency,
                    "benchmark_verified": bool(metadata.get("model_experiment_benchmark_verified")),
                    "artifact_match": bool(metadata.get("model_experiment_artifact_match")),
                    "runtime_match": bool(metadata.get("model_experiment_runtime_match")),
                    "node_match": bool(metadata.get("model_experiment_node_match")),
                    "node_trial_ready": node_qualified,
                    "core_registered": core_registered,
                    "core_trial_ready": core_trial_ready,
                    "core_runtime_match": core_runtime_match,
                    "core_model_match": core_model_match,
                    "core_artifact_match": core_artifact_match,
                    "core_node_match": core_node_match,
                    "core_benchmark_match": core_benchmark_match,
                    "core_bundle_lineage_match": core_bundle_lineage_match,
                    "bundle_lineage_fingerprint": node_bundle_lineage,
                    "benchmark_fingerprint": node_benchmark_fingerprint,
                    "benchmark_case_count": node_benchmark_case_count,
                    "execution_authorized": execution_authorized,
                    "trial_ready": qualified,
                    "runnable": bool(qualified and execution_authorized),
                    "registration_required": bool(node_qualified and not core_trial_ready),
                    "authority": "explicit_core_registered_experiment_trial_only",
                })
        output.sort(key=lambda item: (
            not bool(item.get("runnable")),
            float(item["latency_ms"]) if item.get("latency_ms") is not None else float("inf"),
            str(item.get("node_id") or ""),
        ))
        return output

    def _model_experiment_ledger(self):
        shared = getattr(self.mary, "model_experiments", None)
        if shared is not None and callable(getattr(shared, "get", None)):
            return shared

        # Compatibility fallback for partial/test Mary objects that predate the
        # shared Core handle. Canonical Mary() owns one ledger instance.
        from mary.learning import ModelExperimentLedger

        runtime_root = getattr(
            getattr(getattr(self.mary, "config", None), "paths", None),
            "runtime",
            None,
        )
        if runtime_root is None:
            raise RuntimeError("model experiment runtime path is unavailable")
        return ModelExperimentLedger(
            Path(runtime_root) / "model_experiment_evidence.json"
        )

    def dispatch_capability_task(
        self,
        request: CapabilityTaskDispatchRequest | dict[str, Any],
    ) -> dict[str, Any]:
        """Queue one narrowly typed task for a selected device node.

        Core chooses the node, but the device still decides whether local
        permission authorizes execution. No shell or arbitrary command payload
        exists in this contract.
        """

        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        model = (
            request
            if isinstance(request, CapabilityTaskDispatchRequest)
            else CapabilityTaskDispatchRequest.from_dict(request)
        )
        task = self.device_tasks.enqueue(
            self.mary.node_registry,
            capability=model.capability,
            intent=model.intent,
            args=model.args,
            requester_device_id=model.device_id,
        )
        if model.capability == "sensor.image_describe":
            asset_id = str(model.args.get("asset_id") or "").strip()[:120]
            if asset_id:
                asset = self.perception_assets.get(asset_id)
                encoded = str(model.args.get("image_base64") or "")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except Exception as exc:
                    raise ValueError("Creator image payload must be valid base64.") from exc
                actual_sha = hashlib.sha256(raw).hexdigest()
                expected_sha = str(asset.get("content_sha256") or "")
                if expected_sha and not secrets.compare_digest(actual_sha, expected_sha):
                    raise ValueError("Creator image bytes do not match registered asset metadata.")
                self._perception_asset_tasks[str(task.task_id)] = asset_id
        return _json_safe({
            "ok": True,
            "task": task.to_dict(),
            "execution": {
                "authorized_by_core": False,
                "device_permission_required": True,
                "policy": "typed task queued; selected device controls local execution permission",
            },
        })

    def poll_capability_task(
        self,
        request: NodeTaskPollRequest | dict[str, Any],
        *,
        node_token: str | None = None,
    ) -> dict[str, Any]:
        model = (
            request
            if isinstance(request, NodeTaskPollRequest)
            else NodeTaskPollRequest.from_dict(request)
        )
        captured_token = str(node_token or "")

        def authorized_live_node(node_id: str) -> bool:
            # DeviceTaskBroker invokes this only while holding the shared
            # lifecycle lock, including after every long-poll wake.
            return (
                self._valid_node_token(node_id, captured_token)
                and self.mary.node_registry.is_live(node_id)
            )

        task = self.device_tasks.poll(
            model.node_id,
            wait_seconds=model.wait_seconds,
            live_node=authorized_live_node,
        )
        return _json_safe({
            "ok": True,
            "task": task.to_dict() if task is not None else None,
        })

    def complete_capability_task(
        self,
        request: NodeTaskCompletionRequest | dict[str, Any],
        *,
        node_token: str | None = None,
    ) -> dict[str, Any]:
        model = (
            request
            if isinstance(request, NodeTaskCompletionRequest)
            else NodeTaskCompletionRequest.from_dict(request)
        )
        with self._node_lifecycle_lock:
            self.require_node_token(model.node_id, node_token)
            task = self.device_tasks.complete(
                node_id=model.node_id,
                task_id=model.task_id,
                status=model.status,
                result=model.result,
                error=model.error,
            )
        self._record_task_replay(task)
        self._settle_continuity_task_link(task)
        perception_asset = None
        asset_id = self._perception_asset_tasks.pop(str(task.task_id), "")
        if asset_id and str(getattr(task, "status", "") or "") == "completed":
            result = dict(getattr(task, "result", {}) or {})
            description = str(result.get("description") or "").strip()
            source_sha = str(result.get("source_sha256") or "").strip().lower()
            if description:
                registered = self.perception_assets.get(asset_id)
                expected_sha = str(registered.get("content_sha256") or "").strip().lower()
                if expected_sha and source_sha and not secrets.compare_digest(expected_sha, source_sha):
                    raise ValueError("Visual description source does not match the registered creator asset.")
                perception_asset = self.perception_assets.describe(
                    asset_id,
                    description=description,
                    provider=str(result.get("provider") or ""),
                    model=str(result.get("model") or ""),
                    description_source="perception_capability",
                )
        return _json_safe({
            "ok": True,
            "task": task.to_dict(),
            "perception_asset": perception_asset,
        })

    @staticmethod
    def _node_token_digest(token: str) -> str:
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def validate_node_token(self, node_id: str, token: str | None) -> bool:
        """Validate a scoped node credential for protocol transports."""
        with self._node_lifecycle_lock:
            return self._valid_node_token(node_id, token)

    def _valid_node_token(self, node_id: str, token: str | None) -> bool:
        supplied = str(token or "")
        expected = self._node_token_digests.get(str(node_id))
        return bool(supplied and expected) and secrets.compare_digest(
            self._node_token_digest(supplied), expected
        )

    def require_node_token(self, node_id: str, token: str | None) -> None:
        """Require the current credential for an explicitly named node."""
        with self._node_lifecycle_lock:
            if not self._valid_node_token(node_id, token):
                raise PermissionError("Valid scoped node token required.")

    def capability_task_status(self, task_id: str) -> dict[str, Any]:
        task = self.device_tasks.get(task_id)
        if task is None:
            raise KeyError(f"Unknown capability task: {task_id}")
        status = str(getattr(task, "status", "") or "")
        terminal = status in {"completed", "rejected", "failed", "expired"}
        if terminal:
            self._settle_continuity_task_link(task)

        terminal_recorded = getattr(
            self, "_model_experiment_terminal_recorded", None
        )
        if terminal_recorded is None:
            terminal_recorded = set()
            self._model_experiment_terminal_recorded = terminal_recorded
        experiment_tasks = getattr(self, "_model_experiment_tasks", None)
        if experiment_tasks is None:
            experiment_tasks = {}
            self._model_experiment_tasks = experiment_tasks

        lineage_recorded = str(task_id) in terminal_recorded
        experiment_id = experiment_tasks.get(str(task_id), "")
        if terminal and experiment_id and not lineage_recorded:
            result = dict(getattr(task, "result", {}) or {})
            error = str(getattr(task, "error", "") or "")
            error_class = (
                error.split(":", 1)[0].strip()[:120]
                if error
                else ""
            )
            try:
                self._model_experiment_ledger().record_trial_outcome(
                    experiment_id,
                    task_id=str(task_id),
                    node_id=str(getattr(task, "selected_node_id", "") or ""),
                    status=status,
                    provider=str(result.get("provider") or "")[:120],
                    model=str(result.get("model") or "")[:240],
                    error_class=error_class,
                )
                terminal_recorded.add(str(task_id))
                lineage_recorded = True
            except Exception:
                # Task truth remains available even if the optional durable lab
                # ledger cannot be updated. The caller can see that evidence
                # persistence has not yet succeeded and retry status later.
                lineage_recorded = False

        asset_id = self._perception_asset_tasks.get(str(task_id), "")
        asset = self.perception_assets.get(asset_id) if asset_id else None
        return _json_safe({
            "ok": True,
            "task": task.to_dict(),
            "perception_asset": asset,
            "model_experiment_id": experiment_id or None,
            "experiment_lineage_recorded": lineage_recorded,
        })

    def workspace_status(self) -> dict[str, Any]:
        """Return the canonical remote-safe Mary workspace snapshot."""

        with self._turn_lock:
            return _json_safe(
                self.application.ecosystem.workspace_snapshot()
            )

    def workspace_action(
        self,
        request: WorkspaceActionRequest | dict[str, Any],
    ) -> dict[str, Any]:
        """Apply one bounded canonical workspace mutation.

        Workspace writes share the same lock as conversation turns so the Core
        remains the single writer for canonical state. Device-local abilities
        are deliberately not exposed here.
        """

        if self._closed:
            raise RuntimeError("Mary Core is closed.")

        action = (
            request
            if isinstance(request, WorkspaceActionRequest)
            else WorkspaceActionRequest.from_dict(request)
        )

        # EverWork owns these records. A slow directory lookup must not hold Mary's turn lock.
        if action.action in EVERWORK_DATA_ACTIONS:
            return self.application.ecosystem.apply_workspace_action(
                action.action, action.args, source=f"mary_protocol:{action.device_id}"
            )

        with self._turn_lock:
            result = self.application.ecosystem.apply_workspace_action(
                action.action,
                action.args,
                source=f"mary_protocol:{action.device_id}",
            )
            return _json_safe({
                **dict(result or {}),
                "workspace": self.application.ecosystem.workspace_snapshot(),
            })

    def runtime_action(
        self,
        request: RuntimeActionRequest | dict[str, Any],
    ) -> dict[str, Any]:
        """Apply bounded conversation/realtime control on canonical Mary."""

        if self._closed:
            raise RuntimeError("Mary Core is closed.")
        action = (
            request
            if isinstance(request, RuntimeActionRequest)
            else RuntimeActionRequest.from_dict(request)
        )
        values = dict(action.args or {})

        def scene_floor(owner: str, phase: str) -> None:
            try:
                self.application.ecosystem.presence.scene.set_floor(
                    owner,
                    realtime_phase=phase,
                )
            except Exception:
                # LiveScene is an optional disposable projection. Runtime
                # control remains valid for compatibility/test doubles that
                # expose only RealtimeInteractionCoordinator.
                pass

        with self._turn_lock:
            if action.action == "conversation.set_mode":
                mode = str(values.get("mode") or "adaptive")
                return _json_safe(self.mary.engagement.set_mode(mode))

            if action.action == "conversation.begin_session":
                mode = str(values.get("mode") or "engaged")
                turns = max(1, min(100, int(values.get("turns", 8))))
                self.mary.engagement.begin_session(
                    mode,
                    turns=turns,
                    reason=f"protocol:{action.device_id}",
                )
                return _json_safe(self.mary.engagement.status())

            if action.action == "conversation.end_session":
                self.mary.engagement.end_session()
                return _json_safe(self.mary.engagement.status())

            if action.action == "realtime.speech_started":
                self.mary.realtime.speech_started(
                    turn_id=str(values.get("turn_id") or "") or None,
                    source=f"protocol:{action.device_id}",
                )
                scene_floor("mary", "speaking")
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.speech_ended":
                self.mary.realtime.speech_ended(
                    reason=str(values.get("reason") or "speech_finished")
                )
                scene_floor("none", "idle")
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.interrupt":
                reason = str(values.get("reason") or "client_barge_in")
                self.mary.realtime.interrupt(
                    reason=reason,
                    by_source=f"protocol:{action.device_id}",
                )
                self.mary.realtime.speech_ended(reason="interrupted")
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.voice_activity":
                active = bool(values.get("active", False))
                confirmed = bool(values.get("confirmed", False))
                raw_confidence = values.get("confidence")
                try:
                    confidence = None if raw_confidence is None else float(raw_confidence)
                except (TypeError, ValueError):
                    confidence = None
                self.mary.realtime.report_voice_activity(
                    active, confirmed=confirmed,
                    source=f"protocol:{action.device_id}", confidence=confidence,
                )
                if active and confirmed:
                    scene_floor("creator", "listening")
                elif not active:
                    scene_floor("none", "idle")
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.listening":
                active = bool(values.get("active", False))
                self.mary.realtime.mark_listening(
                    active,
                    source=f"protocol:{action.device_id}",
                )
                scene_floor(
                    "creator" if active else "none",
                    "listening" if active else "idle",
                )
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.transcribing":
                active = bool(values.get("active", False))
                self.mary.realtime.mark_transcribing(
                    active,
                    source=f"protocol:{action.device_id}",
                )
                scene_floor(
                    "creator" if active else "none",
                    "transcribing" if active else "idle",
                )
                return _json_safe(self.mary.realtime.status())

            if action.action == "realtime.speech_request":
                return _json_safe(
                    self.mary.realtime.request_speech(
                        str(values.get("text") or ""),
                        source=f"protocol:{action.device_id}",
                        target=str(values.get("target") or "creator")[:120],
                        priority=max(0, min(100, int(values.get("priority", 50)))),
                        interruptible=bool(values.get("interruptible", True)),
                        can_interrupt=bool(values.get("can_interrupt", False)),
                        ttl_seconds=max(1.0, min(300.0, float(values.get("ttl_seconds", 30.0)))),
                        metadata={"surface": str(values.get("surface") or "remote")[:80]},
                    )
                )

            if action.action == "realtime.brain_activity.status":
                return _json_safe(self.mary.realtime.brain_activity.snapshot())

            if action.action == "presence.scene.status":
                return _json_safe(self.application.ecosystem.presence.scene.snapshot())

            if action.action == "presence.observe":
                from mary.presence import PresenceEventType
                allowed = {
                    "foreground_app": PresenceEventType.FOREGROUND_APP,
                    "obs_scene": PresenceEventType.OBS_SCENE,
                    "media_changed": PresenceEventType.MEDIA_CHANGED,
                    "project_changed": PresenceEventType.PROJECT_CHANGED,
                    "creative_changed": PresenceEventType.CREATIVE_CHANGED,
                    "visual_observation": PresenceEventType.VISUAL_OBSERVATION,
                    "system": PresenceEventType.SYSTEM,
                }
                requested = str(values.get("event_type") or "system").strip().casefold()
                event_type = allowed.get(requested, PresenceEventType.SYSTEM)
                summary = " ".join(str(values.get("summary") or "").split()).strip()[:700]
                if not summary:
                    raise ValueError("Presence observations require a summary.")
                metadata = dict(values.get("metadata") or {}) if isinstance(values.get("metadata"), dict) else {}
                published = self.application.ecosystem.presence.publish(
                    event_type,
                    summary,
                    source=f"device:{action.device_id}",
                    importance=max(0.0, min(1.0, float(values.get("importance", .5)))),
                    metadata={
                        str(key)[:60]: value
                        for key, value in list(metadata.items())[:12]
                        if str(key).casefold() not in {"token", "authorization", "api_key", "secret", "password"}
                    },
                )
                return _json_safe({
                    "ok": True,
                    "published": published,
                    "scene": self.application.ecosystem.presence.scene.snapshot(),
                    "authority": "environment_context_only",
                })

            if action.action == "relationship.status":
                relational = self.mary.performance_hardening.relational_presence
                return _json_safe({
                    **relational.snapshot(),
                    "authority": (
                        "canonical relationship history plus bounded ephemeral "
                        "shared-activity state"
                    ),
                })

            if action.action == "relationship.set_mode":
                relational = self.mary.performance_hardening.relational_presence
                result = relational.set_relationship_mode(
                    str(values.get("mode") or ""),
                    source=f"creator_surface:{action.device_id}",
                )
                return _json_safe({
                    "ok": True,
                    **result,
                    "relationship": relational.snapshot(),
                    "authority": "canonical_relationship_owner",
                })

            if action.action == "shared_activity.start":
                relational = self.mary.performance_hardening.relational_presence
                activity = relational.start_activity(
                    str(values.get("activity_type") or "shared"),
                    str(values.get("title") or ""),
                    context=str(values.get("context") or ""),
                )
                return _json_safe({
                    "ok": True,
                    "activity": activity,
                    "relationship": relational.snapshot(),
                    "durable_write_performed": False,
                    "authority": "ephemeral_shared_activity",
                })

            if action.action == "shared_activity.note":
                relational = self.mary.performance_hardening.relational_presence
                activity = relational.note_activity(
                    str(values.get("note") or "")
                )
                return _json_safe({
                    "ok": True,
                    "activity": activity,
                    "relationship": relational.snapshot(),
                    "durable_write_performed": False,
                    "authority": "ephemeral_shared_activity",
                })

            if action.action == "shared_activity.complete":
                relational = self.mary.performance_hardening.relational_presence
                event = relational.complete_activity(
                    summary=str(values.get("summary") or ""),
                    importance=max(
                        0.0,
                        min(1.0, float(values.get("importance", 0.8))),
                    ),
                )
                return _json_safe({
                    "ok": True,
                    "event": event,
                    "relationship": relational.snapshot(),
                    "durable_write_performed": True,
                    "authority": "canonical_relationship_owner",
                })

            if action.action == "shared_activity.cancel":
                relational = self.mary.performance_hardening.relational_presence
                activity = relational.cancel_activity()
                return _json_safe({
                    "ok": True,
                    "cancelled_activity": activity,
                    "relationship": relational.snapshot(),
                    "durable_write_performed": False,
                    "authority": "ephemeral_shared_activity",
                })

            if action.action == "perception.browser.observe":
                from mary.perception import BrowserContext
                raw_metadata = values.get("metadata")
                metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
                context = BrowserContext(
                    page_title=str(values.get("page_title") or "")[:240],
                    url=str(values.get("url") or "")[:2000],
                    visible_text_summary=str(values.get("visible_text_summary") or "")[:700],
                    video_subtitle_segment=str(values.get("video_subtitle_segment") or "")[:500],
                    media_state=str(values.get("media_state") or "")[:120],
                    source=f"browser:{action.device_id}",
                    metadata=metadata,
                )
                observation = self.mary.browser_context_sensor.ingest(
                    context,
                    importance=max(0.0, min(1.0, float(values.get("importance", .45)))),
                )
                return _json_safe({
                    "ok": True,
                    "observation": observation.to_dict(),
                    "authority": "environment_context_only",
                })

            if action.action == "perception.status":
                return _json_safe({
                    **self.mary.perception_director.snapshot(),
                    "assets": self.perception_assets.status(),
                })

            if action.action == "perception.asset.status":
                return _json_safe(self.perception_assets.status())

            if action.action == "perception.asset.register":
                digest = str(values.get("content_sha256") or "").strip().lower()
                item = self.perception_assets.register(
                    kind=str(values.get("kind") or "image")[:40],
                    source=f"creator_surface:{action.device_id}",
                    mime_type=str(values.get("mime_type") or "")[:100],
                    content_sha256=digest,
                    byte_count=int(values.get("byte_count", 0) or 0),
                )
                return _json_safe({
                    "ok": True,
                    "asset": item,
                    "raw_media_stored": False,
                    "authority": "ephemeral_perception_asset_metadata",
                })

            if action.action == "perception.observe":
                description = " ".join(str(values.get("description") or "").split()).strip()[:1400]
                if not description:
                    raise ValueError("Perception observations require a description.")
                metadata = dict(values.get("metadata") or {}) if isinstance(values.get("metadata"), dict) else {}
                observation = self.mary.perception_director.observe(
                    description,
                    modality=str(values.get("modality") or "screen")[:60],
                    source=f"device:{action.device_id}",
                    confidence=max(0.0, min(1.0, float(values.get("confidence", .5)))),
                    importance=max(0.0, min(1.0, float(values.get("importance", .5)))),
                    metadata=metadata,
                )
                self.application.ecosystem.presence.scene.observe(
                    event_id=observation.id,
                    kind="visual_observation",
                    source=observation.source,
                    summary=observation.description,
                    importance=max(0.0, min(1.0, float(values.get("importance", .5)))),
                    metadata={
                        "modality": observation.modality,
                        "confidence": observation.confidence,
                    },
                )
                return _json_safe({
                    "ok": True,
                    "observation": observation.to_dict(),
                    "scene": self.application.ecosystem.presence.scene.snapshot(),
                })

            if action.action == "stream.status":
                return _json_safe(self.application.ecosystem.streaming.snapshot())

            if action.action == "stream.chat.ingest":
                from mary.streaming import ChatMessage
                message = ChatMessage(
                    message_id=str(values.get("message_id") or "")[:160],
                    author_id=str(values.get("author_id") or "unknown")[:160],
                    display_name=str(values.get("display_name") or "viewer")[:120],
                    text=str(values.get("text") or "")[:1000],
                    platform=str(values.get("platform") or "stream")[:40],
                    channel=str(values.get("channel") or "")[:120],
                    direct_to_mary=bool(values.get("direct_to_mary", False)),
                    metadata={"device_id": action.device_id},
                )
                creator_speaking = str(self.mary.realtime.status().get("phase") or "") in {"listening", "transcribing", "thinking"}
                return _json_safe(
                    self.application.ecosystem.ingest_stream_chat(
                        message,
                        creator_speaking=creator_speaking,
                    )
                )

            if action.action == "world.status":
                return _json_safe({
                    "context": self.application.ecosystem.world.snapshot(),
                    "pulse": self.application.ecosystem.world_pulse.snapshot(),
                    "beliefs": self.mary.world_model.status(),
                    "temporal": self.mary.temporal_knowledge.status(),
                    "contradictions": [
                        item.to_dict()
                        for item in self.mary.world_model.contradictions(limit=12)
                    ],
                    "reconciliation_queue": self.mary.world_model.reconciliation_queue(limit=24),
                    "authority": "evidence/status projection only",
                })

            if action.action == "world.reconcile":
                belief_id = str(values.get("belief_id") or "").strip()
                if not belief_id:
                    raise ValueError("world reconciliation requires belief_id")
                belief = self.mary.world_model.reconcile(
                    belief_id,
                    resolved_by=f"protocol:{action.device_id}",
                    source=str(values.get("source") or "")[:240] or None,
                )
                temporal_relation = self.mary.temporal_knowledge.record(
                    subject=belief.subject,
                    predicate=belief.predicate,
                    value=belief.value,
                    source=f"world_reconcile:{action.device_id}",
                    confidence=belief.confidence,
                    authority="creator",
                    supersede_current=True,
                )
                return _json_safe({
                    "ok": True,
                    "belief": belief.to_dict(),
                    "temporal_relation": asdict(temporal_relation),
                    "policy": "explicit reconciliation only; competing beliefs are retired as history rather than deleted",
                })

            if action.action == "world.refresh_plan":
                return _json_safe({
                    "due": self.application.ecosystem.world_pulse.due(
                        limit=max(1, min(16, int(values.get("limit", 8)))),
                        force=bool(values.get("force", False)),
                    ),
                    "policy": "research plan only; execute through an approved web/research boundary",
                })

            if action.action == "world.ingest":
                from mary.knowledge import WorldContextItem
                item = WorldContextItem(
                    topic=str(values.get("topic") or "")[:180],
                    summary=str(values.get("summary") or "")[:1200],
                    source=str(values.get("source") or f"protocol:{action.device_id}")[:180],
                    lane=str(values.get("lane") or "general")[:60],
                    confidence=max(0.0, min(1.0, float(values.get("confidence", .5)))),
                    ttl_hours=max(.25, min(720.0, float(values.get("ttl_hours", 24.0)))),
                    url=str(values.get("url") or "")[:500],
                    metadata={"device_id": action.device_id},
                )
                self.application.ecosystem.world.ingest(item)
                self.application.ecosystem.world_pulse.mark_refreshed(item.lane)
                return _json_safe({
                    "ok": True,
                    "item": item.to_dict(),
                    "world": self.application.ecosystem.world.snapshot(),
                    "pulse": self.application.ecosystem.world_pulse.snapshot(),
                })

            if action.action == "world.accept_evidence":
                item_id = str(values.get("item_id") or "").strip()
                item = self.application.ecosystem.world.get(item_id)
                if item is None:
                    raise KeyError("world context item is missing or expired")
                subject = " ".join(str(values.get("subject") or "").split())[:240]
                predicate = " ".join(str(values.get("predicate") or "").split())[:160]
                if not subject or not predicate:
                    raise ValueError("world evidence acceptance requires subject and predicate")

                raw_value = values.get("value")
                if isinstance(raw_value, str):
                    accepted_value: Any = " ".join(raw_value.split())[:2000]
                elif isinstance(raw_value, (int, float, bool)) or raw_value is None:
                    accepted_value = raw_value
                elif isinstance(raw_value, (list, tuple)):
                    accepted_value = [
                        (
                            " ".join(str(entry).split())[:300]
                            if not isinstance(entry, (int, float, bool)) and entry is not None
                            else entry
                        )
                        for entry in list(raw_value)[:32]
                    ]
                elif isinstance(raw_value, dict):
                    accepted_value = {
                        str(key)[:80]: (
                            " ".join(str(entry).split())[:300]
                            if not isinstance(entry, (int, float, bool)) and entry is not None
                            else entry
                        )
                        for key, entry in list(raw_value.items())[:24]
                    }
                else:
                    accepted_value = " ".join(str(raw_value).split())[:2000]

                requested_confidence = max(
                    0.0,
                    min(1.0, float(values.get("confidence", item.confidence))),
                )
                supersede_current = bool(values.get("supersede_current", False))
                accepted_confidence = min(
                    float(item.confidence),
                    requested_confidence,
                )
                belief = self.mary.world_model.observe(
                    subject=subject,
                    predicate=predicate,
                    value=accepted_value,
                    source=item.source,
                    belief_type=str(values.get("belief_type") or "fact")[:40],
                    confidence=accepted_confidence,
                    authority="verified_external",
                    evidence_ids=(f"world_context:{item.id}",),
                    verification="verified",
                    observed_at=item.observed_at,
                    supersede_current=supersede_current,
                    metadata={
                        "world_context_id": item.id,
                        "lane": item.lane,
                        "url": item.url,
                        "accepted_by": action.device_id,
                    },
                )
                temporal_relation = self.mary.temporal_knowledge.record(
                    subject=subject,
                    predicate=predicate,
                    value=accepted_value,
                    source=item.source,
                    confidence=accepted_confidence,
                    authority="verified_external",
                    valid_from=item.observed_at,
                    supersede_current=supersede_current,
                )
                return _json_safe({
                    "ok": True,
                    "belief": belief.to_dict(),
                    "temporal_relation": asdict(temporal_relation),
                    "source_context": item.to_dict(),
                    "policy": (
                        "explicit evidence acceptance only; accepted facts enter "
                        "both belief and temporal evidence stores; "
                        "external context never promotes itself automatically"
                    ),
                })

            if action.action == "model.adapter.status":
                return _json_safe({
                    **self.application.ecosystem.adapter_lab.snapshot(),
                    "reviewed_candidates": self.application.ecosystem.model_candidates.snapshot(),
                })

            if action.action == "model.experiment.import_evidence":
                evidence = values.get("evidence")
                if not isinstance(evidence, dict):
                    raise ValueError("model experiment evidence import requires an evidence object")
                ledger = self._model_experiment_ledger()
                record = ledger.import_portable_evidence(
                    evidence,
                    reviewed_by=f"creator:{action.device_id}",
                )
                return _json_safe({
                    "ok": True,
                    "experiment": record.to_dict(),
                    "nodes": self._model_experiment_trial_nodes(record.id),
                    "core_registration_present": True,
                    "execution_performed": False,
                    "production_route_changed": False,
                    "promotion_performed": False,
                    "identity_or_memory_authority_granted": False,
                    "authority": "explicit_creator_imported_experiment_evidence",
                })

            if action.action == "model.experiment.status":
                requested = str(values.get("experiment_id") or "").strip()[:160]
                from mary.runtime.system_fabric import build_system_fabric_projection
                fabric = build_system_fabric_projection(self.application)
                return _json_safe({
                    "experiments": dict(dict(fabric.get("models") or {}).get("experiments") or {}),
                    "nodes": self._model_experiment_trial_nodes(requested),
                    "requested_experiment_id": requested,
                    "execution_performed": False,
                    "promotion_performed": False,
                    "authority": "experiment_evidence_only",
                })

            if action.action == "model.experiment.dispatch":
                experiment_id = str(values.get("experiment_id") or "").strip()[:160]
                prompt = " ".join(str(values.get("prompt") or "").split())[:12_000]
                if not experiment_id:
                    raise ValueError("model experiment dispatch requires experiment_id")
                if not prompt:
                    raise ValueError("model experiment dispatch requires a prompt")
                candidates = [
                    item for item in self._model_experiment_trial_nodes(experiment_id)
                    if bool(item.get("runnable"))
                ]
                if not candidates:
                    raise PermissionError(
                        "No live node advertises this exact benchmarked experiment "
                        "with device-local runtime permission."
                    )
                selected = candidates[0]
                try:
                    max_tokens = max(1, min(1024, int(values.get("max_tokens", 512) or 512)))
                except (TypeError, ValueError) as exc:
                    raise ValueError("model experiment max_tokens must be an integer") from exc
                try:
                    temperature = max(0.0, min(1.5, float(values.get("temperature", 0.7))))
                except (TypeError, ValueError) as exc:
                    raise ValueError("model experiment temperature must be numeric") from exc
                task = self.device_tasks.enqueue(
                    self.mary.node_registry,
                    capability=str(selected.get("capability") or "llm.llama_cpp"),
                    intent=(
                        "Run an explicit reviewed Mary model/adapter experiment "
                        f"{experiment_id}; output is experiment evidence only."
                    ),
                    args={
                        "experiment_id": experiment_id,
                        "messages": [
                            {
                                "role": "system",
                                "content": (
                                    "You are an explicit local model experiment. "
                                    "Generate only the requested experimental text. "
                                    "Do not claim this output is canonical Mary memory, "
                                    "identity, relationship state, a completed tool action, "
                                    "or a production routing decision."
                                ),
                            },
                            {"role": "user", "content": prompt},
                        ],
                        "role": "utility",
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    },
                    requester_device_id=action.device_id,
                    preferred_node_id=str(selected["node_id"]),
                )
                experiment_tasks = getattr(self, "_model_experiment_tasks", None)
                if experiment_tasks is None:
                    experiment_tasks = {}
                    self._model_experiment_tasks = experiment_tasks
                experiment_tasks[str(task.task_id)] = experiment_id
                lineage_recorded = False
                try:
                    self._model_experiment_ledger().record_trial_dispatch(
                        experiment_id,
                        task_id=str(task.task_id),
                        node_id=str(selected["node_id"]),
                        capability=str(selected.get("capability") or "llm.llama_cpp"),
                    )
                    lineage_recorded = True
                except Exception:
                    lineage_recorded = False
                return _json_safe({
                    "ok": True,
                    "experiment_id": experiment_id,
                    "node": selected,
                    "task": task.to_dict(),
                    "execution": "queued_explicit_trial",
                    "experiment_lineage_recorded": lineage_recorded,
                    "production_route_changed": False,
                    "promotion_performed": False,
                    "authority": "experiment_trial_only",
                })

            if action.action == "mind.rebuild_reservoir":
                records = int(self.mary.mind.rebuild_reservoir())
                return _json_safe({
                    "ok": True,
                    "records": records,
                    "status": self.mary.mind.status(),
                })

            if action.action == "mind.maintenance":
                return _json_safe(self.mary.mind.maintenance())

            if action.action == "continuity.status":
                return _json_safe(self.mary.experiential_continuity.status())

            if action.action == "continuity.maintenance":
                self.enforce_execution_policy("continuity.maintenance")
                return _json_safe(self.mary.experiential_continuity.maintenance())

            if action.action == "continuity.skill.status":
                candidates = list(self.mary.procedural_skills.candidates())[:50]
                approved = list(self.mary.procedural_skills.approved())[:50]
                return _json_safe({
                    "status": self.mary.procedural_skills.status(),
                    "candidates": [self._skill_view(item) for item in candidates],
                    "approved": [self._skill_view(item) for item in approved],
                    "revision_queue": self.mary.procedural_skills.revision_queue(limit=50),
                    "revision_lineage": self.mary.procedural_skills.revision_lineage(
                        limit=100,
                        competence=self.mary.competence,
                    ),
                    "revision_review_history": self.mary.procedural_skills.revision_review_history(
                        limit=100,
                    ),
                    "revision_adoption_evidence": self.mary.procedural_skills.revision_adoption_evidence(
                        limit=100,
                    ),
                    "execution_performed": False,
                })

            if action.action == "continuity.skill.revise":
                skill_id = str(values.get("skill_id") or "").strip()
                reason = str(values.get("reason") or "").strip()
                candidate = self.mary.procedural_skills.register_revision(
                    skill_id,
                    reason=reason,
                    description=(
                        str(values.get("description"))
                        if values.get("description") is not None
                        else None
                    ),
                    steps=(
                        tuple(str(item) for item in list(values.get("steps") or [])[:32])
                        if "steps" in values
                        else None
                    ),
                    verification=(
                        tuple(str(item) for item in list(values.get("verification") or [])[:24])
                        if "verification" in values
                        else None
                    ),
                    failure_recovery=(
                        tuple(str(item) for item in list(values.get("failure_recovery") or [])[:24])
                        if "failure_recovery" in values
                        else None
                    ),
                    source=f"protocol:{action.device_id}",
                )
                return _json_safe({
                    "ok": True,
                    "candidate": self._skill_view(candidate),
                    "promotion_performed": False,
                    "authority": "review candidate only",
                })

            if action.action == "continuity.skill.approve":
                skill_id = str(values.get("skill_id") or "").strip()
                candidate = self.mary.procedural_skills.get(skill_id)
                if str(getattr(candidate, "supersedes", "") or "").strip():
                    reviewed = self.mary.procedural_skills.review_revision(
                        skill_id,
                        decision="approve",
                        reviewed_by=f"protocol:{action.device_id}",
                        reason=str(values.get("reason") or "")[:800],
                        competence=self.mary.competence,
                    )
                    skill = reviewed["skill"]
                    review = dict(reviewed["review"])
                else:
                    skill = self.mary.procedural_skills.approve(
                        skill_id,
                        approved_by=f"protocol:{action.device_id}",
                    )
                    review = {}
                return _json_safe({
                    "ok": True,
                    "skill": self._skill_view(skill),
                    "revision_review": review,
                    "execution_performed": False,
                    "authority": "explicit creator approval",
                })

            if action.action == "continuity.skill.reject":
                skill_id = str(values.get("skill_id") or "").strip()
                candidate = self.mary.procedural_skills.get(skill_id)
                if str(getattr(candidate, "supersedes", "") or "").strip():
                    reviewed = self.mary.procedural_skills.review_revision(
                        skill_id,
                        decision="reject",
                        reviewed_by=f"protocol:{action.device_id}",
                        reason=str(values.get("reason") or "")[:800],
                        competence=self.mary.competence,
                    )
                    skill = reviewed["skill"]
                    review = dict(reviewed["review"])
                else:
                    skill = self.mary.procedural_skills.reject(skill_id)
                    review = {}
                return _json_safe({
                    "ok": True,
                    "skill": self._skill_view(skill),
                    "revision_review": review,
                    "execution_performed": False,
                    "authority": "explicit creator rejection",
                })

            if action.action == "continuity.skill.recommend":
                plan_id = str(values.get("plan_id") or "").strip()
                step_id = str(values.get("step_id") or "").strip()
                plan = self.mary.executive_plans.get(plan_id)
                step = self.mary.executive_plans.get_step(plan_id, step_id)
                return _json_safe({
                    "ok": True,
                    "plan_id": plan_id,
                    "step_id": step_id,
                    "linked_skill_id": str(getattr(step, "skill_id", "") or ""),
                    "recommendations": self._recommend_skills_for_plan_step(
                        plan,
                        step,
                        limit=max(1, min(8, int(values.get("limit", 3)))),
                    ),
                    "execution_performed": False,
                    "authority": (
                        "recommendation only; only creator-approved procedures "
                        "are visible and no capability permission is granted"
                    ),
                })

            if action.action == "continuity.plan.bind_skill":
                plan_id = str(values.get("plan_id") or "").strip()
                step_id = str(values.get("step_id") or "").strip()
                skill_id = str(values.get("skill_id") or "").strip()
                step = self.mary.executive_plans.get_step(plan_id, step_id)
                skill = self.mary.procedural_skills.get(skill_id)
                if skill.status != "approved":
                    raise PermissionError(
                        "only a creator-approved procedural skill may be bound"
                    )
                capabilities = tuple(step.required_capabilities)
                if len(capabilities) != 1:
                    raise ValueError(
                        "skill binding requires one atomic typed capability"
                    )
                if not set(skill.required_capabilities).issubset(
                    {capabilities[0]}
                ):
                    raise ValueError(
                        "skill capabilities do not fit this atomic plan step"
                    )
                bound = self.mary.executive_plans.bind_skill(
                    plan_id,
                    step_id,
                    skill_id,
                )
                return _json_safe({
                    "ok": True,
                    "step": self._plan_step_view(bound),
                    "procedure": self._skill_view(skill),
                    "execution_performed": False,
                    "authority": (
                        f"explicit procedural binding from {action.device_id}; "
                        "execution permission remains separate"
                    ),
                })

            if action.action == "continuity.improvement.propose":
                from mary.runtime.system_fabric import (
                    build_improvement_proposal,
                    build_system_fabric_projection,
                )

                fabric = build_system_fabric_projection(self.application)
                agenda = dict(fabric.get("improvement_agenda") or {})
                proposal = build_improvement_proposal(
                    agenda,
                    kind=str(values.get("kind") or ""),
                    subject=str(values.get("subject") or ""),
                )
                return _json_safe({
                    "ok": True,
                    "proposal": proposal,
                    "agenda_version": str(agenda.get("version") or ""),
                    "execution_performed": False,
                    "plan_created": False,
                    "authority": (
                        "proposal only; creator must explicitly choose the next "
                        "typed runtime action before any durable or executable change"
                    ),
                })

            if action.action == "continuity.plan.status":
                self._settle_terminal_continuity_links()
                plan_id = str(values.get("plan_id") or "").strip()
                if plan_id:
                    plan = self.mary.executive_plans.get(plan_id)
                    return _json_safe({
                        "plan": self._plan_view(plan),
                        "status": self.mary.executive_plans.status(),
                    })
                plans = list(self.mary.executive_plans.active())[:20]
                return _json_safe({
                    "plans": [self._plan_view(plan) for plan in plans],
                    "status": self.mary.executive_plans.status(),
                    "task_links": len(self._continuity_task_links),
                    "policy": (
                        "durable explicit progress only; plan state does not grant "
                        "tool/node execution permission"
                    ),
                })

            if action.action == "continuity.plan.create":
                raw_steps = values.get("steps") or []
                raw_tags = values.get("tags") or []
                if not isinstance(raw_steps, (list, tuple)):
                    raise ValueError("plan steps must be a list")
                if not isinstance(raw_tags, (list, tuple)):
                    raise ValueError("plan tags must be a list")
                plan = self.mary.executive_plans.create(
                    objective=str(values.get("objective") or "")[:1600],
                    source=f"protocol:{action.device_id}",
                    steps=[str(item)[:800] for item in list(raw_steps)[:64]],
                    priority=max(0.0, min(1.0, float(values.get("priority", .5)))),
                    goal_id=str(values.get("goal_id") or "")[:160],
                    workflow_id=str(values.get("workflow_id") or "")[:160],
                    parent_plan_id=str(values.get("parent_plan_id") or "")[:160],
                    tags=[str(item)[:80] for item in list(raw_tags)[:24]],
                )
                return _json_safe({
                    "ok": True,
                    "plan": self._plan_view(plan),
                    "execution_performed": False,
                })

            if action.action == "continuity.plan.add_step":
                def bounded_list(name: str, *, limit: int, width: int) -> list[str]:
                    raw = values.get(name) or []
                    if not isinstance(raw, (list, tuple)):
                        raise ValueError(f"{name} must be a list")
                    return [
                        str(item).strip()[:width]
                        for item in list(raw)[:limit]
                        if str(item).strip()
                    ]

                step = self.mary.executive_plans.add_step(
                    str(values.get("plan_id") or ""),
                    title=str(values.get("title") or "")[:800],
                    depends_on=bounded_list("depends_on", limit=50, width=180),
                    blockers=bounded_list("blockers", limit=32, width=240),
                    required_capabilities=bounded_list(
                        "required_capabilities", limit=16, width=160
                    ),
                    required_approvals=bounded_list(
                        "required_approvals", limit=16, width=160
                    ),
                    verification=bounded_list("verification", limit=24, width=300),
                    skill_id=str(values.get("skill_id") or "")[:180],
                )
                return _json_safe({
                    "ok": True,
                    "step": self._plan_step_view(step),
                    "plan": self._plan_view(
                        self.mary.executive_plans.get(str(values.get("plan_id") or ""))
                    ),
                    "execution_performed": False,
                })

            if action.action == "continuity.plan.satisfy_approval":
                plan_id = str(values.get("plan_id") or "")
                step_id = str(values.get("step_id") or "")
                approval = str(values.get("approval") or "").strip()[:160]
                if not approval:
                    raise ValueError("approval is required")
                step = self.mary.executive_plans.satisfy_approval(
                    plan_id, step_id, approval
                )
                return _json_safe({
                    "ok": True,
                    "step": self._plan_step_view(step),
                    "execution_performed": False,
                    "authority": f"explicit runtime action from {action.device_id}",
                })

            if action.action == "continuity.plan.resolve_blocker":
                plan_id = str(values.get("plan_id") or "")
                step_id = str(values.get("step_id") or "")
                blocker = str(values.get("blocker") or "").strip()[:240]
                if not blocker:
                    raise ValueError("blocker is required")
                step = self.mary.executive_plans.resolve_blocker(
                    plan_id, step_id, blocker
                )
                return _json_safe({
                    "ok": True,
                    "step": self._plan_step_view(step),
                    "plan": self._plan_view(self.mary.executive_plans.get(plan_id)),
                    "execution_performed": False,
                })

            if action.action == "continuity.plan.next":
                self._settle_terminal_continuity_links()
                next_actions = self.mary.executive_plans.next_actions(
                    available_capabilities=self._plan_capabilities(),
                    granted_approvals=(),
                    limit=max(1, min(32, int(values.get("limit", 8)))),
                )
                enriched = []
                for item in next_actions:
                    row = dict(item)
                    try:
                        plan = self.mary.executive_plans.get(
                            str(row.get("plan_id") or "")
                        )
                        step = self.mary.executive_plans.get_step(
                            str(row.get("plan_id") or ""),
                            str(row.get("step_id") or ""),
                        )
                        if str(getattr(step, "skill_id", "") or ""):
                            skill = self.mary.procedural_skills.get(step.skill_id)
                            if skill.status == "approved":
                                row["linked_procedure"] = self._skill_view(skill)
                        else:
                            row["skill_recommendations"] = (
                                self._recommend_skills_for_plan_step(
                                    plan,
                                    step,
                                    limit=3,
                                )
                            )
                            row["procedure_selection"] = (
                                self._select_skill_for_plan_step(plan, step)
                            )
                    except Exception:
                        pass
                    enriched.append(row)
                return _json_safe({
                    "next_actions": enriched,
                    "policy": (
                        "readiness plus approved procedural guidance only; node "
                        "execution still requires a separate explicit dispatch "
                        "and device-local permission"
                    ),
                })

            if action.action == "continuity.plan.dispatch":
                self._settle_terminal_continuity_links()
                plan_id = str(values.get("plan_id") or "").strip()
                step_id = str(values.get("step_id") or "").strip()
                plan = self.mary.executive_plans.get(plan_id)
                step = self.mary.executive_plans.get_step(plan_id, step_id)

                if plan.status in {"paused", "completed", "failed", "cancelled"}:
                    raise ValueError(f"plan is not dispatchable: {plan.status}")
                if step.status not in {"pending", "ready"}:
                    raise ValueError(f"plan step is not dispatchable: {step.status}")
                if step.blockers:
                    raise ValueError("plan step has unresolved blockers")
                if step.required_approvals:
                    raise PermissionError(
                        "plan step still requires explicit approval: "
                        + ", ".join(step.required_approvals)
                    )
                completed_steps = {
                    item.id for item in plan.steps if item.status == "completed"
                }
                if not set(step.depends_on).issubset(completed_steps):
                    raise ValueError("plan step dependencies are not complete")
                capabilities = tuple(step.required_capabilities)
                if len(capabilities) != 1:
                    raise ValueError(
                        "dispatchable plan steps must name exactly one typed capability"
                    )
                capability = capabilities[0]

                skill_id = str(step.skill_id or "")
                skill = None
                procedure_selection: dict[str, Any] | None = None
                procedure_source = "explicit_plan_binding" if skill_id else "none"
                if not skill_id:
                    procedure_selection = self._select_skill_for_plan_step(plan, step)
                    if bool(procedure_selection.get("selected")):
                        skill_id = str(procedure_selection.get("skill_id") or "")
                        procedure_source = "evidence_selected_for_dispatch"
                procedure_review_provenance: dict[str, Any] = {}
                if skill_id:
                    skill = self.mary.procedural_skills.get(skill_id)
                    if skill.status != "approved":
                        raise PermissionError("linked procedural skill is not creator-approved")
                    if not set(skill.required_capabilities).issubset({capability}):
                        raise ValueError(
                            "linked skill requires capabilities outside this atomic plan step"
                        )
                    latest_review = getattr(
                        self.mary.procedural_skills,
                        "latest_revision_review",
                        None,
                    )
                    if callable(latest_review):
                        try:
                            procedure_review_provenance = dict(
                                latest_review(skill_id) or {}
                            )
                        except Exception:
                            procedure_review_provenance = {}

                task_args = values.get("args") or {}
                if not isinstance(task_args, dict):
                    raise ValueError("plan dispatch args must be a JSON object")
                task = self.device_tasks.enqueue(
                    self.mary.node_registry,
                    capability=capability,
                    intent=step.title,
                    args=dict(task_args),
                    requester_device_id=action.device_id,
                    preferred_node_id=(
                        str(values.get("preferred_node_id") or "").strip() or None
                    ),
                )
                started = self.mary.executive_plans.start_step(
                    plan_id,
                    step_id,
                    node_id=str(getattr(task, "selected_node_id", "") or ""),
                )
                self._continuity_task_links[str(task.task_id)] = {
                    "plan_id": plan_id,
                    "step_id": step_id,
                    "skill_id": skill_id,
                    "review_id": str(
                        procedure_review_provenance.get("id") or ""
                    ),
                }
                return _json_safe({
                    "ok": True,
                    "task": task.to_dict(),
                    "step": self._plan_step_view(started),
                    "plan": self._plan_view(self.mary.executive_plans.get(plan_id)),
                    "procedure": (
                        self._skill_view(skill)
                        if skill is not None
                        else None
                    ),
                    "procedure_source": procedure_source,
                    "procedure_selection": procedure_selection,
                    "procedure_review_provenance": procedure_review_provenance,
                    "execution": {
                        "queued": True,
                        "core_execution_gate_passed": True,
                        "device_permission_enforced": True,
                        "policy": (
                            "explicit typed plan dispatch; an unbound step may use only a "
                            "creator-approved demonstrated non-degrading procedure selected "
                            "from prior outcome evidence; Core sleep/offline gate and selected-node "
                            "local permission both pass separately before queueing"
                        ),
                    },
                })

            if action.action == "llm.probe":
                return _json_safe(self._probe_llm_provider(values))

            if action.action == "presence.idle_tick":
                self.enforce_execution_policy("presence.idle_tick")
                return _json_safe(
                    self.application.ecosystem.presence.idle_tick(
                        focus_active=bool(values.get("focus_active", False))
                    )
                )

            if action.action == "runtime.performance.status":
                return _json_safe(self.mary.performance_profiles.status())

            if action.action == "runtime.performance.set":
                self.mary.performance_profiles.set(
                    str(values.get("profile") or values.get("name") or "balanced")
                )
                return _json_safe(self.mary.performance_profiles.status())

            if action.action == "game.action.preview":
                from mary.game_control import GameAction
                raw_constraints = values.get("constraints")
                constraints = dict(raw_constraints) if isinstance(raw_constraints, dict) else {}
                action_model = GameAction(
                    verb=str(values.get("verb") or ""),
                    target=str(values.get("target") or ""),
                    game_id=str(values.get("game_id") or ""),
                    urgency=float(values.get("urgency", .5)),
                    constraints=constraints,
                )
                return _json_safe(self.mary.game_action_router.route(action_model))

            if action.action == "capability.invocations.status":
                return _json_safe(self.mary.capability_invocations.status())

            if action.action == "performance.context.status":
                return _json_safe(
                    self._performance_context_status(action.device_id)
                )

            if action.action == "performance.context.set":
                return _json_safe(
                    self._set_performance_context(
                        action.device_id,
                        str(values.get("mode") or "private"),
                    )
                )

            if action.action == "presence.pulse":
                return _json_safe(self._presence_pulse(values, device_id=action.device_id))

            if action.action == "social.status":
                social = getattr(self.mary, "social_presence", None)
                if social is None:
                    raise RuntimeError("Mary social presence is unavailable.")
                return _json_safe(
                    social.status(
                        limit=max(1, min(32, int(values.get("limit", 12)))),
                    )
                )

            if action.action == "social.proposal":
                social = getattr(self.mary, "social_presence", None)
                if social is None:
                    raise RuntimeError("Mary social presence is unavailable.")
                return _json_safe(
                    social.proposal(str(values.get("proposal_id") or ""))
                )

            if action.action == "social.propose":
                return _json_safe(
                    self._social_propose(values, device_id=action.device_id)
                )

            if action.action == "social.approve":
                social = getattr(self.mary, "social_presence", None)
                if social is None:
                    raise RuntimeError("Mary social presence is unavailable.")
                proposal = social.approve(
                    str(values.get("proposal_id") or ""),
                    edited_content=str(values.get("edited_content") or ""),
                    note=str(values.get("note") or ""),
                )
                return _json_safe({
                    "ok": True,
                    "proposal": proposal,
                    "voice_request": {
                        "text": str(proposal.get("content") or ""),
                        "delivery_plan": dict(proposal.get("delivery_plan") or {}),
                    },
                    "publication": {
                        "automatic": False,
                        "creator_approval_required": True,
                        "next": "publish externally, then record with social.mark_published",
                    },
                })

            if action.action == "social.reject":
                social = getattr(self.mary, "social_presence", None)
                if social is None:
                    raise RuntimeError("Mary social presence is unavailable.")
                proposal = social.reject(
                    str(values.get("proposal_id") or ""),
                    reason=str(values.get("reason") or ""),
                )
                return _json_safe({"ok": True, "proposal": proposal})

            if action.action == "social.mark_published":
                social = getattr(self.mary, "social_presence", None)
                if social is None:
                    raise RuntimeError("Mary social presence is unavailable.")
                proposal = social.mark_published(
                    str(values.get("proposal_id") or ""),
                    public_url=str(values.get("public_url") or ""),
                    external_id=str(values.get("external_id") or ""),
                    published_at=str(values.get("published_at") or ""),
                )
                return _json_safe({
                    "ok": True,
                    "proposal": proposal,
                    "external_write_performed": False,
                    "authority": "publication_confirmation_only",
                })

            if action.action == "training.feedback.status":
                return _json_safe(self.mary.training_feedback.status())

            if action.action == "training.dataset.preview":
                from mary.training import MaryTrainingDatasetExporter
                return _json_safe(MaryTrainingDatasetExporter().preview(self.mary.training_feedback))

            if action.action == "production.jobs.preview":
                return self.production_jobs(str(values.get("production_id") or ""))

            if action.action == "integration.status":
                return self.integration_status()

            if action.action == "training.feedback.record":
                tags = values.get("tags") or []
                if not isinstance(tags, (list, tuple)):
                    raise ValueError("training feedback tags must be a list")
                patterns = values.get("character_patterns") or []
                if not isinstance(patterns, (list, tuple)):
                    raise ValueError("training feedback character_patterns must be a list")
                record = self.mary.training_feedback.record(
                    rating=str(values.get("rating") or "neutral"),
                    user_text=str(values.get("user_text") or ""),
                    context_text=str(values.get("context_text") or ""),
                    assistant_text=str(values.get("assistant_text") or ""),
                    chosen_text=str(values.get("chosen_text") or values.get("correction_text") or ""),
                    source_kind=str(values.get("source_kind") or "creator_turn"),
                    input_authority=str(values.get("input_authority") or "creator"),
                    provider=str(values.get("provider") or "unknown"),
                    model=str(values.get("model") or "unknown"),
                    conversation_mode=str(values.get("conversation_mode") or "adaptive"),
                    performance_context=str(values.get("performance_context") or "private"),
                    character_patterns=list(patterns),
                    tags=list(tags),
                    note=str(values.get("note") or ""),
                    turn_id=str(values.get("turn_id") or ""),
                )
                return _json_safe({
                    "ok": True,
                    "id": record.id,
                    "status": self.mary.training_feedback.status(),
                })

        raise ValueError(f"Unsupported runtime action: {action.action}")

    def _social_propose(
        self,
        values: dict[str, Any],
        *,
        device_id: str,
    ) -> dict[str, Any]:
        """Generate one public-safe social draft through canonical Mary.

        This deliberately uses a Mary-initiated/context-only turn.  The creator's
        brief may shape the task, but it is not learned as creator biography or
        relationship evidence.  The performance context is temporarily public
        and is restored before returning.
        """

        social = getattr(self.mary, "social_presence", None)
        if social is None:
            raise RuntimeError("Mary social presence is unavailable.")
        self.enforce_execution_policy("turn.execute")

        kind = social.normalize_kind(values.get("kind") or "caption")
        platform = social.normalize_platform(values.get("platform") or "instagram")
        default_limit = {
            "bio": 240,
            "reply": 1_200,
            "story": 1_200,
            "caption": 2_200,
            "post": 2_200,
            "reel_script": 4_000,
        }.get(kind, 2_200)
        try:
            max_chars = max(
                80,
                min(8_000, int(values.get("max_chars", default_limit))),
            )
        except (TypeError, ValueError):
            max_chars = default_limit

        raw_context = values.get("context")
        context = dict(raw_context) if isinstance(raw_context, dict) else {}
        prompt = social.prompt_for_draft(
            kind=kind,
            platform=platform,
            brief=values.get("brief") or "",
            media_summary=values.get("media_summary") or "",
            context=context,
            audience_text=values.get("audience_text") or "",
            tone=values.get("tone") or "",
            max_chars=max_chars,
        )

        manager = getattr(self.mary, "performance_context", None)
        previous_mode = str(getattr(manager, "mode", "private") or "private")
        if not callable(getattr(manager, "set_mode", None)):
            raise RuntimeError("Mary performance context is unavailable.")

        before = self._state_fingerprint()
        manager.set_mode("performance")
        try:
            result = self.application.run(
                prompt,
                metadata={
                    "surface": "social",
                    "transport": "core",
                    "conversation_id": f"social-{platform}"[:160],
                    "device_id": str(device_id or "unknown-device")[:160],
                    "initiated_by": "mary_initiative",
                    "input_authority": "context_only",
                    "presence_action": "react",
                    "social_kind": kind,
                    "social_platform": platform,
                },
            )
        finally:
            manager.set_mode(previous_mode)

        if not bool(getattr(result, "success", False)):
            raise RuntimeError("Mary could not create the social draft.")

        content = str(getattr(result, "output", "") or "").strip()
        if not content:
            raise RuntimeError("Mary returned an empty social draft.")
        if len(content) > max_chars:
            content = content[:max_chars].rstrip()

        display = self._display_hints(result)
        delivery_plan = dict(display.get("delivery_plan") or {})
        performance_packet = dict(display.get("performance_packet") or {})
        provenance = self._provenance(result)
        conversation_id = f"social-{platform}"[:160]
        proposal = social.create_proposal(
            platform=platform,
            kind=kind,
            content=content,
            brief=values.get("brief") or "",
            media_summary=values.get("media_summary") or "",
            context=context,
            audience_text=values.get("audience_text") or "",
            asset_refs=values.get("asset_refs") or [],
            tags=values.get("tags") or [],
            collaborators=values.get("collaborators") or [],
            delivery_plan=delivery_plan,
            performance_packet=performance_packet,
            provenance=provenance,
            conversation_id=conversation_id,
            supersedes_id=values.get("supersedes_id") or "",
        )
        after = self._state_fingerprint()
        return {
            "ok": True,
            "proposal": proposal,
            "display_hints": display,
            "voice_request": {
                "text": str(proposal.get("content") or ""),
                "delivery_plan": delivery_plan,
            },
            "creative_brief": dict(proposal.get("creative_brief") or {}),
            "canonical_state_changes": self._state_changes(before, after),
            "publication": {
                "automatic": False,
                "creator_approval_required": True,
                "external_write_performed": False,
            },
            "authority": "canonical_mary_public_draft_creator_review_required",
        }

    def _performance_context_status(self, device_id: str | None) -> dict[str, Any]:
        """Return the presentation context for one creator surface/device.

        This is deliberately ephemeral. It never creates another Mary identity
        or persists a mode into canonical memory/relationship state.
        """

        manager = getattr(self.mary, "performance_context", None)
        if not callable(getattr(manager, "status", None)):
            return {
                "mode": "private",
                "enabled": False,
                "scope": "device",
                "scope_id": str(device_id or "unknown-device")[:160],
            }
        scope_id = str(device_id or "unknown-device")[:160]
        desired = self._surface_performance_modes.get(scope_id)
        if not desired:
            payload = dict(manager.status() or {})
        else:
            previous = str(getattr(manager, "mode", "private") or "private")
            manager.set_mode(desired)
            try:
                payload = dict(manager.status() or {})
            finally:
                manager.set_mode(previous)
        payload.update({
            "scope": "device",
            "scope_id": scope_id,
            "canonical_identity": "mary_core",
        })
        return payload

    def _set_performance_context(
        self,
        device_id: str | None,
        mode: str,
    ) -> dict[str, Any]:
        manager = getattr(self.mary, "performance_context", None)
        if not callable(getattr(manager, "set_mode", None)):
            raise RuntimeError("Mary performance context is unavailable.")
        scope_id = str(device_id or "unknown-device")[:160]
        previous = str(getattr(manager, "mode", "private") or "private")
        candidate = dict(manager.set_mode(mode) or {})
        normalized = str(candidate.get("mode") or "private")
        manager.set_mode(previous)
        self._surface_performance_modes[scope_id] = normalized
        candidate.update({
            "scope": "device",
            "scope_id": scope_id,
            "canonical_identity": "mary_core",
        })
        return candidate

    def _speech_service(self):
        if self._mobile_speech_service is None:
            from mary.mobile.audio import MobileSpeechService
            self._mobile_speech_service = MobileSpeechService()
        return self._mobile_speech_service

    def voice_status(self) -> dict[str, Any]:
        """Return secret-free Core-side voice capability status."""

        return _json_safe(self._speech_service().status())

    def voice_synthesize(
        self,
        text: str,
        *,
        user_text: str | None = None,
        delivery_plan: dict[str, Any] | None = None,
    ):
        """Synthesize Mary's configured voice without exposing provider keys."""

        return self._speech_service().synthesize(
            text,
            user_text=user_text,
            delivery_plan=delivery_plan,
        )

    def _presence_pulse(self, values: dict[str, Any], *, device_id: str) -> dict[str, Any]:
        """Expose MaryApplication's canonical Presence cycle over Core protocol.

        Presence policy lives in one place now.  Core only adds transport-safe
        display/provenance/state-change projections for remote clients.
        """

        self.enforce_execution_policy("presence.pulse")
        before = self._state_fingerprint()
        pulse = dict(
            self.application.presence_pulse(
                surface=str(values.get("surface") or "presence")[:64],
                conversation_id=str(
                    values.get("conversation_id")
                    or self.mary.dialogue.DEFAULT_SESSION_ID
                )[:160],
                device_id=str(device_id or "unknown-device")[:160],
                surface_visible=bool(values.get("surface_visible", True)),
                focus_active=(
                    bool(values.get("focus_active"))
                    if "focus_active" in values
                    else None
                ),
            )
            or {}
        )

        if not bool(pulse.get("speak") or pulse.get("spoke")):
            # PipelineResult is an in-process object and must never leak through
            # the transport serialization boundary.
            pulse.pop("pipeline_result", None)
            pulse.setdefault("llm_calls", 0)
            return _json_safe(pulse)

        result = pulse.pop("pipeline_result", None)
        if result is None:
            return _json_safe({**pulse, "ok": False, "speak": False, "spoke": False, "reason": "presence_result_missing"})

        display = self._display_hints(result)
        cycle = None
        try:
            cycle = dict(getattr(result, "metadata", {}) or {}).get("pipeline_values", {}).get("cognitive_cycle")
        except Exception:
            cycle = None
        cycle_meta = dict(getattr(cycle, "metadata", {}) or {}) if cycle is not None else {}
        result_metadata = dict(getattr(result, "metadata", {}) or {})
        after = self._state_fingerprint()
        response_text = str(getattr(result, "output", "") or pulse.get("text") or "")

        return _json_safe({
            **pulse,
            "ok": True,
            "speak": True,
            "spoke": True,
            "text": response_text,
            "response": response_text,
            "turn_id": str(getattr(result, "turn_id", "") or pulse.get("turn_id") or ""),
            "display_hints": display,
            "performance_packet": display.get("performance_packet", {}),
            "provenance": self._provenance(result),
            "state_changes": self._state_changes(before, after),
            "conversation_state": self.conversation_status(),
            "handled_by": cycle_meta.get("handled_by") or result_metadata.get("handled_by"),
        })

    def _probe_llm_provider(self, values: dict[str, Any]) -> dict[str, Any]:
        """Run one bounded, non-state-mutating provider diagnostic.

        This intentionally bypasses Mary's turn pipeline so benchmarking an
        engine never creates relationship history, memories, growth evidence,
        or conversation state. It uses the exact provider objects owned by the
        canonical Core, including the connected-device Ollama adapter. Paid
        OpenAI is deliberately excluded.
        """

        self.enforce_execution_policy("llm.probe")
        provider_name = str(values.get("provider") or "").strip().lower()
        if provider_name not in {"groq", "gemini", "openrouter", "ollama", "llama_cpp"}:
            raise ValueError(
                "llm.probe provider must be groq, gemini, openrouter, ollama, or llama_cpp"
            )

        purpose = str(values.get("purpose") or "conversation").strip().lower()
        if purpose not in {"social_instant", "conversation", "general"}:
            raise ValueError("llm.probe purpose must be social_instant, conversation, or general")

        profile = str(values.get("profile") or "latency").strip().lower()
        if profile not in {"latency", "conversation"}:
            raise ValueError("llm.probe profile must be latency or conversation")

        if profile == "conversation":
            prompt = (
                "A close collaborator says, 'I finally solved the bug that kept me up late.' "
                "Reply in exactly two natural sentences: acknowledge the moment and ask one "
                "grounded follow-up question. Do not mention being an AI or this benchmark."
            )
            temperature = 0.45
            max_tokens = 96
        else:
            prompt = "Reply with exactly: MARY ENGINE OK"
            temperature = 0.0
            max_tokens = 32

        router = getattr(self.mary, "llm", None)
        selector = getattr(router, "_get_provider_for_purpose", None)
        if router is None or not callable(selector):
            raise RuntimeError("Mary's LLM router is unavailable")

        selected = selector(provider_name, purpose)
        availability_started = monotonic()
        try:
            available = bool(selected.is_available())
        except Exception as exc:
            return {
                "ok": False,
                "status": "availability_error",
                "provider": provider_name,
                "purpose": purpose,
                "profile": profile,
                "error_type": type(exc).__name__,
                "availability_ms": round((monotonic() - availability_started) * 1000.0, 2),
            }

        availability_ms = (monotonic() - availability_started) * 1000.0
        if not available:
            return {
                "ok": False,
                "status": "unavailable",
                "provider": provider_name,
                "purpose": purpose,
                "profile": profile,
                "model": str(selected.model_name() or ""),
                "availability_ms": round(availability_ms, 2),
            }

        messages = [LLMMessage(role="user", content=prompt)]
        diagnostic_request = GenerationRequest(
            messages=tuple(messages),
            operation=GenerationOperation.CONVERSATION.value,
            privacy=(
                GenerationPrivacy.LOCAL_ONLY.value
                if provider_name == "ollama"
                else GenerationPrivacy.CLOUD_OK.value
            ),
            cost_class=(
                GenerationCost.ZERO_LOCAL.value
                if provider_name == "ollama"
                else GenerationCost.FREE_CLOUD.value
            ),
            correlation_id=generation_correlation_id("provider-probe"),
            purpose=f"diagnostic_{purpose}",
            temperature=temperature,
            max_tokens=max_tokens,
        )
        generation_started = monotonic()
        try:
            constrained = getattr(selected, "generate_constrained", None)
            if callable(constrained):
                response = constrained(diagnostic_request)
            else:
                response = selected.generate(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
        except Exception as exc:
            payload = {
                "ok": False,
                "status": "generation_error",
                "provider": provider_name,
                "purpose": purpose,
                "profile": profile,
                "model": str(selected.model_name() or ""),
                "error_type": type(exc).__name__,
                "availability_ms": round(availability_ms, 2),
                "generation_ms": round((monotonic() - generation_started) * 1000.0, 2),
            }
            if provider_name in {"ollama", "llama_cpp"}:
                payload["error_detail"] = " ".join(str(exc or "").split())[:240]
            return payload

        generation_ms = (monotonic() - generation_started) * 1000.0
        content = str(response.content or "").strip()
        issue = inspect_output_quality(content, messages)
        return {
            "ok": issue is None,
            "status": "ok" if issue is None else "invalid_output",
            "provider": str(response.provider or provider_name),
            "model": str(response.model or selected.model_name() or ""),
            "purpose": purpose,
            "profile": profile,
            "availability_ms": round(availability_ms, 2),
            "generation_ms": round(generation_ms, 2),
            "usage": dict(response.usage or {}),
            "finish_reason": str(response.finish_reason or ""),
            "output_quality": None if issue is None else {
                "code": issue.code,
                "description": issue.description,
            },
            "content": content[:1200],
            "canonical_state_changed": False,
        }

    def save(self) -> bool:
        with self._turn_lock:
            return bool(self.application.save())

    def close(self) -> bool:
        with self._turn_lock:
            if self._closed:
                return True
            saved = bool(self.application.close())
            self._closed = True
            with self._creator_lifecycle_lock:
                if self._creator_lifecycle_timer is not None:
                    self._creator_lifecycle_timer.cancel()
                    self._creator_lifecycle_timer = None
            return saved

    def _state_fingerprint(self) -> dict[str, Any]:
        memory = _json_safe(self.mary.memory.status())
        relationship = _json_safe(self.mary.relationship.governance_status())
        growth = _json_safe(self.mary.growth.status())
        return {"memory": memory, "relationship": relationship, "growth": growth}

    @staticmethod
    def _state_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for key in ("memory", "relationship", "growth"):
            if before.get(key) != after.get(key):
                changes[key] = {"changed": True, "current": deepcopy(after.get(key))}
        return changes

    @staticmethod
    def _provenance(result: Any) -> dict[str, Any]:
        values = dict(getattr(result, "metadata", {}).get("pipeline_values", {}) or {})
        cycle = values.get("cognitive_cycle")
        reasoning = getattr(cycle, "reasoning", None)
        metadata = dict(getattr(reasoning, "metadata", {}) or {})
        safe_attempts: list[dict[str, str]] = []
        for raw in list(metadata.get("provider_attempts", []) or [])[:12]:
            if not isinstance(raw, dict):
                continue
            provider = str(raw.get("provider") or "")[:64]
            status = str(raw.get("status") or "")[:32]
            safe_attempts.append({
                "provider": provider,
                "status": status,
            })
        usage: dict[str, int] = {}
        raw_usage = dict(metadata.get("usage", {}) or {})
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            try:
                usage[name] = max(0, min(int(raw_usage[name]), 10_000_000))
            except (KeyError, TypeError, ValueError):
                continue
        return _json_safe({
            "provider": str(metadata.get("provider") or "local/system")[:64],
            "model": str(metadata.get("model") or "")[:128],
            "finish_reason": str(metadata.get("finish_reason") or "")[:64],
            "route": str(
                metadata.get("route")
                or metadata.get("generation_purpose")
                or ""
            )[:64],
            "provider_attempts": safe_attempts,
            "conversation_lane": {
                "lane": str(
                    dict(metadata.get("conversation_lane", {}) or {}).get("lane")
                    or ""
                ),
            },
            "self_grounded": bool(metadata.get("self_grounded", False)),
            "deliberation": {
                key: value
                for key, value in dict(
                    metadata.get("deliberation_execution", {}) or {}
                ).items()
                if key in {
                    "requested_strategy",
                    "executed_strategy",
                    "strategy",
                    "passes",
                    "branches",
                    "verifier_calls",
                    "verifier_score",
                    "degraded",
                    "failure_kind",
                    "latency_ms",
                    "authority",
                    "private_reasoning_retained",
                    "production_policy",
                }
            },
            "usage": usage,
        })

    def _display_hints(
        self,
        result: Any,
        *,
        pipeline_ms: float | None = None,
    ) -> dict[str, Any]:
        values = dict(getattr(result, "metadata", {}).get("pipeline_values", {}) or {})
        cycle = values.get("cognitive_cycle")
        cycle_metadata = dict(getattr(cycle, "metadata", {}) or {})
        raw_timings = dict(cycle_metadata.get("timings", {}) or {})
        timings: dict[str, float] = {}
        for name in (
            "context_ms",
            "intent_ms",
            "reasoning_ms",
            "reflection_ms",
            "response_select_ms",
            "cognition_total_ms",
        ):
            try:
                value = float(raw_timings.get(name))
            except (TypeError, ValueError):
                continue
            if value >= 0.0:
                timings[name] = round(min(value, 86_400_000.0), 2)

        measured_pipeline_ms = pipeline_ms
        if measured_pipeline_ms is None:
            try:
                elapsed = getattr(result, "elapsed", None)
                measured_pipeline_ms = None if elapsed is None else float(elapsed) * 1000.0
            except (TypeError, ValueError):
                measured_pipeline_ms = None
        if measured_pipeline_ms is not None and measured_pipeline_ms >= 0.0:
            timings["pipeline_ms"] = round(
                min(float(measured_pipeline_ms), 86_400_000.0),
                2,
            )
        try:
            emotion = self.mary.emotion.snapshot()
        except Exception:
            emotion = {}
        try:
            avatar = self.mary.avatar.state.to_dict()
        except Exception:
            avatar = {}
        result_metadata = dict(getattr(result, "metadata", {}) or {})
        dialogue_plan = dict(result_metadata.get("dialogue_plan", {}) or {})
        safe_dialogue_plan = {
            key: dialogue_plan.get(key)
            for key in (
                "drive",
                "stance",
                "tone",
                "emotional_color",
                "opening_style",
                "ending_style",
                "allow_question",
                "initiative",
                "pacing",
                "energy",
                "warmth",
                "spontaneity",
                "intimacy",
                "expressiveness",
            )
            if dialogue_plan.get(key) not in (None, "", [], {})
        }
        return _json_safe({
            "delivery_plan": cycle_metadata.get("delivery_plan", {}) or result_metadata.get("delivery_plan", {}),
            "performance_packet": cycle_metadata.get("performance_packet", {}) or result_metadata.get("performance_packet", {}),
            "surface_performance": cycle_metadata.get("surface_performance", {}) or result_metadata.get("surface_performance", {}),
            "performance_context": cycle_metadata.get("performance_context", {}) or result_metadata.get("performance_context", {}),
            "dialogue_plan": safe_dialogue_plan,
            "timings": timings,
            "realtime": result_metadata.get("realtime", {}),
            "emotion": emotion,
            "avatar": avatar,
        })
