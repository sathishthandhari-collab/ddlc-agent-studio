"""Streamlit multi-page application for DDLC Agent Studio (Day-0 Builds & Day-2 Changes)."""

from __future__ import annotations

import asyncio
import inspect
import shlex
import threading
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

import streamlit as st
import yaml

from src.coordinator.dependencies import CoordinatorDeps
from src.coordinator.graph import load_impl_docs_package_from_dir
from src.core.settings import DEFAULT_PROJECT_ROOT, get_env_settings
from src.metadata.catalog import CatalogClient
from src.metadata.db import MetadataDatabase
from src.state.blackboard import ChangeRequestContext, initial_blackboard_state
from src.state.checkpointer import (
    ThreadRecoverySnapshot,
    arecover_thread_state,
    create_memory_checkpointer,
    make_resume_command,
    open_async_checkpointer,
    open_sync_checkpointer,
    recover_thread_state,
)
from src.ui.gates import handle_gate_interrupt, render_gate_prompt, uri_to_local_path
from src.ui.handlers import (
    WorkflowTurnResult,
    build_telemetry_handler,
    format_delivery_summary,
    is_windows_proactor_loop,
    run_coordinator_turn,
    unwrap_recovered_interrupt,
)

CANONICAL_SPEC_REL_PATH = Path("tests/reference_specs/dbt_pipeline_builder_agent.yaml")

_DEFAULT_SETTINGS: dict[str, Any] = {
    "enable_rag_retrieval": True,
    "enable_tier2_registration": True,
    "enable_rag_indexing": True,
    "enable_git_delivery": True,
    "enable_tier3_migration": True,
    "strict_delivery": True,
    "use_memory_checkpointer": False,
}

# ---------------------------------------------------------------------------
# Session-state helpers
# ---------------------------------------------------------------------------

def _ss() -> Any:
    """Shortcut for st.session_state."""
    return st.session_state


