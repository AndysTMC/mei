"""Composition root: wires the store, providers, engine, and D-Bus service, and runs until stopped."""

import asyncio
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from pathlib import Path

import httpx
from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

from mei.domain.constants import JournalLimits
from mei.domain.ports import ScreenLockTarget, SecretStore
from mei.ops import runtime as background
from mei.lifecycle import legacy
from mei.tools.base import App, Env
from mei.tools.builtin.catalog import default_registry
from mei.tools.computer import jail as computer_jail
from mei.tools.computer.controller import Desktop, DesktopError
from mei.agent.engine import Engine
from mei.tools.os import apps as desktop_apps
from mei.tools.os.gsettings import GSETTINGS, GSettingsCli
from mei.tools.os.notify import BusNotifier
from mei.tools.os.pdf import PdfPages, PdfToText
from mei.tools.os.media import Mpris
from mei.tools.sandbox.runner import Sandbox
from mei.channels.dbus.screen import fanout_lock, watch_lock
from mei.tools.os.status import SystemStatus
from mei.tools.os.sound import WPCTL, Wpctl
from mei.channels.dbus import dbus_patch
from mei.channels.dbus.service import RUNTIME_VERSION, RuntimeService
from mei.ops.logging import redact
from mei.ops.runtime import cache_home, data_dir, data_home, user_dirs
from mei.protocol import Envelope, ProviderConfig, provider_config
from mei.models import factory
from mei.models.transport import catalog as models
from mei.models.base import ChatTurn, ModelRequest, Provider, ProviderError, TextDelta
from mei.models.factory import label_of
from mei.models.transport.http import make_clients
from mei.models.providers.profiles import PROFILES
from mei.memory.secrets.keyring import KeyringLocked, KeyringSecretStore, KeyringUnavailable
from mei.lifecycle.setup import Probes, Setup
from mei.memory.store import repo
from mei.memory.store.db import Store, iso_now, new_id
from mei.channels.voice import jail as voice_jail
from mei.agent.events import EventBus

log = logging.getLogger("mei.app")

EXIT_LOCKED = 75  # EX_TEMPFAIL: another instance owns the data directory
USER_AGENT = f"Mei/{RUNTIME_VERSION} (+https://github.com/AndysTMC/Mei)"


def key_lookup(secrets: SecretStore):
    async def key_for(provider_id: str) -> str:
        label = PROFILES[provider_id].label if provider_id in PROFILES else provider_id
        try:
            return await secrets.lookup_provider_key(provider_id) or ""
        except KeyringLocked:
            raise ProviderError(f"{label}: the keyring is locked. Unlock it, then try again.") from None
        except KeyringUnavailable as e:
            log.warning("keyring unavailable: %s", e)
            return ""

    return key_for


def provider_factory(client: httpx.AsyncClient, key_for, *, local_client: httpx.AsyncClient | None = None,
                     store: Store | None = None):
    configured_url: Callable[[str], str] | None = None
    if store is not None:
        def configured_url_for(provider_id: str, _store: Store = store) -> str:
            _revision, config = repo.get_config(_store)
            saved = config.providers.get(provider_id)
            return saved.url if saved is not None else ""
        configured_url = configured_url_for

    async def make(cfg: ProviderConfig) -> Provider:
        return await factory.build(
            cfg, client, key_for, local_client=local_client,
            configured_url=configured_url,
        )

    return make


def model_lister(store: Store, client: httpx.AsyncClient, key_for, *, local_client: httpx.AsyncClient | None = None):
    def _configured_url(provider_id: str) -> str:
        _revision, config = repo.get_config(store)
        configured = config.providers.get(provider_id)
        return configured.url if configured else ""

    async def list_for(provider_id: str, url: str) -> dict:
        label = PROFILES[provider_id].label if provider_id in PROFILES else provider_id
        mismatch = {
            "models": [], "requires_key": False, "from_fallback": False,
            "error": f"Save this endpoint in Settings first: Mei sends your {label} key only to the "
                     "endpoint saved there.",
        }
        if not models.credential_allowed(provider_id, url, _configured_url(provider_id)):
            return mismatch
        try:
            api_key = (await key_for(provider_id) or "").strip()
            # Re-verify endpoint origin AFTER awaiting keyring lookup so concurrent Settings edits
            # cannot attach a rotated key to an outdated URL (SEC-102).
            if not models.credential_allowed(provider_id, url, _configured_url(provider_id)):
                return mismatch
            result = await models.list_models(client, provider_id, url=url, api_key=api_key,
                                              local_client=local_client)
        except ProviderError as e:
            return {"models": [], "requires_key": False, "from_fallback": False, "error": redact(str(e))}
        return {"models": result.models, "requires_key": result.requires_key, "from_fallback": result.from_fallback}

    return list_for


