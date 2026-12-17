"""Single-threaded, batched persistence for cells."""

from __future__ import annotations

from atexit import register
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import groupby
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING

from sqlalchemy.orm import object_session
from sqlmodel import Session

from . import engine as database
from . import kdb
from .materialization import materialize_virtual_instances, validate_virtual_instances
from .models.cell import (
    Cell,
    CellInfo,
    CellParameters,
    CellParameterUnits,
    VirtualCell,
    VirtualCellInfo,
    VirtualCellParameters,
    VirtualCellParameterUnits,
)
from .models.geometry import Geometry, Layout
from .models.instance import (
    Instance,
    InstanceInfo,
    VirtualInstance,
    VirtualInstanceInfo,
)
from .models.port import CellPort, VirtualCellPort
from .models.trans import InstanceTrans, PortTrans
from .models.vector import Vector

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from .typing import JSONSerializable


@dataclass(frozen=True)
class InstanceWrite:
    """An instance whose child is saved or included in the same cell graph."""

    child: int | CellWrite
    name: str | None = None
    trans: bytes | None = None
    a: bytes | None = None
    b: bytes | None = None
    na: int = 0
    nb: int = 0
    virtual_source: int | None = None
    info: dict[str, JSONSerializable] | None = None


@dataclass(frozen=True)
class PortWrite:
    """A port referring to an already saved cross section."""

    name: str
    cross_section_id: int
    transformation: bytes
    port_type: str


@dataclass(frozen=True)
class VirtualInstanceWrite:
    child: int | CellWrite | VirtualCellWrite
    virtual_target: bool
    name: str | None
    trans: bytes
    a: bytes
    b: bytes
    na: int
    nb: int
    info: dict[str, JSONSerializable] | None = None


@dataclass(frozen=True)
class VirtualCellWrite:
    name: str
    polygons: dict[str, list[str]]
    ports: tuple[PortWrite, ...]
    instances: tuple[VirtualInstanceWrite, ...]
    pdk_id: int | None
    pcell_id: int | None
    hashkey: bytes | None
    info: dict[str, JSONSerializable]
    parameters: dict[str, JSONSerializable]
    parameter_units: dict[str, str]


