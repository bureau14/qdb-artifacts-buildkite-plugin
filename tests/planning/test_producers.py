"""Interleave builds at job boundaries. The tests choose when the queue releases a helper."""

import pytest
from builds import PLUGIN_COMMIT, artifacts_options, folders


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
