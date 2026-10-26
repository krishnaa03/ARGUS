import asyncio

from prometheus_client import start_http_server

from argus.orchestrator.incidents import AGENT, IncidentManager
from argus.orchestrator.timeouts import run_timeouts
from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import AnomalyRepo, Db, IncidentRepo, ProposalRepo
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import Anomaly, Diagnosis, Execution, SafetyDecision
from argus.shared.settings import get_settings
from argus.shared.topology import Topology

log = get_logger(__name__)


async def _main(bus: Bus) -> None:
    settings = get_settings()
    topology = Topology.load(settings.topology_path)
    db = Db.from_settings(settings)
    await db.migrate()
    manager = IncidentManager(
        db,
        IncidentRepo(db),
        AnomalyRepo(db),
        ProposalRepo(db),
        topology,
        settings,
        bus.publish,
    )
    bus.subscribe(f"{Subjects.ANOMALY_PREFIX}.>", Anomaly, manager.on_anomaly, name="anomalies")
    bus.subscribe(Subjects.INCIDENT_DIAGNOSIS, Diagnosis, manager.on_diagnosis, name="diagnosis")
    bus.subscribe(Subjects.INCIDENT_DECISION, SafetyDecision, manager.on_decision, name="decision")
    bus.subscribe(Subjects.INCIDENT_EXECUTION, Execution, manager.on_execution, name="execution")
    bus.start_heartbeat()
    stop = asyncio.Event()
    log.info("orchestrator_started", tick_sec=settings.orchestrator_tick_sec)
    try:
        await run_timeouts(manager, settings.orchestrator_tick_sec, stop)
    finally:
        stop.set()
        await db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    if settings.metrics_port:
        start_http_server(settings.metrics_port)
    asyncio.run(run_agent(AGENT, _main, settings=settings))


if __name__ == "__main__":
    run()
