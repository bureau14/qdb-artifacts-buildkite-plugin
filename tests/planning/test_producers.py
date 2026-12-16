"""Interleave builds at job boundaries. The tests choose when the queue releases a helper."""

import pytest
import yaml
from builds import PLUGIN_COMMIT, SHAPED, artifacts_options, build_step, folders
from fakes import BuildAgent

from lib import ArtifactsError, layout
from lib.codec import decoded, encoded
from lib.job import Build
from lib.layout import Folder
from lib.planning.plan_step import plan_step
from lib.planning.records import SHARED_AFTER


def writers(builds):
    """Count submissions even if a second job would find its folder already promoted."""
    return [
        (b.id, step["key"])
        for b in builds
        for step in b.steps
        if (options := artifacts_options(step)) and (options.upload or options.promote)
    ]


def start_request(world, project):
    parent = world.start(project, "master", None, {})
    assert world.advance(parent)
    trigger = world.next_step(parent)
    return parent, trigger, world.start_child(parent, trigger)


def start_wait(world, waiter, producer):
    """Suspend the real trigger before the helper runs its only command."""
    trigger = world.next_step(waiter)
    assert trigger["trigger"] == waiter.project
    assert trigger["build"]["env"] == {"SNAPSHOT_WAIT_FOR": producer.id}
    assert trigger["soft_fail"] and not trigger.get("async")
    helper = world.start_child(waiter, trigger)
    assert (helper.commit, helper.branch) == (waiter.commit, waiter.branch)
    assert helper.started > producer.started
    assert len(helper.steps) == 1
    # Only the producer's group puts the helper behind the job that records failures.
    assert helper.steps[0]["concurrency_group"] == f"snapshot/finish/{producer.id}"
    return trigger, helper


@pytest.mark.parametrize("order", ["arrival", "reverse"])
def test_overlapping_requests_share_one_producer(worlds, shape, order):
    """Pause after matrix submission but before any promotion, in both planning orders."""
    # Every parent gets a child even when another child produces everything it needs.
    #
    # 1. Start independent parents that can request different subsets of the same key.
    # 2. Plan two children before any writer runs and add a third request during production.
    # 3. Finish the producer and release the helpers before the parents download.

    # 1. start independent parents
    matrix, steps = shape
    world = worlds({"app": ("core",), "tools": ("core",), "docs": ("core",), "core": ()}, *shape)
    world.projects["app"].variants = matrix[:1]
    world.commit("app")
    requests = [start_request(world, p) for p in ("app", "tools")]
    children = [child for _, _, child in requests]
    producer, waiter = children if order == "arrival" else reversed(children)

    # 2. plan two children
    assert world.advance(producer)
    assert world.advance(waiter)
    expected = writers([producer])
    assert expected and writers(children) == expected
    requests.append(start_request(world, "docs"))
    later = requests[-1][2]
    assert world.advance(later)
    waits = [(b, *start_wait(world, b, producer)) for b in (waiter, later)]
    # No job polls, submits work or finishes a waiting build during a simulated hour.
    for _ in range(60):
        world.now += 60
        for b, _, _ in waits:
            assert not world.advance(b)
            assert "snapshot-outcome" not in world.agents.meta_data[b.id]
            assert "snapshot-promotes" not in world.agents.meta_data[b.id]

    # 3. finish the producer
    world.play(producer)
    for b, trigger, helper in waits:
        world.play(helper)
        world.finish_child(b, trigger)
        resumed = world.next_step(b)
        assert resumed["key"] == f"snapshot-wait-{producer.id}"
        assert PLUGIN_COMMIT in next(iter(resumed["plugins"][0]))
        assert artifacts_options(resumed).plan_again
        assert world.play(b).state == "passed"
        assert world.agents.meta_data[b.id]["snapshot-outcome"] == "reused"
    for parent, trigger, child in requests:
        assert world.finish_child(parent, trigger) == "passed"
        assert world.play(parent).state == "passed"
        downloads = [d for d in world.downloads if d.build is parent]
        assert downloads and all(d.made_by == producer.id for d in downloads)
    assert writers(world.builds_of("core")) == expected
    compiled = [c.folder for c in world.compiled if c.build.project == "core"]
    assert sorted(compiled) == sorted(folders(matrix, steps))


