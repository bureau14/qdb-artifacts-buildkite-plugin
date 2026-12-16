"""Connect the planning steps to the store, git, the agent and the Buildkite API.

The root build stores ``snapshot-plan``. Before uploading jobs, the plan step lists the
steps that promote folders in ``snapshot-promotes`` and sets ``snapshot-outcome`` to
``built``. That tells the last step to check the listed promotions.
The runner supplies the arrival time in ``snapshot-arrived`` and advertises the last step's
queue in ``snapshot-wait-group``. The store keeps the producer claim across builds.
"""

from __future__ import annotations

import functools
import json
import os
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from dacite import DaciteError

from .. import layout
from ..codec import decoded, encoded
from ..config import WRITE, env_or_ssm
from ..errors import ArtifactsError
from ..job import Build, Job, checkout_commit
from ..key import create_key_json
from ..layout import Folder
from ..log import log
from ..manifest import Manifest, is_made, read_manifest_at
from ..objects import open_destination
from .agent import RealAgent
from .buildkite import PipelineFacts, fetch_finished, fetch_pipeline
from .git import RealGit
from .plan import Plan, Planned, decode_plan, key_json_of, planned_project, tree_of
from .records import Cause, Origin, Record, failure_in_plan
from .states import Held

OUTCOME = "snapshot-outcome"
REUSED, BUILT, FAILED = "reused", "built", "failed"
PROMOTES = "snapshot-promotes"
PLAN = "snapshot-plan"
ARRIVED = "snapshot-arrived"


TOKEN_VARIABLE = "ARTIFACTS_BUILDKITE_TOKEN"
TOKEN_SSM_PARAM = "/services/buildkite/credentials/artifacts/buildkite-api-token"

# The plugin's own checkout: lib/planning/edge.py is two levels below it.
PLUGIN_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Edge:
    """Give each step access to its checkout, other repositories, the store and Buildkite.
    The agent acts on builds. The API supplies pipeline settings and producer status.
    ``plugin_commit`` identifies the plugin this step runs. The clock gives epoch seconds.
    """

    store: Any
    agent: Any
    checkout: Any
    git: Any
    pipelines: Callable[[str], PipelineFacts]
    producer_finished: Callable[[str, Build], bool]
    plugin_commit: Callable[[], str]
    clock: Callable[[], float]
    log: Callable[[str], None]


def buildkite_access(
    ssm: Any,
) -> tuple[Callable[[str], PipelineFacts], Callable[[str, Build], bool]]:
    """Return two API readers that share a single credential lookup per step."""

    # A dependency build can need producer status without ever asking about a pipeline.
    @functools.cache
    def credentials() -> tuple[str, str]:
        # A parameter written from a file ends with a newline.
        token = (env_or_ssm(ssm, TOKEN_VARIABLE, TOKEN_SSM_PARAM) or "").strip()
        if not token:
            raise ArtifactsError(
                f"no Buildkite API token: set {TOKEN_VARIABLE} or the SSM parameter {TOKEN_SSM_PARAM}"
            )
        return os.environ["BUILDKITE_ORGANIZATION_SLUG"], token

    # Steps that make no API request need no token.
    return (
        lambda slug: fetch_pipeline(slug, *credentials()),
        lambda project, build: fetch_finished(project, build, *credentials()),
    )


def real_edge() -> Edge:
    """The edge of a step on an agent."""
    at = open_destination(WRITE)
    git = RealGit(log=log)
    pipelines, producer_finished = buildkite_access(at.ssm)
    return Edge(
        store=at.store,
        agent=RealAgent(),
        checkout=git,
        git=git,
        pipelines=pipelines,
        producer_finished=producer_finished,
        plugin_commit=lambda: checkout_commit(str(PLUGIN_ROOT)),
        clock=time.time,
        log=log,
    )


# ---------------------------------------------------------------------------
# The producer of a snapshot
# ---------------------------------------------------------------------------


