"""What a step of a pipeline relies on when the plugin works, through the real hooks as an
agent runs them, against the object store of ``world.py``: a download gets the steps its entry
names at the keys it names, among builds that compete for them; an upload and a promote add
exactly what they make; the first promote of a folder wins; the library gives what the hooks
give; and a build started for a dependency passes its plan step and its last step.
"""

from __future__ import annotations

import dataclasses
import gzip
import hashlib
import io
import json
import platform
import re
import subprocess
import sys
import tarfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
import zstandard
from builds import MATRICES, PLUGIN, SHAPED, build_step, entry, generated
from world import (
    BUCKET,
    GENERATED,
    MASTER,
    READ_ONLY_KEY,
    READ_WRITE_KEY,
    STEP_KINDS,
    Outcome,
    build_id,
    build_url,
    paired,
    store_variables,
)

from lib import ArtifactsError, Key, StoreConfig, layout, resolve_artifacts, resolve_dependency_keys
from lib.codec import decoded, encoded
from lib.forms import branch_ref, name_of, short_commit
from lib.job import Build
from lib.key import KeyJson, commit_of, encode_key_json, key_of
from lib.layout import Folder
from lib.manifest import Manifest, Promoted, Uploaded, captured
from lib.objects import Store
from lib.planning.plan import Plan, Planned, Root, encode_plan, keyed
from lib.planning.records import Record


def decode_manifest(body: bytes) -> Manifest:
    return decoded(Manifest, body)


FEATURE = "refs/heads/feature"
TAG = "refs/tags/v1.0.0"
REFS = (TAG, FEATURE, MASTER)
BACKENDS = ("s3", "r2")
PLANNED_KEY = "5" * 40 + "-" + "5" * 32
PROMOTED_AT = "2026-11-19T00:00:00.000Z"


def latest_ref(ref: str) -> str:
    """The ref whose latest files a build of ``ref`` writes: its name's, as a branch."""
    return branch_ref(name_of(ref))


def made_up_key(*facts) -> str:
    """A key of the form of the plugin's, for a build the test only writes objects of."""
    digest = hashlib.sha512(" ".join(map(str, facts)).encode()).hexdigest()
    return f"{digest[:40]}-{digest[40:72]}"


@pytest.mark.parametrize("contenders", [(2, 3), (3, 2)], ids=["second-first", "third-first"])
def test_only_the_observed_producer_can_be_replaced(store, contenders):
    """Check both arrival orders when two builds try to replace the same producer."""
    # Both contenders read before either writes.
    #
    # 1. Only the first build can create the object.
    # 2. Only the first replacement can use the tag they both read.

    # 1. create the object
    bucket = Store(store.s3, BUCKET)
    key = made_up_key("claim", *contenders)
    original, winner, stale = (
        encoded(Build(build_id(n), n, build_url("widget", n))) for n in (1, *contenders)
    )
    assert bucket.get_version(key) is None
    assert bucket.put_if_version(key, original, "application/json", etag=None)
    assert not bucket.put_if_version(key, winner, "application/json", etag=None)

    # 2. replace with the shared tag
    first, second = bucket.get_version(key), bucket.get_version(key)
    assert first == second and first[0] == original
    assert bucket.put_if_version(key, winner, "application/json", etag=first[1])
    assert not bucket.put_if_version(key, stale, "application/json", etag=second[1])
    assert store.get(key) == winner


def upload_and_promote(variant="linux", step="build", promotes=True, **upload) -> dict:
    """The options of a step ``step`` that uploads ``variant`` and, when ``promotes``,
    promotes it; an upload option given as None is left out."""
    upload = {k: v for k, v in upload.items() if v is not None}
    options = {"step": step, "upload": {"variant": variant, **upload}}
    return {**options, "promote": {"variant": variant}} if promotes else options


def case_id(value) -> str:
    return "+".join(map(case_id, value)) if isinstance(value, tuple) else str(value)


def step_wrote(key, ref, folder, files, number, promoted, project="widget", under="") -> dict:
    """The objects the plugin writes for a step of ``project``'s build ``number`` on ``ref``
    that uploaded ``files`` as ``folder`` at ``key``: the files and the manifest, and when
    ``promoted`` the manifest promoted and the latest file of the branch."""
    location = layout.step_folder(under, project, key, folder)
    build = Build(build_id(number), number, build_url(project, number))
    m = captured(((rel, len(data)) for rel, data in files.items()), Uploaded(name_of(ref), build))
    if promoted:
        m = dataclasses.replace(m, promoted=Promoted(PROMOTED_AT, name_of(ref), build))
    objects = {f"{location}/{rel}": data for rel, data in files.items()}
    objects[layout.manifest(location)] = encoded(m)
    if promoted:
        objects[layout.latest_file(under, project, latest_ref(ref), folder)] = key.encode()
    return objects


# ---------------------------------------------------------------------------
# What travels: payloads, builds that compete, how an entry names its steps
# ---------------------------------------------------------------------------


def tar(members: dict) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def zipped(members: dict) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return raw.getvalue()


def zstd(data: bytes) -> bytes:
    return zstandard.ZstdCompressor().compress(data)


def made_by(stamp: str, *names: str) -> dict:
    """Files of ``names`` whose bytes say which build made them."""
    return {n: f"{n} of {stamp}\n".encode() for n in names}


def members(step: str) -> tuple[str, ...]:
    """The members of the archives step ``step`` makes."""
    return (f"bin/{step}-tool", f"lib/{step}.so", f"share/{step}.txt")