@dataclass(frozen=True)
class CellWrite:
    """Session-free snapshot of a cell and its instance relationships."""

    name: str
    geometry: bytes
    info: dict[str, JSONSerializable] = field(default_factory=dict)
    settings: dict[str, JSONSerializable] = field(default_factory=dict)
    instances: tuple[InstanceWrite, ...] = ()
    ports: tuple[PortWrite, ...] = ()
    pcell_id: int | None = None
    hashkey: bytes | None = None
    parameter_units: dict[str, str] = field(default_factory=dict)

    virtual_instances: tuple[VirtualInstanceWrite, ...] = ()
    virtual_delta: bytes | None = None

    @classmethod
    def from_cell(cls, cell: Cell) -> CellWrite:
        """Snapshot an unsaved cell and its relationships for another thread.

        Args:
            cell: New cell with any unsaved child definitions available in memory.

        Returns:
            A snapshot containing serialized geometry and session-independent
            relationships.

        Raises:
            ValueError: If the cell graph cannot be snapshotted, such as when it
                contains a cycle or references an unsaved cross section.
        """
        return cls._from_cell(cell, {}, set())

    @classmethod
    def _from_cell(
        cls,
        cell: Cell,
        seen: dict[int, CellWrite | VirtualCellWrite],
        visiting: set[int],
    ) -> CellWrite:
        """Recursively snapshot shared child cells and detect cycles."""
        if cell.id is not None:
            raise ValueError("CellWrite.from_cell requires a new, unsaved cell")
        if object_session(cell) is not None:
            raise ValueError("CellWrite.from_cell requires a session-free cell")
        identity = id(cell)
        cached = seen.get(identity)
        if isinstance(cached, CellWrite):
            return cached
        if identity in visiting:
            raise ValueError("Cell instances cannot contain a cycle")
        visiting.add(identity)
        geometry = Layout().process_bind_param(
            cell.geometry.layout, database.engine.dialect
        )
        if geometry is None:
            raise ValueError("Cell geometry cannot be empty")
        instances = []
        source_indices = {
            id(instance): index for index, instance in enumerate(cell.virtual_instances)
        }
        for instance in cell.instances:
            child = instance.cell
            child_ref = (
                cls._from_cell(child, seen, visiting) if child.id is None else child.id
            )
            instances.append(
                InstanceWrite(
                    child=child_ref,
                    name=instance.name,
                    trans=InstanceTrans().process_bind_param(
                        instance.cplx_trans, database.engine.dialect
                    ),
                    a=Vector().process_bind_param(instance.a, database.engine.dialect),
                    b=Vector().process_bind_param(instance.b, database.engine.dialect),
                    na=instance.na,
                    nb=instance.nb,
                    virtual_source=(
                        source_indices[id(instance.virtual_instance)]
                        if instance.virtual_instance is not None
                        else None
                    ),
                    info=deepcopy(instance.info.data)
                    if instance.info is not None
                    else None,
                )
            )
        result = cls(
            name=cell.name,
            geometry=geometry,
            virtual_delta=(
                cell.virtual_delta.to_bytes()
                if cell.virtual_delta is not None
                else None
            ),
            info=deepcopy(cell.info.data),
            settings=deepcopy(cell.parameters.data),
            instances=tuple(instances),
            ports=_snapshot_ports(cell),
            virtual_instances=_snapshot_virtual_instances(
                cell.virtual_instances, seen, visiting
            ),
            pcell_id=cell.pcell_id,
            hashkey=cell.hashkey,
            parameter_units=(
                cell.parameter_units.data.copy()
                if cell.parameter_units is not None
                else {}
            ),
        )
        seen[identity] = result
        visiting.remove(identity)
        return result


def _snapshot_ports(cell: Cell | VirtualCell) -> tuple[PortWrite, ...]:
    ports = []
    for port in cell.ports:
        cross_section_id = port.cross_section_id or port.cross_section.id
        if cross_section_id is None:
            raise ValueError("A port's cross section must be saved first")
        transformation = PortTrans().process_bind_param(
            port.transformation, database.engine.dialect
        )
        if transformation is None:
            raise ValueError("Port transformation cannot be empty")
        ports.append(
            PortWrite(port.name, cross_section_id, transformation, port.port_type)
        )
    return tuple(ports)


def _snapshot_virtual_instances(
    instances: list[VirtualInstance],
    seen: dict[int, CellWrite | VirtualCellWrite],
    visiting: set[int],
) -> tuple[VirtualInstanceWrite, ...]:
    result = []
    for instance in instances:
        child = instance.cell
        virtual_target = isinstance(child, VirtualCell)
        if child.id is not None:
            child_ref = child.id
        elif virtual_target:
            child_ref = _snapshot_virtual_cell(child, seen, visiting)
        else:
            child_ref = CellWrite._from_cell(child, seen, visiting)
        result.append(
            VirtualInstanceWrite(
                child_ref,
                virtual_target,
                instance.name,
                instance.dcplx_trans.to_bytes(),
                instance.a.to_bytes(),
                instance.b.to_bytes(),
                instance.na,
                instance.nb,
                deepcopy(instance.info.data) if instance.info is not None else None,
            )
        )
    return tuple(result)