TEST_PROMPT = "Reply with the single word OK."
TEST_TIMEOUT_S = 45
RETENTION_EVERY_S = JournalLimits.RETENTION_EVERY_S


def provider_tester(store: Store, make: Callable[[ProviderConfig], Awaitable[Provider]]):
    """One short request to a configured provider, for the setup assistant's Test button."""

    async def test(provider_id: str) -> dict:
        _revision, config = repo.get_config(store)
        cfg = provider_config(config, provider_id or config.active)
        if not cfg.id:
            return {"ok": False, "error": "Choose a provider first.", "ms": 0}
        started, text = time.monotonic(), ""

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            provider = await make(cfg)
            async with asyncio.timeout(TEST_TIMEOUT_S), \
                    aclosing(provider.stream(ModelRequest([ChatTurn("user", TEST_PROMPT)]))) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        text += event.text
                        if len(text) > 200:
                            break  # it answers; that's all the test needs to know
        except ProviderError as e:
            return {"ok": False, "error": redact(str(e)), "ms": elapsed()}
        except TimeoutError:
            return {"ok": False, "error": f"{label_of(cfg)} didn't answer within {TEST_TIMEOUT_S} seconds.",
                    "ms": elapsed()}
        if not text.strip():
            return {"ok": False, "error": f"{label_of(cfg)} answered with no text.", "ms": elapsed()}
        return {"ok": True, "reply": text.strip()[:80], "ms": elapsed()}

    return test


def setup_probes(secrets: SecretStore) -> Probes:
    async def has_key(provider_id: str) -> bool | None:
        try:
            return bool(await secrets.lookup_provider_key(provider_id))
        except KeyringLocked:
            return None
        except KeyringUnavailable:
            return False

    return Probes(keyring=secrets.state, has_key=has_key, unlock=secrets.unlock)


APPS_FRESH_S = 30.0


def app_index() -> Callable[[], list[App]]:
    """Installed apps, rescanned at most every 30 s (installing one shows up without a restart)."""
    cache: tuple[float, list[App]] = (0.0, [])

    def current() -> list[App]:
        nonlocal cache
        if time.monotonic() - cache[0] > APPS_FRESH_S:
            cache = (time.monotonic(), desktop_apps.installed(desktop_apps.app_dirs()))
        return cache[1]

    return current


def desktop_env(bus: MessageBus, bridge: Callable) -> Env:
    """The world capabilities act on. Ports whose tools are missing stay None, and the capabilities
    that need them are left out of what the model is offered."""
    home = Path.home()
    return Env(home=home, data_dir=data_dir(), data_home=data_home(), user_dirs=user_dirs(home),
               gsettings=GSettingsCli() if os.access(GSETTINGS, os.X_OK) else None, bridge=bridge, apps=app_index(),
               launcher=desktop_apps.Launcher(bridge), notifier=BusNotifier(bus),
               extractor=PdfToText() if PdfToText.available() else None,
               volume=Wpctl() if os.access(WPCTL, os.X_OK) else None, runner=Sandbox(), cache_home=cache_home(),
               media=Mpris(bus), status=SystemStatus(home))


def pdf_pages() -> PdfPages | None:
    """The popup's PDF viewer (decision 0034): pages drawn into the runtime dir, gone at logout."""
    if not PdfPages.available():
        log.info("PDFs can't be shown in the popup: pdftoppm or pdfinfo isn't installed")
        return None
    return PdfPages(Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "mei" / "pages")


def computer_stopped(engine: Engine, reason: str, by_person: bool) -> None:
    """The worker stopped input. From the Shell (the kill switch, the chip, the Shell or Mei's extension going),
    the tasks using the computer end now, whatever the runtime was doing meanwhile (it may have been frozen)."""
    log.info("computer use stopped: %s", reason)
    if by_person:
        engine.stop_computer_use()


