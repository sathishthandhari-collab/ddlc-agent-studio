"""Interactive human-in-the-loop gate renderers, parsers, and Streamlit handlers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import streamlit as st
import yaml

DEFAULT_GATE_TIMEOUT_SECONDS = 3600

_IMPL_DOC_FILE_ORDER: tuple[str, ...] = (
    "agent.yaml",
    "stages.yaml",
    "contracts.yaml",
    "governance.yaml",
    "config.yaml",
    "tests.yaml",
    "tier3_contract.yaml",
)


def uri_to_local_path(uri_or_path: Optional[str]) -> Optional[Path]:
    """Convert a file:// URI or filesystem path string to a local Path, or None."""
    raw = str(uri_or_path or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        path_part = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc not in {"localhost", ""}:
            combined = f"//{parsed.netloc}{path_part}"
            return Path(url2pathname(combined))
        return Path(url2pathname(path_part))
    return Path(raw)


def load_impl_doc_previews(
    storage_uri: Optional[str],
    *,
    max_chars_per_file: int = 1800,
) -> dict[str, str]:
    """Read YAML implementation document previews from ``storage_uri`` cleanly."""
    base_dir = uri_to_local_path(storage_uri)
    if base_dir is None or not base_dir.is_dir():
        return {}

    previews: dict[str, str] = {}
    ordered_names = list(_IMPL_DOC_FILE_ORDER)
    extra_yaml = sorted(
        p.name
        for p in base_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".yaml", ".yml"} and p.name not in _IMPL_DOC_FILE_ORDER
    )
    for filename in [*ordered_names, *extra_yaml]:
        file_path = base_dir / filename
        if not file_path.is_file():
            continue
        try:
            text = file_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if max_chars_per_file > 0 and len(text) > max_chars_per_file:
            text = text[:max_chars_per_file].rstrip() + "\n# ... (truncated for preview)"
        previews[filename] = text
    return previews


def _question_id_lookup(questions: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str], list[str]]:
    canonical_ids: list[str] = []
    aliases: dict[str, str] = {}
    for idx, item in enumerate(questions, start=1):
        qid = str(item.get("question_id") or f"q{idx}").strip()
        canonical_ids.append(qid)
        aliases[qid.lower()] = qid
        aliases[str(idx)] = qid
        aliases[f"q{idx}"] = qid
        aliases[f"q-{idx}"] = qid
        aliases[f"q-{idx:03d}"] = qid
        field_path = str(item.get("field_path") or "").strip().lower()
        if field_path:
            aliases[field_path] = qid
    return aliases, canonical_ids


