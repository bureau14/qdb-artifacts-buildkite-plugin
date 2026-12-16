"""Decide whether to reuse a snapshot, wait for another build or submit jobs.

1. Check the generated pipeline and the requested folders. Only a root's initial run makes
   a plan. Dependencies and continuations read that plan from the root build.
2. Publish eligible latest files and reuse a complete request. A shared hard failure can
   stop the build only for folders it still needs.
3. Check the dependencies of the remaining steps. Only the first run can start missing
   builds, and a failure in this plan takes precedence over another trigger.
4. Claim the project's full key before submitting a pipeline with promotions. A contender
   starts a helper and resumes at the first decision when the helper ends.
5. Check promotions, failures and inputs again after winning. Submit only remaining work.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import NoReturn

import yaml

from ..errors import ArtifactsError
from ..job import Job, is_started_for_dependency
from ..layout import Folder
from ..promote import write_latest_file
from .annotation import (
    PLAN_STEP_ERROR,
    failure_annotation,
    left_no_record,
    refused_line,
    reused_annotation,
    shown_folders,
    which_build,
)
from .buildkite import https_repository
from .edge import (
    BUILT,
    FAILED,
    OUTCOME,
    PROMOTES,
    REUSED,
    Edge,
    claim_or_wait,
    made_only,
    manifests_at,
    promotes_value,
    records_of_plan,
    root_build_began,
    stored_plan,
    stored_records,
)
from .failing import Refusal, run_step
from .own_build import OwnBuild, own_build, refreshed_build
from .pipeline import DocumentError, dependencies, promotions, taken_folders
from .plan import Plan
from .records import (
    NOT_DECLARED,
    Cause,
    Record,
    failure_in_plan,
    record,
    shared_failure,
    shared_record,
)
from .rewrite import Rewrite, planned, replaced
from .templates import declared_path
from .triggers import WAIT_GROUP, second_run_pipeline, wait_pipeline

# One annotation per context: a retried step replaces its own.
STEP_CONTEXT = "snapshot"
# The variable of an uploaded pipeline that tells its jobs whether they write latest files.
BRANCH_BUILD = "SNAPSHOT_BRANCH_BUILD"


# ---------------------------------------------------------------------------
# What is made at the build's own key
# ---------------------------------------------------------------------------


def point_latest_files(job: Job, edge: Edge, own: OwnBuild) -> None:
    """Point the latest file of every folder made at the build's key at it, when git names
    the build's commit as its ref's: so a branch cut at built commits gets its latest files at
    the first build on it, and an older build that runs again does not move them back. A build
    started for a dependency asks git now, not the plan: its ref may have moved since the
    plan was made."""
    planned_own = own.plan.projects[job.project]
    if not own.made or not planned_own.writes_latest_file:
        return
    key, ref = own.origin.key, planned_own.ref
    named = own.named
    if named is None:
        named = edge.git.commits_of(https_repository(job.repository), [ref])
    newest = named.get(ref)
    if newest != edge.checkout.head_commit():
        edge.log(
            f"git names {newest or 'no commit'} for {job.branch}, not this build's commit: no "
            f"latest file moves to {key}"
        )
        return
    for f in sorted(own.made):
        write_latest_file(edge.store, job.project, job.branch, f, key)
    edge.log(f"the latest files of {job.branch} name {key} for {shown_folders(sorted(own.made))}")


def reuse(job: Job, edge: Edge, own: OwnBuild) -> None:
    """Nothing is built: the page names the build that made each folder asked for."""
    builds = {f: own.made[f].promoted.build for f in own.needs}
    edge.agent.meta_data_set(OUTCOME, REUSED)
    edge.agent.annotate(reused_annotation(job.project, builds), "success", STEP_CONTEXT)
    edge.log(f"{job.project} is reused: every step asked for is made")


def check_shared(job: Job, edge: Edge, own: OwnBuild, wanted: frozenset[Folder]) -> None:
    """Another build of the key hard failed on every wanted folder since the root build
    began: fail, compiling nothing. The own record copies its entries and names that build."""
    origin = own.origin
    records = stored_records(edge, origin.project, origin.key) if wanted else []
    if not records:
        return
    source = shared_failure(records, job.build.id, root_build_began(job, edge), wanted)
    if source is None:
        return
    copied = shared_record(origin, source, wanted, edge.clock())
    message = (
        f"build {source.build.number} of the same snapshot failed on "
        f"{shown_folders(sorted(wanted))} after the root build of this plan started: "
        f"{source.build.url}"
    )
    raise Refusal(message, failure_annotation(own.plan, copied, {}), copied)


# ---------------------------------------------------------------------------
# The dependencies
# ---------------------------------------------------------------------------


def lacking(edge: Edge, p: Plan, needs: Mapping[str, frozenset[Folder]]) -> list[Cause]:
    """Each dependency of ``needs`` with the folders that are not made at its planned key."""
    found = []
    for project, folders in sorted(needs.items()):
        key = p.projects[project].key
        manifests = manifests_at(edge, project, key, folders)
        missing = tuple(f for f in manifests if f not in made_only(manifests))
        if missing:
            found.append(Cause(project, key, missing))
    return found


def with_asking_entry(job: Job, own: OwnBuild, c: Cause, records: Mapping[str, Record]) -> Cause:
    """``c``, when the build of its dependency under this plan refused folders this build
    asked for, with the template of the entry that asked and the steps that entry names: the
    entry a person changes. A refusal of what another dependent asked for leaves ``c`` as it
    is."""
    r = records.get(c.key)
    refused = frozenset(x.folder for x in r.refused) if r and r.reason == NOT_DECLARED else ()
    wanted = frozenset(c.missing) & frozenset(refused)
    if not wanted:
        return c
    step_ids = own.plan.projects[c.project].steps
    entry = next(
        e
        for _, project, e in dependencies(own.generated.steps, job.project, latest=False)
        if project == c.project and taken_folders(e, step_ids) & wanted
    )
    template = declared_path(own.generated.declaration, c.project, latest=False)
    return replace(c, template=template, takes=entry.step or None)


def cause_message(p: Plan, c: Cause, records: Mapping[str, Record]) -> str:
    """One log line of a build that a dependency left without folders."""
    if c.template is not None:
        return refused_line(p, c, records[c.key])
    lacks = f"{which_build(p, c)} has no {shown_folders(c.missing)}"
    if c.key in records:
        return f"{lacks}: its build {records[c.key].build.number} failed under this plan"
    return f"{lacks}: {left_no_record(p, c)}"


def fail_with_causes(job: Job, edge: Edge, own: OwnBuild, causes: list[Cause]) -> NoReturn:
    """Fail a build that its dependencies left without folders, each named as a cause."""
    records = records_of_plan(edge, own.plan, causes)
    named = tuple(with_asking_entry(job, own, c, records) for c in causes)
    message = "\n".join(cause_message(own.plan, c, records) for c in named)
    written = record(own.origin, edge.clock(), caused_by=named)
    raise Refusal(message, failure_annotation(own.plan, written, records), written)


def start_builds(
    job: Job, edge: Edge, p: Plan, wanted: Mapping[str, frozenset[Folder]], path: str
) -> None:
    """Upload a trigger step per dependency of ``wanted``, each handing down every folder
    this pipeline takes of it, and the step of the second run."""
    document = second_run_pipeline(p, wanted, job.command, edge.plugin_commit(), path)
    # JSON quotes every string: the agent reads YAML 1.2, which reads as numbers some strings
    # YAML writes plain, such as a commit of digits and one "e", or a branch named 1e3.
    edge.agent.pipeline_upload(json.dumps(document, sort_keys=True))
    edge.log(f"started {', '.join(sorted(wanted))}; the second run goes on when they end")


# ---------------------------------------------------------------------------
# The upload
# ---------------------------------------------------------------------------


def upload_pipeline(job: Job, edge: Edge, own: OwnBuild) -> None:
    """Upload the generated pipeline with every key written into it, and with whether its
    jobs write their branch's latest files, as the plan says. The meta-data the last step
    reads is set before the upload, so no uploaded step runs in a build without it."""
    p, steps = own.plan, own.generated.steps
    planned_own = p.projects[job.project]
    dependencies_of_own = {d: p.projects[d] for d in planned_own.deps}
    latest = {r.download: r.keys for r in planned_own.latest}
    rewrite = Rewrite(
        job.project, own.origin.key, edge.plugin_commit(), dependencies_of_own, latest, own.made
    )
    gone = replaced(steps, own.made)
    built = {f: s for f, s in promotions(steps).items() if s.position not in gone}
    keyless = sorted(f for f, s in built.items() if s.key is None)
    if keyless:
        raise DocumentError(f"the step that promotes {keyless[0]} has no key")
    doc = planned(own.generated.doc, steps, rewrite)
    env = {**doc.get("env", {}), BRANCH_BUILD: str(planned_own.writes_latest_file).lower()}
    document = yaml.safe_dump({**doc, "env": env})
    edge.agent.meta_data_set(PROMOTES, promotes_value({f: s.key for f, s in built.items()}))
    edge.agent.meta_data_set(OUTCOME, BUILT)
    edge.agent.pipeline_upload(document)
    edge.log(
        f"{job.project} builds: uploaded the pipeline with the keys of {len(planned_own.deps)} "
        f"planned projects and {len(planned_own.latest)} latest successful downloads"
    )


# ---------------------------------------------------------------------------
# The initial run and its continuations
# ---------------------------------------------------------------------------


def unpublished_folders(own: OwnBuild, published: frozenset[Folder]) -> OwnBuild:
    return replace(own, made={f: m for f, m in own.made.items() if f not in published})


def remaining_request(own: OwnBuild) -> frozenset[Folder] | None:
    """Return missing requested folders, or None if the build can reuse its results."""
    wanted = own.needs.difference(own.made)
    # An upload-only pipeline has an empty request but still needs to run.
    return None if own.promotes and not wanted else wanted


def publish_and_reuse(
    job: Job, edge: Edge, own: OwnBuild, *, published: frozenset[Folder] = frozenset()
) -> bool:
    """Publish eligible folders and report reuse. Fail on a shared hard failure."""
    # Promotions take precedence over failure records for the same folders.
    #
    # 1. Point eligible latest files even when this build will run no jobs.
    # 2. Finish a fulfilled request even if the pipeline could produce more folders.
    # 3. Check failures only for the remaining request.

    # 1. point eligible latest files
    point_latest_files(job, edge, unpublished_folders(own, published))

    # 2. finish a fulfilled request
    wanted = remaining_request(own)
    if wanted is None:
        reuse(job, edge, own)
        return True

    # 3. check failures
    check_shared(job, edge, own, wanted)
    return False


def dispatch(job: Job, edge: Edge, own: OwnBuild, path: str) -> None:
    """Submit a ready pipeline once or arrange a check after the producer's last step."""
    # A build competes for its key only once its inputs are ready.
    #
    # 1. Leave pipelines without promotions outside the competition.
    # 2. Let another producer finish without holding this agent.
    # 3. Check results again under the claim. A predecessor could have finished since our read.
    # 4. Submit the remaining work with its fixed downloads.

    # 1. leave pipelines without promotions outside
    if not own.promotes:
        return upload_pipeline(job, edge, own)

    # 2. let another producer finish
    producer = claim_or_wait(edge, own.origin)
    if producer is not None:
        # Only runners that handle wait-only triggers may advertise a last step group.
        # Check the waiter too: its checkout supplies the runner that starts the helper.
        for build in (job.build, producer):
            group = edge.agent.meta_data_get(WAIT_GROUP, build.id, default="")
            if group != f"snapshot/finish/{build.id}":
                raise ArtifactsError(
                    f"cannot wait for {job.project} build {producer.number}: "
                    f"build {build.number} lacks a matching {WAIT_GROUP}"
                )
        document = wait_pipeline(
            job, producer, edge.checkout.head_commit(), edge.plugin_commit(), path
        )
        edge.log(f"waiting for {job.project} build {producer.number} at {own.origin.key}")
        edge.agent.pipeline_upload(json.dumps(document, sort_keys=True))
        return

    # 3. check results again
    found = manifests_at(edge, job.project, own.origin.key, own.promotes)
    # A newly discovered promotion needs a current branch tip before publication.
    fresh = refreshed_build(
        found, own.generated, own.plan, own.origin, own.promotes, own.needs, named=None
    )
    # Avoid writing the same latest file twice while keeping all promotions for the rewrite.
    if publish_and_reuse(job, edge, fresh, published=frozenset(own.made)):
        return
    if causes := lacking(edge, fresh.plan, fresh.takes):
        fail_with_causes(job, edge, fresh, causes)

    # 4. submit the remaining work
    upload_pipeline(job, edge, fresh)