@dataclasses.dataclass(frozen=True)
class Payload:
    """What a step uploads (by path below its directory), the upload's options besides its
    files, what its exclude leaves out, the download options of it, and the files that arrive
    under the output directory. ``stored`` and ``arrives`` take the stamp of the build that made
    the files, which their bytes carry, and the step's id, which their names carry, so that two
    steps of one platform make files of their own."""

    name: str
    stored: Callable[[str, str], dict]
    download: dict
    arrives: Callable[[str, str], dict]
    upload: dict = dataclasses.field(default_factory=dict)
    left_out: dict = dataclasses.field(default_factory=dict)

    def __str__(self) -> str:
        return self.name

    def made(self, stamp: str, step: str) -> dict:
        """What the step leaves in its checkout, in its own directory."""
        files = {**self.stored(stamp, step), **self.left_out}
        return {f"{step}/{rel}": data for rel, data in files.items()}

    def options(self, step: str) -> dict:
        """The upload options of the step: its directory, stripped, and the payload's."""
        return {"files": f"{step}/**/*", "base_dir": step, **self.upload}


PAYLOADS = [
    Payload(
        "plain",
        lambda s, n: made_by(s, f"{n}.bin", f"sub/{n}.txt", f"sub/{n}.tmp"),
        {"files": ["*"], "exclude": ["*.tmp"]},
        lambda s, n: made_by(s, f"{n}.bin", f"sub/{n}.txt"),
        {"exclude": ["*.log"]},
        {"debug.log": b"log"},
    ),
    Payload(
        "tar.gz",
        lambda s, n: {f"{n}.tar.gz": gzip.compress(tar(made_by(s, *members(n))))},
        {"files": ["*.tar.gz"], "extract": True},
        lambda s, n: made_by(s, *members(n)),
    ),
    Payload(
        "tar.zst",
        lambda s, n: {f"{n}.tar.zst": zstd(tar(made_by(s, *members(n))))},
        {"files": ["*.tar.zst"], "extract": True},
        lambda s, n: made_by(s, *members(n)),
    ),
    Payload(
        "zip-and-jar",
        lambda s, n: {
            f"{n}.zip": zipped(made_by(s, f"bin/{n}")),
            f"{n}.jar": zipped(made_by(s, f"META-INF/{n}")),
        },
        {"files": ["*.zip", "*.jar"], "extract": True},
        lambda s, n: made_by(s, f"bin/{n}", f"META-INF/{n}"),
    ),
    Payload(
        "entry-filters",
        lambda s, n: {f"{n}.tar.zst": zstd(tar(made_by(s, *members(n))))},
        {"files": ["*.tar.zst!bin/*", "*.tar.zst!lib/*"], "extract": True},
        lambda s, n: {Path(m).name: d for m, d in made_by(s, *members(n)[:2]).items()},
    ),
]

# Builds of widget, numbered in the order they ran; the build under test is SUBJECT.
EARLIER, NEWER, SUBJECT, LATER = 1, 2, 3, 4
NEXT = "refs/heads/next"
NEW_BRANCH = "refs/heads/new"  # a branch whose one build made no step
STEPS = ("build", "notes")


def stamp(number: int, ref: str, variant: str, step: str) -> str:
    return f"build {number} of {ref} {variant} {step}"


def built(payload: Payload, number: int, ref: str, variant: str, promoted: bool) -> dict:
    """The objects of both steps of widget's build ``number`` of ``payload`` at a key of its
    own, as the plugin writes them."""
    key = made_up_key("widget", number, ref)
    return {
        k: body
        for step in STEPS
        for k, body in step_wrote(
            key,
            ref,
            Folder(variant, step),
            payload.stored(stamp(number, ref, variant, step), step),
            number,
            promoted,
        ).items()
    }


def promotes_lost(payload: Payload, number: int, ref: str, variant: str) -> dict:
    """The objects of both steps of widget's build ``number`` of ``variant`` whose latest files
    of ``ref`` name its key while its manifests say captured: a promote that a late upload
    overwrote."""
    key = made_up_key("widget", number, ref).encode()
    latest = {layout.latest_file("", "widget", ref, Folder(variant, s)): key for s in STEPS}
    return {**built(payload, number, ref, variant, promoted=False), **latest}


def history(payload: Payload, ref: str) -> dict:
    """The builds of widget before the build under test: on its ref and on master, for linux
    and macos, an earlier build that was promoted and a newer one that was not; on a new
    branch, a build of macos whose promotes were lost."""
    made = {
        k: body
        for r in dict.fromkeys((ref, MASTER))
        for v in ("linux", "macos")
        for number, promoted in ((EARLIER, True), (NEWER, False))
        for k, body in built(payload, number, r, v, promoted).items()
    }
    return {**made, **promotes_lost(payload, NEWER, NEW_BRANCH, "macos")}


@dataclasses.dataclass(frozen=True)
class Naming:
    """How a downloading step names steps of linux that the build under test made on its ref:
    its pipeline, whether it is a job of that build (else of build 9 on ``own_ref``), its entry
    for that ref, whether the notes step of the build under test passed, which build made each
    step the entry takes (``taken``: the build under test, or the earlier one), whether a
    later build of the ref was promoted before it downloads, so that the latest files name
    another key than the one it names, and whether the walk finds its steps through the ref's
    latest files, else their keys are known."""

    name: str
    pipeline: str
    same_build: bool
    entry: Callable[[str, str], dict]
    notes_pass: bool
    taken: dict
    later_promoted: bool = False
    own_ref: str = MASTER
    walks: bool = True

    def __str__(self) -> str:
        return self.name


