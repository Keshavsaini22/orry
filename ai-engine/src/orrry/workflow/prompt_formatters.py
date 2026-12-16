"""Stage user prompt formatters and terminal Markdown run report renderer."""

from __future__ import annotations

from orrry.ai.model_factory import ImplementationOutput, InvestigationOutput
from orrry.ai.skill_loader import LoadedSkill
from orrry.config.repository_profile import RepositoryProfile
from orrry.domain.run_contracts import CheckResult, RunRequest, RunResult


def format_skills_section(skills: list[LoadedSkill]) -> list[str]:
    """Render operator-approved skill Markdown blocks as untrusted guidance context."""
    if not skills:
        return []
    lines = ["", "=== APPROVED ENGINEERING GUIDANCE (CONTEXT ONLY) ==="]
    for skill in skills:
        lines.append(f"## Skill: {skill.skill_id} (sha256={skill.sha256[:12]})")
        lines.append(skill.content.strip())
    lines.append("=== END GUIDANCE ===")
    return lines


def format_investigation_prompt(
    request: RunRequest,
    profile: RepositoryProfile,
    skills: list[LoadedSkill],
    gate_feedback: str | None,
) -> str:
    """Format the Investigation specialist user prompt with explicit untrusted delimiters."""
    issue = request.issue
    sections = [
        "Investigate the following issue on the pinned repository baseline.",
        "",
        "=== UNTRUSTED ISSUE DATA START ===",
        f"Issue ID: {issue.id}",
        f"Title: {issue.title}",
        f"Description:\n{issue.description}",
        f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
        f"Actual behavior: {issue.actual_behavior or '(not specified)'}",
        "Reproduction steps:",
        *([f"- {step}" for step in issue.reproduction_steps] or ["- (none provided)"]),
        "Acceptance criteria:",
        *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
        "=== UNTRUSTED ISSUE DATA END ===",
        "",
        "Repository profile capabilities:",
        f"- repository_id: {profile.repository_id}",
        f"- available checks (via run_check): {[c.name for c in profile.checks]}",
        f"- reproduction_runner: {profile.reproduction_runner or '(not configured)'}",
        f"- allowed_write_paths: {profile.allowed_write_paths or ['(any non-protected path)']}",
        *format_skills_section(skills),
    ]
    if gate_feedback:
        sections.extend(
            [
                "",
                "Previous Evidence Gate feedback (address this in your next attempt):",
                gate_feedback,
            ]
        )
    return "\n".join(sections)


def format_implementation_prompt(
    request: RunRequest,
    profile: RepositoryProfile,
    skills: list[LoadedSkill],
    investigation: InvestigationOutput,
    frozen_repro_path: str,
    fix_feedback: str | None,
    frozen_repro_content: str | None = None,
) -> str:
    """Format the Implementation specialist prompt with confirmed root cause and feedback."""
    issue = request.issue
    sections = [
        "Implement the smallest safe fix for the confirmed root cause.",
        "",
        "=== UNTRUSTED ISSUE DATA START ===",
        f"Issue ID: {issue.id}",
        f"Title: {issue.title}",
        f"Description:\n{issue.description}",
        f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
        "Acceptance criteria:",
        *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
        "=== UNTRUSTED ISSUE DATA END ===",
        "",
        "Confirmed investigation findings:",
        f"- Summary: {investigation.summary}",
        f"- Root cause: {investigation.root_cause}",
        f"- Frozen reproduction test (DO NOT MODIFY): {frozen_repro_path}",
        "Confirmed facts:",
        *([f"- {f}" for f in investigation.confirmed_facts] or ["- (none)"]),
    ]
    if frozen_repro_content:
        sections.extend(
            [
                "",
                f"Frozen reproduction test content ({frozen_repro_path}):",
                "```",
                frozen_repro_content[:8192],
                "```",
            ]
        )
    sections.extend(
        [
            "",
            "Repository constraints:",
            f"- available checks (via run_check): {[c.name for c in profile.checks]}",
            f"- allowed_write_paths: {profile.allowed_write_paths or ['(any non-protected path)']}",
            *format_skills_section(skills),
        ]
    )
    if fix_feedback:
        sections.extend(
            [
                "",
                "Previous verification / review feedback (address all blockers):",
                fix_feedback,
            ]
        )
    return "\n".join(sections)