def _init_session() -> None:
    """Initialise all session keys exactly once per browser session."""
    thread_id = f"ddlc-{uuid4().hex[:12]}"
    defaults: dict[str, Any] = {
        "thread_id": thread_id,
        "run_id": str(uuid4()),
        "user_id": "studio-user",
        "mode": "build",
        "active_agent": None,
        "awaiting_gate": None,
        "chat_history": [{"role": "assistant", "content": _format_help_markdown(thread_id)}],
        "settings": dict(_DEFAULT_SETTINGS),
        "memory_checkpointer": None,
        "workflow_running": False,
        "pending_input": None,
        "uploader_nonce": 0,
        "inspected_snapshot": None,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val

    # Lazy-create memory checkpointer when Postgres is not configured.
    env = get_env_settings()
    if not env.checkpointer_db_uri and st.session_state.get("memory_checkpointer") is None:
        st.session_state["memory_checkpointer"] = create_memory_checkpointer()


def _clear_gate_widget_state(prefix: str = "active_gate") -> None:
    """Clear transient Streamlit widget keys for a completed/cancelled human gate."""
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(prefix):
            del st.session_state[key]


# ---------------------------------------------------------------------------
# Pure helpers (ported from Chainlit app, now framework-agnostic)
# ---------------------------------------------------------------------------

def strip_yaml_code_fences(text: str) -> str:
    """Remove surrounding ```yaml ... ``` or ``` ... ``` markdown code fences if present."""
    stripped = str(text or "").strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if not lines:
        return stripped
    if lines[0].lstrip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_yaml_spec_text(text: str) -> Optional[dict[str, Any]]:
    """Parse raw or fenced text as a DDLC intake YAML dictionary if structurally recognizable."""
    candidate = strip_yaml_code_fences(text)
    if not candidate or ":" not in candidate:
        return None
    try:
        loaded = yaml.safe_load(candidate)
    except Exception:
        return None
    if not isinstance(loaded, dict):
        return None
    agent_section = loaded.get("agent")
    if not isinstance(agent_section, Mapping):
        return None
    if not any(k in loaded for k in ("stages", "contracts", "purpose", "infrastructure", "governance")):
        return None
    return loaded


def discover_local_delivered_agents(agents_dir: Optional[Path] = None) -> dict[str, Path]:
    """Scan local ``agents/<name>/impl_docs`` directories containing ``agent.yaml``."""
    root = Path(agents_dir).resolve() if agents_dir is not None else (DEFAULT_PROJECT_ROOT / "agents")
    if not root.is_dir():
        return {}
    discovered: dict[str, Path] = {}
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        impl_dir = entry / "impl_docs"
        if (impl_dir / "agent.yaml").is_file():
            discovered[entry.name] = impl_dir.resolve()
    return discovered


def list_available_agents(
    *,
    catalog_client: Optional[CatalogClient] = None,
    agents_dir: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """List known DDLC agents from Tier 2 CatalogClient and local ``agents/*/impl_docs``."""
    combined: dict[str, dict[str, Any]] = {}

    if catalog_client is not None:
        try:
            for rec in catalog_client.list_agents():
                combined[rec.agent_id] = {
                    "agent_id": rec.agent_id,
                    "version": rec.agent_version,
                    "status": rec.status,
                    "runtime": rec.runtime,
                    "pattern": rec.pattern,
                    "source": "tier2_catalog",
                    "code_repo_uri": rec.code_repo_uri,
                }
        except Exception:
            pass

    for agent_name, impl_dir in discover_local_delivered_agents(agents_dir).items():
        if agent_name not in combined:
            combined[agent_name] = {
                "agent_id": agent_name,
                "version": "local",
                "status": "local",
                "runtime": "unknown",
                "pattern": "unknown",
                "source": "workspace",
                "impl_docs_dir": str(impl_dir),
            }
        else:
            combined[agent_name]["impl_docs_dir"] = str(impl_dir)

    return [combined[k] for k in sorted(combined)]


def resolve_agent_impl_docs_dir(
    agent_name: str,
    *,
    catalog_client: Optional[CatalogClient] = None,
    agents_dir: Optional[Path] = None,
) -> tuple[Optional[Path], Optional[str]]:
    """Resolve an existing delivered agent's ``impl_docs/`` directory for Day-2 change mode."""
    target = str(agent_name or "").strip()
    if not target:
        return None, "Agent name cannot be empty."

    local_agents = discover_local_delivered_agents(agents_dir)
    if target in local_agents:
        return local_agents[target], None

    if catalog_client is not None:
        try:
            rec = catalog_client.get_agent(target)
            if rec is not None and rec.code_repo_uri:
                repo_path = uri_to_local_path(rec.code_repo_uri)
                if repo_path is not None:
                    candidate = (
                        repo_path
                        if repo_path.name == "impl_docs"
                        else (repo_path / "impl_docs")
                    )
                    if (candidate / "agent.yaml").is_file():
                        return candidate.resolve(), None
        except Exception as exc:
            return None, f"Failed querying Tier 2 catalog for '{target}': {exc}"

    return (
        None,
        f"No delivered agent named `{target}` with valid `impl_docs/` was found locally or in Tier 2 catalog.",
    )


def classify_user_input(
    text: str,
    *,
    active_agent_names: Sequence[str] = (),
    session_active_agent: Optional[str] = None,
) -> dict[str, Any]:
    """Deterministically route user chat input to commands, Day-0 specs, or Day-2 change mode."""
    raw = str(text or "").strip()
    if not raw:
        return {"kind": "help"}

    lowered = raw.lower()
    if lowered in {"/help", "help", "?"}:
        return {"kind": "help"}
    if lowered in {"/catalog", "catalog"}:
        return {"kind": "catalog"}
    if lowered in {"/status", "status"}:
        return {"kind": "status"}
    if lowered in {"/canonical", "build the canonical dbt_pipeline_builder_agent"}:
        return {"kind": "canonical"}

    if lowered == "/resume" or lowered.startswith("/resume "):
        parts = raw.split(maxsplit=1)
        target_tid = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
        return {"kind": "resume", "thread_id": target_tid}

    if lowered.startswith("/change"):
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split(maxsplit=2)
        if len(tokens) < 2:
            return {
                "kind": "guidance",
                "message": "Usage: `/change <agent_name> <change description>`",
            }
        agent_name = tokens[1].strip()
        if len(tokens) >= 3:
            after_cmd = raw[len(tokens[0]) :].strip()
            if after_cmd.startswith(agent_name):
                change_text = after_cmd[len(agent_name) :].strip()
            else:
                change_text = " ".join(tokens[2:]).strip()
        else:
            change_text = ""
        return {"kind": "day2_change", "agent_name": agent_name, "request_text": change_text}

    # Check Day-0 YAML specification (raw or markdown-fenced).
    parsed = parse_yaml_spec_text(raw)
    if parsed is not None:
        cleaned_yaml = strip_yaml_code_fences(raw)
        agent_name = str((parsed.get("agent") or {}).get("name") or "").strip() or None
        return {
            "kind": "day0_spec",
            "raw_yaml": cleaned_yaml,
            "parsed": parsed,
            "agent_name": agent_name,
        }

    # Match conversational Day-2 change request referencing a known delivered agent name.
    known_sorted = sorted({str(a) for a in active_agent_names if a}, key=len, reverse=True)
    for known in known_sorted:
        if known.lower() in lowered:
            return {
                "kind": "day2_change",
                "agent_name": known,
                "request_text": raw,
            }

    if session_active_agent and not raw.startswith("/"):
        return {
            "kind": "day2_change",
            "agent_name": session_active_agent,
            "request_text": raw,
        }

    return {"kind": "guidance", "raw_text": raw}


def extract_yaml_from_upload(uploaded_file: Any) -> Optional[tuple[str, str]]:
    """Read a ``.yaml`` / ``.yml`` file from a Streamlit UploadedFile-like object."""
    if uploaded_file is None:
        return None
    name = str(getattr(uploaded_file, "name", "") or "spec.yaml")
    suffix = Path(name).suffix.lower()
    if suffix not in {".yaml", ".yml"}:
        return None
    getvalue = getattr(uploaded_file, "getvalue", None)
    raw_bytes = getvalue() if callable(getvalue) else uploaded_file.read()
    if isinstance(raw_bytes, bytes):
        return name, raw_bytes.decode("utf-8", errors="replace")
    return name, str(raw_bytes)


def load_canonical_reference_spec(workspace_root: Optional[Path] = None) -> tuple[str, dict[str, Any]]:
    """Read the canonical Day-0 ``dbt_pipeline_builder_agent.yaml`` reference spec."""
    root = Path(workspace_root).resolve() if workspace_root is not None else DEFAULT_PROJECT_ROOT
    spec_path = root / CANONICAL_SPEC_REL_PATH
    raw_yaml = spec_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_yaml) or {}
    return raw_yaml, parsed


def build_coordinator_deps_from_settings(
    settings: Optional[Mapping[str, Any]] = None,
    *,
    telemetry_handler: Optional[Any] = None,
    catalog_client: Optional[Any] = None,
) -> CoordinatorDeps:
    """Create CoordinatorDeps respecting UI toggle switches without hardcoding secrets."""
    cfg = dict(_DEFAULT_SETTINGS)
    if settings:
        cfg.update(settings)
    return CoordinatorDeps(
        enable_rag_retrieval=bool(cfg.get("enable_rag_retrieval", True)),
        enable_tier2_registration=bool(cfg.get("enable_tier2_registration", True)),
        enable_rag_indexing=bool(cfg.get("enable_rag_indexing", True)),
        enable_git_delivery=bool(cfg.get("enable_git_delivery", True)),
        enable_tier3_migration=bool(cfg.get("enable_tier3_migration", True)),
        strict_delivery=bool(cfg.get("strict_delivery", True)),
        telemetry_handler=telemetry_handler,
        catalog_client=catalog_client,
    )


@contextmanager
def _open_optional_catalog_client() -> Iterator[Optional[CatalogClient]]:
    env = get_env_settings()
    uri = env.metadata_db_uri or env.rag_db_uri
    if not uri:
        yield None
        return
    db: Optional[MetadataDatabase] = None
    try:
        db = MetadataDatabase(db_uri=uri)
        yield CatalogClient(db=db)
    except Exception:
        yield None
    finally:
        if db is not None:
            db.close()


# ---------------------------------------------------------------------------
# Async workflow runner (runs the LangGraph coordinator in a background thread)
# ---------------------------------------------------------------------------

async def _load_checkpoint_snapshot(
    thread_id: str,
    *,
    db_uri: Optional[str] = None,
    memory_checkpointer: Optional[Any] = None,
) -> Optional[ThreadRecoverySnapshot]:
    """Recover a Coordinator checkpoint snapshot safely across async/sync/memory backends."""
    if memory_checkpointer is not None:
        return await arecover_thread_state(memory_checkpointer, thread_id, verify_pointers=True)

    resolved_uri = db_uri if db_uri is not None else get_env_settings().checkpointer_db_uri
    if not resolved_uri:
        return None

    if is_windows_proactor_loop():
        def _sync_recover() -> Optional[ThreadRecoverySnapshot]:
            with open_sync_checkpointer(resolved_uri, verify_setup=False) as cp:
                return recover_thread_state(cp, thread_id, verify_pointers=True)

        return await asyncio.to_thread(_sync_recover)

    async with open_async_checkpointer(resolved_uri, verify_setup=False) as cp:
        return await arecover_thread_state(cp, thread_id, verify_pointers=True)


def _run_in_thread(coro: Any) -> Any:
    """Run an async coroutine synchronously from Streamlit's sync context."""
    result_holder: list[Any] = []
    exc_holder: list[BaseException] = []

    def _target() -> None:
        policy = asyncio.WindowsSelectorEventLoopPolicy() if hasattr(asyncio, "WindowsSelectorEventLoopPolicy") else None
        if policy is not None:
            asyncio.set_event_loop_policy(policy)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result_holder.append(loop.run_until_complete(coro))
        except BaseException as exc:
            exc_holder.append(exc)
        finally:
            loop.close()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join()
    if exc_holder:
        raise exc_holder[0]
    return result_holder[0] if result_holder else None


async def _run_coordinator_until_pause(
    *,
    initial_or_command: Any,
    thread_id: str,
    run_id: str,
    deps: CoordinatorDeps,
    checkpointer: Optional[Any],
    force_memory_checkpointer: bool,
    telemetry_handler: Optional[Any],
    mode_label: str,
    is_resume: bool,
    resume_decision: Optional[Mapping[str, Any]],
    step_events: list[str],
) -> WorkflowTurnResult:
    """Single coordinator turn — does NOT loop on gates (Streamlit handles that via re-runs)."""
    async def _step_sink(event: Any) -> None:
        node = getattr(event, "node_name", "") or ""
        md = getattr(event, "markdown", "") or ""
        if node or md:
            step_events.append(f"**{node}**\n\n{md}" if md else f"**{node}**")

    return await run_coordinator_turn(
        initial_or_command=initial_or_command,
        thread_id=thread_id,
        run_id=run_id,
        deps=deps,
        checkpointer=checkpointer,
        force_memory_checkpointer=force_memory_checkpointer,
        telemetry_handler=telemetry_handler,
        stream_to_chainlit=False,
        step_sink=_step_sink,
        mode_label=mode_label,
        is_resume=is_resume,
        resume_decision=resume_decision,
    )


async def drive_coordinator_until_pause_or_done(
    *,
    initial_or_command: Any,
    thread_id: str,
    run_id: str,
    deps: CoordinatorDeps,
    checkpointer: Optional[Any] = None,
    compiled_graph: Optional[Any] = None,
    db_uri: Optional[str] = None,
    force_memory_checkpointer: bool = False,
    telemetry_handler: Optional[Any] = None,
    mode_label: str = "build",
    reviewer: str = "studio-user",
    is_resume: bool = False,
    resume_decision: Optional[Mapping[str, Any]] = None,
    gate_handler: Callable[..., Awaitable[Optional[dict[str, Any]]] | Optional[dict[str, Any]]] = handle_gate_interrupt,
    stream_to_chainlit: bool = False,
    step_sink: Optional[Callable[[Any], Awaitable[None] | None]] = None,
    notify_fn: Optional[Callable[[str], Awaitable[Any]]] = None,
    session_store: Optional[dict[str, Any]] = None,
) -> WorkflowTurnResult:
    """Run Coordinator, interactively resolve human gates cleanly, and return final turn result."""
    async def _notify(content: str) -> None:
        if notify_fn is not None:
            res = notify_fn(content)
            if inspect.isawaitable(res):
                await res

    pending_input = initial_or_command
    current_is_resume = is_resume
    current_resume_decision = resume_decision

    while True:
        result = await run_coordinator_turn(
            initial_or_command=pending_input,
            thread_id=thread_id,
            run_id=run_id,
            deps=deps,
            checkpointer=checkpointer,
            compiled_graph=compiled_graph,
            db_uri=db_uri,
            force_memory_checkpointer=force_memory_checkpointer,
            telemetry_handler=telemetry_handler,
            stream_to_chainlit=stream_to_chainlit,
            step_sink=step_sink,
            mode_label=mode_label,
            is_resume=current_is_resume,
            resume_decision=current_resume_decision,
        )

        if result.status == "interrupted" and result.interrupt_payload is not None:
            if session_store is not None:
                session_store["awaiting_gate"] = result.interrupt_payload

            raw_decision = gate_handler(result.interrupt_payload, reviewer=reviewer)
            decision_payload = await raw_decision if inspect.isawaitable(raw_decision) else raw_decision
            if decision_payload is None:
                await _notify(
                    f"Gate prompt timed out cleanly. Thread `{thread_id}` remains paused at its "
                    "checkpoint — send `/resume` whenever you are ready to continue."
                )
                return result

            if session_store is not None:
                session_store["awaiting_gate"] = None
            pending_input = make_resume_command(decision_payload)
            current_is_resume = True
            current_resume_decision = decision_payload
            continue

        if session_store is not None:
            session_store["awaiting_gate"] = None
            manifest = result.final_state.get("delivery_manifest")
            if isinstance(manifest, Mapping) and manifest.get("agent_id"):
                session_store["active_agent"] = str(manifest["agent_id"])

        if result.status in {"completed", "aborted"}:
            await _notify(result.delivery_summary or format_delivery_summary(result.final_state))
        elif result.status == "failed":
            await _notify(
                f"### Run Failed (`{thread_id}`)\n\n"
                f"**Error:** `{result.error}`\n\n"
                "_State prior to the failed step remains recoverable via `/resume`._"
            )
        return result


# ---------------------------------------------------------------------------
# Markdown formatters for the chat
# ---------------------------------------------------------------------------

def _format_help_markdown(thread_id: str) -> str:
    return "\n".join(
        [
            "### DDLC Agent Studio",
            f"**Active Thread ID:** `{thread_id}`",
            "",
            "**Day-0 Agent Creation:**",
            "- Paste a DDLC intake YAML spec (raw or ```yaml fenced) or upload a `.yaml` file",
            "- Type `/canonical` to launch the canonical `dbt_pipeline_builder_agent` build",
            "",
            "**Day-2 Maintenance & Recovery:**",
            "- Type `/change <agent_name> <description>` (or mention an existing agent name) to modify `impl_docs/`",
            "- Type `/catalog` to inspect delivered agents",
            "- Type `/status` to inspect the current thread checkpoint state",
            "- Type `/resume [thread_id]` to recover and resume a paused checkpoint",
        ]
    )


def _format_catalog_markdown(agents: Sequence[Mapping[str, Any]]) -> str:
    if not agents:
        return "No delivered agents found yet in Tier 2 `agent_registry` or `agents/*/impl_docs/`."
    lines = [
        "### Registered & Delivered DDLC Agents",
        "",
        "| Agent ID | Version | Runtime | Pattern | Status | Source |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in agents:
        lines.append(
            f"| `{item.get('agent_id')}` | `{item.get('version')}` | `{item.get('runtime')}` | "
            f"`{item.get('pattern')}` | `{item.get('status')}` | `{item.get('source')}` |"
        )
    lines.extend(["", "_Use `/change <agent_name> <requested change>` to modify any listed agent._"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Streamlit page renderers
# ---------------------------------------------------------------------------

def _page_build() -> None:
    """Main Build / Chat page — Day-0 builds, Day-2 changes, human gates."""
    ss = st.session_state
    st.title("🏗️ DDLC Agent Studio — Build")

    # --- Chat history display ---
    for msg in ss["chat_history"]:
        with st.chat_message(msg["role"]):
            steps = msg.get("steps")
            if steps:
                with st.expander("🔎 Workflow Step Details", expanded=False):
                    st.markdown("\n\n---\n\n".join(steps))
            if msg.get("content"):
                st.markdown(msg["content"])

    # --- Render pending human gate if coordinator is paused ---
    if ss.get("awaiting_gate"):
        payload = ss["awaiting_gate"]
        st.divider()
        with st.container(border=True):
            st.subheader("🚦 Human Approval Gate", divider="orange")
            decision = handle_gate_interrupt(
                payload,
                reviewer=ss.get("user_id", "studio-user"),
                gate_key_prefix="active_gate",
            )
        if decision is not None:
            ss["awaiting_gate"] = None
            _clear_gate_widget_state("active_gate")
            _resume_from_gate_decision(decision)
            st.rerun()
        return  # Don't show chat input while gate is active

    # --- File upload for YAML specs ---
    uploaded = st.file_uploader(
        "Upload YAML spec",
        type=["yaml", "yml"],
        key=f"yaml_uploader_{ss['uploader_nonce']}",
        label_visibility="collapsed",
    )
    if uploaded is not None:
        extracted = extract_yaml_from_upload(uploaded)
        ss["uploader_nonce"] += 1
        if extracted is None:
            _bot_message(f"Uploaded file `{uploaded.name}` is not a `.yaml` or `.yml` specification.")
        else:
            filename, raw_yaml = extracted
            parsed = parse_yaml_spec_text(raw_yaml)
            if parsed is None:
                _bot_message(
                    f"File `{filename}` is not a valid DDLC intake specification (missing `agent` / `stages` / `contracts`)."
                )
            else:
                ss["chat_history"].append({"role": "user", "content": f"Uploaded `{filename}`"})
                route: dict[str, Any] = {
                    "kind": "day0_spec",
                    "raw_yaml": strip_yaml_code_fences(raw_yaml),
                    "parsed": parsed,
                    "agent_name": str((parsed.get("agent") or {}).get("name") or "").strip() or None,
                }
                _handle_route(route)
        st.rerun()

    # --- Chat input ---
    user_input = st.chat_input("Paste YAML spec, type a command (/help, /canonical…), or describe a Day-2 change")
    if user_input:
        ss["chat_history"].append({"role": "user", "content": user_input})
        with _open_optional_catalog_client() as catalog_client:
            known_agents = [a["agent_id"] for a in list_available_agents(catalog_client=catalog_client)]
        route = classify_user_input(
            user_input,
            active_agent_names=known_agents,
            session_active_agent=ss.get("active_agent"),
        )
        _handle_route(route)
        st.rerun()


def _handle_route(route: dict[str, Any]) -> None:
    """Dispatch a classified user route to the appropriate handler."""
    ss = st.session_state
    kind = route["kind"]

    if kind == "help":
        _bot_message(_format_help_markdown(ss["thread_id"]))
        return

    if kind == "catalog":
        with _open_optional_catalog_client() as catalog_client:
            agents = list_available_agents(catalog_client=catalog_client)
        _bot_message(_format_catalog_markdown(agents))
        return

    if kind == "status":
        snap = _run_in_thread(
            _load_checkpoint_snapshot(ss["thread_id"], memory_checkpointer=ss.get("memory_checkpointer"))
        )
        if snap is None:
            _bot_message(f"No active checkpoint recorded yet for thread `{ss['thread_id']}`.")
            return
        pending_msg = ""
        if snap.pending_interrupts:
            pending_gate = unwrap_recovered_interrupt(snap.pending_interrupts[0]) or {}
            pending_msg = "\n\n**Pending Human Gate:**\n" + render_gate_prompt(pending_gate)
        _bot_message(
            f"### Checkpoint Status (`{ss['thread_id']}`)\n"
            f"- **Checkpoint ID:** `{snap.checkpoint_id}`\n"
            f"- **Phase:** `{snap.state.get('current_phase', 'unknown')}`\n"
            f"- **Mode:** `{snap.state.get('mode', 'build')}`\n"
            f"- **Target Agent:** `{snap.state.get('target_agent_name') or 'n/a'}`\n"
            f"- **Pointer Integrity Verified:** `{all(snap.pointer_integrity.values()) if snap.pointer_integrity else True}`"
            f"{pending_msg}"
        )
        return

    if kind == "resume":
        target_tid = str(route.get("thread_id") or ss["thread_id"])
        _do_resume(target_tid)
        return

    if kind == "guidance":
        _bot_message(
            route.get("message")
            or (
                "Could not classify that message as a YAML specification or a Day-2 agent change request.\n\n"
                + _format_help_markdown(ss["thread_id"])
            )
        )
        return

    if kind in {"canonical", "day0_spec"}:
        if kind == "canonical":
            raw_yaml, parsed = load_canonical_reference_spec()
            agent_name = str((parsed.get("agent") or {}).get("name") or "dbt_pipeline_builder_agent")
            spec_version = str((parsed.get("agent") or {}).get("version") or "1.0.0")
        else:
            raw_yaml = str(route["raw_yaml"])
            parsed = dict(route["parsed"])
            agent_name = route.get("agent_name")
            spec_version = str((parsed.get("agent") or {}).get("version") or "1.0.0")

        run_id = str(uuid4())
        ss["run_id"] = run_id
        ss["mode"] = "build"
        ss["active_agent"] = agent_name

        initial_state = initial_blackboard_state(
            run_id=run_id,
            thread_id=ss["thread_id"],
            mode="build",
            raw_spec_yaml=raw_yaml,
            spec_version=spec_version,
            target_agent_name=agent_name,
        )
        _bot_message(
            f"Starting **Day-0 Build** for `{agent_name or 'new agent'}` "
            f"(`thread_id={ss['thread_id']}`, `run_id={run_id[:8]}...`)."
        )
        _execute_coordinator_turn(initial_state, mode_label="build", is_resume=False)
        return

    if kind == "day2_change":
        agent_name = str(route["agent_name"])
        change_text = str(route.get("request_text") or "").strip()
        if not change_text:
            _bot_message(f"Specify what to change on `{agent_name}`, e.g. `/change {agent_name} add a validation rule for null keys`.")
            return

        with _open_optional_catalog_client() as catalog_client:
            impl_dir, err_msg = resolve_agent_impl_docs_dir(agent_name, catalog_client=catalog_client)
        if impl_dir is None:
            _bot_message(err_msg or f"Cannot locate `impl_docs/` for `{agent_name}`.")
            return

        baseline_pkg = load_impl_docs_package_from_dir(impl_dir)
        run_id = str(uuid4())
        ss["run_id"] = run_id
        ss["mode"] = "change"
        ss["active_agent"] = agent_name

        change_ctx = ChangeRequestContext(
            request_text=change_text,
            intake_source="streamlit_chat",
            agent_id=agent_name,
        )
        initial_state = initial_blackboard_state(
            run_id=run_id,
            thread_id=ss["thread_id"],
            mode="change",
            target_agent_name=agent_name,
            change_request=change_ctx,
            baseline_impl_docs=baseline_pkg,
        )
        _bot_message(
            f"Starting **Day-2 Change** on `{agent_name}` using baseline `{impl_dir}` "
            f"(`thread_id={ss['thread_id']}`, `run_id={run_id[:8]}...`)."
        )
        _execute_coordinator_turn(initial_state, mode_label="change", is_resume=False)


def _resume_from_gate_decision(decision: dict[str, Any]) -> None:
    """Resume the coordinator after a human gate is resolved."""
    ss = st.session_state
    _bot_message(f"Gate resolved — decision: **{decision.get('decision')}**. Resuming coordinator…")
    _execute_coordinator_turn(
        make_resume_command(decision),
        mode_label=ss.get("mode", "build"),
        is_resume=True,
        resume_decision=decision,
    )


def _do_resume(target_thread_id: str) -> None:
    """Recover a paused checkpoint and re-open its gate or show delivery summary."""
    ss = st.session_state
    env = get_env_settings()
    mem_cp = ss.get("memory_checkpointer") if (ss["settings"].get("use_memory_checkpointer") or not env.checkpointer_db_uri) else None
    snap = _run_in_thread(_load_checkpoint_snapshot(target_thread_id, memory_checkpointer=mem_cp))
    if snap is None:
        _bot_message(f"No recoverable checkpoint found for thread `{target_thread_id}`.")
        return

    ss["thread_id"] = target_thread_id
    ss["run_id"] = str(snap.state.get("run_id") or uuid4())
    ss["mode"] = str(snap.state.get("mode") or "build")
    if snap.state.get("target_agent_name"):
        ss["active_agent"] = snap.state["target_agent_name"]

    if not snap.pending_interrupts:
        _bot_message(format_delivery_summary(snap.state))
        return

    pending = unwrap_recovered_interrupt(snap.pending_interrupts[0]) or {}
    _bot_message(f"Recovered paused checkpoint on thread `{target_thread_id}`. Review the gate below.")
    ss["awaiting_gate"] = pending


def _execute_coordinator_turn(
    initial_or_command: Any,
    *,
    mode_label: str,
    is_resume: bool,
    resume_decision: Optional[Mapping[str, Any]] = None,
) -> None:
    """Run one coordinator turn synchronously (via background thread) and handle result."""
    ss = st.session_state
    env = get_env_settings()
    settings = ss.get("settings") or _DEFAULT_SETTINGS
    use_mem = bool(settings.get("use_memory_checkpointer") or not env.checkpointer_db_uri)
    mem_cp = ss.get("memory_checkpointer") if use_mem else None
    if use_mem and mem_cp is None:
        mem_cp = create_memory_checkpointer()
        ss["memory_checkpointer"] = mem_cp

    telemetry = build_telemetry_handler(
        run_id=ss["run_id"],
        mode=mode_label,
        initiator_id=ss.get("user_id", "studio-user"),
    )
    deps = build_coordinator_deps_from_settings(settings, telemetry_handler=telemetry)
    step_events: list[str] = []

    try:
        result: WorkflowTurnResult = _run_in_thread(
            _run_coordinator_until_pause(
                initial_or_command=initial_or_command,
                thread_id=ss["thread_id"],
                run_id=ss["run_id"],
                deps=deps,
                checkpointer=mem_cp,
                force_memory_checkpointer=use_mem,
                telemetry_handler=telemetry,
                mode_label=mode_label,
                is_resume=is_resume,
                resume_decision=resume_decision,
                step_events=step_events,
            )
        )
    except Exception as exc:
        _bot_message(f"### Run Error\n\n`{exc}`\n\n_State prior to error may be recoverable via `/resume`._")
        return
    finally:
        # Close deps regardless of outcome
        try:
            _run_in_thread(deps.aclose())
        except Exception:
            pass

    if result.status == "interrupted" and result.interrupt_payload is not None:
        ss["awaiting_gate"] = result.interrupt_payload
        if step_events:
            _bot_message("", steps=step_events)

    elif result.status in {"completed", "aborted"}:
        ss["awaiting_gate"] = None
        manifest = result.final_state.get("delivery_manifest")
        if isinstance(manifest, Mapping) and manifest.get("agent_id"):
            ss["active_agent"] = str(manifest["agent_id"])
        summary = result.delivery_summary or format_delivery_summary(result.final_state)
        _bot_message(summary, steps=step_events or None)

    elif result.status == "failed":
        ss["awaiting_gate"] = None
        _bot_message(
            f"### Run Failed (`{ss['thread_id']}`)\n\n"
            f"**Error:** `{result.error}`\n\n"
            "_State prior to the failed step remains recoverable via `/resume`._",
            steps=step_events or None,
        )


def _bot_message(content: str, *, steps: Optional[list[str]] = None) -> None:
    """Append an assistant message to chat history."""
    entry: dict[str, Any] = {"role": "assistant", "content": content}
    if steps:
        entry["steps"] = list(steps)
    st.session_state["chat_history"].append(entry)


# ---------------------------------------------------------------------------
# Sidebar: settings + thread info
# ---------------------------------------------------------------------------

def _render_sidebar() -> None:
    ss = st.session_state
    with st.sidebar:
        st.title("⚙️ DDLC Agent Studio")
        st.caption(f"Thread: `{ss['thread_id']}`")
        if ss.get("active_agent"):
            st.info(f"Active agent: **{ss['active_agent']}**")
        if ss.get("awaiting_gate"):
            st.warning("⏸ Paused at human gate")

        st.divider()
        st.subheader("Settings")
        cfg = ss["settings"]

        cfg["enable_rag_retrieval"] = st.toggle("Domain RAG Retrieval", value=cfg["enable_rag_retrieval"])
        cfg["enable_tier2_registration"] = st.toggle("Tier 2 Catalog Registration", value=cfg["enable_tier2_registration"])
        cfg["enable_rag_indexing"] = st.toggle("Index ADRs into RAG", value=cfg["enable_rag_indexing"])
        cfg["enable_git_delivery"] = st.toggle("Git Delivery", value=cfg["enable_git_delivery"])
        cfg["enable_tier3_migration"] = st.toggle("Tier 3 DCM Migrations", value=cfg["enable_tier3_migration"])
        cfg["strict_delivery"] = st.toggle("Strict Delivery Guarantees", value=cfg["strict_delivery"])

        env = get_env_settings()
        cfg["use_memory_checkpointer"] = st.toggle(
            "Ephemeral In-Memory Checkpointer",
            value=cfg.get("use_memory_checkpointer", not bool(env.checkpointer_db_uri)),
            help="Enable when no Postgres CHECKPOINTER_DB_URI is set",
        )

        st.divider()
        if st.button("🗑 Clear Chat", use_container_width=True):
            ss["chat_history"] = []
            st.rerun()
        if st.button("🆕 New Thread", use_container_width=True):
            ss["thread_id"] = f"ddlc-{uuid4().hex[:12]}"
            ss["run_id"] = str(uuid4())
            ss["active_agent"] = None
            ss["awaiting_gate"] = None
            ss["chat_history"] = []
            ss["memory_checkpointer"] = None if env.checkpointer_db_uri else create_memory_checkpointer()
            st.rerun()


# ---------------------------------------------------------------------------
# Multi-page navigation
# ---------------------------------------------------------------------------

def _page_catalog() -> None:
    """Catalog page — list registered and locally delivered agents."""
    st.title("📦 Agent Catalog")
    with _open_optional_catalog_client() as catalog_client:
        agents = list_available_agents(catalog_client=catalog_client)
    st.markdown(_format_catalog_markdown(agents))

    if agents:
        st.divider()
        st.subheader("Agent Details")
        agent_ids = [a["agent_id"] for a in agents]
        selected = st.selectbox("Select an agent", agent_ids)
        if selected:
            agent = next((a for a in agents if a["agent_id"] == selected), None)
            if agent:
                st.json(agent)
                impl_dir_str = agent.get("impl_docs_dir")
                if impl_dir_str:
                    impl_dir = Path(impl_dir_str)
                    yaml_files = sorted(impl_dir.glob("*.yaml"))
                    if yaml_files:
                        st.subheader(f"`impl_docs/` for `{selected}`")
                        for yf in yaml_files:
                            with st.expander(f"`{yf.name}`"):
                                st.code(yf.read_text(encoding="utf-8"), language="yaml")


def _page_checkpoint() -> None:
    """Checkpoint inspector page."""
    st.title("🔍 Checkpoint Inspector")
    ss = st.session_state

    tid = st.text_input("Thread ID", value=ss.get("thread_id", ""), placeholder="ddlc-abc123…")
    if st.button("Load Checkpoint", disabled=not tid):
        env = get_env_settings()
        mem_cp = ss.get("memory_checkpointer") if (ss["settings"].get("use_memory_checkpointer") or not env.checkpointer_db_uri) else None
        snap = _run_in_thread(_load_checkpoint_snapshot(tid, memory_checkpointer=mem_cp))
        ss["inspected_snapshot"] = (tid, snap)

    inspected = ss.get("inspected_snapshot")
    if inspected is not None:
        inspected_tid, snap = inspected
        if snap is None:
            st.warning(f"No checkpoint found for thread `{inspected_tid}`.")
        else:
            st.success(f"Checkpoint ID: `{snap.checkpoint_id}`")
            st.json({
                "phase": snap.state.get("current_phase"),
                "mode": snap.state.get("mode"),
                "target_agent": snap.state.get("target_agent_name"),
                "run_id": snap.state.get("run_id"),
                "pointer_integrity": snap.pointer_integrity,
                "pending_interrupts": len(snap.pending_interrupts),
            })
            if snap.pending_interrupts:
                pending = unwrap_recovered_interrupt(snap.pending_interrupts[0]) or {}
                st.warning("Paused at gate: **" + str(pending.get("gate", "unknown")) + "**")
                st.markdown(render_gate_prompt(pending))
                if st.button("Resume in Build page"):
                    ss["thread_id"] = inspected_tid
                    ss["run_id"] = str(snap.state.get("run_id") or ss["run_id"])
                    ss["mode"] = str(snap.state.get("mode") or "build")
                    if snap.state.get("target_agent_name"):
                        ss["active_agent"] = snap.state["target_agent_name"]
                    ss["awaiting_gate"] = pending
                    _clear_gate_widget_state("active_gate")
                    build_page = ss.get("_build_page")
                    if build_page is not None:
                        st.switch_page(build_page)
                    else:
                        st.rerun()


def _page_help() -> None:
    """Help & quick-start page."""
    st.title("📖 Help & Quick Start")
    st.markdown(
        """
## DDLC Agent Studio

The studio orchestrates a **Meta-Agent** (8-phase LangGraph coordinator) that designs, builds,
validates, and delivers specialized DDLC data-engineering agents from declarative YAML specs.

---

### Day-0: Building a New Agent

1. Go to the **Build** page.
2. Upload a DDLC intake `.yaml` file **or** paste its contents in the chat.
3. Type `/canonical` to run the built-in canonical `dbt_pipeline_builder_agent` spec.
4. Respond to human approval gates (Clarification → Architecture → Impl Docs → Build).
5. The delivered agent is committed to `agents/<name>/` on a versioned Git branch.

---

### Day-2: Modifying an Existing Agent

```
/change <agent_name> <description of change>
```

or simply mention the agent name in a sentence:
```
Add a null-key validation rule to dbt_pipeline_builder_agent
```

---

### Commands

| Command | Action |
| --- | --- |
| `/help` | Show this help |
| `/canonical` | Build the reference dbt pipeline builder agent |
| `/catalog` | List delivered agents |
| `/status` | Show current thread checkpoint |
| `/resume [thread_id]` | Recover a paused checkpoint |
| `/change <agent> <desc>` | Day-2 change request |

---

### Settings (Sidebar)

Toggle capabilities such as RAG retrieval, Tier 2 catalog registration, Git delivery,
and Tier 3 DCM schema migrations.  When no `CHECKPOINTER_DB_URI` is configured,
enable **Ephemeral In-Memory Checkpointer** for local development.
        """
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Streamlit app entry point — configure page and render multi-page navigation."""
    st.set_page_config(
        page_title="DDLC Agent Studio",
        page_icon="🏗️",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    get_env_settings().export_provider_env_vars()
    _init_session()

    build_page = st.Page(_page_build, title="Build", icon="🏗️", default=True)
    catalog_page = st.Page(_page_catalog, title="Catalog", icon="📦")
    checkpoint_page = st.Page(_page_checkpoint, title="Checkpoint", icon="🔍")
    help_page = st.Page(_page_help, title="Help", icon="📖")
    st.session_state["_build_page"] = build_page

    nav = st.navigation([build_page, catalog_page, checkpoint_page, help_page])
    _render_sidebar()
    nav.run()


if __name__ == "__main__":
    main()