class KeyringTokens:
    """The screen session's restore token, in the keyring: whoever holds it can start a session with no
    dialog. A locked or missing keyring reads as no token, so the next session asks the person again."""

    NAME = "screen-session"

    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets

    async def get(self) -> str:
        try:
            return await self._secrets.lookup_secret(self.NAME) or ""
        except (KeyringLocked, KeyringUnavailable) as e:
            log.info("no screen session token: %s", e)
            return ""

    async def put(self, token: str) -> None:
        try:
            await self._secrets.store_secret(self.NAME, "Mei screen session", token)
        except (KeyringLocked, KeyringUnavailable) as e:
            log.warning("couldn't keep the screen session token (the next session will ask again): %s", e)


def desktop_controller(bus: MessageBus, bridge: Callable, *, secrets: SecretStore) -> Desktop | None:
    """Computer use, where it can run: bubblewrap, xdg-dbus-proxy and the system's Python. None otherwise."""
    missing = computer_jail.missing()
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if missing or not address:
        log.info("computer use isn't available here: %s", missing or "no session bus address")
        return None

    async def a11y_address() -> str:
        reply = await bus.call(Message(destination="org.a11y.Bus", path="/org/a11y/bus", interface="org.a11y.Bus",
                                       member="GetAddress"))
        if reply.message_type != MessageType.METHOD_RETURN:
            raise DesktopError("unavailable", "the accessibility bus isn't running")
        return str(reply.body[0])

    async def overlay(active: bool) -> None:
        shell = bridge()
        if shell is not None:
            await shell.show_overlay(active)

    async def make_way(window_id: int) -> None:
        shell = bridge()
        if shell is not None:
            await shell.make_way(window_id)

    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return Desktop(address, a11y_address, KeyringTokens(secrets), runtime / "mei",
                   overlay=overlay, make_way=make_way)


def voice_controller(engine: Engine, service_ref: Callable[[], RuntimeService | None], client: httpx.AsyncClient,
                     key_for):
    """Voice, where it can run: the local engine installed (the optional `voice` extra, imported only
    then) and bubblewrap for the worker's jail. None otherwise."""
    if not voice_jail.engine_installed() or not voice_jail.available():
        log.info("voice isn't available here (the voice engine or bubblewrap is missing)")
        return None
    from mei.channels.voice.cloud import CloudSpeech
    from mei.channels.voice.controller import VoiceController

    def emit(kind: str, payload: dict) -> None:
        service = service_ref()
        if service is not None:
            service.publish_ephemeral(Envelope(type=kind, event_id=new_id(), epoch=engine.store.epoch, at=iso_now(),
                                               required=False, payload=payload))

    # Test-only (like MEI_DATA_DIR): a recorded file instead of the microphone, and playback captured
    # to a file, so end-to-end tests never open the real microphone or play sound aloud.
    source, sink = os.environ.get("MEI_VOICE_SOURCE_FILE", ""), os.environ.get("MEI_VOICE_SINK_FILE", "")
    extra = {"source_file": source, "source_realtime": True, "sink_file": sink} if source and sink else {}

    def argv(settings, models: Path, gpu_engine: Path | None) -> list[str]:
        return voice_jail.worker_argv(models, gpu_engine=gpu_engine, readable=(Path(source),) if extra else (),
                                      writable=(Path(sink).parent,) if extra else ())

    return VoiceController(engine, emit, argv, load_extra=extra, cloud=CloudSpeech(client, key_for), client=client)


async def retention_loop(engine: Engine) -> None:
    while True:
        try:
            engine.apply_retention()
        except Exception:
            log.exception("applying the retention setting failed")
        await asyncio.sleep(RETENTION_EVERY_S)


async def import_legacy(store: Store, secrets: SecretStore) -> None:
    keyring = legacy.Keyring(store=secrets.store_provider_key, lookup=secrets.lookup_provider_key)
    report = await legacy.run(store, data_dir(), legacy.DconfCli(), keyring)
    if report.settings_imported or report.conversations or report.keys_moved or report.keys_pending:
        log.info("imported earlier settings: providers=%s keys_moved=%s keys_pending=%s conversations=%d messages=%d",
                 report.providers, report.keys_moved, report.keys_pending, report.conversations, report.messages)