def test_upload_only_roots_do_not_compete(worlds, shape):
    """Check that an unpromoted capture cannot fulfill another request."""
    matrix, steps = shape
    world = worlds({"core": ()}, *shape)
    # Build the template from uploads alone. The usual check step would promote notes.
    uploads = [build_step("core", v, [], step=s, promotes=False) for v in matrix for s in steps]
    files = {
        ".buildkite/steps.yml": yaml.safe_dump({"steps": uploads}),
        ".buildkite/pipeline.py": SHAPED,
    }
    commit = world.hosting.commit("core", files)
    roots = [world.start("core", "master", commit, {}) for _ in range(2)]
    # Neither request has executed a writer when the other submits its matrix.
    for b in roots:
        assert world.advance(b)
        assert len(writers([b])) == len(uploads)
        assert not any("trigger" in step for step in b.steps)
    key = world.plan(roots[0]).projects["core"].key
    assert layout.producer("", "core", key) not in world.store.objects


@pytest.mark.parametrize("side", ["producer", "waiter"])
@pytest.mark.parametrize("marker", ["missing", "wrong"])
def test_an_incompatible_runner_cannot_start_a_helper(worlds, side, marker):
    world = worlds({"core": ()})
    producer, waiter = (world.start("core", "master", None, {}) for _ in range(2))
    assert world.advance(producer)
    build = producer if side == "producer" else waiter
    meta = world.agents.meta_data[build.id]
    if marker == "missing":
        del meta["snapshot-wait-group"]
    else:
        meta["snapshot-wait-group"] = "snapshot/finish/another"
    assert world.play(waiter).state == "failed"
    assert not world.agents.uploads[waiter.id]
    assert not world.records()


@pytest.mark.parametrize("invalid", ["json", "uuid", "zero", "boolean"])
def test_an_invalid_claim_cannot_authorize_production(worlds, invalid):
    world = worlds({"core": ()})
    producer = world.start("core", "master", None, {})
    assert world.advance(producer)
    claim = layout.producer("", "core", world.plan(producer).projects["core"].key)
    corrupt = {
        "json": b"{",
        "uuid": encoded(Build("wrong", producer.number, producer.url)),
        "zero": encoded(Build(producer.id, 0, producer.url)),
        "boolean": encoded(Build(producer.id, True, producer.url)),
    }
    world.store.put(claim, corrupt[invalid], "application/json")
    checked = []
    world.producer_finished = lambda project, build: checked.append(build)
    other = world.build("core")
    assert other.state == "failed" and not checked
    assert not world.agents.uploads[other.id] and not world.records()
    assert world.store.objects[claim] == corrupt[invalid]


@pytest.mark.parametrize("early", ["passed", "failed"])
def test_an_early_helper_exit_does_not_release_a_live_producer(worlds, early):
    """Reject a second wait for the same producer even if the helper passed."""
    # The producer remains live throughout this schedule.
    #
    # 1. Suspend another build behind the producer.
    # 2. End the helper early and check that the continuation stops without submitting jobs.

    # 1. suspend another build
    world = worlds({"core": ()})
    producer, waiter = (world.start("core", "master", None, {}) for _ in range(2))
    assert world.advance(producer) and world.advance(waiter)
    trigger, helper = start_wait(world, waiter, producer)

    # 2. end the helper early
    if early == "failed":
        world.record_outcome(helper, helper.steps[0], "hard_failed")
    else:
        world.play(helper)
    world.finish_child(waiter, trigger)
    assert world.play(waiter).state == "failed"
    # The first upload contained the helper trigger and continuation. A second would loop.
    assert len(world.agents.uploads[waiter.id]) == 1
    assert waiter.children == [helper] and not writers([waiter])
    assert not world.records()


