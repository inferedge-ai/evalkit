"""One importer code path for `sync`: loads and
validates YAML, lints against the other datasets in the workspace, checks that
every fixture's bytes were uploaded, then hands the cases and overlays to the
store, which diffs by content hash.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from evalkit.contracts.cases import (
    REGISTRY_FILENAME,
    Case,
    CaseSchemaError,
    FixtureEntry,
    Overlay,
    content_hash,
    is_case_yaml,
    load_cases_from_yaml,
)
from evalkit.contracts.conversation import turn_limit_problem
from evalkit.contracts.enums import DatasetKind, SyncSource
from evalkit.core.access import WorkspaceRef
from evalkit.core.dataset_readme import (
    README_FILENAME,
    DatasetReadme,
    parse_dataset_readme_file,
)
from evalkit.core.fixtures import load_registries
from evalkit.core.lint import Finding, fixture_findings, has_errors
from evalkit.core.lint import lint as lint_cases
from evalkit.core.overlays import OverlayBlock, incoming_overlay, overlay_clashes
from evalkit.store.base import (
    CarriedReview,
    CaseFile,
    IncomingCase,
    IncomingOverlay,
    NotPromoted,
    SyncResult,
    TargetCases,
)


class CaseCatalog(Protocol):
    async def workspace_cases(
        self, workspace: WorkspaceRef, *, exclude_dataset: str | None
    ) -> dict[str, str]: ...

    async def overlays_on(
        self, workspace: WorkspaceRef, case_ids: list[str], *, exclude_dataset: str
    ) -> dict[str, list[OverlayBlock]]: ...

    async def known_blobs(self, shas: list[str]) -> set[str]: ...

    async def has_dataset(self, workspace: WorkspaceRef, name: str) -> bool: ...

    async def sync(
        self,
        *,
        workspace: WorkspaceRef,
        dataset: str,
        kind: DatasetKind,
        incoming: list[IncomingCase],
        overlays: list[IncomingOverlay],
        full: bool,
        actor_id: int,
        source: SyncSource,
        detail: dict,
        readme: DatasetReadme | None = None,
        under: tuple[str, ...] | None = None,
    ) -> SyncResult: ...


class ReviewReport(BaseModel):
    now_unreviewed: list[str] = Field(default_factory=list)
    carried: list[CarriedReview] = Field(default_factory=list)


class ImportReport(BaseModel):
    created: int = 0
    patched: int = 0
    deleted: int = 0
    removed: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    removed_from: TargetCases | None = None
    promoted_to: TargetCases | None = None
    not_promoted: list[NotPromoted] = Field(default_factory=list)
    readme_changed: bool = False
    overlays_applied: int = 0
    findings: list[Finding] = Field(default_factory=list)
    aborted: bool = False
    review: ReviewReport = Field(default_factory=ReviewReport)


def load_files(
    files: list[Path], root: Path | None = None
) -> tuple[list[tuple[Case, Path]], list[tuple[Overlay, str]], list[Finding]]:
    cases: list[tuple[Case, Path]] = []
    overlays: list[tuple[Overlay, str]] = []
    findings: list[Finding] = []
    for path in files:
        if not is_case_yaml(path):
            continue
        shown = path.relative_to(root) if root is not None and path.is_relative_to(root) else path
        try:
            file_cases, file_overlays = load_cases_from_yaml(path)
        except CaseSchemaError as exc:
            findings.extend(
                Finding(
                    severity="error",
                    code="E-SCHEMA",
                    case_id=problem.case_id if problem.case_id is not None else str(shown),
                    message=f"{shown}: " + " | ".join(problem.lines),
                )
                for problem in exc.problems
            )
            continue
        cases.extend((case, path) for case in file_cases)
        overlays.extend((ov, path.name) for ov in file_overlays)
    return cases, overlays, findings


def read_dataset_readme(
    files: list[Path], root: Path | None
) -> tuple[DatasetReadme, list[Finding]]:
    at_root = root / README_FILENAME if root is not None else None
    if at_root is None or at_root not in files:
        return DatasetReadme(), []
    return parse_dataset_readme_file(at_root)


def case_files(case: Case, entries: dict[str, FixtureEntry]) -> list[CaseFile]:
    return [
        CaseFile(key=key, sha256=entries[key].sha256, context=entries[key].context)
        for key in case.fixtures
        if key in entries
    ]


def turn_limit_findings(cases: list[Case]) -> list[Finding]:
    return [
        Finding(severity="error", code="E-SCHEMA", case_id=case.id, message=problem)
        for case in cases
        if case.conversation is not None
        and (problem := turn_limit_problem(case.conversation)) is not None
    ]


async def missing_blobs(
    catalog: CaseCatalog, cases: list[Case], entries: dict[str, FixtureEntry]
) -> list[Finding]:
    wanted = [(case.id, file) for case in cases for file in case_files(case, entries)]
    known = await catalog.known_blobs(sorted({file.sha256 for _, file in wanted}))
    return [
        Finding(
            severity="error",
            code="E-FIXTURE-MISSING",
            case_id=case_id,
            message=(
                f"fixture {file.key!r} (sha256 {file.sha256}) was never uploaded; the evalkit "
                "CLI uploads it from the `fixtures:` directory in evalkit.yaml when you sync"
            ),
        )
        for case_id, file in wanted
        if file.sha256 not in known
    ]


def _source(dataset: str, source_path: Path | None, root: Path | None) -> str:
    if source_path is None:
        return dataset
    if root is None:
        return source_path.name
    return source_path.resolve().relative_to(root.resolve()).as_posix()


def _path_tags(source_path: Path | None, root: Path | None) -> list[str]:
    if source_path is None or root is None:
        return []
    return list(source_path.resolve().relative_to(root.resolve()).parent.parts)


def incoming_case(
    case: Case, source: str, files: list[CaseFile], extra_tags: list[str]
) -> IncomingCase:
    return IncomingCase(
        case_id=case.id,
        content_hash=content_hash(case, [f.model_dump() for f in files]),
        input=dict(case.input),
        expected=case.expected,
        evaluators=case.evaluators.as_metadata(),
        tags=list(case.tags),
        path_tags=[tag for tag in dict.fromkeys(extra_tags) if tag not in case.tags],
        source=source,
        files=files,
        conversation=(
            case.conversation.model_dump(mode="json", exclude_defaults=True)
            if case.conversation is not None
            else None
        ),
    )


async def import_cases(
    catalog: CaseCatalog,
    *,
    workspace: WorkspaceRef,
    dataset: str,
    kind: DatasetKind,
    sourced_cases: list[tuple[Case, Path | None]],
    overlays: list[tuple[Overlay, str]],
    findings: list[Finding],
    full: bool,
    known_custom_evaluators: set[str],
    actor_id: int,
    source: SyncSource,
    detail: dict,
    entries: dict[str, FixtureEntry] | None = None,
    root: Path | None = None,
    readme: DatasetReadme | None = None,
    under: tuple[str, ...] | None = None,
) -> ImportReport:
    cases = [case for case, _ in sourced_cases]
    entries = entries or {}
    findings = [*findings, *turn_limit_findings(cases)]
    findings.extend(
        lint_cases(
            cases,
            [overlay for overlay, _ in overlays],
            known_custom_evaluators=known_custom_evaluators,
            other_cases=await catalog.workspace_cases(workspace, exclude_dataset=dataset),
        )
    )
    existing = await catalog.overlays_on(
        workspace, [overlay.extends for overlay, _ in overlays], exclude_dataset=dataset
    )
    findings.extend(overlay_clashes([overlay for overlay, _ in overlays], existing))
    findings.extend(fixture_findings(cases, entries, warn_unused=False))
    if has_errors(findings):
        return ImportReport(findings=findings, aborted=True)
    findings.extend(await missing_blobs(catalog, cases, entries))
    if has_errors(findings):
        return ImportReport(findings=findings, aborted=True)
    if (
        not sourced_cases
        and not overlays
        and readme in (None, DatasetReadme())
        and not await catalog.has_dataset(workspace, dataset)
    ):
        return ImportReport(findings=findings)
    result = await catalog.sync(
        workspace=workspace,
        dataset=dataset,
        kind=kind,
        incoming=[
            incoming_case(
                case,
                source=_source(dataset, source_path, root),
                files=case_files(case, entries),
                extra_tags=_path_tags(source_path, root),
            )
            for case, source_path in sourced_cases
        ],
        overlays=[incoming_overlay(overlay, file) for overlay, file in overlays],
        full=full,
        actor_id=actor_id,
        source=source,
        detail=detail,
        readme=readme,
        under=under,
    )
    return ImportReport(
        created=len(result.created),
        patched=len(result.patched),
        deleted=len(result.removed),
        removed=result.removed,
        missing=result.missing,
        removed_from=result.removed_from,
        promoted_to=result.promoted_to,
        not_promoted=result.not_promoted,
        readme_changed=result.readme_changed,
        overlays_applied=result.overlays,
        findings=findings,
        review=ReviewReport(now_unreviewed=result.now_unreviewed, carried=result.carried),
    )


async def import_dataset(
    catalog: CaseCatalog,
    *,
    workspace: WorkspaceRef,
    dataset: str,
    files: list[Path],
    full: bool,
    known_custom_evaluators: set[str],
    actor_id: int,
    detail: dict,
    root: Path | None = None,
    under: tuple[str, ...] | None = None,
) -> ImportReport:
    sourced_cases, overlays, findings = load_files(files, root)
    entries, registry_findings = load_registries([p for p in files if p.name == REGISTRY_FILENAME])
    sourced: list[tuple[Case, Path | None]] = list(sourced_cases)
    readme, readme_findings = read_dataset_readme(files, root)
    return await import_cases(
        catalog,
        workspace=workspace,
        dataset=dataset,
        kind=DatasetKind.SUITE,
        sourced_cases=sourced,
        overlays=overlays,
        findings=findings + registry_findings + (readme_findings if full else []),
        full=full,
        known_custom_evaluators=known_custom_evaluators,
        actor_id=actor_id,
        source=SyncSource.GIT,
        detail=detail,
        entries=entries,
        root=root,
        readme=readme if full else None,
        under=under,
    )