async def serve() -> int:
    dbus_patch.apply()
    store = Store(data_dir())
    bus: MessageBus | None = None
    unwatch_lock: Callable[[], None] | None = None
    retention: asyncio.Task | None = None
    service: RuntimeService | None = None
    engine: Engine | None = None
    desktop: Desktop | None = None
    voice = None
    cloud_client: httpx.AsyncClient | None = None
    local_client: httpx.AsyncClient | None = None
    status_port: SystemStatus | None = None
    loop: asyncio.AbstractEventLoop | None = None
    registered_signals: list[int] = []
    exit_code = 0
    try:
        bus = await MessageBus(bus_type=BusType.SESSION, negotiate_unix_fd=True).connect()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, stop.set)
            registered_signals.append(sig)
        secrets = KeyringSecretStore(bus)
        if legacy.enabled(data_dir_overridden="MEI_DATA_DIR" in os.environ):
            try:
                async with asyncio.timeout(20):
                    await import_legacy(store, secrets)
            except TimeoutError:
                log.warning("importing earlier settings timed out; will retry next start")
        key_for = key_lookup(secrets)
        cloud_client, local_client = make_clients(user_agent=USER_AGENT)
        env = desktop_env(bus, lambda: service.bridge if service is not None else None)
        status_port = env.status if isinstance(env.status, SystemStatus) else None
        env.desktop = desktop = desktop_controller(bus, env.bridge, secrets=secrets)
        make_provider = provider_factory(cloud_client, key_for, local_client=local_client, store=store)
        engine = Engine(store, publisher=None, provider_factory=make_provider,
                        registry=default_registry(), env=env)
        setup = Setup(store, setup_probes(secrets), data_dir(), RUNTIME_VERSION)
        voice = voice_controller(engine, lambda: service, cloud_client, key_for)
        service = RuntimeService(bus, engine,
                                 list_models=model_lister(store, cloud_client, key_for, local_client=local_client),
                                 setup=setup, test_provider=provider_tester(store, make_provider),
                                 notifier=env.notifier, voice=voice, desktop=desktop, pdf=pdf_pages())
        # The service needs the engine and the engine publishes through it (and through voice).
        engine.publisher = EventBus(service, voice) if voice is not None else service
        if desktop is not None:
            desktop.revoked = lambda reason, by_person: computer_stopped(engine, reason, by_person)
        lock_targets: list[ScreenLockTarget] = [c for c in (voice, desktop) if c is not None]
        if lock_targets:
            # Establish initial lock state before enabling voice or computer capture (R2-09, SEC-06).
            # Fan out concurrently so worker cleanup in one controller never delays locking another.
            unwatch_lock = await watch_lock(bus, lambda is_locked: fanout_lock(lock_targets, is_locked))
        engine.recover()
        await service.start()
        if voice is not None:
            await voice.apply(repo.get_config(store)[1].voice)
        retention = asyncio.ensure_future(retention_loop(engine))
        disconnected = asyncio.ensure_future(bus.wait_for_disconnect())
        stopped = asyncio.ensure_future(stop.wait())
        done, _ = await asyncio.wait({disconnected, stopped}, return_when=asyncio.FIRST_COMPLETED)
        for pending in (disconnected, stopped):
            if pending not in done:
                pending.cancel()
        if disconnected in done:
            disconnected.exception()  # retrieve it (EOFError from dbus-fast) so asyncio doesn't warn
            log.error("lost the session bus; exiting so systemd can restart the runtime")
            exit_code = 1
        else:
            stopped.result()
    finally:
        if loop is not None:
            for sig in registered_signals:
                with suppress(Exception):
                    loop.remove_signal_handler(sig)
        if retention is not None:
            retention.cancel()
            with suppress(asyncio.CancelledError):
                await retention
        if unwatch_lock is not None:
            with suppress(Exception):
                unwatch_lock()
        if service is not None:
            await service.close()
        if desktop is not None:
            await desktop.stop()
        if voice is not None:
            await voice.stop()
        if engine is not None:
            await engine.shutdown()
        await background.drain()
        # Close HTTP transports AFTER every caller (service, voice, engine, background) has stopped (REL-106).
        for http_client in (cloud_client, local_client):
            if http_client is not None:
                with suppress(Exception):
                    await http_client.aclose()
        if status_port is not None:
            status_port.close()
        if bus is not None and exit_code == 0:
            with suppress(Exception):
                bus.disconnect()
        store.close()
    if exit_code == 0:
        log.info("stopped")
    return exit_code
