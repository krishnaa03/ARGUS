import asyncio

import uvicorn

from argus.shared.bus import Bus
from argus.shared.db import Db
from argus.shared.logging import configure_logging, get_logger
from argus.shared.settings import get_settings
from argus.shared.topology import Topology

from .api import AGENT, create_app
from .ws import Hub, attach_bus

log = get_logger(__name__)


async def _serve() -> None:
    settings = get_settings()
    db = Db.from_settings(settings)
    bus = Bus(AGENT, settings)
    try:
        await db.migrate()
        await bus.connect()
        topology = Topology.load(settings.topology_path)
        hub = Hub()
        attach_bus(bus, hub, db)
        bus.start_heartbeat()
        app = create_app(db, bus, topology, settings, hub=hub)
        config = uvicorn.Config(
            app,
            host=settings.dashboard_host,
            port=settings.dashboard_port,
            log_level=settings.log_level,
            access_log=False,
        )
        log.info("dashboard_listening", port=settings.dashboard_port)
        await uvicorn.Server(config).serve()
    finally:
        await bus.close()
        await db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    asyncio.run(_serve())
