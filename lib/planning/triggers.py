"""Start dependency builds or a wait-only helper and resume the stored plan when they end."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from ..errors import ArtifactsError
from ..forms import name_of
from ..job import Build, Job
from ..layout import Folder
from .plan import Plan, below, dependencies_first, dependencies_of, trigger_label
from .rewrite import plugin_key

# The runner recognizes wait triggers by key and advertises its last step's group on each
# ordinary build. Without both markers a helper might start another ordinary build.
WAIT_PREFIX = "snapshot-wait-"
WAIT_GROUP = "snapshot-wait-group"
TRIGGER_KEY_PREFIX = "snapshot-dep-"
SECOND_RUN_KEY = "snapshot-plan-step-again"
SECOND_RUN_LABEL = ":camera_with_flash: snapshot: plan again"
# As the plan step: before every other step, and never for long.
PRIORITY = 100
TIMEOUT_MINUTES = 15


def needs_value(needs: Iterable[Folder]) -> str:
    """``SNAPSHOT_NEEDS``: the folders a started build must make, as a JSON list of
    ``[<platform>, <step id>]``, sorted."""
    return json.dumps([[f.platform, f.step] for f in sorted(set(needs))])


def read_needs(value: str) -> frozenset[Folder]:
    return frozenset(Folder(platform, step) for platform, step in json.loads(value))


def trigger_key(project: str) -> str:
    return f"{TRIGGER_KEY_PREFIX}{project}"


def trigger_step(plan: Plan, project: str, needs: Iterable[Folder], after: list[str]) -> dict:
    """The step that starts the build of ``project`` as the plan says, hands it ``needs``, and
    waits for the trigger steps ``after``.
    ``soft_fail``: the manifests say whether the dependency is usable, not the build's colour."""
    n = plan.projects[project]
    return {
        "label": trigger_label(plan, project),
        "key": trigger_key(project),
        "trigger": project,
        "soft_fail": True,
        **({"depends_on": after} if after else {}),
        "build": {
            "branch": name_of(n.ref),
            "commit": n.commit,
            "message": f"snapshot dependency of {plan.root.project} build {plan.root.build_number}",
            "env": {
                "SNAPSHOT_PLAN": plan.id,
                "SNAPSHOT_NEEDS": needs_value(needs),
                # For a started build whose plugin is older and reads it here: it runs the
                # plugin its own templates name, which may not write it into its upload.
                "SNAPSHOT_BRANCH_BUILD": "true" if n.writes_latest_file else "false",
            },
        },
    }


def trigger_steps(plan: Plan, needs: Mapping[str, Iterable[Folder]]) -> list[dict]:
    """One trigger step per project of ``needs``, dependencies first, each waiting for the
    trigger steps of the projects below it."""
    deps = dependencies_of(plan)
    order = [p for p in dependencies_first(deps) if p in needs]
    return [
        trigger_step(plan, p, needs[p], [trigger_key(q) for q in order if q in below(deps, p)])
        for p in order
    ]


def continuation(command: str, plugin_commit: str, pipeline_path: str) -> dict:
    """Resume the stored plan with the same command, plugin and generated pipeline."""
    return {
        "label": SECOND_RUN_LABEL,
        "priority": PRIORITY,
        "timeout_in_minutes": TIMEOUT_MINUTES,
        # A manual retry could submit jobs after a successor took over.
        "retry": {"manual": False},
        "command": command,
        "plugins": [{plugin_key(plugin_commit): {"plan_again": pipeline_path}}],
    }


def second_run_pipeline(
    plan: Plan,
    needs: Mapping[str, Iterable[Folder]],
    command: str,
    plugin_commit: str,
    pipeline_path: str,
) -> dict[str, Any]:
    triggers = trigger_steps(plan, needs)
    second_run = {
        **continuation(command, plugin_commit, pipeline_path),
        "key": SECOND_RUN_KEY,
        "depends_on": [{"step": t["key"], "allow_failure": True} for t in triggers],
    }
    return {"steps": [*triggers, second_run]}


def wait_pipeline(
    job: Job, producer: Build, waiter_commit: str, plugin_commit: str, path: str
) -> dict:
    """Start a helper and resume planning when it ends. Refuse a second wait for the same build."""
    resume_key = f"{WAIT_PREFIX}{producer.id}"
    # A failed or early helper must not start an endless series of helpers.
    if job.step_key == resume_key:
        raise ArtifactsError(
            f"{job.project} build {producer.number} is still producing the snapshot"
        )
    # A new build gets a fresh queue time. Another job here could precede the producer.
    # The waiter's commit supplies qdb-cicd-tools. Its qdb_pipeline.run must check the
    # trigger and SNAPSHOT_WAIT_FOR before generating the pipeline and queue just one
    # no-op in the group of the producer's last step.
    trigger = {
        "key": f"{WAIT_PREFIX}for-{producer.id}",
        "label": f"Wait for {job.project} build {producer.number}",
        "trigger": job.project,
        "soft_fail": True,
        "build": {
            "branch": job.branch,
            "commit": waiter_commit,
            "env": {"SNAPSHOT_WAIT_FOR": producer.id},
        },
    }
    # Even a failed helper wakes the planner. Only the claim can authorize production.
    resume = {
        **continuation(job.command, plugin_commit, path),
        "key": resume_key,
        "depends_on": [{"step": trigger["key"], "allow_failure": True}],
    }
    return {"steps": [trigger, resume]}
