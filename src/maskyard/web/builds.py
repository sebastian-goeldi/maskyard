"""Parameter validation and serial execution for viewer PCells."""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from inspect import Parameter, iscoroutinefunction, signature, unwrap
from logging import getLogger
from queue import Queue
from threading import Lock, Thread
from typing import (
    Annotated,
    Any,
    Literal,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import uuid4

from annotated_types import Unit
from pydantic import BaseModel, ConfigDict, create_model
from pydantic.fields import FieldInfo

from ..engine import session_context
from ..models.cell import Cell
from ..models.pdk import RemotePCell

type PCellBuilder = Callable[..., Cell] | RemotePCell[...]

_DEFAULT_QUEUE_SIZE = 16
_DEFAULT_HISTORY_SIZE = 128
_logger = getLogger(__name__)


@dataclass(frozen=True)
class PCellParameter:
    name: str
    kind: str
    label: str
    unit: str | None
    description: str | None
    required: bool
    default: object
    choices: tuple[str, ...] = ()


class PCellForm:
    """Describe and validate the keyword arguments of one exposed PCell."""

    def __init__(self, name: str, builder: PCellBuilder) -> None:
        if not name or "/" in name or name in {".", ".."}:
            raise ValueError(f"Invalid viewer PCell name: {name!r}")
        function = builder.__wrapped__ if isinstance(builder, RemotePCell) else builder
        if not callable(function) or iscoroutinefunction(unwrap(function)):
            raise TypeError(f"Viewer PCell {name!r} must be a synchronous callable")
        self.builder = builder
        try:
            hints = get_type_hints(unwrap(function), include_extras=True)
        except (NameError, TypeError) as exc:
            raise TypeError(
                f"Cannot resolve annotations for viewer PCell {name!r}"
            ) from exc

        self.arguments: dict[str, str] = {}
        self.parameters: list[PCellParameter] = []
        fields: dict[str, Any] = {}
        for index, parameter in enumerate(signature(function).parameters.values()):
            annotation = hints.get(parameter.name)
            scalar = (
                get_args(annotation)[0]
                if get_origin(annotation) is Annotated
                else annotation
            )
            metadata = ()
            nullable = type(None) in get_args(scalar) and len(get_args(scalar)) == 2
            if nullable:
                scalar = next(t for t in get_args(scalar) if t is not type(None))
                if get_origin(scalar) is Annotated:
                    scalar, *metadata = get_args(scalar)
            choices = ()
            if get_origin(scalar) is Literal and all(
                isinstance(v, str) for v in get_args(scalar)
            ):
                choices = get_args(scalar)
                scalar = str
            structured = get_origin(scalar) is dict
            sequence = get_origin(scalar) is tuple and all(
                t in (int, float, str, bool, ...) for t in get_args(scalar)
            )
            if parameter.kind not in (
                Parameter.POSITIONAL_OR_KEYWORD,
                Parameter.KEYWORD_ONLY,
            ) or (
                not structured
                and not sequence
                and scalar not in (int, float, str, bool)
            ):
                raise TypeError(
                    f"Viewer PCell {name!r} parameter {parameter.name!r} "
                    "must accept a keyword argument annotated with int, float, "
                    "str, bool, a tuple of scalars, or a structured dictionary"
                )
            annotation = cast("type", annotation)
            field = (
                FieldInfo.from_annotation(annotation)
                if parameter.default is Parameter.empty
                else FieldInfo.from_annotated_attribute(annotation, parameter.default)
            )
            # Use internal model field names so Python parameters can use names that
            # Pydantic reserves. The public schema and requests use the signature names.
            field.alias = parameter.name
            field.validation_alias = parameter.name
            field.serialization_alias = parameter.name
            field.alias_priority = 2
            field_name = f"arg_{index}"
            fields[field_name] = (field.annotation, field)
            self.arguments[parameter.name] = field_name
            has_default = not field.is_required() and field.default_factory is None
            self.parameters.append(
                PCellParameter(
                    name=parameter.name,
                    choices=choices,
                    kind="json" if structured or sequence else scalar.__name__,
                    label=field.title
                    or parameter.name.replace("_", " ")
                    .title()
                    .replace("Pcell", "PCell"),
                    unit=next(
                        (
                            item.unit if isinstance(item, Unit) else item
                            for item in (*field.metadata, *metadata)
                            if isinstance(item, (str, Unit))
                        ),
                        None,
                    ),
                    description=field.description,
                    required=field.is_required(),
                    default=field.default if has_default else None,
                )
            )

        self.model = create_model(
            f"{name}Parameters",
            __config__=ConfigDict(
                extra="forbid", strict=True, allow_inf_nan=False, validate_default=True
            ),
            **fields,
        )

    def validate(self, parameters: dict[str, object]) -> dict[str, object]:
        parameters = dict(parameters)
        for param in self.parameters:
            value = parameters.get(param.name)
            if param.kind == "json" and isinstance(value, list):
                parameters[param.name] = tuple(value)
        validated = self.model.model_validate(parameters)
        return {
            name: getattr(validated, field) for name, field in self.arguments.items()
        }


class BuildStatus(BaseModel, frozen=True):
    phase: str | None = None
    cached: bool | None = None
    shared_with: str | None = None
    submission_id: str | None = None
    ray_job_id: str | None = None
    cancel_requested: bool | None = None
    id: str
    status: Literal["queued", "running", "succeeded", "failed"]
    cell_id: int | None = None
    error: str | None = None


def _build(builder: PCellBuilder, parameters: dict[str, object]) -> int:
    with session_context():
        if isinstance(builder, RemotePCell):
            cell = builder.get_cell(builder.remote(**parameters))
        else:
            cell = builder(**parameters)
        if not isinstance(cell, Cell):
            raise TypeError("PCell build must return a Cell")
        cell_id = cell.id
        if cell_id is None:
            raise RuntimeError("PCell build returned an unsaved cell")
    with session_context() as session:
        if session.get(Cell, cell_id) is None:
            raise RuntimeError("PCell build returned an unsaved cell")
    return cell_id


class BuildQueue:
    """Execute one build at a time and retain a bounded set of finished jobs."""

    def __init__(
        self,
        *,
        queue_size: int = _DEFAULT_QUEUE_SIZE,
        history_size: int = _DEFAULT_HISTORY_SIZE,
    ) -> None:
        self._pending: Queue[tuple[str, PCellBuilder, dict[str, object]] | None] = (
            Queue(maxsize=queue_size)
        )
        self._history_size = history_size
        self._finished: deque[str] = deque()
        self._jobs: dict[str, BuildStatus] = {}
        self._lock = Lock()
        self._thread = Thread(target=self._run, name="maskyard-pcell-builds")
        self._thread.start()

    def submit(
        self, builder: PCellBuilder, parameters: dict[str, object]
    ) -> BuildStatus:
        """Admit a build without waiting for a queue slot. Raise Full if busy."""
        job = BuildStatus(id=uuid4().hex, status="queued")
        with self._lock:
            self._pending.put_nowait((job.id, builder, parameters))
            self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> BuildStatus | None:
        with self._lock:
            return self._jobs.get(job_id)

    def close(self) -> None:
        """Drain accepted builds and join the worker on server shutdown."""
        self._pending.put(None)
        self._thread.join()

    def _run(self) -> None:
        while (pending := self._pending.get()) is not None:
            job_id, builder, parameters = pending
            with self._lock:
                self._jobs[job_id] = BuildStatus(id=job_id, status="running")
            try:
                cell_id = _build(builder, parameters)
            except Exception:
                _logger.exception("PCell build %s failed", job_id)
                result = BuildStatus(
                    id=job_id, status="failed", error="PCell build failed."
                )
            else:
                result = BuildStatus(id=job_id, status="succeeded", cell_id=cell_id)
            with self._lock:
                self._jobs[job_id] = result
                self._finished.append(job_id)
                if len(self._finished) > self._history_size:
                    del self._jobs[self._finished.popleft()]