def read_producer(edge: Edge, origin: Origin) -> tuple[bytes, str] | None:
    where = layout.producer(edge.store.prefix, origin.project, origin.key)
    return edge.store.get_version(where)


def write_producer(edge: Edge, origin: Origin, *, etag: str | None) -> bool:
    where = layout.producer(edge.store.prefix, origin.project, origin.key)
    return edge.store.put_if_version(where, encoded(origin.build), "application/json", etag=etag)


def competing_build(observed: tuple[bytes, str] | None, own_id: str) -> Build:
    """Read a competitor's identity. Reject missing, malformed and repeated claims."""
    # After a lost write the store must identify the winner before we can wait for it.
    if observed is None:
        raise ArtifactsError("snapshot producer disappeared after a conflicting write")
    try:
        producer = decoded(Build, observed[0])
        canonical = str(UUID(producer.id))
    except (DaciteError, ValueError, TypeError, AttributeError, RecursionError):
        raise ArtifactsError("invalid snapshot producer record") from None
    # The ID becomes part of a concurrency group. The number addresses the build in the API.
    if canonical != producer.id or type(producer.number) is not int or producer.number <= 0:
        raise ArtifactsError("invalid snapshot producer identity")
    # Finding our own write after a lost response cannot prove we have yet to submit jobs.
    if producer.id == own_id:
        raise ArtifactsError(f"build {producer.number} already claimed this snapshot")
    return producer


def producer_to_wait_for(producer: Build, *, finished: bool) -> Build | None:
    return None if finished else producer


def claim_or_wait(edge: Edge, origin: Origin) -> Build | None:
    """Return None only after winning production, or the build to wait for. Fail on uncertainty."""
    # Each new build has a distinct ID, so successive claims for a key have different bodies.
    #
    # 1. Pair the producer's identity with the ETag of the same read.
    # 2. Leave a live producer in place regardless of how long it has run.
    # 3. Compete for that version alone so that two successors cannot both win.

    # 1. pair the producer's identity with the ETag
    observed = read_producer(edge, origin)

    # 2. leave a live producer in place
    if observed is not None:
        producer = competing_build(observed, origin.build.id)
        # A confirmed pass, failure or cancellation permits a claim. Promotions and
        # shared failures still decide whether the winner has any work to submit.
        finished = edge.producer_finished(origin.project, producer)
        if waiting := producer_to_wait_for(producer, finished=finished):
            return waiting

    # 3. compete for that version
    if write_producer(edge, origin, etag=observed[1] if observed else None):
        return None
    # Even if the winner has finished, dispatch queues its helper rather than looping
    # on this agent. When the helper ends, plan_again rechecks results at the pinned keys.
    return competing_build(read_producer(edge, origin), origin.build.id)


# ---------------------------------------------------------------------------
# Manifests and failure records
# ---------------------------------------------------------------------------


def manifests_at(
    edge: Edge, project: str, key: str, folders: Iterable[Folder]
) -> dict[Folder, Manifest | None]:
    """The manifest of each folder of ``project`` at ``key``; None where no upload wrote one."""
    return {
        f: read_manifest_at(edge.store, layout.step_folder(edge.store.prefix, project, key, f))
        for f in sorted(folders)
    }


def made_only(found: Mapping[Any, Manifest | None]) -> dict[Any, Manifest]:
    """The manifests of ``found`` that say promoted."""
    return {k: m for k, m in found.items() if is_made(m)}


def stored_records(edge: Edge, project: str, key: str) -> list[Record]:
    listed = edge.store.list(layout.failure_records(edge.store.prefix, project, key))
    found = (edge.store.get_version(item.key) for item in listed)
    return [decoded(Record, version[0]) for version in found if version is not None]


def folders_at(edge: Edge, project: str, key: str) -> list[Folder]:
    """Every folder of ``project`` that holds an object at ``key``."""
    at = layout.at_key(edge.store.prefix, project, key)
    platforms = [p for p in edge.store.below(at) if p != layout.FAILURES]
    return [Folder(p, s) for p in platforms for s in edge.store.below(f"{at}{p}/")]


