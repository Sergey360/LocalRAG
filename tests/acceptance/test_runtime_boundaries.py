"""Independent clock/shutdown checks where wall-clock HTTP is insufficient."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from localrag.domain.errors import ServiceError
from localrag.runtime.server import ServerRuntime
from localrag.runtime.settings import ServerSettings


def runtime():
    provider = SimpleNamespace(model_backend=SimpleNamespace(model_key=str),
                               get_index_snapshot=lambda: {"ready": True},
                               get_ollama_models=lambda: ["gemma4:12b-it-qat"])
    return ServerRuntime(ServerSettings(max_queue_size=1), provider)


def test_readiness_cache_expires_at_sixty_seconds_without_dependency_call(monkeypatch):
    instance = runtime()
    instant = [100.0]
    # Keep asyncio deadlines on the real clock while controlling sample age.
    monkeypatch.setattr("localrag.runtime.server.time", SimpleNamespace(monotonic=lambda: instant[0]))
    calls = []

    def probe():
        calls.append(instant[0])
        return [instance.default_model]

    async def scenario():
        instance.provider.get_ollama_models = probe
        await instance.start(skip=True)
        try:
            instance.stop_monitor.set()
            await asyncio.wait_for(instance.background[-1], 2)
            await asyncio.to_thread(instance.refresh_inventory)
            instant[0] = 159.9
            assert instance.ready()
            instant[0] = 159.999
            assert instance.ready()
            instant[0] = 160.0
            assert not instance.ready()
            instant[0] = 160.001
            assert not instance.ready()
            assert calls == [100.0]
            await asyncio.to_thread(instance.refresh_inventory)
            assert instance.ready()
            assert calls == [100.0, 160.001]
        finally:
            await instance.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("new_available", [False, True])
def test_delayed_inventory_cannot_overwrite_a_newer_result(new_available):
    instance = runtime()
    instance.startup_done = True
    started, release = threading.Event(), threading.Event()
    model = instance.default_model

    def delayed():
        started.set()
        assert release.wait(5)
        return [] if new_available else [model]

    instance.provider.get_ollama_models = delayed
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            older = pool.submit(instance.refresh_inventory)
            try:
                assert started.wait(2)
                instance.provider.get_ollama_models = lambda: [model] if new_available else []
                instance.refresh_inventory()
                assert instance.ready() is new_available
            finally:
                release.set()
            older.result(timeout=2)
            assert instance.ready() is new_available
    finally:
        instance.executor.pool.shutdown(wait=True)
        instance.jobs.pool.shutdown(wait=True)


def test_foreground_inventory_from_previous_lifespan_cannot_restore_readiness():
    instance = runtime()
    model = instance.default_model
    first_poll = threading.Event()
    old_started, old_release = threading.Event(), threading.Event()
    new_started, new_release = threading.Event(), threading.Event()

    def empty():
        first_poll.set()
        return []

    def held(started, release):
        started.set()
        assert release.wait(5)
        return [model]

    async def scenario():
        instance.provider.get_ollama_models = empty
        await instance.start(skip=True)
        try:
            assert await asyncio.to_thread(first_poll.wait, 2)
            instance.provider.get_ollama_models = lambda: held(old_started, old_release)
            old = asyncio.create_task(asyncio.to_thread(instance.refresh_inventory))
            assert await asyncio.to_thread(old_started.wait, 2)
            await instance.close()
            instance.provider.get_ollama_models = lambda: held(new_started, new_release)
            await instance.start(skip=True)
            assert await asyncio.to_thread(new_started.wait, 2)
            old_release.set()
            assert await old == [model]
            assert not instance.ready()
        finally:
            old_release.set()
            new_release.set()
            if not instance.closed:
                await instance.close()

    asyncio.run(scenario())


def test_monitor_invalidates_and_recovers_on_fifteen_second_schedule(monkeypatch):
    instance = runtime()
    model = instance.default_model
    observations = []
    real_wait = asyncio.wait_for

    def probe():
        if len(observations) == 1:
            raise RuntimeError("offline")
        return [model]

    async def advance(waiter, timeout):
        observations.append((timeout, instance.ready()))
        if len(observations) >= 3:
            instance.stop_monitor.set()
            return await waiter
        # Expire the wait deterministically without sleeping or changing the loop clock.
        return await real_wait(waiter, timeout=0)

    async def scenario():
        instance.provider.get_ollama_models = probe
        monkeypatch.setattr(asyncio, "wait_for", advance)
        await instance.start(skip=True)
        try:
            await real_wait(instance.background[-1], timeout=3)
            assert observations == [(15, True), (15, False), (15, True)]
        finally:
            await instance.close()

    asyncio.run(scenario())


def test_graceful_close_waits_for_timed_out_sync_inference_before_restart(monkeypatch):
    instance = runtime()
    started, release = threading.Event(), threading.Event()
    shutting_down = threading.Event()
    physical_calls = []

    def invoke(name):
        physical_calls.append(name + "_start")
        try:
            if name == "old":
                started.set()
                assert release.wait(5)
            return name
        finally:
            physical_calls.append(name + "_finish")

    async def scenario():
        await instance.start(skip=True)
        await asyncio.to_thread(instance.refresh_inventory)
        assert instance.ready()
        old_pool = instance.executor.pool
        shutdown = old_pool.shutdown

        def observe_shutdown(*args, **kwargs):
            shutting_down.set()
            return shutdown(*args, **kwargs)

        monkeypatch.setattr(old_pool, "shutdown", observe_shutdown)
        task = asyncio.create_task(instance.executor.run(lambda: invoke("old"), timeout=0.1))
        closing = None
        try:
            assert await asyncio.to_thread(started.wait, 1)
            with pytest.raises(ServiceError) as error:
                await task
            assert error.value.status == 504
            closing = asyncio.create_task(instance.close())
            assert await asyncio.to_thread(shutting_down.wait, 2)
            assert not closing.done() and not instance.closed
            assert not instance.ready()
            assert instance.gate.queries == 1
            with pytest.raises(ServiceError) as rejected:
                await instance.query(SimpleNamespace(top_k=1, model_fields_set=set(), question="stop"), "shutdown")
            assert (rejected.value.status, rejected.value.code) == (503, "index_not_ready")
            assert instance.gate.queries == 1
            with pytest.raises(ServiceError):
                instance.gate.admit_admin()
            assert physical_calls == ["old_start"]
        finally:
            release.set()
            await asyncio.wait_for(closing or instance.close(), timeout=3)
        assert instance.closed and instance.gate.queries == 0
        assert physical_calls == ["old_start", "old_finish"]
        await instance.start(skip=True)
        try:
            assert instance.executor.pool is not old_pool
            assert await instance.executor.run(lambda: invoke("fresh"), timeout=1) == "fresh"
            assert physical_calls == ["old_start", "old_finish", "fresh_start", "fresh_finish"]
        finally:
            await instance.close()

    asyncio.run(scenario())
