"""PostgreSQL-backed admission and reconciliation for Ray Jobs builds."""

from __future__ import annotations

import logging
import os
import re
from queue import Full
from threading import Event, Thread
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select, text

from ..config import settings
from ..engine import session_context
from ..models.cell import Cell
from ..models.pdk import RemotePCell
from ..pcell_cache import identity
from .builds import BuildStatus, PCellForm
from .job_store import ACTIVE, TERMINAL, Build, initialize, now, revision, variant

if TYPE_CHECKING:
    from ray.job_submission import JobSubmissionClient
    from requests import Response
    from sqlmodel import Session

log = logging.getLogger(__name__)


class UnknownSubmissionError(Exception):
    """Ray answered the status request with a definitive 404."""


def connect() -> JobSubmissionClient:
    from ray.job_submission import JobSubmissionClient

    class Client(JobSubmissionClient):
        # The pinned SDK raises an untyped RuntimeError for all HTTP errors.
        def _do_request(self, method: str, endpoint: str, **kwargs: Any) -> Response:
            kwargs.setdefault("timeout", (3, 20))
            response = super()._do_request(method, endpoint, **kwargs)
            if (
                method == "GET"
                and endpoint.startswith("/api/jobs/")
                and response.status_code == 404
            ):
                raise UnknownSubmissionError
            return response

    token = os.environ["RAY_AUTH_TOKEN"]
    return Client(
        settings.ray_jobs_address, headers={"Authorization": f"Bearer {token}"}
    )


def _admission_lock(session: Session) -> None:
    # Serialize capacity checks and admission across viewer processes, never Ray I/O.
    session.execute(text("SELECT pg_advisory_xact_lock(220, 3)"))


def _request(session: Session, key: str, *, lock: bool = False) -> Build:
    row = session.get(Build, key, with_for_update=lock)
    if row is None or row.registry_path != settings.ray_registry:
        raise HTTPException(404, "Build not found")
    return row


def _saved_variants(
    session: Session, rows: list[Build]
) -> dict[int, tuple[int, bytes]]:
    """Validate historical IDs against the actual variant after layout eviction."""
    ids = {r.cell_id for r in rows if r.cell_id is not None}
    if not ids:
        return {}
    return {
        cell_id: (pcell_id, key)
        for cell_id, pcell_id, key in session.execute(
            select(Cell.id, Cell.pcell_id, Cell.hashkey).where(Cell.id.in_(ids))
        )
        if key is not None
    }


def _status(
    session: Session, row: Build, saved: dict[int, tuple[int, bytes]] | None = None
) -> BuildStatus:
    owner = _request(session, row.shared_with) if row.shared_with else row
    phase = owner.state
    error = owner.error
    if saved is None:
        saved = _saved_variants(session, [owner])
    match = saved.get(owner.cell_id) if owner.cell_id else None
    if phase == "succeeded" and (
        not match
        or match[0] != owner.pcell_id
        or identity(owner.pdk, str(match[0]), owner.revision, match[1].hex())
        != owner.variant
    ):
        phase, error = "failed", "Saved layout expired. Rebuild this variant."
    return BuildStatus(
        id=row.id,
        status={"submitting": "queued", "pending": "queued", "cancelled": "failed"}.get(
            phase, phase
        ),
        phase=phase,
        cached=owner.cached,
        shared_with=row.shared_with,
        submission_id=owner.submission_id,
        ray_job_id=owner.ray_job_id,
        cancel_requested=owner.cancel_requested,
        cell_id=owner.cell_id if phase == "succeeded" else None,
        error=error,
    )