NAMINGS = [
    Naming(
        "own-build",
        "widget",
        True,
        lambda ref, key: {"step": list(STEPS)},
        False,
        {"build": SUBJECT, "notes": SUBJECT},
        later_promoted=True,
        walks=False,
    ),
    Naming(
        "keys",
        "app",
        False,
        lambda ref, key: {"project_id": "widget", "keys": {s: key for s in STEPS}},
        True,
        {"build": SUBJECT, "notes": SUBJECT},
        later_promoted=True,
        walks=False,
    ),
    Naming(
        "one-step",
        "app",
        False,
        lambda ref, key: {"project_id": "widget", "git_ref": ref, "step": "build"},
        False,
        {"build": SUBJECT},
    ),
    Naming(
        "a-list-one-captured",
        "app",
        False,
        lambda ref, key: {"project_id": "widget", "git_ref": ref, "step": list(STEPS)},
        False,
        {"build": SUBJECT, "notes": EARLIER},
    ),
    Naming(
        "no-step",
        "app",
        False,
        lambda ref, key: {"project_id": "widget", "git_ref": ref},
        True,
        {"build": SUBJECT, "notes": SUBJECT},
    ),
    Naming(
        "empty-list",
        "app",
        False,
        lambda ref, key: {"project_id": "widget", "git_ref": ref, "step": []},
        True,
        {"build": SUBJECT, "notes": SUBJECT},
    ),
    Naming(
        "own-project-at-another-ref",
        "widget",
        False,
        lambda ref, key: {"git_ref": ref, "step": "build", "require_strict_ref_match": True},
        False,
        {"build": SUBJECT},
        own_ref=NEXT,
    ),
]


@dataclasses.dataclass(frozen=True)
class Transfer:
    """Options of both transfers and of the plugin, and what an earlier attempt of the
    downloading job left in its output directory, which ``clean`` removes."""

    name: str
    upload: dict
    download: dict
    plugin: dict = dataclasses.field(default_factory=dict)
    left_over: dict = dataclasses.field(default_factory=dict)

    def __str__(self) -> str:
        return self.name

    @property
    def annotates(self) -> bool:
        return self.upload.get("annotate", True)


TRANSFERS = [
    Transfer("defaults", {}, {}),
    Transfer(
        "retried-one-at-a-time-clean-unannotated",
        {"parallel": 1, "concurrency": 1, "annotate": False},
        {"parallel": 1, "concurrency": 1, "clean": True},
        left_over={"in/stale.bin": b"from an earlier attempt"},
    ),
    Transfer(
        "wide-debug",
        {"parallel": 8, "concurrency": 2},
        {"parallel": 8, "concurrency": 2},
        {"debug": True},
    ),
]

# Where the key of the build under test comes from: its plan step, or each job of a build
# without one.
KEY_SOURCES = ("its-plan-step", "each-job")


def names_each(
    text: str, taken: set[tuple[str, str]], shown: Callable[[str], str] = lambda commit: commit
) -> bool:
    """Whether ``text`` names each step of ``taken``, ``(key, URL of the build whose files it
    holds)``: its key, the key's commit apart from it in the form ``shown`` gives it, and that
    build."""

    def alone(commit: str) -> bool:
        return re.search(rf"(?<![0-9a-f-]){shown(commit)}(?![0-9a-f-])", text) is not None

    return all(key in text and alone(commit_of(key)) and url in text for key, url in taken)