def _snapshot_virtual_cell(
    cell: VirtualCell,
    seen: dict[int, CellWrite | VirtualCellWrite],
    visiting: set[int],
) -> VirtualCellWrite:
    key = id(cell)
    if object_session(cell) is not None:
        raise ValueError("An unsaved virtual child must be session-free")
    if key in visiting:
        raise ValueError("Cell instances cannot contain a cycle")
    cached = seen.get(key)
    if isinstance(cached, VirtualCellWrite):
        return cached
    visiting.add(key)
    result = VirtualCellWrite(
        cell.name,
        deepcopy(cell.polygons),
        _snapshot_ports(cell),
        _snapshot_virtual_instances(cell.instances, seen, visiting),
        cell.pdk_id,
        cell.pcell_id,
        cell.hashkey,
        deepcopy(cell.info.data) if cell.info is not None else {},
        deepcopy(cell.parameters.data) if cell.parameters is not None else {},
        cell.parameter_units.data.copy() if cell.parameter_units is not None else {},
    )
    seen[key] = result
    visiting.remove(key)
    return result


@dataclass
class _Request:
    cell: CellWrite | VirtualCellWrite
    future: Future[int]
    flush: bool = False


class CellWriter:
    """Own one session on one thread and commit queued cells in batches."""

    def __init__(
        self,
        engine: Engine,
        *,
        batch_size: int = 64,
        batch_delay: float = 0.005,
        queue_size: int = 1024,
    ) -> None:
        """Start a dedicated database writer thread.

        Args:
            engine: Database engine used by the worker's session.
            batch_size: Maximum number of requests in one batch.
            batch_delay: Maximum time in seconds spent waiting for more requests.
            queue_size: Maximum number of requests waiting in the queue.

        Raises:
            ValueError: If either size is below one or the delay is negative.
        """
        if batch_size < 1 or batch_delay < 0 or queue_size < 1:
            raise ValueError("Invalid writer batch or queue size")
        self._engine = engine
        self._batch_size = batch_size
        self._batch_delay = batch_delay
        self._requests: Queue[_Request | None] = Queue(maxsize=queue_size)
        self._lock = Lock()
        self._closed = False
        self._thread = Thread(target=self._run, name="maskyard-writer", daemon=True)
        self._thread.start()

    def submit_cell(self, cell: CellWrite, *, flush: bool = False) -> Future[int]:
        """Queue a snapshot for the writer thread.

        Args:
            cell: Session-independent snapshot to persist.
            flush: Whether to end the current batch at this request.

        Returns:
            A future that resolves to the cell ID after its transaction commits.

        Raises:
            RuntimeError: If the writer has been shut down.
        """
        return self._submit(cell, flush=flush)

    def submit_virtual_cell(
        self, cell: VirtualCellWrite, *, flush: bool = False
    ) -> Future[int]:
        """Queue a virtual root for persistence in its own batch."""
        return self._submit(cell, flush=flush)

    def _submit(
        self, cell: CellWrite | VirtualCellWrite, *, flush: bool
    ) -> Future[int]:
        future: Future[int] = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("Cell writer is closed")
            self._requests.put(_Request(cell, future, flush))
        return future

    def shutdown(self) -> None:
        """Commit queued requests and stop the writer thread."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._requests.put(None)
        self._thread.join()

    def _run(self) -> None:
        """Drain the queue into batches using one session on the writer thread."""
        with Session(self._engine, expire_on_commit=False) as session:
            while True:
                first = self._requests.get()
                if first is None:
                    return
                batch = [first]
                deadline = monotonic() + self._batch_delay
                closing = False
                while len(batch) < self._batch_size and not batch[-1].flush:
                    try:
                        next_request = self._requests.get(
                            timeout=max(0, deadline - monotonic())
                        )
                    except Empty:
                        break
                    if next_request is None:
                        closing = True
                        break
                    batch.append(next_request)
                for _, requests in groupby(
                    batch, key=lambda request: type(request.cell)
                ):
                    self._commit_batch(session, list(requests))
                if closing:
                    return

    def _commit_batch(self, session: Session, batch: list[_Request]) -> None:
        """Commit active requests together and resolve their futures."""
        active = [
            request
            for request in batch
            if request.future.set_running_or_notify_cancel()
        ]
        if not active:
            return
        try:
            cells: list[Cell | VirtualCell] = []
            for request in active:
                if isinstance(request.cell, VirtualCellWrite):
                    cell = self._make_virtual_cell(session, request.cell, {})
                    session.add(cell)
                else:
                    cell = self._make_cell(session, request.cell, {})
                    session.add(cell)
                    materialize_virtual_instances(cell)
                cells.append(cell)
            session.flush()
            for cell in cells:
                if isinstance(cell, Cell) and cell.pcell_id is not None:
                    validate_virtual_instances(cell)
            ids = [self._cell_id(cell) for cell in cells]
            session.commit()
            for request, cell_id in zip(active, ids, strict=True):
                request.future.set_result(cell_id)
        except BaseException as error:
            session.rollback()
            for request in active:
                if not request.future.done():
                    request.future.set_exception(error)
        finally:
            session.expunge_all()

    @staticmethod
    def _cell_id(cell: Cell | VirtualCell) -> int:
        """Read a flushed cell's ID and fail if the flush did not assign one."""
        if cell.id is None:
            raise RuntimeError("Flushed cell has no ID")
        return cell.id

    def _make_cell(
        self, session: Session, data: CellWrite, seen: dict[int, Cell | VirtualCell]
    ) -> Cell:
        """Rebuild a snapshot as ORM objects, reusing shared children."""
        identity = id(data)
        cached = seen.get(identity)
        if isinstance(cached, Cell):
            return cached
        layout = kdb.Layout()
        layout.read_bytes(data.geometry)
        cell = Cell(
            name=data.name,
            pcell_id=data.pcell_id,
            hashkey=data.hashkey,
            virtual_delta=(
                kdb.DCplxTrans.from_bytes(data.virtual_delta)
                if data.virtual_delta is not None
                else None
            ),
        )
        cell.geometry = Geometry(id=None, layout=layout)
        cell.info = CellInfo(id=None, data=deepcopy(data.info))
        cell.parameters = CellParameters(id=None, data=deepcopy(data.settings))
        cell.parameter_units = CellParameterUnits(
            id=None, data=data.parameter_units.copy()
        )
        self._restore_ports(session, cell, data.ports)
        seen[identity] = cell
        for spec in data.virtual_instances:
            cell.virtual_instances.append(
                self._make_virtual_instance(session, spec, seen)
            )
        for spec in data.instances:
            child = (
                self._make_cell(session, spec.child, seen)
                if isinstance(spec.child, CellWrite)
                else session.get(Cell, spec.child)
            )
            if child is None:
                raise LookupError(f"Child cell {spec.child} does not exist")
            cell.instances.append(
                Instance(
                    name=spec.name,
                    cplx_trans=(
                        InstanceTrans().process_result_value(
                            spec.trans, session.get_bind().dialect
                        )
                        if spec.trans is not None
                        else kdb.ICplxTrans()
                    ),
                    a=(
                        Vector().process_result_value(
                            spec.a, session.get_bind().dialect
                        )
                        if spec.a is not None
                        else kdb.Vector()
                    ),
                    b=(
                        Vector().process_result_value(
                            spec.b, session.get_bind().dialect
                        )
                        if spec.b is not None
                        else kdb.Vector()
                    ),
                    na=spec.na,
                    nb=spec.nb,
                    virtual_instance=(
                        cell.virtual_instances[spec.virtual_source]
                        if spec.virtual_source is not None
                        else None
                    ),
                    info=InstanceInfo(id=None, data=deepcopy(spec.info))
                    if spec.info is not None
                    else None,
                    cell=child,
                )
            )
        return cell

    @staticmethod
    def _restore_ports(
        session: Session, cell: Cell | VirtualCell, ports: tuple[PortWrite, ...]
    ) -> None:
        for spec in ports:
            transformation = PortTrans().process_result_value(
                spec.transformation, session.get_bind().dialect
            )
            if transformation is None:
                raise ValueError("Port transformation cannot be empty")
            if isinstance(cell, VirtualCell):
                cell.ports.append(
                    VirtualCellPort(
                        name=spec.name,
                        cross_section_id=spec.cross_section_id,
                        port_type=spec.port_type,
                        transformation=transformation,
                    )
                )
            else:
                cell.ports.append(
                    CellPort(
                        name=spec.name,
                        cross_section_id=spec.cross_section_id,
                        port_type=spec.port_type,
                        transformation=transformation,
                    )
                )

    def _make_virtual_instance(
        self,
        session: Session,
        spec: VirtualInstanceWrite,
        seen: dict[int, Cell | VirtualCell],
    ) -> VirtualInstance:
        if isinstance(spec.child, int):
            child = session.get(
                VirtualCell if spec.virtual_target else Cell, spec.child
            )
        elif isinstance(spec.child, VirtualCellWrite):
            child = self._make_virtual_cell(session, spec.child, seen)
        else:
            child = self._make_cell(session, spec.child, seen)
        if child is None:
            raise LookupError(f"Child cell {spec.child} does not exist")
        return VirtualInstance(
            name=spec.name,
            dcplx_trans=kdb.DCplxTrans.from_bytes(spec.trans),
            a=kdb.DVector.from_bytes(spec.a),
            b=kdb.DVector.from_bytes(spec.b),
            na=spec.na,
            nb=spec.nb,
            regular_cell=child if isinstance(child, Cell) else None,
            virtual_cell=child if isinstance(child, VirtualCell) else None,
            info=VirtualInstanceInfo(id=None, data=deepcopy(spec.info))
            if spec.info is not None
            else None,
        )

    def _make_virtual_cell(
        self,
        session: Session,
        data: VirtualCellWrite,
        seen: dict[int, Cell | VirtualCell],
    ) -> VirtualCell:
        cached = seen.get(id(data))
        if isinstance(cached, VirtualCell):
            return cached
        cell = VirtualCell(
            name=data.name,
            polygons=deepcopy(data.polygons),
            pdk_id=data.pdk_id,
            pcell_id=data.pcell_id,
            hashkey=data.hashkey,
            info=VirtualCellInfo(data=deepcopy(data.info)),
            parameters=VirtualCellParameters(data=deepcopy(data.parameters)),
            parameter_units=VirtualCellParameterUnits(data=data.parameter_units.copy()),
        )
        seen[id(data)] = cell
        self._restore_ports(session, cell, data.ports)
        for spec in data.instances:
            cell.instances.append(self._make_virtual_instance(session, spec, seen))
        return cell


