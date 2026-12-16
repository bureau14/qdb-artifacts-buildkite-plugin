"""Read pipeline settings (``read_pipelines``) and producer status (``read_builds``).

Both readers send the bearer token only to Buildkite's API host. They refuse redirects
and retry network errors, rate limits and server errors. An unreadable build cannot give
another build permission to produce its snapshot.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from datetime import datetime

import urllib3

from ..errors import ArtifactsError
from ..job import Build
from ..retry import with_retry

API = "https://api.buildkite.com"
ATTEMPTS = 5
TIMEOUT = 30.0

# How the configuration of a generated pipeline runs a generator: the pipeline.py of the
# commit's own, and the one of the runner's library for a commit that has a pipeline.yml in
# its place. The first step of such a pipeline holds both commands, or the first alone.
OWN_GENERATOR = ".buildkite/pipeline.py | buildkite-agent pipeline upload"
LIBRARY_GENERATOR = ".buildkite/tools/pipeline.py | buildkite-agent pipeline upload"

HTTP = urllib3.PoolManager()


class PipelineNotFound(ArtifactsError):
    """The API answered 404: no pipeline of that slug that the token can see."""


@dataclass(frozen=True)
class PipelineFacts:
    """``runs_pipeline_py``: the configuration runs the ``pipeline.py`` of a commit that has
    one. ``runs_pipeline_yml``: it runs the library's generator on the ``pipeline.yml`` of a
    commit that has no ``pipeline.py``."""

    repository: str
    runs_pipeline_py: bool
    runs_pipeline_yml: bool


def https_repository(repository: str) -> str:
    """``repository`` as an https URL without a user part, which may hold a secret. The ssh
    form ``[user@]host:path`` becomes ``https://host/path``."""
    if "://" not in repository:
        host, _, path = repository.partition(":")
        return f"https://{host.rpartition('@')[2]}/{path}"
    url = urllib.parse.urlsplit(repository)
    return urllib.parse.urlunsplit(url._replace(netloc=url.netloc.rpartition("@")[2]))


def http_get(url: str, token: str) -> tuple[int, bytes]:
    """The status and body of one GET of ``url``, whatever the status."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        r = HTTP.request(
            "GET", url, headers=headers, redirect=False, retries=False, timeout=TIMEOUT
        )
    except ValueError:
        # The HTTP client refuses such a header with a message that holds its value.
        raise ArtifactsError("the token cannot be sent in an HTTP header") from None
    return r.status, r.data


def answer_of(url: str, token: str) -> tuple[int, bytes]:
    """``http_get``; 429 and 5xx raise, so that ``with_retry`` asks again."""
    status, body = http_get(url, token)
    if status == 429 or status >= 500:
        raise RuntimeError(f"Buildkite answered {status}")
    return status, body


def fetch_answer(parts: tuple[str, ...], token: str, description: str) -> tuple[int, bytes]:
    """Read a Buildkite resource and retry transient failures. Return its status and body."""
    # The stored build URL is for display. Only the fixed API host may receive the token.
    path = "/".join(urllib.parse.quote(part, safe="") for part in parts)
    url = f"{API}/v2/organizations/{path}"
    # Retry logs name the resource without including headers or response data.
    return with_retry(lambda: answer_of(url, token), description, ATTEMPTS)


def fetch_pipeline(slug: str, organisation: str, token: str) -> PipelineFacts:
    """Read the pipeline settings. Raise PipelineNotFound on 404 and ArtifactsError on
    other unsuccessful responses."""
    parts = (organisation, "pipelines", slug)
    status, body = fetch_answer(parts, token, f"pipeline {slug}")
    if status == 404:
        raise PipelineNotFound(
            f"project {slug}: Buildkite has no pipeline {slug} in organisation "
            f"{organisation} that the token can see (404)"
        )
    if status != 200:
        raise ArtifactsError(f"pipeline {slug}: Buildkite answered {status}")
    answer = json.loads(body)
    configuration = answer["configuration"] or ""
    return PipelineFacts(
        https_repository(answer["repository"]),
        OWN_GENERATOR in configuration,
        LIBRARY_GENERATOR in configuration,
    )


def producer_finished(answer: object, project: str, build: Build) -> bool:
    """Check whether the recorded producer has stopped. Raise ArtifactsError on uncertainty."""
    invalid = ArtifactsError(f"cannot verify the state of {project} build {build.number}")
    # A number addresses a build within a pipeline. Its UUID must match the claim too.
    if not (
        isinstance(answer, dict)
        and isinstance(answer.get("pipeline"), dict)
        and answer["pipeline"].get("slug") == project
        and answer.get("id") == build.id
        and type(answer.get("number")) is int
        and answer["number"] == build.number
        and isinstance(answer.get("blocked"), bool)
    ):
        raise invalid
    state = answer.get("state")
    if state in ("scheduled", "running", "creating", "canceling", "blocked"):
        return False
    if state not in ("passed", "failed", "canceled"):
        raise invalid
    # Buildkite can report a blocked build as passed while it still has work to run.
    if answer["blocked"]:
        return False
    # A terminal state alone cannot release the key before Buildkite records completion.
    try:
        finished = datetime.fromisoformat(answer.get("finished_at"))
    except (TypeError, ValueError):
        raise invalid from None
    if finished.tzinfo is None:
        raise invalid
    return True


def fetch_finished(project: str, build: Build, organisation: str, token: str) -> bool:
    """Read the producer's status. Fail if Buildkite cannot confirm its identity or state."""
    parts = (organisation, "pipelines", project, "builds", str(build.number))
    description = f"{project} build {build.number}"
    status, body = fetch_answer(parts, token, description)
    # Even a 404 can mean that the token cannot see this build.
    if status != 200:
        raise ArtifactsError(f"{description}: Buildkite answered {status}")
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        # The response can include secrets, even in a decoder's error message.
        raise ArtifactsError(f"{description}: invalid Buildkite response") from None
    return producer_finished(answer, project, build)
