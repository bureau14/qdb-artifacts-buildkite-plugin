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
from types import SimpleNamespace

import pytest
import zstandard
from builds import GRAPHS
from fakes import url
from world import TOKEN

from lib import layout, retry
from lib.extract import extract_local_archive
from lib.planning import buildkite
from lib.planning.edge import buildkite_access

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


def api(answers: dict, received: list):
    """Stand in for urllib3 so the test sees the host, token and redirect flag on each GET."""
    replies = {path: iter(sequence) for path, sequence in answers.items()}

    def request(method, address, *, headers, redirect, **kwargs):
        assert method == "GET" and redirect is False
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        prefix = "https://api.buildkite.com/v2/organizations/example/pipelines/"
        assert address.startswith(prefix)
        path = address.removeprefix(prefix)
        received.append(path)
        if path in replies:
            status, body = next(replies[path])
        else:
            status, body = 200, {"repository": url(path), "configuration": FIRST_STEP}
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        return SimpleNamespace(status=status, data=data)

    return request


# Each case gives the status sequence, changes to a terminal answer and the expected
# permission to replace the producer. None means that the reader must raise.
ANSWERS = {
    **{state: ((200,), {"state": state}, True) for state in ("passed", "failed", "canceled")},
    **{
        state: ((200,), {"state": state, "finished_at": None}, False)
        for state in ("scheduled", "creating", "running", "canceling", "blocked")
    },
    "passed-but-blocked": ((200,), {"blocked": True}, False),
    "unknown": ((200,), {"state": TOKEN}, None),
    "wrong-project": ((200,), {"pipeline": {"slug": TOKEN}}, None),
    "wrong-id": ((200,), {"id": TOKEN}, None),
    "wrong-number": ((200,), {"number": 42}, None),
    "boolean-number": ((200,), {"number": True}, None),
    "bad-blocked": ((200,), {"blocked": "false"}, None),
    "no-finish": ((200,), {"finished_at": None}, None),
    "bad-time": ((200,), {"finished_at": TOKEN}, None),
    "no-zone": ((200,), {"finished_at": "2026-01-01T12:00:00"}, None),
    "malformed": ((200,), TOKEN.encode(), None),
    "missing-fields": ((200,), b"{}", None),
    "not-an-object": ((200,), b"[]", None),
    **{str(status): ((status,), {}, None) for status in (302, 401, 403, 404)},
    "transient": ((429, 503, 200), {}, True),
}


@pytest.mark.parametrize("token_source", ["variable", "ssm"])
@pytest.mark.parametrize("answers", sorted(ANSWERS))
def test_the_buildkite_token_never_shows(worlds, monkeypatch, capsys, token_source, answers):
    """Exercise both readers without exposing the token in a request to another host or output."""
    # The API can echo the token in an invalid response.
    #
    # 1. Give both readers the same credential source and intercept the HTTP requests.
    # 2. Drive both a contested claim and a dependency lookup. Even an error must keep
    #    the token out of logs, annotations, uploads and stored objects.

    # 1. give both readers a credential source
    received = []
    monkeypatch.setenv("BUILDKITE_ORGANIZATION_SLUG", "example")
    if token_source == "variable":
        monkeypatch.setenv("ARTIFACTS_BUILDKITE_TOKEN", TOKEN)
    else:
        monkeypatch.delenv("ARTIFACTS_BUILDKITE_TOKEN", raising=False)
    monkeypatch.setattr(retry, "BACKOFF_BASE", 0)
    world = worlds(GRAPHS["diamond"])
    race = worlds({"app": ("core",), "core": ()})
    producer = race.start("core", "master", None, {})
    parent = race.start("app", "master", None, {})
    assert race.advance(producer) and race.advance(parent)
    child = race.start_child(parent, race.next_step(parent))
    # The dependency has a plan already. Its first authenticated request is for the producer.
    world.pipelines, race.producer_finished = buildkite_access(TokenParameter())
    terminal = {
        "pipeline": {"slug": "core"},
        "number": producer.number,
        "id": producer.id,
        "state": "passed",
        "blocked": False,
        "finished_at": "2026-01-01T12:00:00.123Z",
    }
    statuses, changes, expected = ANSWERS[answers]
    body = changes if isinstance(changes, bytes) else {**terminal, **changes}
    path = f"core/builds/{producer.number}"
    replies = {
        path: [(s, body if s == 200 else TOKEN.encode()) for s in statuses],
        "core": [
            (s, {"repository": url("core"), "configuration": FIRST_STEP} if s == 200 else {})
            for s in statuses
        ],
    }
    monkeypatch.setattr(buildkite.HTTP, "request", api(replies, received))

    # 2. drive both a contested claim and a dependency lookup
    before = race.store.objects.copy()
    assert race.advance(child)
    claim = layout.producer("", "core", race.plan(parent).projects["core"].key)
    if expected is None:
        assert race.play(child).state == "failed"
        assert not race.agents.uploads[child.id]
        assert race.store.objects == before
    elif expected:
        assert json.loads(race.store.objects[claim])["id"] == child.id
        assert race.agents.meta_data[child.id]["snapshot-outcome"] == "built"
    else:
        assert race.next_step(child)["build"]["env"] == {"SNAPSHOT_WAIT_FOR": producer.id}
        assert race.store.objects == before
    assert not race.records()
    root_build = world.build("app")
    assert root_build.state == ("passed" if statuses[-1] == 200 else "failed")
    assert received.count("core") == received.count(path) == len(statuses)
    printed = capsys.readouterr()
    for simulation in (world, race):
        agent = simulation.agents
        kept = (agent.meta_data, agent.annotations, agent.uploads, agent.artifacts)
        shown = [
            printed.out,
            printed.err,
            *(line for b in simulation.builds for line in b.outputs),
            *map(json.dumps, kept),
        ]
        assert [text for text in shown if TOKEN in text] == []
        assert all(TOKEN.encode() not in body for body in simulation.store.objects.values())