@pytest.mark.parametrize(
    "payload, naming, transfer, ref, key_source, backend",
    paired(PAYLOADS, NAMINGS, TRANSFERS, REFS, KEY_SOURCES, BACKENDS),
    ids=case_id,
)
def test_a_download_gets_the_bytes_of_the_steps_it_names(
    jobs, store, agent, payload, naming, transfer, ref, key_source
):
    """Among builds of other refs, platforms and keys, earlier and later, promoted and not, a
    step whose entry names steps of a build (its own build's, by their keys, or the latest
    successful of a ref, by name, as a list, or without a step) gets exactly the files of
    those steps at the keys they name, at the paths the options name, and nothing else there;
    an entry of a branch whose latest files name a key at which no step is promoted gets every
    step of master's newest key. Its job's log and its build page name each step it took with
    its key, the key's commit and the build whose files it took, and each step the walk found
    with the branch whose latest file named it, the log also with that file. The uploads
    annotate their build unless told not to."""
    store.put_all(history(payload, ref))
    maker = jobs("widget", SUBJECT, ref)
    for s in STEPS:
        maker.write(payload.made(stamp(SUBJECT, ref, "linux", s), s))
    planned = {"key": PLANNED_KEY} if key_source == "its-plan-step" else {}
    outcomes = [
        maker.with_env(
            BUILDKITE_COMMAND_EXIT_STATUS="0" if s == "build" or naming.notes_pass else "1"
        )
        .with_plugin(
            {
                **planned,
                **upload_and_promote("linux", s, **payload.options(s), **transfer.upload),
                **transfer.plugin,
            }
        )
        .run("post-command")
        for s in STEPS
    ]
    own = KeyJson("widget", maker.commit, (), build_id(SUBJECT))
    key = PLANNED_KEY if planned else key_of(own)
    if naming.later_promoted:
        store.put_all(built(payload, LATER, ref, "linux", promoted=True))
    downloader = maker if naming.same_build else jobs(naming.pipeline, 9, naming.own_ref)
    downloader.write(transfer.left_over)
    entries = [
        {"variant": "linux", "output-dir": "in", **naming.entry(latest_ref(ref), key)},
        {
            "project_id": "widget",
            "variant": "macos",
            "git_ref": NEW_BRANCH,
            "output-dir": "in-macos",
        },
    ]
    projects = [{**e, **payload.download} for e in entries]
    download = {"download": {"projects": projects, **transfer.download}, **transfer.plugin}
    fetched = downloader.with_plugin({**(planned if naming.same_build else {}), **download}).run(
        "pre-command"
    )

    annotations = agent.files(maker.env["BUILDKITE_BUILD_ID"], "annotations/artifacts")
    shown = agent.files(downloader.env["BUILDKITE_BUILD_ID"], "annotations/artifacts-downloads")
    expected = {
        rel: data
        for s, number in sorted(naming.taken.items())
        for rel, data in payload.arrives(stamp(number, ref, "linux", s), s).items()
    }
    macos = {
        rel: data
        for s in STEPS
        for rel, data in payload.arrives(stamp(EARLIER, MASTER, "macos", s), s).items()
    }
    taken = {
        (key if n == SUBJECT else made_up_key("widget", n, ref), build_url("widget", n))
        for n in naming.taken.values()
    } | {(made_up_key("widget", EARLIER, MASTER), build_url("widget", EARLIER))}
    linux = naming.taken if naming.walks else {}
    walked = {
        (name_of(r), layout.latest_file("", "widget", r, Folder(v, s)))
        for r, v, steps in ((latest_ref(ref), "linux", linux), (MASTER, "macos", STEPS))
        for s in steps
    }
    assert [o.code for o in (*outcomes, fetched)] == [0, 0, 0], [
        o.output for o in (*outcomes, fetched)
    ]
    assert downloader.files("in") == expected
    assert downloader.files("in-macos") == macos
    assert names_each(fetched.stderr, taken)
    assert all(latest in fetched.stderr for _, latest in walked)
    assert len(shown) == 1 and names_each(shown[0], taken, short_commit)
    assert all(branch in shown[0] for branch, _ in walked)
    assert bool(annotations) == transfer.annotates


# Output directories that are the job's checkout or hold it, spelled as a pipeline may spell
# them; ``None`` writes no ``output-dir``, and ``{workspace}`` is the checkout's absolute path.
CHECKOUT_SPELLINGS = [None, ".", "./", "..", "sub/..", "{workspace}", "{workspace}/.."]


@pytest.mark.parametrize("spelling", CHECKOUT_SPELLINGS, ids=str)
def test_clean_never_removes_the_checkout(jobs, spelling):
    """A download with ``clean`` whose entry's output directory is the job's checkout, or a
    directory that holds it, fails the job before any entry's output directory is removed:
    the checkout and the other entry's directory keep their files."""
    job = jobs("widget", SUBJECT)
    job.write({"keep.txt": "the checkout", "in/stale.bin": "an earlier attempt"})
    entry = {"variant": "linux"}
    if spelling is not None:
        entry["output-dir"] = spelling.format(workspace=job.workspace)
    projects = [{"variant": "linux", "output-dir": "in"}, entry]
    outcome = job.with_plugin({"download": {"projects": projects, "clean": True}}).run(
        "pre-command"
    )
    assert outcome.code != 0, outcome.output
    assert job.files("").get("keep.txt") == b"the checkout", outcome.output
    assert job.files("in") == {"stale.bin": b"an earlier attempt"}, outcome.output


OTHER_KEY = "6" * 40 + "-" + "6" * 32


class Attempt(NamedTuple):
    """One job of the step: its build, its command's exit status, whether it has files to
    upload, whether the step promotes, whether it uploads, and the key of its build."""

    build: int
    status: int
    has_files: bool
    promotes: bool
    uploads: bool = True
    key: str = PLANNED_KEY


# Orders of jobs of one step of one platform: a job retried after it failed or passed, another
# build of the key, a job without files, a step that only uploads, and a step that only
# promotes what another step uploaded: after its build step, from a later build, and after a
# build of another key moved the branch's latest file.
ORDERS = {
    "one-passes": [Attempt(1, 0, True, True)],
    "retried-after-a-failure": [Attempt(1, 1, True, True), Attempt(1, 0, True, True)],
    "retried-after-it-passed": [Attempt(1, 0, True, True), Attempt(1, 0, True, True)],
    "another-build-after": [Attempt(1, 0, True, True), Attempt(2, 0, True, True)],
    "no-files-then-a-failure": [Attempt(1, 0, False, True), Attempt(2, 1, True, True)],
    "uploads-only-then-promotes": [
        Attempt(1, 0, True, False),
        Attempt(2, 1, False, True),
        Attempt(3, 0, True, True),
    ],
    "promotes-only-after-another-key": [
        Attempt(1, 0, True, True),
        Attempt(2, 0, True, True, key=OTHER_KEY),
        Attempt(3, 0, False, True, uploads=False),
    ],
    "a-check-promotes-what-its-build-uploaded": [
        Attempt(1, 0, True, False),
        Attempt(1, 0, False, True, uploads=False),
        Attempt(2, 0, False, True, uploads=False),
    ],
}