class JobsQueue:
    """Keep web requests independent of the optional, reconnectable Ray client."""

    def __init__(self, forms: dict[str, PCellForm]) -> None:
        initialize()
        if any(not isinstance(f.builder, RemotePCell) for f in forms.values()):
            raise ValueError("Ray Jobs requires a registry of remote PCells")
        self.forms = forms
        self.source = revision(settings.ray_working_dir)
        self.client = None
        self.stop = Event()
        self.thread = Thread(target=self._run, name="maskyard-jobs", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=5)

    def submit_request(
        self, name: str, params: dict[str, object], retry_of: str | None = None
    ) -> BuildStatus:
        if revision(settings.ray_working_dir) != self.source:
            raise HTTPException(
                409, "Workspace changed. Restart the viewer before building."
            )
        pcell = self.forms[name].builder
        key = variant(pcell, params, self.source)
        row = Build(
            id=uuid4().hex,
            registry_path=settings.ray_registry,
            pdk=pcell.pdk_name,
            pcell_id=pcell.pcell_id,
            name=name,
            parameters=jsonable_encoder(params),
            variant=key,
            revision=self.source,
            state="queued",
            created=now(),
            retry_of=retry_of,
        )
        with session_context(expire_on_commit=False) as session:
            _admission_lock(session)
            owner = session.scalar(
                select(Build).where(Build.variant == key, Build.state.in_(ACTIVE))
            )
            if owner:
                row.state = "shared"
                row.shared_with = owner.id
            elif (cell := pcell.get_cached_cell(**params)) is not None:
                row.cell_id = cell.id
                row.cached = True
                row.finish("succeeded")
            elif (
                session.scalar(
                    select(func.count())
                    .select_from(Build)
                    .where(Build.state == "queued")
                )
                >= 16
            ):
                raise Full
            session.add(row)
            session.flush()
            status = _status(session, row)
            session.commit()
            return status

    def get(self, key: str) -> BuildStatus:
        with session_context() as session:
            return _status(session, _request(session, key))

    def history(self, offset: int = 0) -> list[dict[str, object]]:
        with session_context() as session:
            rows = session.scalars(
                select(Build)
                .where(Build.registry_path == settings.ray_registry)
                .order_by(Build.created.desc(), Build.id)
                .limit(50)
                .offset(offset)
            ).all()
            shared_ids = {row.shared_with for row in rows if row.shared_with}
            owners = (
                {
                    b.id: b
                    for b in session.scalars(
                        select(Build).where(
                            Build.id.in_(shared_ids),
                            Build.registry_path == settings.ray_registry,
                        )
                    )
                }
                if shared_ids
                else {}
            )
            saved = _saved_variants(session, [*rows, *owners.values()])
            result = []
            for row in rows:
                owner = owners[row.shared_with] if row.shared_with else row
                result.append(
                    dict(
                        **_status(session, row, saved).model_dump(exclude_none=True),
                        name=row.name,
                        pdk=row.pdk,
                        parameters=row.parameters,
                        retry_of=row.retry_of,
                        created=row.created,
                        started=owner.started,
                        finished=owner.finished,
                        duration=round(
                            ((owner.finished or now()) - row.created).total_seconds(), 2
                        ),
                    )
                )
            return result

    def cancel(self, key: str) -> BuildStatus:
        with session_context() as session:
            caller = _request(session, key)
            row = _request(session, caller.shared_with or key, lock=True)
            if row.state == "queued" or (
                row.state == "submitting" and not row.attempts
            ):
                row.finish("cancelled", "Build cancelled.")
            elif row.state in ACTIVE:
                row.cancel_requested = True
            session.commit()
        return self.get(key)

    def retry(self, key: str) -> BuildStatus:
        with session_context() as session:
            row = _request(session, key)
            if _status(session, row).status != "failed":
                raise HTTPException(409, "Only unsuccessful builds can be retried")
            if row.name not in self.forms:
                raise HTTPException(409, "PCell is no longer available")
            try:
                params = self.forms[row.name].validate(row.parameters)
            except ValueError as exc:
                raise HTTPException(
                    409, "Parameters changed. Start a new build."
                ) from exc
            name = row.name
        return self.submit_request(name, params, retry_of=key)

    def _claim(self) -> list[Build]:
        with session_context(expire_on_commit=False) as session:
            _admission_lock(session)
            rows = session.scalars(
                select(Build)
                .where(
                    Build.registry_path == settings.ray_registry,
                    Build.state.in_(ACTIVE),
                )
                .order_by(Build.created)
                .with_for_update()
            ).all()
            active = [r for r in rows if r.state != "queued"]
            for row in rows:
                if len(active) >= settings.max_concurrent_builds:
                    break
                if row.state != "queued":
                    continue
                if row.revision != self.source or row.name not in self.forms:
                    row.finish(
                        "failed", "Workspace changed. Retry with current sources."
                    )
                    continue
                form = self.forms[row.name]
                cell = form.builder.get_cached_cell(**form.validate(row.parameters))
                if cell is not None:
                    row.cell_id = cell.id
                    row.cached = True
                    row.finish("succeeded")
                    continue
                label = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{row.pdk}-{row.name}")[:80]
                row.submission_id = f"{label}-{row.id}"
                row.state = "submitting"
                active.append(row)
            session.commit()
            return active

    def _submit(self, key: str) -> None:
        with session_context(expire_on_commit=False) as session:
            row = _request(session, key, lock=True)
            if row.state != "submitting":
                return
            if row.last_attempt and (now() - row.last_attempt).total_seconds() < 25:
                return
            if row.cancel_requested:
                row.finish("cancelled", "Build cancelled.")
            elif (
                row.revision != self.source
                or revision(settings.ray_working_dir) != row.revision
            ):
                row.finish("failed", "Workspace changed. Restart the viewer.")
            elif row.attempts >= 3:
                row.finish(
                    "failed", "Ray did not accept the build. Check the Jobs API."
                )
            else:
                row.attempts += 1
                row.last_attempt = now()
            session.commit()
            if row.state != "submitting":
                return

        runtime = settings.ray_runtime_env()
        runtime["env_vars"]["MASKYARD_RAY_REGISTRY"] = row.registry_path
        self.client.submit_job(
            submission_id=row.submission_id,
            entrypoint=f"python -m maskyard.web.ray_job --build-id {row.id}",
            metadata={"name": f"{row.pdk}.{row.name}", "build_id": row.id},
            runtime_env=runtime,
        )
        with session_context() as session:
            current = _request(session, key, lock=True)
            if current.state == "submitting":
                current.state = "pending"
                session.commit()

    def _monitor(self, item: Build) -> None:
        if item.state == "submitting" and not item.attempts and item.cancel_requested:
            self.cancel(item.id)
            return
        if self.client is None:
            self.client = connect()
        try:
            info = self.client.get_job_info(item.submission_id)
        except UnknownSubmissionError:
            if item.state == "submitting":
                self._submit(item.id)
            else:
                with session_context() as session:
                    row = _request(session, item.id, lock=True)
                    if row.state in ACTIVE:
                        row.finish(
                            "failed", "Ray no longer has this job. Retry the build."
                        )
                        session.commit()
            return

        if item.cancel_requested and not info.status.is_terminal():
            self.client.stop_job(item.submission_id)
        with session_context() as session:
            row = _request(session, item.id, lock=True)
            if row.state in TERMINAL:
                return
            row.ray_job_id = info.job_id or row.ray_job_id
            state = info.status.value.lower()
            if state == "succeeded":
                cell = session.get(Cell, row.candidate_id) if row.candidate_id else None
                if (
                    cell is None
                    or cell.pcell_id != row.pcell_id
                    or cell.hashkey is None
                    or identity(
                        row.pdk, str(row.pcell_id), row.revision, cell.hashkey.hex()
                    )
                    != row.variant
                    or row.revision != self.source
                    or row.name not in self.forms
                ):
                    row.finish(
                        "failed", "Job finished without a matching saved layout."
                    )
                else:
                    row.cell_id = cell.id
                    row.finish("succeeded")
            elif state == "failed":
                if row.cancel_requested:
                    row.finish("cancelled", "Build cancelled.")
                else:
                    row.finish("failed", "Ray build failed. See the job logs.")
            elif state == "stopped":
                row.finish("cancelled", "Build cancelled.")
            elif state == "running":
                row.started = row.started or now()
                row.state = "running"
            elif state == "pending" and row.state != "running":
                row.state = "pending"
            session.commit()

    def _run(self) -> None:
        while not self.stop.is_set():
            delay = 0.35
            try:
                for item in self._claim():
                    if self.stop.is_set():
                        return
                    try:
                        self._monitor(item)
                    except Exception as exc:
                        # Do not expose SDK responses or credentials. Reconcile by ID
                        # on the next pass, including after an ambiguous submit timeout.
                        log.warning(
                            "Ray reconciliation delayed for %s (%s)",
                            item.id,
                            type(exc).__name__,
                        )
                        self.client = None
                        delay = 2
            except Exception as exc:
                log.warning("Build dispatch delayed (%s)", type(exc).__name__)
                delay = 2
            self.stop.wait(delay)