def held_at(edge: Edge, project: str, n: Planned, asked: Iterable[Folder]) -> Held:
    """What the store holds of ``project`` at its planned key, of the folders ``asked`` of it
    and of those found there."""
    manifests = manifests_at(edge, project, n.key, {*asked, *folders_at(edge, project, n.key)})
    keys = edge.store.below(layout.keys_of_commit(edge.store.prefix, project, n.commit))
    records = tuple(stored_records(edge, project, n.key))
    return Held(manifests, records, built_before=any(k != n.key for k in keys))


def held_of_tree(
    edge: Edge, p: Plan, project: str, asked: Mapping[str, Iterable[Folder]]
) -> dict[str, Held]:
    """``held_at`` of every project of the tree of ``project``, all read at once: each takes
    a request per platform and per folder."""
    projects = tree_of(p, project)
    with ThreadPoolExecutor() as pool:
        held = pool.map(lambda q: held_at(edge, q, p.projects[q], asked.get(q, ())), projects)
        return dict(zip(projects, held))


def create_record(edge: Edge, r: Record) -> None:
    """Write ``r`` once: a record already at its place is left as it is."""
    where = layout.failure_record(edge.store.prefix, r.project, r.key, r.build.id)
    created = edge.store.put_if_version(where, encoded(r), "application/json", etag=None)
    shown = f"s3://{edge.store.bucket}/{where}"
    edge.log(f"wrote the failure record {shown}" if created else f"{shown} exists; left as it is")


def records_of_plan(edge: Edge, plan: Plan, causes: Iterable[Cause]) -> dict[str, Record]:
    """By key, the record of this plan of every key the causes name, and of the keys those
    records name."""
    found: dict[str, Record] = {}
    asked: set[str] = set()
    pending = list(causes)
    while pending:
        c = pending.pop()
        if c.key in asked:
            continue
        asked.add(c.key)
        r = failure_in_plan(stored_records(edge, c.project, c.key), plan.id)
        if r is not None:
            found[c.key] = r
            pending.extend(r.caused_by)
    return found


# ---------------------------------------------------------------------------
# The plan of a build, and its own place in it
# ---------------------------------------------------------------------------


def stored_plan(job: Job, edge: Edge) -> Plan:
    """The plan from the meta-data of the root build: this build, or the one that started it."""
    return decode_plan(edge.agent.meta_data_get(PLAN, job.root_build))


def root_build_began(job: Job, edge: Edge) -> int:
    """When the root build began, in epoch seconds."""
    return int(edge.agent.meta_data_get(ARRIVED, job.root_build))


def own_planned(job: Job, edge: Edge, p: Plan) -> Planned:
    """This build's project in the plan, which must plan it at the commit it checked out."""
    return planned_project(p, job.project, edge.checkout.head_commit())


def create_own_key_json(job: Job, edge: Edge, p: Plan) -> Origin:
    """Create ``key.json`` of the key the plan fixed for this build unless it is there; the
    origin of the records this build writes at that key."""
    key = own_planned(job, edge, p).key
    if create_key_json(edge.store, key, key_json_of(p, job.project)):
        where = layout.key_json(edge.store.prefix, job.project, key)
        edge.log(f"wrote s3://{edge.store.bucket}/{where}")
    return Origin(job.project, key, p.id, job.build)


# ---------------------------------------------------------------------------
# The steps that promote, as the last step reads them
# ---------------------------------------------------------------------------


def promotes_value(promotes: Mapping[Folder, str]) -> str:
    return json.dumps([[f.platform, f.step, key] for f, key in sorted(promotes.items())])


def read_promotes(value: str) -> dict[Folder, str]:
    return {Folder(platform, step): key for platform, step, key in json.loads(value)}