def first_promoter(attempts: list[Attempt], key: str) -> int | None:
    """The position of the job that promotes the folder at ``key``: the first there whose step
    promotes, whose command passed, and that uploaded files or uploads nothing."""
    return next(
        (
            i
            for i, a in enumerate(attempts)
            if a.key == key and a.promotes and a.status == 0 and (a.has_files or not a.uploads)
        ),
        None,
    )


def last_promoted_key(attempts: list[Attempt]) -> str | None:
    """The key the branch's latest file names: that of the folder promoted last."""
    promoted = {k: first_promoter(attempts, k) for k in {a.key for a in attempts}}
    found = sorted((i, k) for k, i in promoted.items() if i is not None)
    return found[-1][1] if found else None


def step_options(a: Attempt) -> dict:
    """The options of the step a job of ``a`` runs: it uploads, promotes, or both. A step that
    only promotes names in its promote block the step id it promotes, which another step
    uploaded."""
    if not a.uploads:
        return {"promote": {"variant": "linux", "step": "build"}}
    return upload_and_promote(promotes=a.promotes, files="out/*", allow_empty=True)


@pytest.mark.parametrize("order, backend", paired(sorted(ORDERS), BACKENDS), ids=case_id)
def test_the_first_promote_wins(jobs, store, order):
    """Jobs of one step upload their files whatever their command did, and promote only after
    a passed command and an upload that was not empty: the folder's manifest at a key names
    the first job that promoted it, with the files of the last job that uploaded before it,
    and nothing is uploaded into it after; without a promote it names the last job that
    uploaded files, captured. The branch's latest file names the key of the folder promoted
    last: a promote that finds its folder promoted leaves it, and the latest file, as they
    were."""
    attempts = ORDERS[order]
    for i, a in enumerate(attempts):
        job = jobs("widget", a.build)
        if a.has_files:
            job.write({"out/a.bin": f"attempt {i} of build {a.build}".encode()})
        outcome = (
            job.with_env(BUILDKITE_COMMAND_EXIT_STATUS=str(a.status))
            .with_plugin({"key": a.key, **step_options(a)})
            .run("post-command")
        )
        assert outcome.code == 0, outcome.output

    folder = layout.step_folder("", "widget", PLANNED_KEY, Folder("linux", "build"))
    stored = store.get(layout.manifest(folder))
    winner = first_promoter(attempts, PLANNED_KEY)
    uploaders = [
        i
        for i, a in enumerate(attempts)
        if a.key == PLANNED_KEY and a.uploads and a.has_files and (winner is None or i <= winner)
    ]
    holder = uploaders[-1] if uploaders else None
    latest = store.get(layout.latest_file("", "widget", MASTER, Folder("linux", "build")))
    named = last_promoted_key(attempts)
    assert latest == (None if named is None else named.encode())
    if holder is None:
        assert stored is None
        return
    m = decode_manifest(stored)
    number = attempts[holder].build
    assert (m.promoted.build.number if m.promoted else None) == (
        None if winner is None else attempts[winner].build
    )
    assert m.uploaded.build.number == number
    assert [f.path for f in m.files] == ["out/a.bin"]
    assert store.get(f"{folder}/out/a.bin") == f"attempt {holder} of build {number}".encode()


# Upload blocks that set options and name no files to upload.
UPLOADS_WITHOUT_FILES = (
    {"variant": "linux"},
    {"variant": "linux", "base_dir": "dist"},
    {"variant": "linux", "allow_empty": True},
    {"variant": "linux", "annotate": False, "parallel": 2},
    {"variant": "linux", "exclude": ["*.log"]},
    {"variant": "linux", "files": []},
    {"base_dir": "dist"},
    {"allow_empty": True},
)


@pytest.mark.parametrize("hook", ["pre-command", "post-command"])
@pytest.mark.parametrize("block", UPLOADS_WITHOUT_FILES, ids=case_id)
def test_an_upload_block_without_files_fails_the_step(jobs, store, hook, block):
    """A step whose upload block sets any option and names no files fails in both hooks with
    the plugin's error, and writes nothing, so that no step is skipped silently."""
    job = jobs().with_plugin({"step": "build", "upload": block})
    job.write({"out/a.bin": "payload"})
    outcome = job.run(hook)
    assert outcome.code != 0, outcome.output
    assert "[artifacts] ERROR:" in outcome.stderr, outcome.output
    assert store.stored() == set()


@pytest.mark.parametrize("hook", ["pre-command", "post-command"])
def test_a_step_without_upload_or_promote_options_leaves_at_once(jobs, store, hook):
    """A step that sets no upload, promote or plan option exits 0 without starting Python."""
    job = jobs().with_plugin({"step": "build"})
    outcome = job.run(hook)
    assert outcome.code == 0, outcome.output
    assert store.stored() == set()


# SNAPSHOT_BRANCH_BUILD of the build: unset, as in a build a person or a push starts, or as
# the trigger step of a plan step writes it.
BRANCH_BUILDS = (None, "true", "false")


