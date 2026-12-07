import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, TypeVar

import nats
from nats.aio.client import Client as NatsClient
from nats.aio.msg import Msg
from nats.js import JetStreamContext
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, RetentionPolicy, StreamConfig
from nats.js.errors import NotFoundError
from pydantic import BaseModel, ValidationError

from argus.shared.logging import bind_incident, get_logger
from argus.shared.models import Heartbeat, Message, utcnow
from argus.shared.settings import Settings, get_settings

log = get_logger(__name__)
M = TypeVar("M", bound=Message)
Handler = Callable[[M], Awaitable[None]]


class Subjects:
    ANOMALY_PREFIX = "argus.anomaly"
    INCIDENT_OPENED = "argus.incident.opened"
    INCIDENT_TRANSITION = "argus.incident.transition"
    INCIDENT_EVIDENCE = "argus.incident.evidence"
    INCIDENT_DIAGNOSIS = "argus.incident.diagnosis"
    INCIDENT_PROPOSAL = "argus.incident.proposal"
    INCIDENT_DECISION = "argus.incident.decision"
    INCIDENT_EXECUTION = "argus.incident.execution"
    INCIDENT_CLOSED = "argus.incident.closed"
    AGENT_HEARTBEAT = "argus.agent.heartbeat"
    DLQ_PREFIX = "argus.dlq"
    MEMORY_QUERY = "argus.memory.query"

    @staticmethod
    def anomaly(service: str) -> str:
        return f"{Subjects.ANOMALY_PREFIX}.{service}"

    @staticmethod
    def dlq(agent: str) -> str:
        return f"{Subjects.DLQ_PREFIX}.{agent}"


@dataclass(frozen=True)
class StreamSpec:
    name: str
    subjects: tuple[str, ...]
    max_age_sec: int = 7 * 24 * 3600


STREAMS: tuple[StreamSpec, ...] = (
    StreamSpec("ANOMALIES", ("argus.anomaly.>",)),
    StreamSpec("INCIDENTS", ("argus.incident.>",)),
    StreamSpec("AGENTS", ("argus.agent.>",), max_age_sec=3600),
    StreamSpec("DLQ", ("argus.dlq.>",)),
)
STREAM_FOR_SUBJECT: dict[str, str] = {
    "argus.anomaly": "ANOMALIES",
    "argus.incident": "INCIDENTS",
    "argus.agent": "AGENTS",
    "argus.dlq": "DLQ",
}
MAX_DELIVER = 5
ACK_WAIT_SEC = 30


def stream_for(subject: str) -> str:
    prefix = ".".join(subject.split(".")[:2])
    return STREAM_FOR_SUBJECT[prefix]


class BusError(Exception):
    pass


