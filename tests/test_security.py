"""Two properties that are no happy path and must hold all the same: a downloaded archive
writes nothing outside its output directory, and the Buildkite API token shows nowhere."""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

import pytest
import zstandard
from builds import GRAPHS
from fakes import url
from world import TOKEN

from lib import retry
from lib.extract import extract_local_archive
from lib.planning import buildkite
from lib.planning.edge import buildkite_pipelines

# ---------------------------------------------------------------------------
# Archive members that would leave the output directory
# ---------------------------------------------------------------------------

COMPRESSIONS = {".tar.gz": gzip.compress, ".tar.zst": zstandard.ZstdCompressor().compress}
TAR_ESCAPES = ("parent-path", "symbolic-link", "hard-link", "absolute-path")
# The ways a member of each archive format would leave the output directory: a member of a
# zip or a jar is a file, never a link.
ESCAPES = {
    **{suffix: TAR_ESCAPES for suffix in COMPRESSIONS},
    ".zip": ("parent-path", "absolute-path"),
    ".jar": ("parent-path", "absolute-path"),
}


def member(
    name: str, kind=tarfile.REGTYPE, target: str = ""
) -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    data = b"escaped" if kind == tarfile.REGTYPE else None
    info.size = len(data or b"")
    return info, data


def escaping(escape: str, outside: Path, prefix: str) -> list:
    """Members that would write into ``outside``, or next to the output directory."""
    if escape == "parent-path":
        return [member(prefix + "../escaped")]
    if escape == "symbolic-link":
        return [
            member(prefix + "link", tarfile.SYMTYPE, str(outside)),
            member(prefix + "link/escaped"),
        ]
    if escape == "hard-link":
        return [
            member(prefix + "hard", tarfile.LNKTYPE, str(outside / "secret")),
            member(prefix + "hard"),
        ]
    return [member(str(outside / "escaped"))]


def archived(members: list, suffix: str) -> bytes:
    raw = io.BytesIO()
    if suffix not in COMPRESSIONS:
        with zipfile.ZipFile(raw, "w") as archive:
            for info, data in members:
                archive.writestr(info.name, data or b"")
        return raw.getvalue()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data) if data is not None else None)
    return COMPRESSIONS[suffix](raw.getvalue())


def everything_but(root: Path, out: Path) -> dict:
    """What lies under ``root`` outside ``out``: each path with its bytes or link target."""

    def content(p: Path):
        return os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None

    return {
        p.relative_to(root).as_posix(): content(p)
        for p in root.rglob("*")
        if p != out and out not in p.parents
    }


@pytest.mark.parametrize(
    "suffix, escape", [(suffix, e) for suffix, found in sorted(ESCAPES.items()) for e in found]
)
@pytest.mark.parametrize("rule", ["whole archive", "prefix stripped"])
def test_no_archive_member_is_written_outside_the_output_directory(
    tmp_path, monkeypatch, suffix, escape, rule
):
    """Extracting a downloaded archive, tar, zip or jar, whose member would land outside the
    output directory, through a parent path, a link or an absolute path, creates and changes
    nothing outside it, with or without an entry rule that strips a prefix; and its transfer
    extracts it once, since another attempt would meet the same member."""
    monkeypatch.setattr(retry, "BACKOFF_BASE", 0)  # the pause before a retry, in seconds
    out, outside = tmp_path / "out", tmp_path / "outside"
    out.mkdir()
    outside.mkdir()
    (outside / "secret").write_bytes(b"secret")
    stripped = rule == "prefix stripped"
    prefix, rules = ("pkg/", [("pkg/*", "pkg/")]) if stripped else ("", [(None, None)])
    archive = tmp_path / f"w{suffix}"
    archive.write_bytes(archived(escaping(escape, outside, prefix), suffix))
    before = everything_but(tmp_path, out)
    attempts: list[str] = []

    def extracted() -> None:
        attempts.append(archive.name)
        extract_local_archive(str(archive), archive.name, out, rules)

    with contextlib.suppress(Exception):
        retry.with_retry(extracted, archive.name)

    assert everything_but(tmp_path, out) == before
    assert attempts == [archive.name]