@pytest.mark.parametrize(
    "prefix, ref, key_source, branch_build",
    paired(["", "ci/artifacts"], REFS, KEY_SOURCES, BRANCH_BUILDS),
    ids=case_id,
)
def test_storage_is_additive(jobs, store, prefix, ref, key_source, branch_build):
    """An upload and a promote on a branch add exactly the step's files, its manifest, the
    branch's latest file (none in a build whose SNAPSHOT_BRANCH_BUILD is false) and, in a build
    without a plan step, the key.json of the key the job computed; and leave every other object
    as it was."""
    under = prefix
    files = {"a.bin": b"a", "sub/b.bin": b"bb"}
    folder = Folder("linux", "build")
    others = {
        k: body
        for r in REFS
        if r != ref
        for k, body in step_wrote(made_up_key(r), r, folder, files, 7, True, under=under).items()
    }
    store.put_all(others)
    job = jobs("widget", 1, ref, destination=f"s3://{BUCKET}/{prefix}".rstrip("/"))
    job = job.with_env(SNAPSHOT_BRANCH_BUILD=branch_build)
    job.write({f"dist/{rel}": data for rel, data in files.items()})
    planned = {"key": PLANNED_KEY} if key_source == "its-plan-step" else {}
    options = {**planned, **upload_and_promote(files="dist/**/*", base_dir="dist")}

    outcome = job.with_plugin(options).run("post-command")

    own = KeyJson("widget", job.commit, (), build_id(1))
    key = PLANNED_KEY if planned else key_of(own)
    location = layout.step_folder(under, "widget", key, folder)
    written = {f"{location}/{rel}": data for rel, data in files.items()}
    latest = layout.latest_file(under, "widget", latest_ref(ref), folder)
    expected = {
        *written,
        layout.manifest(location),
        *([] if branch_build == "false" else [latest]),
        *([] if planned else [layout.key_json(under, "widget", key)]),
    }
    objects = store.objects()
    m = decode_manifest(objects[layout.manifest(location)])
    assert outcome.code == 0, outcome.output
    assert objects.keys() - others.keys() == expected
    assert {k: objects[k] for k in others} == others
    assert {k: objects[k] for k in written} == written
    assert [(f.path, f.size) for f in m.files] == sorted((r, len(d)) for r, d in files.items())
    assert (m.promoted.build.id, m.uploaded.build.id) == (build_id(1), build_id(1))
    assert objects.get(latest, key.encode()) == key.encode()
    assert planned or objects[layout.key_json(under, "widget", key)] == encode_key_json(own)


@pytest.mark.parametrize("backend", ["r2"])
def test_a_reader_signs_with_the_read_only_key_and_a_writer_with_the_read_write_key(jobs, store):
    """On R2 an upload and a promote sign every request with the read-write key and a download
    signs every request with the read-only key, which no request that writes ever uses."""
    payload = PAYLOADS[0]
    maker, reader = jobs("widget", SUBJECT), jobs("app", 9)
    maker.write(payload.made(stamp(SUBJECT, MASTER, "linux", "build"), "build"))
    options = {"key": PLANNED_KEY, **upload_and_promote(**payload.options("build"))}
    project = {
        "project_id": "widget",
        "variant": "linux",
        "step": "build",
        "output-dir": "in",
        "keys": {"build": PLANNED_KEY},
        **payload.download,
    }

    made = maker.with_plugin(options).run("post-command")
    written_by = store.signed.keys()
    store.signed.clear()
    fetched = reader.with_plugin({"download": {"projects": [project]}}).run("pre-command")

    assert (made.code, fetched.code) == (0, 0), made.output + fetched.output
    assert written_by == {READ_WRITE_KEY}
    assert store.signed.keys() == {READ_ONLY_KEY}


@pytest.mark.parametrize(
    "payload, by, backend", paired(PAYLOADS, ("branch", "key"), BACKENDS), ids=str
)
def test_the_library_downloads_what_the_hooks_download(
    jobs, store, plugin, tmp_path, payload, by, backend
):
    """A program outside Buildkite that vendors the library, as the README shows, downloads
    one step of a platform, by a branch or by a key, and gets the same files at the same key
    as the download hook, among builds that compete."""
    store.put_all(history(payload, MASTER))
    dependency, dependent = jobs("widget", SUBJECT), jobs("app", 9)
    dependency.write(payload.made(stamp(SUBJECT, MASTER, "linux", "build"), "build"))
    options = {"key": PLANNED_KEY, **upload_and_promote(**payload.options("build"))}
    found = {"git_ref": MASTER} if by == "branch" else {"key": PLANNED_KEY}
    hooks_found = {"git_ref": MASTER} if by == "branch" else {"keys": {"build": PLANNED_KEY}}
    project = {
        "project_id": "widget",
        "variant": "linux",
        "step": "build",
        "output-dir": "in",
        **hooks_found,
        **payload.download,
    }
    request = {
        "project_id": "widget",
        "variant": "linux",
        "step": "build",
        **found,
        "patterns": payload.download["files"],
        "exclude_patterns": payload.download.get("exclude"),
        "extract": payload.download.get("extract", False),
    }
    tree = tmp_path / "caller"
    (tree / "vendor").mkdir(parents=True)
    (tree / "vendor" / "qdb_artifacts").symlink_to(plugin.root, target_is_directory=True)

    made = dependency.with_plugin(options).run("post-command")
    fetched = dependent.with_plugin({"download": {"projects": [project]}}).run("pre-command")
    caller = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            Path(__file__).parent / "outside_caller.py",
            tree,
            json.dumps(request),
            tmp_path / "library",
        ],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), **store_variables(store, backend)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert (made.code, fetched.code, caller.returncode) == (0, 0, 0), (
        made.output + fetched.output + caller.stderr
    )
    assert json.loads(caller.stdout)["key"] == PLANNED_KEY
    files = {
        p.relative_to(tmp_path / "library").as_posix(): p.read_bytes()
        for p in (tmp_path / "library").rglob("*")
        if p.is_file()
    }
    assert files == dependent.files("in")