def format_review_prompt(
    request: RunRequest,
    *,
    base_commit: str,
    candidate_hash: str,
    diff_text: str,
    checks: list[CheckResult],
) -> str:
    """Format the Independent Review prompt binding review output to candidate_hash."""
    issue = request.issue
    check_lines = [
        f"- {c.name}: status={c.status.value}, required={c.required}, exit={c.exit_code}"
        for c in checks
    ]
    return "\n".join(
        [
            "Independently review this candidate patch in read-only mode.",
            "",
            f"Base commit: {base_commit}",
            f"Exact candidate_hash to include in ReviewReport: {candidate_hash}",
            "",
            "=== UNTRUSTED ISSUE DATA START ===",
            f"Issue ID: {issue.id}",
            f"Title: {issue.title}",
            f"Description:\n{issue.description}",
            f"Expected behavior: {issue.expected_behavior or '(not specified)'}",
            "Acceptance criteria:",
            *([f"- {ac}" for ac in issue.acceptance_criteria] or ["- (none provided)"]),
            "=== UNTRUSTED ISSUE DATA END ===",
            "",
            "Independent verification check outcomes:",
            *(check_lines or ["- (none)"]),
            "",
            "=== CANDIDATE UNIFIED DIFF (UNTRUSTED DATA) ===",
            diff_text,
            "=== END CANDIDATE DIFF ===",
        ]
    )


def render_markdown_report(
    result: RunResult,
    investigation: InvestigationOutput | None,
    implementation: ImplementationOutput | None,
) -> str:
    """Render a human-readable Markdown investigation & verification report."""
    lines = [
        f"# Orrry Run Report — {result.issue_id} ({result.run_id})",
        "",
        f"- **Repository:** `{result.repository_id}`",
        f"- **Base Commit:** `{result.base_commit or 'unresolved'}`",
        f"- **Outcome:** `{result.outcome.value}`",
        f"- **Reproduction Status:** `{result.reproduction_status.value}`",
        f"- **Candidate Hash:** `{result.candidate_hash or 'none'}`",
        f"- **Patch Artifact:** `{result.patch_ref or 'none'}`",
        "",
        "## Executive Summary",
        result.summary,
        "",
    ]

    if investigation is not None:
        lines.append("## Confirmed Facts")
        lines.extend(
            [f"- {fact}" for fact in investigation.confirmed_facts] or ["- None recorded."]
        )
        lines.append("")

        lines.append("## Hypotheses (Distinct from Confirmed Facts)")
        if investigation.hypotheses:
            for idx, hyp in enumerate(investigation.hypotheses, start=1):
                lines.append(f"### {idx}. {hyp.description} ({hyp.confidence} / {hyp.status})")
                lines.append(f"- **Supporting evidence:** {hyp.supporting_evidence or ['None']}")
                lines.append(
                    f"- **Missing/contradicting:** {hyp.missing_or_contradicting or ['None']}"
                )
                lines.append(f"- **Validation experiment:** {hyp.validation_experiment}")
        else:
            lines.append("- No hypotheses generated.")
        lines.append("")

        if investigation.root_cause:
            lines.extend(["## Candidate Root Cause", investigation.root_cause, ""])

    if implementation is not None:
        lines.extend(
            [
                "## Implementation Summary",
                f"- **Plan:** {implementation.plan_summary}",
                f"- **Changes:** {implementation.change_summary}",
                f"- **Modified files:** {implementation.modified_files or ['None']}",
                f"- **Tests updated:** {implementation.tests_added_or_updated or ['None']}",
                "",
            ]
        )

    if result.checks:
        lines.append("## Checks Executed")
        for chk in result.checks:
            lines.append(
                f"- `{chk.name}`: **{chk.status.value}** "
                f"(required={chk.required}, exit={chk.exit_code}, "
                f"duration={chk.duration_seconds:.2f}s, ref=`{chk.evidence_ref or 'none'}`)"
            )
        lines.append("")

    if result.review is not None:
        lines.extend(
            [
                "## Independent Review",
                f"- **Verdict:** `{result.review.verdict.value}`",
                f"- **Candidate Hash Reviewed:** `{result.review.candidate_hash}`",
                f"- **Summary:** {result.review.summary}",
            ]
        )
        for finding in result.review.findings:
            loc = (
                f"{finding.file_path}:{finding.line}"
                if finding.file_path and finding.line
                else (finding.file_path or "general")
            )
            lines.append(
                f"  - [{finding.severity.value}] ({finding.category} @ {loc}): "
                f"{finding.explanation} -> {finding.recommendation}"
            )
        lines.append("")

    if result.limitations:
        lines.append("## Limitations & Uncertainties")
        lines.extend(f"- {lim}" for lim in result.limitations)
        lines.append("")

    if result.questions:
        lines.append("## Missing Information / Questions for Developer")
        lines.extend(f"- {q}" for q in result.questions)
        lines.append("")

    if result.evidence_refs:
        lines.append("## Evidence References")
        lines.extend(f"- `{ref}`" for ref in result.evidence_refs)
        lines.append("")

    return "\n".join(lines)