def prepare_build(
    job: Job, edge: Edge, path: str, stored: Plan | None
) -> tuple[OwnBuild, list[Cause]] | None:
    """Reuse a complete request or return the build and its missing dependencies."""
    own = own_build(job, edge, path, stored)
    # Reuse can make all the dependencies unnecessary.
    if publish_and_reuse(job, edge, own):
        return None
    return own, lacking(edge, own.plan, own.takes)


def first_run(job: Job, edge: Edge, path: str) -> None:
    """Start missing dependencies or submit a ready build for its key."""
    # Only the first run can trigger dependencies.
    #
    # 1. Prepare the request with a stored plan only for a dependency build.
    # 2. Report failures in this plan before triggering any missing dependencies.
    # 3. Compete for the key once all inputs are ready.

    # 1. prepare the request
    stored = stored_plan(job, edge) if is_started_for_dependency(job) else None
    ready = prepare_build(job, edge, path, stored)
    if ready is None:
        return
    own, causes = ready

    # 2. report failures in this plan
    failed = [
        c for c in causes if failure_in_plan(stored_records(edge, c.project, c.key), own.plan.id)
    ]
    if failed:
        fail_with_causes(job, edge, own, failed)
    if causes:
        start_builds(job, edge, own.plan, {c.project: own.takes[c.project] for c in causes}, path)
        return

    # 3. compete for the key
    dispatch(job, edge, own, path)


def second_run(job: Job, edge: Edge, path: str) -> None:
    """Resume the stored plan and fail if any required dependency is still missing."""
    # Even a root must keep its pinned refs and latest downloads across a wait.
    ready = prepare_build(job, edge, path, stored_plan(job, edge))
    if ready is None:
        return
    own, causes = ready
    # Dependencies already had their chance to build before we could wait for a producer.
    if causes:
        fail_with_causes(job, edge, own, causes)
    dispatch(job, edge, own, path)


def run(job: Job, edge: Edge, decisions: Callable[[Job, Edge, str], None], path: str) -> int:
    try:
        return run_step(
            job, edge, lambda j, e: decisions(j, e, path), STEP_CONTEXT, PLAN_STEP_ERROR
        )
    except ArtifactsError:
        edge.agent.meta_data_set(OUTCOME, FAILED)
        raise


def plan_step(job: Job, edge: Edge, path: str) -> int:
    """The plan step of a build whose command put the generated pipeline at ``path``."""
    return run(job, edge, first_run, path)


def plan_step_again(job: Job, edge: Edge, path: str) -> int:
    """The plan step's second run, after the builds it started ended."""
    return run(job, edge, second_run, path)