class Bus:
    def __init__(self, agent: str, settings: Settings | None = None) -> None:
        self.agent = agent
        self.settings = settings or get_settings()
        self._nc: NatsClient | None = None
        self._js: JetStreamContext | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._closing = asyncio.Event()

    @property
    def nc(self) -> NatsClient:
        if self._nc is None:
            msg = "bus is not connected"
            raise BusError(msg)
        return self._nc

    @property
    def js(self) -> JetStreamContext:
        if self._js is None:
            msg = "bus is not connected"
            raise BusError(msg)
        return self._js

    @property
    def connected(self) -> bool:
        return self._nc is not None and self._nc.is_connected

    async def connect(self) -> None:
        self._nc = await nats.connect(
            self.settings.nats_url,
            name=f"argus-{self.agent}",
            max_reconnect_attempts=-1,
            reconnect_time_wait=1,
            error_cb=self._on_error,
            disconnected_cb=self._on_disconnect,
            reconnected_cb=self._on_reconnect,
        )
        self._js = self._nc.jetstream()
        await self.ensure_streams()
        log.info("bus_connected", url=self.settings.nats_url)

    async def ensure_streams(self) -> None:
        for spec in STREAMS:
            config = StreamConfig(
                name=spec.name,
                subjects=list(spec.subjects),
                retention=RetentionPolicy.LIMITS,
                max_age=spec.max_age_sec,
                duplicate_window=120,
            )
            try:
                await self.js.stream_info(spec.name)
                await self.js.update_stream(config)
            except NotFoundError:
                await self.js.add_stream(config)

    async def publish(self, subject: str, message: Message) -> None:
        payload = message.model_dump_json().encode()
        await self.js.publish(subject, payload, headers={"Nats-Msg-Id": str(message.msg_id)})

    def subscribe(
        self,
        subject: str,
        model: type[M],
        handler: Handler[M],
        *,
        name: str | None = None,
    ) -> None:
        durable = f"{self.agent}-{name or subject.replace('.', '-').replace('>', 'all').replace('*', 'any')}"
        task = asyncio.create_task(self._consume(subject, model, handler, durable), name=durable)
        self._tasks.append(task)

    async def _consume(self, subject: str, model: type[M], handler: Handler[M], durable: str) -> None:
        stream = stream_for(subject)
        config = ConsumerConfig(
            durable_name=durable,
            filter_subject=subject,
            ack_policy=AckPolicy.EXPLICIT,
            max_deliver=MAX_DELIVER,
            ack_wait=ACK_WAIT_SEC,
            deliver_policy=DeliverPolicy.ALL,
        )
        sub = await self.js.pull_subscribe(subject, durable=durable, stream=stream, config=config)
        log.info("consumer_ready", subject=subject, durable=durable, stream=stream)
        while not self._closing.is_set():
            try:
                msgs = await sub.fetch(batch=16, timeout=1)
            except (TimeoutError, nats.errors.TimeoutError):
                continue
            except Exception:
                if self._closing.is_set():
                    break
                log.warning("consumer_fetch_failed", subject=subject, exc_info=True)
                await asyncio.sleep(0.5)
                continue
            for msg in msgs:
                await self._dispatch(msg, model, handler)

    async def _dispatch(self, msg: Msg, model: type[M], handler: Handler[M]) -> None:
        delivered = msg.metadata.num_delivered if msg.metadata else 1
        try:
            parsed = model.model_validate_json(msg.data)
        except ValidationError:
            log.error("bad_message", subject=msg.subject, exc_info=True)
            await self._dead_letter(msg, reason="validation")
            await msg.ack()
            return
        incident_id = getattr(parsed, "incident_id", None)
        bind_incident(str(incident_id) if incident_id else None, str(parsed.msg_id))
        try:
            await handler(parsed)
        except Exception:
            log.error("handler_failed", subject=msg.subject, delivered=delivered, exc_info=True)
            if delivered >= MAX_DELIVER:
                await self._dead_letter(msg, reason="max_deliver")
                await msg.ack()
            else:
                await msg.nak(delay=min(2.0 * delivered, 10.0))
            return
        finally:
            bind_incident()
        await msg.ack()

    async def _dead_letter(self, msg: Msg, *, reason: str) -> None:
        headers = dict(msg.headers or {})
        headers["Argus-Dlq-Reason"] = reason
        headers["Argus-Dlq-Subject"] = msg.subject
        headers.pop("Nats-Msg-Id", None)
        with contextlib.suppress(Exception):
            await self.js.publish(Subjects.dlq(self.agent), msg.data, headers=headers)

    async def request(self, subject: str, payload: BaseModel, *, timeout: float = 2.0) -> bytes | None:
        try:
            reply = await self.nc.request(subject, payload.model_dump_json().encode(), timeout=timeout)
        except (nats.errors.TimeoutError, nats.errors.NoRespondersError):
            return None
        return reply.data

    async def respond(self, subject: str, handler: Callable[[bytes], Awaitable[BaseModel]]) -> None:
        async def _cb(msg: Msg) -> None:
            try:
                result = await handler(msg.data)
                await msg.respond(result.model_dump_json().encode())
            except Exception:
                log.error("responder_failed", subject=subject, exc_info=True)
                await msg.respond(b"{}")

        await self.nc.subscribe(subject, cb=_cb)
        await self.nc.flush()

    async def publish_core(self, subject: str, payload: BaseModel) -> None:
        await self.nc.publish(subject, payload.model_dump_json().encode())

    async def subscribe_core(self, subject: str, handler: Callable[[bytes], Awaitable[None]]) -> None:
        async def _cb(msg: Msg) -> None:
            try:
                await handler(msg.data)
            except Exception:
                log.error("core_handler_failed", subject=subject, exc_info=True)

        await self.nc.subscribe(subject, cb=_cb)
        await self.nc.flush()

    def start_heartbeat(self, interval_sec: float = 10.0, healthy: Callable[[], bool] | None = None) -> None:
        async def _loop() -> None:
            while not self._closing.is_set():
                ok = healthy() if healthy else True
                with contextlib.suppress(Exception):
                    await self.publish(
                        Subjects.AGENT_HEARTBEAT,
                        Heartbeat(source_agent=self.agent, agent=self.agent, healthy=ok, at=utcnow()),
                    )
                try:
                    await asyncio.wait_for(self._closing.wait(), timeout=interval_sec)
                except TimeoutError:
                    continue

        self._tasks.append(asyncio.create_task(_loop(), name=f"{self.agent}-heartbeat"))

    async def close(self) -> None:
        self._closing.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        if self._nc is not None and not self._nc.is_closed:
            await self._nc.drain()
        self._nc = None
        self._js = None

    async def _on_error(self, error: Exception) -> None:
        log.warning("nats_error", error=str(error))

    async def _on_disconnect(self) -> None:
        log.warning("nats_disconnected")

    async def _on_reconnect(self) -> None:
        log.info("nats_reconnected")


async def run_agent(
    agent: str,
    main: Callable[[Bus], Coroutine[Any, Any, None]],
    *,
    settings: Settings | None = None,
    extra: Any = None,
) -> None:
    del extra
    bus = Bus(agent, settings)
    await bus.connect()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    runner: asyncio.Task[None] = asyncio.create_task(main(bus), name=f"{agent}-main")
    waiter = asyncio.create_task(stop.wait(), name=f"{agent}-stop")
    done, _ = await asyncio.wait({runner, waiter}, return_when=asyncio.FIRST_COMPLETED)
    if runner in done and runner.exception() is not None:
        log.error("agent_crashed", exc_info=runner.exception())
    log.info("agent_stopping")
    runner.cancel()
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await runner
    await bus.close()
