"""On demand: started on use or warm-up, kept while used, stopped after the idle time, each use
restarting the clock; a failed start is reported and tried again on the next use."""

import asyncio

from mei.ops.runtime import OnDemandResource


def resource(idle_s=0.2, fail=0):
    log: list[str] = []
    attempts = [0]

    async def start():
        attempts[0] += 1
        await asyncio.sleep(0.05)
        if attempts[0] <= fail:
            raise RuntimeError("no GPU")
        log.append("start")
        return f"engine{attempts[0]}"

    async def stop(value):
        log.append(f"stop {value}")
    return OnDemandResource("test", start, stop, idle_s), log


async def test_started_on_use_and_stopped_after_idle():
    od, log = resource()
    assert od.ready is None
    assert await od.get() == "engine1" and od.ready == "engine1"
    await asyncio.sleep(0.3)
    assert od.ready is None and log == ["start", "stop engine1"]
    assert await od.get() == "engine2"  # used again: started again
    await od.close()


async def test_each_use_restarts_the_idle_clock():
    od, log = resource(idle_s=0.2)
    await od.get()
    for _ in range(4):
        await asyncio.sleep(0.1)
        await od.get()
    assert log == ["start"]  # 0.5 s in use, never 0.2 s idle
    await asyncio.sleep(0.3)
    assert log == ["start", "stop engine1"]


async def test_warm_starts_ahead_without_waiting_and_shares_one_start():
    od, log = resource()
    od.warm()
    assert od.ready is None  # starting, not up yet
    values = await asyncio.gather(od.get(), od.get())
    assert values == ["engine1", "engine1"] and log == ["start"]
    await od.close()
    assert log == ["start", "stop engine1"] and od.ready is None


async def test_a_failed_start_is_reported_and_the_next_use_tries_again():
    od, _ = resource(fail=1)
    od.warm()
    await asyncio.sleep(0.1)
    assert od.ready is None and od.error == "no GPU"
    assert await od.get() == "engine2" and od.error == ""
    await od.close()


async def test_closing_while_starting_leaves_nothing_running():
    od, log = resource()
    od.warm()
    await od.close()
    await asyncio.sleep(0.1)
    assert od.ready is None and log == []


async def test_close_racing_with_get_never_leaks_resource():
    started = asyncio.Event()
    release_start = asyncio.Event()
    stopped: list[str] = []

    async def start():
        started.set()
        await release_start.wait()
        return "engine1"

    async def stop(value):
        stopped.append(value)

    od = OnDemandResource("test", start, stop, 10.0)
    getter = asyncio.create_task(od.get())
    await started.wait()
    closer = asyncio.create_task(od.close())
    await asyncio.sleep(0.02)
    release_start.set()
    await closer
    getter.cancel()
    try:
        await getter
    except asyncio.CancelledError:
        pass
    assert od.ready is None
    assert stopped == [] or stopped == ["engine1"]


async def test_concurrent_get_waits_for_close_without_spinning():
    stopping = asyncio.Event()
    release_stop = asyncio.Event()
    calls = 0

    async def start():
        nonlocal calls
        calls += 1
        return f"engine{calls}"

    async def stop(_value):
        stopping.set()
        await release_stop.wait()

    od = OnDemandResource("test", start, stop, 10.0)
    assert await od.get() == "engine1"
    closer = asyncio.create_task(od.close())
    await stopping.wait()
    # A concurrent get() must suspend on _not_closing rather than restarting while close() runs.
    getter = asyncio.create_task(od.get())
    await asyncio.sleep(0.02)
    assert calls == 1 and not getter.done()
    release_stop.set()
    await closer
    assert await getter == "engine2" and calls == 2
    await od.close()