def test_an_interrupted_submission_is_not_a_shared_hard_failure(worlds, monkeypatch):
    """Stop the plan after it sets its outcome but before the agent receives any jobs."""
    world = worlds({"core": ()})
    producer, other = (world.start("core", "master", None, {}) for _ in range(2))

    def interrupt(agent, document):
        raise SystemExit

    # A process exit bypasses the plan step's error handler.
    with monkeypatch.context() as patch:
        patch.setattr(BuildAgent, "pipeline_upload", interrupt)
        with pytest.raises(SystemExit):
            world.advance(producer)
    assert world.agents.meta_data[producer.id]["snapshot-outcome"] == "built"
    assert not world.agents.uploads[producer.id]
    world.record_outcome(producer, producer.steps[0], "hard_failed")

    # Record late enough to share a hard failure. Only the empty outcome rules it out.
    world.now += SHARED_AFTER + 1
    assert world.play(producer).state == "failed"
    (record,) = world.records()
    assert record.failed and all(f.outcome == "" for f in record.failed)
    assert world.play(other).state == "passed"
    assert writers([other])


@pytest.mark.parametrize("stop", ["lost-reply", "canceled", "partial", "hard-failure", "finished"])
def test_stopped_producer_leaves_only_unfinished_work(worlds, shape, stop):
    """Resume two waiters when the producer stops early, fails or finishes its work."""
    # Only missing folders can pass to a successor, and a shared failure can prevent retry.
    #
    # 1. Pause a producer and two waiting builds before the first promotion.
    # 2. Stop the producer and interleave the two status checks to force a stale write.
    # 3. Check the original failure or the single successor's work and a fresh request.

    # 1. pause a producer
    matrix, steps = shape
    world = worlds({"core": ()}, *shape)
    producer, first, second = (world.start("core", "master", None, {}) for _ in range(3))
    if stop == "lost-reply":
        put = world.store.put_if_version

        def lose_reply(key, body, content_type, *, etag):
            won = put(key, body, content_type, etag=etag)
            if won and body == encoded(producer.info):
                raise ArtifactsError("lost conditional write response")
            return won

        world.store.put_if_version = lose_reply
        assert world.advance(producer)
        world.store.put_if_version = put
        # On replay the claim cannot tell us whether the first attempt already submitted jobs.
        assert world.plan_step_run(producer, producer.steps[0], "plan", plan_step) == "hard_failed"
        assert not writers([producer])
    else:
        assert world.advance(producer)
    key = world.plan(producer).projects["core"].key
    claim = layout.producer("", "core", key)
    assert world.store.objects[claim] == encoded(producer.info)
    waits = []
    for b in (first, second):
        assert world.advance(b)
        waits.append((b, *start_wait(world, b, producer)))

    # 2. stop the producer
    all_folders = folders(matrix, steps)
    if stop == "partial":
        while not any(world.made("core", key, f) for f in all_folders):
            assert world.advance(producer)
    if stop == "hard-failure":
        # Both roots must predate the failure by more than SHARED_AFTER to share it.
        world.now += SHARED_AFTER + 1
        world.broken.add(("core", Folder(matrix[0], steps[0])))
        world.play(producer)
        world.broken.clear()
    elif stop != "finished":
        producer.canceled = True
    for b, trigger, helper in waits:
        world.play(helper)
        world.finish_child(b, trigger)
    done = {f for f in all_folders if world.made("core", key, f)}
    finished = world.producer_finished

    def after_read(project, owner):
        world.producer_finished = finished
        # Planning reads manifests before competing. The status lookup comes between
        # reading the claim and replacing it, so either observation can now go stale.
        if stop == "finished":
            world.play(producer)
        else:
            assert world.advance(second)
        return finished(project, owner)

    world.producer_finished = after_read
    assert world.advance(first)
    world.producer_finished = finished

    # 3. check the original failure or the single successor
    if stop == "hard-failure":
        assert world.play(first).state == world.play(second).state == "failed"
        assert [r.shared_with for r in world.records() if r.shared_with] == [producer.info] * 2
        assert not writers([first, second])
    elif stop == "finished" or done == all_folders:
        assert world.play(first).state == world.play(second).state == "passed"
        assert not writers([first, second])
    else:
        assert decoded(Build, world.store.objects[claim]) == second.info
        assert not writers([first])
        trigger, helper = start_wait(world, first, second)
        world.play(second)
        world.play(helper)
        world.finish_child(first, trigger)
        assert world.play(first).state == "passed"
        compiled = [c.folder for c in world.compiled if c.build is second]
        assert sorted(compiled) == sorted(all_folders - done)
    # A root started after the failure can retry the folders both waiters had to leave.
    fresh = world.build("core")
    assert fresh.state == "passed"
    assert bool(writers([fresh])) == (stop == "hard-failure")
    assert all(world.made("core", key, f) for f in all_folders)