def parse_clarification_answers(
    raw_text: str,
    questions: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Parse user clarification replies from JSON, YAML, numbered lines, or prose."""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        return {}

    lowered = cleaned.lower()
    if lowered in {"default", "defaults", "use defaults", "approve", "approve defaults"}:
        return {}

    aliases, canonical_ids = _question_id_lookup(questions)

    # 1. Try JSON or YAML object mapping first.
    if cleaned.startswith("{") or ":" in cleaned:
        try:
            loaded = json.loads(cleaned) if cleaned.startswith("{") else yaml.safe_load(cleaned)
        except Exception:
            loaded = None
        if isinstance(loaded, Mapping):
            mapped: dict[str, str] = {}
            for key, val in loaded.items():
                key_norm = str(key).strip().lower()
                target_id = aliases.get(key_norm)
                if target_id is None and len(canonical_ids) == 1:
                    target_id = canonical_ids[0]
                if target_id is not None and val is not None:
                    ans = str(val).strip()
                    if ans:
                        mapped[target_id] = ans
            if mapped:
                return mapped

    # 2. Try line-by-line prefixed format like "Q-001: ...", "1. ...", "[q1] ...".
    line_answers: dict[str, str] = {}
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        sep_idx = -1
        for sep in (":", ")", "."):
            pos = line.find(sep)
            if 0 < pos <= 24:
                prefix = line[:pos].strip("[]()- ").lower()
                if prefix in aliases:
                    target_id = aliases[prefix]
                    value = line[pos + 1 :].strip()
                    if value:
                        line_answers[target_id] = value
                    sep_idx = pos
                    break
        if sep_idx == -1 and " - " in line:
            prefix, value = line.split(" - ", 1)
            prefix_norm = prefix.strip("[]() ").lower()
            if prefix_norm in aliases and value.strip():
                line_answers[aliases[prefix_norm]] = value.strip()

    if line_answers:
        return line_answers

    # 3. Single question or non-empty multi-line / single free-text fallback.
    non_empty_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(canonical_ids) == 1:
        return {canonical_ids[0]: cleaned}
    if len(non_empty_lines) == len(canonical_ids) and non_empty_lines:
        return dict(zip(canonical_ids, non_empty_lines, strict=False))
    if canonical_ids:
        return {canonical_ids[0]: cleaned}
    return {}


# ---------------------------------------------------------------------------
# Markdown renderers (framework-agnostic — used by both render helpers & app)
# ---------------------------------------------------------------------------

def render_clarification_prompt(payload: Mapping[str, Any]) -> str:
    """Render Gate 1 (Spec Clarification) markdown message."""
    round_num = payload.get("round_number", 1)
    max_rounds = payload.get("max_rounds", 3)
    agent_name = payload.get("agent_name") or "New DDLC Agent"
    questions = list(payload.get("questions") or [])

    lines = [
        f"### Gate 1: Specification Clarification ({agent_name})",
        f"**Round:** `{round_num} / {max_rounds}`",
        "",
    ]
    if not questions:
        lines.append("No open clarification questions remain. Choose an option below to proceed.")
        return "\n".join(lines)

    lines.append("Please review the open specification gaps below:")
    lines.append("")
    for idx, q in enumerate(questions, start=1):
        qid = q.get("question_id") or f"q{idx}"
        category = q.get("category") or "general"
        field_path = q.get("field_path") or "unspecified"
        question_text = q.get("question") or ""
        suggested = q.get("suggested_default")
        impact = q.get("impact_area")
        lines.append(f"**{idx}. `{qid}`** ({category} · `{field_path}`)")
        lines.append(f"- Question: {question_text}")
        if suggested:
            lines.append(f"- Suggested default: `{suggested}`")
        if impact:
            lines.append(f"- Impact: {impact}")
        lines.append("")

    lines.append(
        "_Click **Approve Suggested Defaults** to accept all defaults automatically, "
        "or **Answer Questions** to supply custom responses._"
    )
    return "\n".join(lines)


def render_feasibility_prompt(payload: Mapping[str, Any]) -> str:
    """Render Gate 1b (Feasibility Escalation) markdown message."""
    verdict = payload.get("verdict", "not_feasible")
    summary = payload.get("summary") or "Researcher flagged technical or policy constraints."
    constraints = list(payload.get("policy_constraints") or [])
    risks = list(payload.get("risks") or [])

    lines = [
        "### Gate 1b: Technical Feasibility Escalation",
        f"**Verdict:** `{verdict}`",
        "",
        f"**Summary:** {summary}",
    ]
    if constraints:
        lines.extend(["", "**Policy / Compliance Constraints:**"])
        lines.extend(f"- {item}" for item in constraints)
    if risks:
        lines.extend(["", "**Identified Risks:**"])
        lines.extend(f"- {item}" for item in risks)
    lines.extend(
        [
            "",
            "_Choose **Revise Constraints** to amend the request, "
            "**Override & Continue** to accept risk, or **Abort** to stop cleanly._",
        ]
    )
    return "\n".join(lines)


def render_architecture_prompt(payload: Mapping[str, Any]) -> str:
    """Render Gate 2 (Architecture Review) markdown message."""
    rev = payload.get("revision_number", 1)
    max_rev = payload.get("max_revisions", 3)
    agent_name = payload.get("agent_name") or "agent"
    pattern = payload.get("pattern") or "unknown"
    runtime = payload.get("runtime") or "unknown"
    summary = payload.get("summary") or ""
    proposal = payload.get("proposal") or {}

    lines = [
        f"### Gate 2: Architecture Review (`{agent_name}`)",
        f"**Revision:** `{rev} / {max_rev}` · **Pattern:** `{pattern}` · **Runtime:** `{runtime}`",
    ]
    if summary:
        lines.extend(["", summary])

    stages = list(proposal.get("stages") or [])
    if stages:
        lines.extend(["", "**Proposed Stages:**", "| Stage | Type | Autonomy | Tools |", "| --- | --- | --- | --- |"])
        for stg in stages:
            sid = stg.get("stage_id") or stg.get("id") or ""
            stype = stg.get("stage_type") or ""
            auto = stg.get("autonomy") or ""
            tools = ", ".join(str(t) for t in (stg.get("tools") or [])) or "-"
            lines.append(f"| `{sid}` | `{stype}` | `{auto}` | {tools} |")

    reused = list(proposal.get("reused_components") or [])
    new_comps = list(proposal.get("new_components_to_create") or [])
    contracts = list(proposal.get("contracts_to_define") or [])
    tier3_required = bool(proposal.get("tier_3_schema_required"))
    tier3_tables = list(proposal.get("tier_3_tables") or [])
    risks = list(proposal.get("risks_and_tradeoffs") or [])

    if reused:
        reused_labels = [
            f"`{c.get('component_name') or c.get('component_id')}` ({c.get('usage_type', 'import')})"
            for c in reused
            if isinstance(c, Mapping)
        ]
        if reused_labels:
            lines.extend(["", f"**Reused Tier 2 Components:** {', '.join(reused_labels)}"])
    if new_comps:
        new_labels = [
            f"`{c.get('name') or c.get('component_name') or c}`"
            for c in new_comps
        ]
        lines.extend(["", f"**New Components:** {', '.join(new_labels)}"])
    if contracts:
        lines.extend(["", "**Contracts:** " + ", ".join(f"`{c}`" for c in contracts)])
    if tier3_required or tier3_tables:
        tbl_str = ", ".join(f"`{t}`" for t in tier3_tables) if tier3_tables else "yes"
        lines.extend(["", f"**Tier 3 Metadata Tables:** {tbl_str}"])
    if risks:
        lines.extend(["", "**Tradeoffs & Risks:**"])
        lines.extend(f"- {r}" for r in risks)

    return "\n".join(lines)


def render_impl_doc_prompt(
    payload: Mapping[str, Any],
    *,
    previews: Optional[Mapping[str, str]] = None,
) -> str:
    """Render Gate 3 (Implementation Docs Review + Claim Check SHA-256) markdown message."""
    rev = payload.get("revision_number", 1)
    max_rev = payload.get("max_revisions", 3)
    agent_name = payload.get("agent_name") or "agent"
    summary = payload.get("summary") or ""
    stages = list(payload.get("stages") or [])
    contracts = list(payload.get("contracts") or [])
    has_tier3 = bool(payload.get("has_tier3_contract"))
    sha256 = payload.get("impl_docs_sha256")
    storage_uri = payload.get("storage_uri")

    lines = [
        f"### Gate 3: Implementation Docs Freeze (`{agent_name}`)",
        f"**Revision:** `{rev} / {max_rev}` · **Tier 3 Contract:** `{'yes' if has_tier3 else 'no'}`",
    ]
    if sha256:
        lines.append(f"**Claim Check SHA-256:** `{sha256}`")
    if storage_uri:
        lines.append(f"**Location:** `{storage_uri}`")
    if summary:
        lines.extend(["", summary])
    if stages:
        lines.extend(["", "**Stages:** " + ", ".join(f"`{s}`" for s in stages)])
    if contracts:
        lines.extend(["", "**Contracts:** " + ", ".join(f"`{c}`" for c in contracts)])

    resolved_previews = (
        previews if previews is not None else load_impl_doc_previews(storage_uri, max_chars_per_file=900)
    )
    if resolved_previews:
        file_list = ", ".join(f"`{name}`" for name in resolved_previews)
        lines.extend(["", f"**Generated `impl_docs/` Files:** {file_list}"])
        if "agent.yaml" in resolved_previews:
            lines.extend(["", "```yaml", "# agent.yaml (preview)", resolved_previews["agent.yaml"], "```"])

    return "\n".join(lines)


def render_build_escalation_prompt(payload: Mapping[str, Any]) -> str:
    """Render Gate 4 (Build / Validation Escalation) markdown message."""
    attempts = payload.get("build_fix_attempt_count", 0)
    max_attempts = payload.get("max_build_fix_attempts", 3)
    code_uri = payload.get("code_storage_uri") or "unknown"
    fix_instructions = list(payload.get("fix_instructions") or [])
    issues = list(payload.get("issues") or [])

    lines = [
        "### Gate 4: Build & Validation Escalation",
        f"**Fix Attempts:** `{attempts} / {max_attempts}`",
        f"**Generated Code URI:** `{code_uri}`",
    ]
    if fix_instructions:
        lines.extend(["", "**Latest Fix Instructions:**"])
        lines.extend(f"- {item}" for item in fix_instructions)
    if issues:
        lines.extend(["", "**Validation Issues:**"])
        for iss in issues[:12]:
            if isinstance(iss, Mapping):
                sev = str(iss.get("severity") or "error").upper()
                check = iss.get("check_name") or iss.get("code") or "check"
                msg = iss.get("message") or str(iss)
                fpath = iss.get("file_path")
                loc = f" (`{fpath}`)" if fpath else ""
                lines.append(f"- **[{sev}] `{check}`**{loc}: {msg}")
            else:
                lines.append(f"- {iss}")
    lines.extend(
        [
            "",
            "_If you fixed the code on disk directly, choose **Re-validate Code**. "
            "Otherwise choose **Send Fix Feedback** or **Abort**._",
        ]
    )
    return "\n".join(lines)


def render_gate_prompt(payload: Mapping[str, Any]) -> str:
    """Render the appropriate markdown prompt for any Coordinator gate payload."""
    gate = str(payload.get("gate") or "")
    renderers = {
        "clarification": render_clarification_prompt,
        "feasibility_escalation": render_feasibility_prompt,
        "architecture_review": render_architecture_prompt,
        "impl_doc_review": render_impl_doc_prompt,
        "build_escalation": render_build_escalation_prompt,
    }
    renderer = renderers.get(gate)
    if renderer is None:
        return f"### Human Gate (`{gate or 'unknown'}`)\n\n```json\n{json.dumps(dict(payload), indent=2, default=str)}\n```"
    return renderer(payload)


# ---------------------------------------------------------------------------
# Streamlit gate UI helpers
# ---------------------------------------------------------------------------

def _gate_button_row(labels_and_keys: list[tuple[str, str]]) -> Optional[str]:
    """Render a horizontal row of buttons and return the clicked key, or None."""
    cols = st.columns(len(labels_and_keys))
    for col, (label, key) in zip(cols, labels_and_keys):
        if col.button(label, key=key, use_container_width=True):
            return key
    return None


def render_clarification_gate(
    payload: Mapping[str, Any],
    *,
    reviewer: str,
    gate_key_prefix: str = "gate_clarify",
) -> Optional[dict[str, Any]]:
    """Render Gate 1 Streamlit widgets. Returns decision dict on submit, None while pending."""
    questions = list(payload.get("questions") or [])
    st.markdown(render_clarification_prompt(payload))

    choice = _gate_button_row([
        ("✅ Approve Suggested Defaults", f"{gate_key_prefix}_approve"),
        ("✏️ Answer Questions", f"{gate_key_prefix}_answer"),
        ("🛑 Abort", f"{gate_key_prefix}_abort"),
    ])

    if choice == f"{gate_key_prefix}_abort":
        return {"decision": "abort", "answers": {}, "reviewer": reviewer, "feedback": "Aborted at specification clarification gate."}

    if choice == f"{gate_key_prefix}_approve":
        return {"decision": "approved", "answers": {}, "reviewer": reviewer, "feedback": None}

    if choice == f"{gate_key_prefix}_answer":
        st.session_state[f"{gate_key_prefix}_show_form"] = True

    if st.session_state.get(f"{gate_key_prefix}_show_form"):
        with st.form(key=f"{gate_key_prefix}_form"):
            if questions:
                id_hint = ", ".join(f"`{q.get('question_id')}`" for q in questions if q.get("question_id"))
                st.caption(
                    f"Enter answers for {id_hint}. Use `q1: answer` per line, YAML/JSON, "
                    "or one line per question. Type `defaults` to accept suggested defaults."
                )
            raw_reply = st.text_area("Your answers:", height=180, key=f"{gate_key_prefix}_text")
            submitted = st.form_submit_button("Submit Answers")
        if submitted:
            answers = parse_clarification_answers(raw_reply or "", questions)
            return {"decision": "approved", "answers": answers, "reviewer": reviewer, "feedback": None}

    return None


def render_feasibility_gate(
    payload: Mapping[str, Any],
    *,
    reviewer: str,
    gate_key_prefix: str = "gate_feasibility",
) -> Optional[dict[str, Any]]:
    """Render Gate 1b Streamlit widgets. Returns decision dict on submit, None while pending."""
    st.markdown(render_feasibility_prompt(payload))

    choice = _gate_button_row([
        ("🔄 Revise Constraints", f"{gate_key_prefix}_revise"),
        ("⚡ Override & Continue", f"{gate_key_prefix}_approve"),
        ("🛑 Abort Build", f"{gate_key_prefix}_abort"),
    ])

    if choice == f"{gate_key_prefix}_abort":
        return {"decision": "abort", "reviewer": reviewer, "feedback": "Aborted at technical feasibility gate."}
    if choice == f"{gate_key_prefix}_approve":
        return {"decision": "approved", "reviewer": reviewer, "feedback": "Human override at technical feasibility gate."}
    if choice == f"{gate_key_prefix}_revise":
        st.session_state[f"{gate_key_prefix}_show_form"] = True

    if st.session_state.get(f"{gate_key_prefix}_show_form"):
        with st.form(key=f"{gate_key_prefix}_form"):
            feedback = st.text_area("Revised requirements, approved alternatives, or policy exceptions:", height=140)
            submitted = st.form_submit_button("Submit Revision")
        if submitted and feedback and feedback.strip():
            return {"decision": "revise", "reviewer": reviewer, "feedback": feedback.strip()}

    return None


def render_architecture_gate(
    payload: Mapping[str, Any],
    *,
    reviewer: str,
    gate_key_prefix: str = "gate_arch",
) -> Optional[dict[str, Any]]:
    """Render Gate 2 Streamlit widgets. Returns decision dict on submit, None while pending."""
    st.markdown(render_architecture_prompt(payload))

    choice = _gate_button_row([
        ("✅ Approve Architecture", f"{gate_key_prefix}_approve"),
        ("🔄 Request Revision", f"{gate_key_prefix}_revise"),
        ("⬆️ Escalate to Spec Analyst", f"{gate_key_prefix}_escalate"),
        ("🛑 Abort Build", f"{gate_key_prefix}_abort"),
    ])

    if choice == f"{gate_key_prefix}_abort":
        return {"decision": "abort", "reviewer": reviewer, "feedback": "Aborted at architecture review gate."}
    if choice == f"{gate_key_prefix}_approve":
        return {"decision": "approved", "reviewer": reviewer, "feedback": None}
    if choice in {f"{gate_key_prefix}_revise", f"{gate_key_prefix}_escalate"}:
        st.session_state[f"{gate_key_prefix}_pending"] = "revise" if "revise" in choice else "escalate"

    pending_action = st.session_state.get(f"{gate_key_prefix}_pending")
    if pending_action:
        verb = "architecture revision" if pending_action == "revise" else "upstream spec escalation"
        with st.form(key=f"{gate_key_prefix}_form"):
            feedback = st.text_area(f"Describe your feedback for {verb}:", height=140)
            submitted = st.form_submit_button("Submit Feedback")
        if submitted and feedback and feedback.strip():
            st.session_state.pop(f"{gate_key_prefix}_pending", None)
            return {"decision": pending_action, "reviewer": reviewer, "feedback": feedback.strip()}

    return None


def render_impl_doc_gate(
    payload: Mapping[str, Any],
    *,
    reviewer: str,
    gate_key_prefix: str = "gate_impl",
) -> Optional[dict[str, Any]]:
    """Render Gate 3 Streamlit widgets. Returns decision dict on submit, None while pending."""
    storage_uri = payload.get("storage_uri")
    previews = load_impl_doc_previews(storage_uri, max_chars_per_file=2400)
    st.markdown(render_impl_doc_prompt(payload, previews=previews))

    if previews and st.button("🔍 Inspect Full YAML Files", key=f"{gate_key_prefix}_inspect"):
        st.session_state[f"{gate_key_prefix}_show_yaml"] = not st.session_state.get(
            f"{gate_key_prefix}_show_yaml", False
        )

    if st.session_state.get(f"{gate_key_prefix}_show_yaml") and previews:
        for name, content in previews.items():
            with st.expander(f"`{name}`", expanded=(name == "agent.yaml")):
                st.code(content, language="yaml")

    btn_labels = [
        ("✅ Approve & Freeze", f"{gate_key_prefix}_approve"),
        ("🔄 Request Revision", f"{gate_key_prefix}_revise"),
        ("⬆️ Escalate to Architecture", f"{gate_key_prefix}_escalate"),
        ("🛑 Abort Build", f"{gate_key_prefix}_abort"),
    ]
    choice = _gate_button_row(btn_labels)

    if choice == f"{gate_key_prefix}_abort":
        return {"decision": "abort", "reviewer": reviewer, "feedback": "Aborted at implementation docs review gate."}
    if choice == f"{gate_key_prefix}_approve":
        return {"decision": "approved", "reviewer": reviewer, "feedback": None}
    if choice in {f"{gate_key_prefix}_revise", f"{gate_key_prefix}_escalate"}:
        st.session_state[f"{gate_key_prefix}_pending"] = "revise" if "revise" in choice else "escalate"

    pending_action = st.session_state.get(f"{gate_key_prefix}_pending")
    if pending_action:
        verb = "impl_docs revision" if pending_action == "revise" else "architecture escalation"
        with st.form(key=f"{gate_key_prefix}_form"):
            feedback = st.text_area(f"Describe your feedback for {verb}:", height=140)
            submitted = st.form_submit_button("Submit Feedback")
        if submitted and feedback and feedback.strip():
            st.session_state.pop(f"{gate_key_prefix}_pending", None)
            return {"decision": pending_action, "reviewer": reviewer, "feedback": feedback.strip()}

    return None


def render_build_escalation_gate(
    payload: Mapping[str, Any],
    *,
    reviewer: str,
    gate_key_prefix: str = "gate_build",
) -> Optional[dict[str, Any]]:
    """Render Gate 4 Streamlit widgets. Returns decision dict on submit, None while pending."""
    st.markdown(render_build_escalation_prompt(payload))

    choice = _gate_button_row([
        ("🔁 Re-validate Code", f"{gate_key_prefix}_approve"),
        ("🔧 Send Fix Feedback", f"{gate_key_prefix}_revise"),
        ("🛑 Abort Build", f"{gate_key_prefix}_abort"),
    ])

    if choice == f"{gate_key_prefix}_abort":
        return {"decision": "abort", "reviewer": reviewer, "feedback": "Aborted at build escalation gate."}
    if choice == f"{gate_key_prefix}_approve":
        return {"decision": "approved", "reviewer": reviewer, "feedback": "Human verified manual fixes on disk; re-validate."}
    if choice == f"{gate_key_prefix}_revise":
        st.session_state[f"{gate_key_prefix}_show_form"] = True

    if st.session_state.get(f"{gate_key_prefix}_show_form"):
        with st.form(key=f"{gate_key_prefix}_form"):
            feedback = st.text_area("Concrete fix instructions for the Builder:", height=140)
            submitted = st.form_submit_button("Submit Fix Instructions")
        if submitted and feedback and feedback.strip():
            return {"decision": "revise", "reviewer": reviewer, "feedback": feedback.strip()}

    return None


def handle_gate_interrupt(
    payload: Mapping[str, Any],
    *,
    reviewer: str = "studio-user",
    timeout_seconds: int = DEFAULT_GATE_TIMEOUT_SECONDS,  # noqa: ARG001 — kept for API compat
    gate_key_prefix: str = "gate",
) -> Optional[dict[str, Any]]:
    """Render the appropriate Streamlit gate UI for a Coordinator interrupt payload.

    Returns a Coordinator-compatible resume payload dict, or ``None`` while the user
    has not yet made a decision (Streamlit re-runs until a button is clicked).
    """
    gate = str(payload.get("gate") or "").strip().lower()

    if gate == "clarification":
        return render_clarification_gate(payload, reviewer=reviewer, gate_key_prefix=f"{gate_key_prefix}_clarify")
    if gate == "feasibility_escalation":
        return render_feasibility_gate(payload, reviewer=reviewer, gate_key_prefix=f"{gate_key_prefix}_feasibility")
    if gate == "architecture_review":
        return render_architecture_gate(payload, reviewer=reviewer, gate_key_prefix=f"{gate_key_prefix}_arch")
    if gate == "impl_doc_review":
        return render_impl_doc_gate(payload, reviewer=reviewer, gate_key_prefix=f"{gate_key_prefix}_impl")
    if gate == "build_escalation":
        return render_build_escalation_gate(payload, reviewer=reviewer, gate_key_prefix=f"{gate_key_prefix}_build")

    # Generic fallback for any unrecognized gate type.
    st.markdown(render_gate_prompt(payload))
    choice = _gate_button_row([
        ("✅ Approve", f"{gate_key_prefix}_generic_approve"),
        ("🛑 Abort", f"{gate_key_prefix}_generic_abort"),
    ])
    if choice is None:
        return None
    return {
        "decision": "approved" if "approve" in choice else "abort",
        "reviewer": reviewer,
        "feedback": None if "approve" in choice else f"Aborted at gate {gate or 'unknown'}",
    }
