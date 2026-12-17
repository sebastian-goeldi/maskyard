"""Ray Jobs driver. Only the UUID is supplied by the submission command."""

import argparse
import logging
import os
import time
from importlib import import_module
from pathlib import Path
from uuid import UUID

from ..config import settings
from ..engine import session_context
from ..models.pdk import RemotePCell
from .builds import PCellForm
from .job_store import Build, revision, variant

logger = logging.getLogger(__name__)


def run(build_id: str) -> None:
    import ray

    with session_context() as session:
        build = session.get(Build, build_id)
        if build is None or build.registry_path != settings.ray_registry:
            raise ValueError("Unknown build or registry")
        if (
            build.state not in ("submitting", "pending", "running")
            or build.cancel_requested
        ):
            raise ValueError("Build is no longer active")
        if revision(Path.cwd()) != build.revision:
            raise ValueError("Workspace revision mismatch")
        name, params, expected = build.name, build.parameters, build.variant

    module, attr = settings.ray_registry.split(":", 1)
    pcell = getattr(import_module(module), attr)[name]
    if not isinstance(pcell, RemotePCell):
        raise TypeError("Expected a remote PCell")
    validated = PCellForm(name, pcell).validate(params)
    if variant(pcell, validated, build.revision) != expected:
        raise ValueError("PCell or parameter identity changed")

    ray.init(address="auto")
    try:
        logger.info("Building %s.%s for request %s", pcell.pdk_name, name, build_id)
        ref = pcell.remote(**validated)
        with session_context() as session:
            cell = pcell.get_cell(ref)
            record = session.get(Build, build_id, with_for_update=True)
            if cell.id is None or record is None:
                raise RuntimeError("Missing result or build record")
            record.candidate_id = cell.id
            session.commit()
            logger.info("Committed layout %s", record.candidate_id)
    finally:
        # Short jobs can tear down their workers before Ray sends the terminal
        # task events. Allow two reporting intervals in deployments opting in.
        interval = int(os.environ.get("RAY_task_events_report_interval_ms", "0"))  # noqa: SIM112
        if interval > 0:
            time.sleep(min(interval / 500, 0.5))
        ray.shutdown()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-id", type=UUID, required=True)
    run(parser.parse_args().build_id.hex)
