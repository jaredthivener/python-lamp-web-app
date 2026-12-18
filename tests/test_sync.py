"""
Checks for how a replica stays level with the others and with its own open pages: the
streams, the catch-up that reads the database, the loop that runs it, and shutdown.
"""

import asyncio
import logging
import time

import pytest
from fastapi import HTTPException

import main

DOWN = OSError("connection refused")


@pytest.fixture
def hub(store, monkeypatch):
    """main's module state pointed at a fresh store and hub"""
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "hub", main.Hub())
    return main.hub


def calls_to(monkeypatch, obj, name):
    """Wraps obj.name to record its arguments, and returns the record"""
    real, calls = getattr(obj, name), []

    def wrapper(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(obj, name, wrapper)
    return calls


async def until(condition, seconds=5):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


async def heard(stream, seconds=5):
    return await asyncio.wait_for(anext(stream), seconds)


# -- the streams ------------------------------------------------------------------


def test_an_idle_stream_notices_people_arriving_and_leaving(hub, store, monkeypatch):
    monkeypatch.setattr(main, "STREAM_WAKE_SECONDS", 0.2)

    async def scenario():
        hub.publish(store.snapshot())
        first, second = hub.subscribe(), hub.subscribe()
        assert (await heard(first)).viewers == 1

        # Nothing is published from here on, so the first stream, now waiting, can only
        # find out by looking again
        waiting = asyncio.create_task(heard(first))
        await asyncio.sleep(
            0.05
        )  # long enough for it to be waiting, not for it to look
        assert (await heard(second)).viewers == 2
        assert (await waiting).viewers == 2

        waiting = asyncio.create_task(heard(first))
        await asyncio.sleep(0.05)
        await second.aclose()
        assert (await waiting).viewers == 1
        await first.aclose()
        assert hub.viewers == 0

    asyncio.run(scenario())


def test_a_pull_reaches_an_open_stream_at_once_not_at_its_next_wake_up(
    hub, store, monkeypatch
):
    monkeypatch.setattr(main, "STREAM_WAKE_SECONDS", 60)

    async def scenario():
        base = store.snapshot()
        hub.publish(base)
        stream = hub.subscribe()
        await heard(stream)

        waiting = asyncio.create_task(heard(stream, seconds=2))
        await asyncio.sleep(0.05)  # it is now waiting, and will for a minute
        hub.publish(base.model_copy(update={"lifetime": 1}))
        assert (await waiting).lifetime == 1
        await stream.aclose()

    asyncio.run(scenario())


def test_a_stream_says_nothing_until_there_is_something_new(hub, store, monkeypatch):
    monkeypatch.setattr(main, "STREAM_WAKE_SECONDS", 0.01)

    async def scenario():
        hub.publish(store.snapshot())
        stream = hub.subscribe()
        await heard(stream)
        with pytest.raises(TimeoutError):  # many wake-ups, and nothing to send
            await heard(stream, seconds=0.2)

    asyncio.run(scenario())


def test_a_slow_client_skips_to_the_latest_state_instead_of_queueing(hub, store):
    async def scenario():
        base = store.snapshot()
        hub.publish(base)
        stream = hub.subscribe()
        assert (await heard(stream)).lifetime == 0

        for n in (1, 2, 3):  # three pulls while this client was not reading
            hub.publish(base.model_copy(update={"lifetime": n}))

        assert (await heard(stream)).lifetime == 3
        with pytest.raises(TimeoutError):  # 1 and 2 were not kept for it
            await heard(stream, seconds=0.1)

    asyncio.run(scenario())


def test_a_stream_counts_everyone_watching_not_just_this_replica(hub, store):
    async def scenario():
        hub.publish(store.snapshot())
        hub.elsewhere = 3
        stream = hub.subscribe()
        assert (await heard(stream)).viewers == 4
        await stream.aclose()

    asyncio.run(scenario())


# -- catching up with the other replicas ----------------------------------------------


def test_a_replica_with_nothing_to_tell_and_no_reason_to_look_does_not_ask(
    hub, store, monkeypatch
):
    pulses = calls_to(monkeypatch, store, "pulse")

    assert asyncio.run(main.catch_up()) is False

    assert pulses == []
    assert hub.snapshot is None
    assert hub.checked_at == float("-inf")


def test_catching_up_reports_the_viewers_here_and_learns_the_lamp_and_the_room(
    hub, store, monkeypatch
):
    store.pulse("another-replica", 3)
    hub.viewers = 2

    before = time.monotonic()
    assert asyncio.run(main.catch_up()) is True

    assert hub.reported == 2
    assert hub.elsewhere == 3
    assert hub.snapshot is not None
    assert before <= hub.checked_at <= time.monotonic()
    assert store.pulse("asking", 0)[1] == 5


def test_a_lamp_nobody_has_pulled_is_not_read_again(hub, store, monkeypatch):
    snapshots = calls_to(monkeypatch, store, "snapshot")
    hub.viewers = 1

    async def scenario():
        await main.catch_up()
        await main.catch_up()
        assert len(snapshots) == 1  # the first read, and nothing changed since

        store.toggle()  # a pull on another replica
        await main.catch_up()
        assert len(snapshots) == 2
        assert hub.snapshot.is_on is True

    asyncio.run(scenario())


def test_a_replica_whose_last_viewer_left_takes_its_count_back_once(
    hub, store, monkeypatch
):
    pulses = calls_to(monkeypatch, store, "pulse")
    hub.viewers = 2

    async def scenario():
        assert await main.catch_up() is True
        hub.viewers = 0
        assert await main.catch_up() is True  # tells the database it has none now
        assert hub.reported == 0
        assert await main.catch_up() is False  # and then has nothing more to say

    asyncio.run(scenario())
    assert [viewers for _, viewers in pulses] == [2, 0]


def test_the_room_never_counts_fewer_people_elsewhere_than_none(
    hub, store, monkeypatch
):
    # The database's count can lag this replica's own: it must not go negative
    monkeypatch.setattr(store, "pulse", lambda replica, viewers: (None, 0))
    hub.viewers = 2
    hub.snapshot = store.snapshot()

    asyncio.run(main.catch_up())

    assert hub.elsewhere == 0


def test_a_failed_catch_up_is_not_recorded_as_a_check(hub, store, monkeypatch):
    def down(*_):
        raise DOWN

    monkeypatch.setattr(store, "pulse", down)

    with pytest.raises(OSError):
        asyncio.run(main.catch_up(idle_too=True))

    assert hub.checked_at == float("-inf")


# -- answering a request from what this replica knows -------------------------------


def test_a_replica_that_has_seen_nothing_asks_the_database_once_a_second_at_most(
    hub, store, monkeypatch
):
    attempts, state = [], {"down": True}
    real_pulse = store.pulse

    def pulse(replica, viewers):
        attempts.append(1)
        if state["down"]:
            raise DOWN
        return real_pulse(replica, viewers)

    monkeypatch.setattr(store, "pulse", pulse)

    async def refused():
        with pytest.raises(HTTPException) as refusal:
            await main.current_snapshot()
        return refusal.value.status_code, refusal.value.detail

    async def scenario():
        for _ in range(3):
            assert await refused() == (503, "The lamp is unreachable right now")
        assert len(attempts) == 1  # one request tried; the others were told no at once

        hub.checked_at -= main.SYNC_SECONDS + 0.1  # a second has gone by
        assert await refused() == (503, "The lamp is unreachable right now")
        assert len(attempts) == 2

        state["down"] = False
        hub.checked_at -= main.SYNC_SECONDS + 0.1
        assert (await main.current_snapshot()).is_on is False

    asyncio.run(scenario())


def test_a_snapshot_is_served_as_a_copy_with_the_whole_room_counted(hub, store):
    hub.snapshot = store.snapshot()
    hub.viewers, hub.elsewhere = 1, 2

    served = asyncio.run(main.current_snapshot())

    assert served.viewers == 3
    assert hub.snapshot.viewers == 0


# -- the loop that keeps a replica level -------------------------------------------


def test_the_loop_warns_once_per_outage_and_says_when_the_database_is_back(
    hub, store, monkeypatch, caplog
):
    monkeypatch.setattr(main, "SYNC_SECONDS", 0.01)
    caplog.set_level(logging.INFO, logger="main")
    attempts, state = [], {"down": True}
    real_pulse = store.pulse

    def pulse(replica, viewers):
        attempts.append(1)
        if state["down"]:
            raise DOWN
        return real_pulse(replica, viewers)

    monkeypatch.setattr(store, "pulse", pulse)
    hub.viewers = 1  # someone is watching, so every pass asks

    def messages(text):
        return [r.getMessage() for r in caplog.records if text in r.getMessage()]

    async def scenario():
        loop = asyncio.create_task(main.keep_in_step())
        try:
            await until(lambda: len(attempts) >= 5)
            [warning] = messages("Database unavailable")  # not one per second
            assert "serving the last known lamp state" in warning
            assert "connection refused" in warning
            assert messages("reachable again") == []

            state["down"] = False
            await until(lambda: messages("reachable again"))
            seen = len(attempts)
            await until(lambda: len(attempts) >= seen + 5)
            assert messages("reachable again") == ["Database is reachable again"]
            assert hub.snapshot is not None

            state["down"] = True  # a second outage is announced too
            await until(lambda: len(messages("Database unavailable")) == 2)
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(scenario())


def test_an_idle_replica_checks_the_database_only_when_its_state_is_old(
    hub, store, monkeypatch
):
    monkeypatch.setattr(main, "SYNC_SECONDS", 0.01)
    pulses = calls_to(monkeypatch, store, "pulse")
    hub.checked_at = time.monotonic()  # fresh, and nobody is watching

    async def scenario():
        loop = asyncio.create_task(main.keep_in_step())
        try:
            await asyncio.sleep(0.1)
            assert pulses == []

            hub.checked_at = time.monotonic() - main.SNAPSHOT_TTL_SECONDS - 1
            await until(lambda: pulses)
            seen = len(pulses)
            await asyncio.sleep(0.1)  # that check made it fresh again
            assert len(pulses) == seen
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(scenario())


# -- shutdown ----------------------------------------------------------------------


def test_shutdown_stops_the_loop_and_takes_this_replicas_viewers_back(
    hub, store, monkeypatch
):
    stopped = []

    async def forever():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    monkeypatch.setattr(main, "keep_in_step", forever)

    async def scenario():
        async with main.lifespan(main.app):
            # let the loop start, as it has by the time a deploy ends it
            await asyncio.sleep(0)
            store.pulse(main.REPLICA, 4)
            assert store.pulse("another-replica", 0)[1] == 4
            assert stopped == []
        # Checked here: asyncio.run() cancels whatever is left when it returns, which
        # would hide a lifespan that forgot to
        assert stopped == [True]

    asyncio.run(scenario())

    assert store.pulse("another-replica", 0)[1] == 0


def test_shutdown_completes_even_if_the_database_cannot_be_told(
    hub, store, monkeypatch
):
    def down(*_):
        raise DOWN

    monkeypatch.setattr(store, "leave", down)

    async def scenario():
        async with main.lifespan(main.app):
            pass

    asyncio.run(scenario())  # a deploy must not hang or fail on a database that is gone
