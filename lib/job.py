"""A job and its build, as the agent's variables name them. Read once, when a hook starts."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass

from .forms import branch_ref, tag_ref


@dataclass(frozen=True)
class Build:
    id: str
    number: int
    url: str


@dataclass(frozen=True)
class Job:
    """The agent names the branch or tag in BUILDKITE_BRANCH and the step in BUILDKITE_STEP_KEY.

    A dependency build receives the root build ID and requested folders in SNAPSHOT_PLAN and
    SNAPSHOT_NEEDS. A person can set SNAPSHOT_REBUILD and SNAPSHOT_REFS on the root build.
    The plan step sets SNAPSHOT_BRANCH_BUILD to ``false`` for jobs that must leave latest
    files alone.
    """

    project: str
    repository: str
    branch: str
    tag: str | None
    build: Build
    command: str | None
    exit_status: int
    root_build: str | None = None
    needs: str | None = None
    rebuild: str | None = None
    refs: str | None = None
    writes_latest_files: bool = True
    step_key: str = ""


def job_of(env: Mapping[str, str]) -> Job:
    return Job(
        project=env["BUILDKITE_PIPELINE_SLUG"],
        repository=env.get("BUILDKITE_REPO", ""),
        branch=env.get("BUILDKITE_BRANCH", ""),
        tag=env.get("BUILDKITE_TAG") or None,
        build=Build(
            env["BUILDKITE_BUILD_ID"],
            int(env["BUILDKITE_BUILD_NUMBER"]),
            env["BUILDKITE_BUILD_URL"],
        ),
        command=env.get("BUILDKITE_COMMAND"),
        exit_status=int(env.get("BUILDKITE_COMMAND_EXIT_STATUS") or "0"),
        root_build=env.get("SNAPSHOT_PLAN"),
        needs=env.get("SNAPSHOT_NEEDS"),
        rebuild=env.get("SNAPSHOT_REBUILD"),
        refs=env.get("SNAPSHOT_REFS"),
        writes_latest_files=env.get("SNAPSHOT_BRANCH_BUILD") != "false",
        step_key=env.get("BUILDKITE_STEP_KEY", ""),
    )


def is_started_for_dependency(job: Job) -> bool:
    return job.root_build is not None


def job_ref(job: Job) -> str | None:
    """The full ref of the job's build, as a download entry writes ``git_ref``; None if unknown."""
    if job.tag:
        return job.tag if job.tag.startswith("refs/") else tag_ref(job.tag)
    if job.branch:
        return job.branch if job.branch.startswith("refs/") else branch_ref(job.branch)
    return None


def checkout_commit(cwd: str = ".") -> str:
    """``git rev-parse HEAD`` of a checkout: by default the job's."""
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