_writer_lock = Lock()
_writer: CellWriter | None = None


def get_writer() -> CellWriter:
    """Return the writer for the current database engine."""
    global _writer  # noqa: PLW0603
    with _writer_lock:
        if _writer is None or _writer._engine is not database.engine:
            if _writer is not None:
                _writer.shutdown()
            if not database._initialized.is_set():
                database.create_db_and_tables()
            _writer = CellWriter(database.engine)
        return _writer


def submit_cell(cell: Cell | CellWrite, *, flush: bool = False) -> Future[int]:
    """Queue a new cell for the process-wide writer.

    Args:
        cell: Unsaved cell to snapshot, or an existing snapshot to queue directly.
        flush: Whether to end the writer's batch at this request.

    Returns:
        A future that resolves to the committed cell ID.
    """
    data = CellWrite.from_cell(cell) if isinstance(cell, Cell) else cell
    return get_writer().submit_cell(data, flush=flush)


def submit_virtual_cell(cell: VirtualCell, *, flush: bool = False) -> Future[int]:
    """Snapshot a new virtual root and return its committed ID asynchronously."""
    if cell.id is not None:
        raise ValueError("submit_virtual_cell requires a new, unsaved virtual cell")
    return get_writer().submit_virtual_cell(
        _snapshot_virtual_cell(cell, {}, set()), flush=flush
    )


def shutdown_writer() -> None:
    """Drain and close the process-wide writer."""
    global _writer  # noqa: PLW0603
    with _writer_lock:
        if _writer is not None:
            _writer.shutdown()
            _writer = None


register(shutdown_writer)