# ---------------------------------------------------------------------------
# The Buildkite API token
# ---------------------------------------------------------------------------

# The first step of a generated pipeline, as Buildkite's configuration holds it: it runs the
# pipeline.py of a commit that has one, and the library's for a commit with a pipeline.yml.
FIRST_STEP = """\
steps:
  - command: |
      if [ -f .buildkite/pipeline.py ]; then
        python3 .buildkite/pipeline.py | buildkite-agent pipeline upload
      else
        python3 .buildkite/tools/pipeline.py | buildkite-agent pipeline upload
      fi
"""


class TokenParameter:
    """The plan step's SSM client, which holds the token's parameter, written from a file."""

    def get_parameter(self, Name, WithDecryption):
        return {"Parameter": {"Value": TOKEN + "\n"}}


def api(answers: tuple, received: list):
    """Buildkite's API behind its transport: every pipeline's settings, and for ``core`` the
    statuses ``answers`` in turn, the last one again for every later call. Each token it is
    sent goes into ``received``."""
    core = iter(answers)

    def http_get(address: str, token: str) -> tuple[int, bytes]:
        received.append(token)
        slug = address.rsplit("/", 1)[-1]
        status = 200 if slug != "core" else next(core, answers[-1])
        body = (
            {"repository": url(slug), "configuration": FIRST_STEP}
            if status == 200
            else {"message": "no"}
        )
        return status, json.dumps(body).encode()

    return http_get


# What Buildkite's API answers for one pipeline, call after call: the pipeline, a 404, a 401,
# or a 503 that the next call repairs.
ANSWERS = {"200": (200,), "404": (404,), "401": (401,), "503-then-200": (503, 200)}


@pytest.mark.parametrize("token_source", ["variable", "ssm"])
@pytest.mark.parametrize("answers", sorted(ANSWERS))
def test_the_buildkite_token_never_shows(worlds, monkeypatch, capsys, token_source, answers):
    """The plan step of a root build sends the Buildkite API token to the API, again after an
    answer that a retry may repair, and puts it in nothing the builds of its tree print, log,
    annotate, raise, set as meta-data, upload or store, whatever the API answers and wherever
    the token was read; the root build passes when the API gives the pipelines in the end.
    (Every job of
    ``world.py`` holds the token too, and its ``Job.run`` fails a hook that prints it.)"""
    received: list[str] = []
    monkeypatch.setenv("BUILDKITE_ORGANIZATION_SLUG", "example")
    if token_source == "variable":
        monkeypatch.setenv("ARTIFACTS_BUILDKITE_TOKEN", TOKEN)
    else:
        monkeypatch.delenv("ARTIFACTS_BUILDKITE_TOKEN", raising=False)
    monkeypatch.setattr(buildkite, "http_get", api(ANSWERS[answers], received))
    monkeypatch.setattr(retry, "BACKOFF_BASE", 0)  # the pause before a retry, in seconds
    world = worlds(GRAPHS["diamond"])
    world.pipelines = buildkite_pipelines(TokenParameter())

    root_build = world.build("app")

    printed = capsys.readouterr()
    kept = (world.agents.meta_data, world.agents.annotations, world.agents.uploads)
    shown = [
        printed.out,
        printed.err,
        *(line for b in world.builds for line in b.outputs),
        *map(json.dumps, kept),
    ]
    assert root_build.state == ("passed" if ANSWERS[answers][-1] == 200 else "failed")
    assert received and set(received) == {TOKEN}
    assert [text for text in shown if TOKEN in text] == []
    assert [key for key, body in world.store.objects.items() if TOKEN.encode() in body] == []