@pytest.mark.parametrize("choice", ["override", "rebuild"])
def test_same_commit_different_keys_progress_independently(worlds, shape, choice):
    """Submit two matrices at one commit and fail only the first."""
    # Both builds reach a continuation after building different inputs.
    #
    # 1. Choose distinct dependency keys at the same project commit.
    # 2. Submit the second matrix before the first producer runs a job.
    # 3. Trace downloads to the child builds to catch reuse across distinct keys.

    # 1. choose distinct dependency keys
    world = worlds({"app": ("core",), "core": ()}, *shape)
    world.commit("core", "other")
    # A forced rebuild includes the plan ID in core's key even without a ref change.
    env = {"SNAPSHOT_REFS": "core=other"} if choice == "override" else {"SNAPSHOT_REBUILD": "all"}
    first = world.start("app", "master", None, {})
    second = world.start("app", "master", first.commit, env)

    # 2. submit the second matrix
    for b in (first, second):
        assert world.advance(b)
        assert world.next_step(b)["trigger"] == "core"
        assert world.advance(b)
        # This continuation can submit a matrix, so it must not be replayable after takeover.
        assert world.next_step(b)["retry"]["manual"] is False
        assert world.advance(b) and writers([b])
        claim = layout.producer("", "app", world.plan(b).projects["app"].key)
        assert world.store.objects[claim] == encoded(b.info)
    assert not [c for c in world.compiled if c.build.project == "app"]
    matrix, steps = shape
    world.broken.add(("app", Folder(matrix[0], steps[0])))
    assert world.play(first).state == "failed"
    world.broken.clear()
    assert world.play(second).state == "passed"

    # 3. trace downloads to the child builds
    assert world.plan(first).projects["core"].key != world.plan(second).projects["core"].key
    for b in (first, second):
        assert {d.made_by for d in world.downloads if d.build is b} == {b.children[0].id}
    assert [r.build for r in world.records()] == [first.info]


def test_a_root_resumes_its_pinned_plan_after_waiting_for_a_child(worlds, shape):
    """Race two continuations and move the waiting root's branch before it resumes."""
    # The dependent and the independent root start with identical inputs.
    #
    # 1. Start both dependency triggers before any folder is made.
    # 2. Let the child win, then move the branch while the root waits.
    # 3. Verify reuse without republishing latest files for an obsolete commit.

    # 1. start both dependency triggers
    world = worlds({"top": ("app",), "app": ("core",), "core": ()}, *shape)
    parent, trigger, child = start_request(world, "top")
    root = world.start("app", "master", None, {})
    assert world.advance(child) and world.advance(root)
    pinned = world.plan(root)
    for b in (child, root):
        assert world.next_step(b)["trigger"] == "core"
        assert world.advance(b)

    # 2. let the child win
    assert world.advance(child) and writers([child])
    assert world.advance(root)
    waiting, helper = start_wait(world, root, child)
    world.play(child)
    # Moving app tests latest-file publication. Moving core exposes a fresh dependency
    # lookup even if the waiter keeps its original app checkout.
    world.commit("app")
    world.commit("core")
    newer = world.build("app")
    assert newer.state == "passed"
    world.play(helper)
    world.finish_child(root, waiting)

    # 3. verify reuse
    assert world.play(root).state == "passed" and not writers([root])
    assert world.plan(root) == pinned
    assert world.finish_child(parent, trigger) == "passed"
    assert world.play(parent).state == "passed"
    assert {d.made_by for d in world.downloads if d.build is parent} == {child.id}
    latest = world.plan(newer).projects["app"].key
    for folder in folders(*shape):
        assert world.latest("app", "refs/heads/master", folder) == latest