@pytest.mark.parametrize("step_kind", sorted(STEP_KINDS))
def test_post_checkout_makes_the_venv_of_the_step(plugin, step_kind):
    """post-checkout makes, with the Python that QDB_CICD_AGENT_PLUGIN_PYTHON names (the suite's
    own), the venv the step's options call for, in which the plugin's job side imports, and its
    planning half only for a step that plans. It runs no other Python the agent names, in
    QDB_CICD_AGENT_PYTHON3 or as python3 on PATH, so without that variable it fails."""
    venv = plugin.root / (".venv-planning" if step_kind == "plan" else ".venv") / "bin" / "python"

    def imports(module):
        script = f"import platform, {module}; print(platform.python_version())"
        run = [venv, "-c", script]
        return subprocess.run(run, cwd=plugin.root, capture_output=True, text=True, check=False)

    job_side, planning = imports("lib.cli"), imports("lib.planning.plan_step")
    assert plugin.prepared[step_kind].code == 0, plugin.prepared[step_kind].output
    assert plugin.unnamed[step_kind].code != 0, plugin.unnamed[step_kind].output
    assert job_side.stdout.strip() == platform.python_version(), job_side.stderr
    assert (planning.returncode == 0) == (step_kind == "plan")


# ---------------------------------------------------------------------------
# A started build's plan step and last step through the real hooks
# ---------------------------------------------------------------------------

ROOT_BUILD = 9
ENGINE_COMMIT = "e" * 40
ENGINE_BUILD = 7
OUTCOMES = ("every-step-passes", "the-last-platform-fails")


def root_build_plan(widget_commit: str) -> Plan:
    """The plan of a root build of app: app takes widget, widget takes engine, each of one
    step id, with the keys their commits give."""
    projects = {
        "app": Planned(MASTER, "a" * 40, None, True, ("widget",), ("build",)),
        "widget": Planned(MASTER, widget_commit, None, True, ("engine",), ("build",)),
        "engine": Planned(MASTER, ENGINE_COMMIT, None, True, (), ("build",)),
    }
    return keyed(Plan(build_id(ROOT_BUILD), "master", "none", Root("app", ROOT_BUILD), projects))


def engine_file(number: int, variant: str) -> dict:
    return {"engine.tar.zst": f"engine {number} {variant}".encode()}


def engine_made(plan: Plan, variant: str) -> dict:
    """engine's build that made the planned key, and a later build at another key that was
    promoted after it, so that engine's latest files name that other key."""
    folder = Folder(variant, "build")
    later = made_up_key("engine", "later")
    return {
        **step_wrote(
            plan.projects["engine"].key,
            MASTER,
            folder,
            engine_file(ENGINE_BUILD, variant),
            ENGINE_BUILD,
            True,
            "engine",
        ),
        **step_wrote(later, MASTER, folder, engine_file(8, variant), 8, True, "engine"),
    }


def artifacts_options(step: dict) -> dict:
    ((options,),) = [
        [o for name, o in p.items() if name.startswith(PLUGIN)] for p in step["plugins"]
    ]
    return options


@pytest.mark.parametrize(
    "matrix, backend, outcome", paired(sorted(MATRICES.values()), BACKENDS, OUTCOMES), ids=case_id
)
def test_a_started_build_passes_its_plan_and_last_steps_through_the_real_hooks(
    jobs, agent, store, matrix, outcome
):
    """Through the real hooks, the plan step of a build started for a dependency creates the
    key.json of its planned key and triggers the dependency it lacks, its second run uploads
    the pipeline, each build step downloads the dependency's step at the key the plan names
    although its latest files name another, and promotes the project's folder at its key after
    a passed command; the last step records exactly the folder whose command failed."""
    failing = set(matrix[-1:]) if outcome == "the-last-platform-fails" else set()
    steps = [build_step("widget", v, [entry("engine")]) for v in matrix]
    template = yaml.safe_dump({"steps": steps})
    job = jobs("widget", 1).committed(
        {".buildkite/steps.yml": template, ".buildkite/pipeline.py": SHAPED}
    )
    job.write(
        {GENERATED: generated(template, MASTER), **{f"out/{v}.bin": v.encode() for v in matrix}}
    )
    plan = root_build_plan(job.commit)
    needs = json.dumps([[v, "build"] for v in sorted(matrix)])
    agent.set(build_id(ROOT_BUILD), "meta-data", "snapshot-plan", encode_plan(plan))
    for build in (ROOT_BUILD, 1):
        agent.set(build_id(build), "meta-data", "snapshot-arrived", str(int(time.time())))
    started = job.with_env(SNAPSHOT_PLAN=build_id(ROOT_BUILD), SNAPSHOT_NEEDS=needs)

    planned = (
        started.with_env(BUILDKITE_STEP_KEY="snapshot-plan-step")
        .with_plugin({"plan": GENERATED})
        .run("post-command")
    )
    for v in matrix:
        store.put_all(engine_made(plan, v))
    planned_again = (
        started.with_env(BUILDKITE_STEP_KEY="snapshot-plan-step-again")
        .with_plugin({"plan_again": GENERATED})
        .run("post-command")
    )
    triggers, pipeline = [yaml.safe_load(u)["steps"] for u in agent.files(build_id(1), "uploads")]
    ran, fetched = [], {}
    for step in pipeline:
        options = artifacts_options(step)
        v = options["upload"]["variant"]
        this = job.with_env(BUILDKITE_STEP_KEY=step["key"]).with_plugin(options)
        ran.append(this.run("pre-command"))
        fetched.update({v: (job.workspace / "engine.tar.zst").read_bytes()})
        status = 1 if v in failing else 0
        ran.append(this.with_env(BUILDKITE_COMMAND_EXIT_STATUS=str(status)).run("post-command"))
        agent.set(build_id(1), "outcomes", step["key"], "hard_failed" if status else "passed")
    last = (
        started.with_env(BUILDKITE_STEP_KEY="snapshot-last-step")
        .with_plugin({"last_step": True})
        .run("post-command")
    )

    key = plan.projects["widget"].key
    manifests = {
        v: store.get(layout.manifest(layout.step_folder("", "widget", key, Folder(v, "build"))))
        for v in matrix
    }
    made = {v for v, m in manifests.items() if m and decode_manifest(m).promoted is not None}
    stored = store.objects(f"widget/{key}/failures/").values()
    records = [decoded(Record, body) for body in stored]
    assert all(o.code == 0 for o in (planned, planned_again, *ran, last)), [
        o.output for o in (planned, planned_again, *ran, last)
    ]
    assert store.get(layout.key_json("", "widget", key)) is not None
    assert [s.get("trigger") for s in triggers if "trigger" in s] == ["engine"]
    assert fetched == {v: engine_file(ENGINE_BUILD, v)["engine.tar.zst"] for v in matrix}
    assert made == set(matrix) - failing
    assert all(decode_manifest(manifests[v]).promoted.build.id == build_id(1) for v in made)
    assert {f.folder for r in records for f in r.failed} == {Folder(v, "build") for v in failing}


