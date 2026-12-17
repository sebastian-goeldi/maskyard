"""Exercise dispatch and recovery without a live Ray or network dependency."""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from maskyard import Cell, Pdk, settings
from maskyard.engine import session_context

pytest.importorskip("fastapi")
from maskyard.web import jobs
from maskyard.web.builds import PCellForm
from maskyard.web.job_store import Base, Build

type TestQueue = tuple[jobs.JobsQueue, Callable[..., Cell]]


@pytest.fixture
def queue(
    test_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestQueue]:
    # Map the auxiliary schema into the disposable SQLite test database.
    test_engine.update_execution_options(schema_translate_map={"maskyard_jobs": None})
    with test_engine.begin() as connection:
        Base.metadata.create_all(connection)
    monkeypatch.setattr(jobs, "initialize", lambda: None)
    monkeypatch.setattr(jobs, "_admission_lock", lambda _: None)
    monkeypatch.setattr(jobs.JobsQueue, "_run", lambda _: None)
    for name, value in {
        "ray_working_dir": tmp_path,
        "ray_registry": "demo:cells",
        "pcell_dependencies": (),
        "max_concurrent_builds": 1,
    }.items():
        monkeypatch.setitem(settings.__dict__, name, value)
    pdk = Pdk(name="jobs_test")

    def shape(width: float = 1.0) -> Cell:
        return pdk.create_cell()

    remote = pdk.pcell(ray=True)(shape)
    q = jobs.JobsQueue({"shape": PCellForm("shape", remote)})
    yield q, pdk.pcell(shape)
    q.close()


def test_cache_queue_and_retry(queue: TestQueue) -> None:
    q, local = queue
    first = q.submit_request("shape", {})
    second = q.submit_request("shape", {"width": 1.0})
    assert second.shared_with == first.id
    assert q.cancel(second.id).phase == "cancelled"
    assert q.get(first.id).phase == "cancelled"
    retried = q.retry(first.id)
    assert retried.id != first.id
    saved = local()
    assert not q._claim()
    assert q.get(retried.id).cell_id == saved.id
    cached = q.submit_request("shape", {})
    assert cached.cached
    assert cached.cell_id == saved.id
    assert not cached.submission_id
    assert len(q.history()) == 4


def test_ambiguous_submission_and_restart(queue: TestQueue) -> None:
    q, local = queue
    first = q.submit_request("shape", {})
    submissions = []

    def submit(**kwargs: Any) -> None:
        submissions.append(kwargs["submission_id"])
        raise TimeoutError

    def missing(_: str) -> None:
        raise jobs.UnknownSubmissionError

    q.client = SimpleNamespace(get_job_info=missing, submit_job=submit)
    with pytest.raises(TimeoutError):
        q._monitor(q._claim()[0])
    saved = local()
    with session_context() as session:
        row = session.get(Build, first.id)
        row.candidate_id = saved.id
        session.commit()
    recovered = jobs.JobsQueue(q.forms)
    recovered.client = SimpleNamespace(
        get_job_info=lambda _: SimpleNamespace(
            status=SimpleNamespace(value="SUCCEEDED"), job_id="01000000"
        )
    )
    recovered._monitor(recovered._claim()[0])
    result = recovered.get(first.id)
    assert submissions == [result.submission_id]
    assert result.cell_id == saved.id
    assert result.ray_job_id == "01000000"
    recovered.close()


@pytest.mark.parametrize("state", ["FAILED", "STOPPED", "SUCCEEDED"])
def test_terminal_without_result(queue: TestQueue, state: str) -> None:
    q, _ = queue
    job = q.submit_request("shape", {})
    q.client = SimpleNamespace(
        get_job_info=lambda _: SimpleNamespace(
            status=SimpleNamespace(value=state), job_id=None
        )
    )
    q._monitor(q._claim()[0])
    result = q.get(job.id)
    assert result.status == "failed"
    assert result.phase == ("cancelled" if state == "STOPPED" else "failed")
    assert not result.cell_id


def test_lost_job_and_evicted_layout(queue: TestQueue) -> None:
    q, local = queue

    def missing(_: str) -> None:
        raise jobs.UnknownSubmissionError

    q.client = SimpleNamespace(get_job_info=missing, submit_job=lambda **_: None)
    first = q.submit_request("shape", {})
    q._monitor(q._claim()[0])
    assert q.get(first.id).phase == "pending"
    q._monitor(q._claim()[0])
    assert q.get(first.id).phase == "failed"
    saved = local()
    cached = q.retry(first.id)
    assert cached.cell_id == saved.id
    with session_context() as session:
        session.delete(session.get(Cell, saved.id))
        session.commit()
    assert q.get(cached.id).phase == "failed"
    assert q.history()[0].get("cell_id") is None


def test_cancel_while_disconnected(queue: TestQueue) -> None:
    q, _ = queue
    row = q.submit_request("shape", {})
    q._claim()
    assert q.cancel(row.id).phase == "cancelled"
    assert not q._claim()
