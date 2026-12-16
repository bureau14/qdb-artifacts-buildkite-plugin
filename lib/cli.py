"""What each hook phase does, decided from the step's options:

    pre-command   fail a step that uploads or promotes without a step id, or whose upload block
                  names no files, before its command; download the step's download entries
    post-command  the plan step, its continuations and the last step run the planning code
                  instead of uploading files. Other steps upload and then promote after a
                  successful command and a nonempty upload

An ArtifactsError ends the phase with "[artifacts] ERROR: <message>" and exit status 1.
"""

from __future__ import annotations

import os
import sys

import dacite

from .download import download
from .errors import ArtifactsError
from .job import Job, job_of
from .options import Options, job_options, step_id_problems, upload_problems
from .promote import promote
from .upload import upload


def section(title: str) -> None:
    """Open a collapsible section of the job log. Flushed at once, because the agent shows it
    among the progress lines that go to stderr."""
    print(f"~~~ {title}", flush=True)


def check_upload_names_files(o: Options) -> None:
    for problem in upload_problems(o):
        raise ArtifactsError(f"This step's upload block {problem}")


def pre_command(job: Job, o: Options) -> int:
    for problem in step_id_problems(o):
        raise ArtifactsError(f"This step {problem}")
    check_upload_names_files(o)
    if o.download and o.download.projects:
        section(":arrow_down: Downloading artifacts")
        download(job, o)
    return 0


def run_plan_side(job: Job, o: Options) -> int:
    """Run the plan step, a continuation or the last step."""
    # Only these jobs install PyYAML, so other jobs must not import the planner.
    from .planning.edge import real_edge
    from .planning.last_step import last_step
    from .planning.plan_step import plan_step, plan_step_again

    if o.last_step:
        section(":camera_with_flash: Snapshot: record failures")
        return last_step(job, real_edge())
    if o.plan:
        section(":camera_with_flash: Snapshot: the plan step")
        return plan_step(job, real_edge(), o.plan)
    section(":camera_with_flash: Snapshot: resume the plan after dependencies or a producer wait")
    return plan_step_again(job, real_edge(), o.plan_again)


def post_command(job: Job, o: Options) -> int:
    """An upload runs also after a failed command: the files of a failed build are evidence.
    Promoting says "this build is good to use", so it needs a passed command and an upload
    that was not empty."""
    if o.plan or o.plan_again or o.last_step:
        return run_plan_side(job, o)
    check_upload_names_files(o)
    if o.upload:
        section(":arrow_up: Uploading artifacts")
        if not upload(job, o):
            section("Skipping artifact promotion (empty upload)")
            return 0
    if not o.promote:
        return 0
    if job.exit_status != 0:
        section(f":warning: Skipping artifact promotion (command exited {job.exit_status})")
        return 0
    section(":pushpin: Promoting artifacts")
    promote(job, o)
    return 0


PHASES = {"pre-command": pre_command, "post-command": post_command}


def main() -> int:
    argv = sys.argv[1:]
    try:
        if len(argv) != 1 or argv[0] not in PHASES:
            raise ArtifactsError(f"expected one of {sorted(PHASES)}, got {argv}")
        return PHASES[argv[0]](job_of(os.environ), job_options(os.environ))
    except dacite.DaciteError as error:
        print(f"[artifacts] ERROR: the plugin's options: {error}", file=sys.stderr)
        return 1
    except ArtifactsError as error:
        print(f"[artifacts] ERROR: {error}", file=sys.stderr)
        return 1