@pytest.mark.parametrize(
    "dependencies, expected",
    [
        pytest.param(None, None, id="missing-document"),
        pytest.param((), {}, id="no-dependencies"),
        pytest.param((("core", "first"),), {"core": [Key("first")]}, id="one-key"),
        pytest.param(
            (("core", "second"), ("tools", "third"), ("core", "first")),
            {"core": [Key("first"), Key("second")], "tools": [Key("third")]},
            id="keys-grouped-by-project",
        ),
    ],
)
def test_external_dependency_keys_come_from_the_selected_snapshot(
    store, monkeypatch, dependencies, expected
):
    # Publish a producer step in the test store with the dependencies for this case.
    for name, value in store_variables(store, "s3").items():
        monkeypatch.setenv(name, value)
    cfg = StoreConfig("s3", f"s3://{BUCKET}/objects", endpoint_url=store.endpoint)
    document = KeyJson("widget", "a" * 40, dependencies or ())
    key = key_of(document)
    store.put_all(
        step_wrote(key, MASTER, Folder("linux", "build"), {"wheel": b"x"}, 1, True, under="objects")
    )
    if dependencies is not None:
        store.put(layout.key_json("objects", "widget", key), encode_key_json(document))

    # Start the lookup from the named step an external caller would resolve.
    _, resolved, _ = resolve_artifacts(cfg, "widget", "linux", "build", Key(key), ["wheel"])

    # Missing metadata must be distinguishable from a snapshot with no dependencies.
    if dependencies is None:
        with pytest.raises(ArtifactsError):
            resolve_dependency_keys(cfg, resolved)
    else:
        assert resolve_dependency_keys(cfg, resolved) == expected


# ---------------------------------------------------------------------------
# An option that cannot work ends the job in a plugin error
# ---------------------------------------------------------------------------


def ends_in_plugin_error(o, *named: str) -> bool:
    """Whether the outcome is exit 1 with an ``[artifacts] ERROR`` line that holds every
    text of ``named``, and no traceback."""
    return (
        o.code == 1
        and "[artifacts] ERROR:" in o.stderr
        and "Traceback" not in o.stderr
        and all(n in o.stderr for n in named)
    )


NOT_A_COUNT = ["many", "", "0", "-2", "1.5", "4 files"]
BLOCKS = {
    "download": ("pre-command", lambda o: {"download": {"projects": [{"variant": "linux"}], **o}}),
    "upload": ("post-command", lambda o: upload_and_promote(files="out/*", promotes=False, **o)),
}


@pytest.mark.parametrize("value", NOT_A_COUNT, ids=case_id)
@pytest.mark.parametrize("name", ["parallel", "concurrency"])
@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_a_transfer_count_that_is_no_whole_number_names_its_option(jobs, block, name, value):
    hook, options = BLOCKS[block]
    job = jobs().with_plugin(options({name: value}))
    assert ends_in_plugin_error(job.run(hook), f"{block}.{name}", repr(value))


def test_a_file_outside_base_dir_is_a_plugin_error(jobs):
    job = jobs().committed({"out/a.txt": "a", "other/b.txt": "b"})
    options = upload_and_promote(files="other/*", base_dir="out", promotes=False)
    assert ends_in_plugin_error(job.with_plugin(options).run("post-command"), "base_dir")


def test_a_missing_phase_is_a_plugin_error(jobs):
    job = jobs()
    done = subprocess.run(
        [sys.executable, "-B", job.plugin / "artifacts.py"],
        cwd=job.workspace,
        env=job.env,
        capture_output=True,
        text=True,
        check=False,
    )
    outcome = Outcome(done.returncode, done.stdout, done.stderr)
    assert ends_in_plugin_error(outcome, "pre-command", "post-command")
