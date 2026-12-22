"""Minimal decorator for persistent parametrized cells."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from functools import wraps
from operator import attrgetter
from pathlib import Path
from threading import RLock
from types import FunctionType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    TypeAliasType,
    TypedDict,
    Unpack,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

import klayout.db as kdb
from annotated_types import Unit
from cachetools.keys import hashkey
from pydantic import PrivateAttr
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import object_session, relationship
from sqlmodel import Field, Relationship, Session, SQLModel, col, select

from ..engine import get_context_session, get_session
from ..materialization import (
    materialize_virtual_instances,
    validate_source_hierarchy,
    validate_virtual_instances,
)
from ..pcell_cache import generation_lock, identity, serialize_hashkey
from ..serialization import (
    _TO_HASHABLE,
    get_cell_name,
    kcl_cross_section_serializer,
    serialize_setting,
    to_hashable,
)
from ..writer import submit_cell, submit_virtual_cell
from .cell import (
    Cell,
    VirtualCell,
    VirtualCellInfo,
    VirtualCellParameters,
    VirtualCellParameterUnits,
    automatic_cell_name,
    create_virtual_cell,
)
from .cell import create_cell as _create_cell
from .cross_section import SymmetricCrossSection
from .dependency import Dependency, refresh_dependencies, source_hash
from .layer import LayerPair, LayerSpec, _LayerMap
from .pcell import PCell, VirtualPCell

if TYPE_CHECKING:
    from collections.abc import Hashable, Mapping, Sequence

    from ray import ObjectRef

# Serializer inputs vary with the registered runtime type or annotation.
type _Serializer = Callable[..., object]
type _TypeSerializers = Sequence[tuple[type | UnionType, _Serializer]]
type _SerializerMap = Mapping[type | UnionType | TypeAliasType, _Serializer]


class _PCellOptions(TypedDict, total=False):
    drop_params: Sequence[str]
    type_serializers: _TypeSerializers
    type_hints_serializer: _SerializerMap | None
    use_writer: bool


def _parameter_hints(
    function: Callable[..., Cell] | Callable[..., VirtualCell],
    *,
    include_extras: bool = False,
) -> dict[str, Any]:
    source = inspect.unwrap(function)
    if isinstance(source, functools.partial):
        source = inspect.unwrap(source.func)
    try:
        return get_type_hints(source, include_extras=include_extras)
    except (NameError, TypeError):
        return {}


def _parameter_units(
    function: Callable[..., Cell] | Callable[..., VirtualCell],
    signature: inspect.Signature,
) -> dict[str, str]:
    """Read unit labels and type names for the PCell's callable parameters."""
    hints = _parameter_hints(function, include_extras=True)
    units: dict[str, str] = {}
    for name, parameter in signature.parameters.items():
        annotation = hints.get(name, parameter.annotation)
        if annotation is inspect.Parameter.empty:
            continue
        if type(None) in get_args(annotation) and len(get_args(annotation)) == 2:
            annotation = next(t for t in get_args(annotation) if t is not type(None))
        if get_origin(annotation) is Annotated:
            unit = get_args(annotation)[1]
            if isinstance(unit, Unit):
                if not isinstance(unit.unit, str):
                    raise TypeError(
                        f"PCell {get_function_name(function)!r} parameter {name!r} "
                        "requires a string Unit payload"
                    )
                unit = unit.unit
            units[name] = unit if isinstance(unit, str) else str(unit)
        else:
            units[name] = inspect.formatannotation(
                annotation, quote_annotation_strings=False
            )
    return units


def _run_remote_pcell(
    pcell_function: Callable[..., Cell],
    pdk_name: str,
    database_url: str,
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    drop_params: tuple[str, ...],
    type_serializers: tuple[tuple[type | UnionType, _Serializer], ...],
    type_hints_serializer: _SerializerMap | None,
) -> int:
    """Run the ordinary persistent PCell path inside a Ray worker."""
    from sqlmodel import create_engine

    from .. import engine as database

    if str(database.engine.url) != database_url:
        database.close_session()
        database.engine.dispose()
        database.engine = create_engine(database_url)
        database._initialized.clear()
        database._register_engine(database.engine)
    with database.session_context():
        pdk = get_or_create_pdk(pdk_name)
        cell = pdk.pcell(
            drop_params=drop_params,
            type_serializers=type_serializers,
            type_hints_serializer=type_hints_serializer,
        )(pcell_function)(*args, **kwargs)
        if cell.id is None:
            raise RuntimeError("Remote PCell was not persisted")
        return cell.id


def _run_remote_vpcell(
    vpcell_function: Callable[..., VirtualCell],
    pdk_name: str,
    database_url: str,
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    drop_params: tuple[str, ...],
    type_serializers: tuple[tuple[type | UnionType, _Serializer], ...],
    type_hints_serializer: _SerializerMap | None,
) -> int:
    """Run the virtual PCell path inside a Ray worker."""
    from sqlmodel import create_engine

    from .. import engine as database

    if str(database.engine.url) != database_url:
        database.close_session()
        database.engine.dispose()
        database.engine = create_engine(database_url)
        database._initialized.clear()
        database._register_engine(database.engine)
    with database.session_context():
        pdk = get_or_create_pdk(pdk_name)
        cell = pdk.vpcell(
            drop_params=drop_params,
            type_serializers=type_serializers,
            type_hints_serializer=type_hints_serializer,
        )(vpcell_function)(*args, **kwargs)
        if cell.id is None:
            raise RuntimeError("Remote virtual PCell was not persisted")
        return cell.id


def _variant_key(
    make_key: Callable[..., tuple[Hashable, ...]], params: Mapping[str, object]
) -> tuple[Hashable, ...]:
    """Use the same normalized parameters for submission, lookup and generation."""
    # Pickle memoizes by object identity. JSON and cloudpickle preserve different
    # string aliases, especially when a parameter name equals its default value.
    # Share equal values with each other but keep them separate from field names.
    strings = {}

    def normalize(value: object) -> object:
        if type(value) is str:
            return strings.setdefault(value, (" " + value)[1:])
        if type(value) is dict:
            return {normalize(k): normalize(v) for k, v in value.items()}
        if type(value) is list:
            return [normalize(v) for v in value]
        if type(value) is tuple:
            return tuple(normalize(v) for v in value)
        return value

    return make_key(
        **{
            name: to_hashable(normalize(value))
            if isinstance(value, _TO_HASHABLE)
            else normalize(value)
            for name, value in params.items()
        }
    )


class RemotePCell[**PCellParams]:
    """Submit a typed PCell function and cache equivalent Ray references."""

    def __init__(
        self,
        pcell_function: Callable[PCellParams, Cell],
        pdk_name: str,
        database_url: str,
        signature: inspect.Signature,
        make_key: Callable[..., tuple[Hashable, ...]],
        pcell_id: int,
        drop_params: tuple[str, ...],
        type_serializers: tuple[tuple[type | UnionType, _Serializer], ...],
        type_hints_serializer: _SerializerMap | None,
    ) -> None:
        """Store the PCell function and database settings for remote submissions."""
        self.__wrapped__ = pcell_function
        self._pdk_name = pdk_name
        self._database_url = database_url
        self._signature = signature
        self._make_key = make_key
        self._pcell_id = pcell_id
        self._drop_params = drop_params
        self._type_serializers = type_serializers
        self._type_hints_serializer = type_hints_serializer
        self._cache: dict[tuple[Hashable, ...], ObjectRef[int]] = {}
        self._lock = RLock()
        self.__name__ = get_function_name(pcell_function)
        self.__signature__ = signature

    @property
    def pcell_id(self) -> int:
        """Registered identity in this database."""
        return self._pcell_id

    @property
    def pdk_name(self) -> str:
        return self._pdk_name

    def variant_key(
        self, *args: PCellParams.args, **kwargs: PCellParams.kwargs
    ) -> bytes:
        """Return the serialized key used by the persistent cache."""
        bound = self._signature.bind(*args, **kwargs)
        bound.apply_defaults()
        return serialize_hashkey(_variant_key(self._make_key, bound.arguments))

    def get_cached_cell(
        self, *args: PCellParams.args, **kwargs: PCellParams.kwargs
    ) -> Cell | None:
        """Read a saved variant in the current session without starting Ray."""
        key = self.variant_key(*args, **kwargs)
        session = get_session()
        with session.no_autoflush:
            row = session.exec(
                select(Cell, Dependency.path, Dependency.file_hash)
                .join(PCell, col(Cell.pcell_id) == col(PCell.id))
                .join(Dependency, col(PCell.dependency_id) == col(Dependency.id))
                .where(Cell.pcell_id == self._pcell_id, Cell.hashkey == key)
            ).one_or_none()
            if row is None:
                return None
            cell, path, fingerprint = row
            if source_hash(path) != fingerprint:
                return None
            validate_virtual_instances(cell)
            return cell

    def remote(
        self, *args: PCellParams.args, **kwargs: PCellParams.kwargs
    ) -> ObjectRef[int]:
        """Reuse a matching Ray reference or submit the PCell function to a worker.

        A failed cached task is discarded so a subsequent call can retry it.

        Args:
            *args: Positional arguments to bind to the PCell function.
            **kwargs: Keyword arguments to bind to the PCell function.

        Returns:
            A Ray reference to the persisted cell ID.

        Raises:
            TypeError: If the arguments do not match the PCell function's signature.
        """
        import ray

        bound = self._signature.bind(*args, **kwargs)
        bound.apply_defaults()
        key = _variant_key(self._make_key, bound.arguments)
        with self._lock:
            ref = self._cache.get(key)
            if ref is not None:
                ready, _ = ray.wait([ref], timeout=0)
                if not ready:
                    return ref
                try:
                    ray.get(ref)
                except Exception:
                    del self._cache[key]
                else:
                    return ref
            # KLayout's LayerInfo needs a serializer to cross a Ray process boundary.
            ray.util.register_serializer(
                kdb.LayerInfo, serializer=str, deserializer=kdb.LayerInfo.from_string
            )
            ref = (
                ray.remote(_run_remote_pcell)
                .options(name=f"{self._pdk_name}.{self.__name__}")
                .remote(
                    self.__wrapped__,
                    self._pdk_name,
                    self._database_url,
                    args,
                    kwargs,
                    self._drop_params,
                    self._type_serializers,
                    self._type_hints_serializer,
                )
            )
            self._cache[key] = ref
            return ref

    def get_cell(self, ref: ObjectRef[int]) -> Cell:
        """Resolve a Ray result in the caller's database session.

        Args:
            ref: Reference to the cell ID returned by a remote submission.

        Returns:
            The persisted cell loaded in the current session.

        Raises:
            LookupError: If the task's cell is missing from the database.
        """
        import ray

        cell_id: int = ray.get(ref)
        cell = get_session().get(Cell, cell_id)
        if cell is None:
            raise LookupError(f"Remote PCell {cell_id} is missing from the database")
        return cell


class RemoteVirtualPCell[**VPCellParams]:
    """Submit a typed PCell function and cache equivalent Ray references."""

    def __init__(
        self,
        vpcell_function: Callable[VPCellParams, VirtualCell],
        pdk_name: str,
        database_url: str,
        signature: inspect.Signature,
        make_key: Callable[..., tuple[Hashable, ...]],
        virtual_pcell_id: int,
        drop_params: tuple[str, ...],
        type_serializers: tuple[tuple[type | UnionType, _Serializer], ...],
        type_hints_serializer: _SerializerMap | None,
    ) -> None:
        """Store the PCell function and database settings for remote submissions."""
        self.__wrapped__ = vpcell_function
        self._pdk_name = pdk_name
        self._database_url = database_url
        self._signature = signature
        self._make_key = make_key
        self._virtual_pcell_id = virtual_pcell_id
        self._drop_params = drop_params
        self._type_serializers = type_serializers
        self._type_hints_serializer = type_hints_serializer
        self._cache: dict[tuple[Hashable, ...], ObjectRef[int]] = {}
        self._lock = RLock()
        self.__name__ = get_function_name(vpcell_function)
        self.__signature__ = signature

    def remote(
        self, *args: VPCellParams.args, **kwargs: VPCellParams.kwargs
    ) -> ObjectRef[int]:
        """Reuse a matching Ray reference or submit the PCell function to a worker.

        A failed cached task is discarded so a subsequent call can retry it.

        Args:
            *args: Positional arguments to bind to the PCell function.
            **kwargs: Keyword arguments to bind to the PCell function.

        Returns:
            A Ray reference to the persisted cell ID.

        Raises:
            TypeError: If the arguments do not match the PCell function's signature.
        """
        import ray

        bound = self._signature.bind(*args, **kwargs)
        bound.apply_defaults()
        key = _variant_key(self._make_key, bound.arguments)
        with self._lock:
            ref = self._cache.get(key)
            if ref is not None:
                ready, _ = ray.wait([ref], timeout=0)
                if not ready:
                    return ref
                try:
                    cell_id: int = ray.get(ref)
                except Exception:
                    del self._cache[key]
                else:
                    with Session(get_session().get_bind()) as lookup:
                        cell = lookup.get(VirtualCell, cell_id)
                        if (
                            cell is not None
                            and cell.pcell_id == self._virtual_pcell_id
                            and cell.hashkey == serialize_hashkey(key)
                        ):
                            return ref
                    del self._cache[key]
            # KLayout's LayerInfo needs a serializer to cross a Ray process boundary.
            ray.util.register_serializer(
                kdb.LayerInfo, serializer=str, deserializer=kdb.LayerInfo.from_string
            )
            ref = (
                ray.remote(_run_remote_vpcell)
                .options(name=f"{self._pdk_name}.{self.__name__}")
                .remote(
                    self.__wrapped__,
                    self._pdk_name,
                    self._database_url,
                    args,
                    kwargs,
                    self._drop_params,
                    self._type_serializers,
                    self._type_hints_serializer,
                )
            )
            self._cache[key] = ref
            return ref

    def get_cell(self, ref: ObjectRef[int]) -> VirtualCell:
        """Resolve a Ray result in the caller's database session.

        Args:
            ref: Reference to the cell ID returned by a remote submission.

        Returns:
            The persisted cell loaded in the current session.

        Raises:
            LookupError: If the task's cell is missing from the database.
        """
        import ray

        cell_id: int = ray.get(ref)
        cell = get_session().get(VirtualCell, cell_id)
        if cell is None:
            raise LookupError(
                f"Remote virtual PCell {cell_id} is missing from the database"
            )
        return cell


class Pdk(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)

    name: str | None = Field(unique=True)
    pcells: list[PCell] = Relationship(
        sa_relationship=relationship("PCell", back_populates="pdk")
    )
    cells: list[Cell] = Relationship(
        sa_relationship=relationship("Cell", back_populates="pdk")
    )

    virtual_pcells: list[VirtualPCell] = Relationship(
        sa_relationship=relationship("VirtualPCell", back_populates="pdk")
    )
    virtual_cells: list[VirtualCell] = Relationship(
        sa_relationship=relationship("VirtualCell", back_populates="pdk")
    )

    _layers: _LayerMap | None = PrivateAttr(default=None)

    def __init__(
        self, *, layers: Mapping[str, LayerPair] | None = None, **data: Any
    ) -> None:
        super().__init__(**data)
        self._layers = _LayerMap(layers)

    @property
    def _layer_map(self) -> _LayerMap:
        # SQLAlchemy loads stored PDK rows without calling __init__.
        if self.__pydantic_private__ is None:
            return _LayerMap()
        return self._layers or _LayerMap()

    def layer(self, value: LayerSpec) -> kdb.LayerInfo:
        """Resolve a PDK layer name, a numeric pair, or KLayout layer information."""
        return self._layer_map.resolve(value)

    @overload
    def pcell[**P](
        self,
        function: Callable[P, Cell],
        /,
    ) -> Callable[P, Cell]: ...

    @overload
    def pcell[**P](
        self, function: Callable[P, Cell], /, *, ray: Literal[True]
    ) -> RemotePCell[P]: ...

    @overload
    def pcell[**P](
        self,
        function: None = None,
        /,
        *,
        ray: Literal[True],
        **kwargs: Unpack[_PCellOptions],
    ) -> Callable[[Callable[P, Cell]], RemotePCell[P]]: ...

    @overload
    def pcell[**P](
        self,
        function: None = None,
        /,
        *,
        drop_params: Sequence[str] = ("self", "cls"),
        type_serializers: _TypeSerializers = (
            (SymmetricCrossSection, attrgetter("id")),
        ),
        type_hints_serializer: _SerializerMap | None = None,
        use_writer: bool = False,
        ray: Literal[False] = False,
    ) -> Callable[[Callable[P, Cell]], Callable[P, Cell]]: ...

    def pcell[**P](
        self,
        function: Callable[P, Cell] | None = None,
        /,
        *,
        drop_params: Sequence[str] = ("self", "cls"),
        type_serializers: _TypeSerializers = (
            (SymmetricCrossSection, attrgetter("id")),
        ),
        type_hints_serializer: _SerializerMap | None = None,
        use_writer: bool = False,
        ray: bool = False,
    ) -> (
        Callable[P, Cell]
        | RemotePCell[P]
        | Callable[[Callable[P, Cell]], Callable[P, Cell] | RemotePCell[P]]
    ):
        """Register a PCell function and reuse cells for matching inputs.

        PCell source changes invalidate the corresponding dependency registration.
        Parameters annotated with ``LayerSpec`` are keyed by their resolved layer pair.

        Args:
            function: PCell function to decorate directly. Omit it to configure a
                decorator.
            drop_params: Parameter names excluded from cache keys.
            type_serializers: Ordered (type, serializer) pairs for matching argument
                values.
            type_hints_serializer: Serializers selected by the function's annotations
                before runtime types are considered.
            use_writer: Whether to persist new cells through the batched writer.
            ray: Whether to expose Ray submissions instead of a synchronous call.

        Returns:
            The wrapped function, a remote PCell handle, or a decorator for either form
            when function is omitted.

        Raises:
            ValueError: If the PDK is unnamed or Ray and the batched writer are both
                requested.
            NotImplementedError: If the database dialect does not support registration.
        """

        def decorate(
            pcell_function: Callable[P, Cell],
        ) -> Callable[P, Cell] | RemotePCell[P]:
            """Register the PCell and build its synchronous wrapper or remote handle."""
            sig = inspect.signature(pcell_function)
            parameter_units = _parameter_units(pcell_function, sig)
            file = _get_path(pcell_function)
            session = get_session()
            name = get_function_name(pcell_function)

            pcell_id, _ = _register_pcell(session, self.name, file, name, PCell)

            hints = _parameter_hints(pcell_function)
            serializers = (
                {SymmetricCrossSection: kcl_cross_section_serializer()}
                if type_hints_serializer is None
                else dict(type_hints_serializer)
            )
            serializers.setdefault(LayerSpec, self._layer_map.key)
            make_key = get_keys_function(
                hints=hints,
                drop_args=drop_params,
                serialize_types=type_serializers,
                serialize_hints=serializers,
            )
            if ray:
                if use_writer:
                    raise ValueError("ray=True cannot be combined with use_writer=True")
                if self.name is None:
                    raise ValueError("Ray PCells require a named PDK")
                return RemotePCell(
                    pcell_function,
                    self.name,
                    str(session.get_bind().engine.url),
                    sig,
                    make_key,
                    pcell_id,
                    tuple(drop_params),
                    tuple(type_serializers),
                    serializers,
                )
            cache: dict[tuple[object, Hashable], int] = {}
            lock = RLock()

            @wraps(pcell_function)
            def wrapper_pcell(*args: P.args, **kwargs: P.kwargs) -> Cell:
                """Reuse a matching cell or build and commit a new one."""
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                params = dict(bound.arguments)
                key = _variant_key(make_key, params)
                key_bytes = serialize_hashkey(key)
                session = get_session()
                cache_key = (session.get_bind(), key)
                with lock:
                    cell_id = cache.get(cache_key)
                    if cell_id is not None:
                        saved = session.get(Cell, cell_id)
                        if saved is not None:
                            validate_virtual_instances(saved)
                            return saved
                        del cache[cache_key]

                    name = get_cell_name(get_function_name(pcell_function), **params)
                    pcell_key = identity(
                        str(session.get_bind().engine.url),
                        str(pcell_id),
                        key_bytes.hex(),
                    )
                    with generation_lock(pcell_key, session.get_bind().engine):
                        with Session(session.get_bind()) as lookup:
                            existing_id = lookup.exec(
                                select(Cell.id).where(
                                    Cell.pcell_id == pcell_id,
                                    Cell.hashkey == key_bytes,
                                )
                            ).first()
                        if existing_id is not None:
                            saved = session.get(Cell, existing_id)
                            if saved is not None:
                                cache[cache_key] = existing_id
                                validate_virtual_instances(saved)
                                return saved

                        with automatic_cell_name.set(name):
                            cell = pcell_function(*args, **kwargs)
                        cell.pcell_id = pcell_id
                        cell.hashkey = key_bytes
                        cell_info = cell.info
                        cell_parameters = cell.parameters
                        cell_parameter_units = cell.parameter_units
                        cell_parameters.data = {
                            name: serialize_setting(value)
                            for name, value in params.items()
                        }
                        cell_parameter_units.data = parameter_units.copy()
                        if use_writer:
                            cell_id = submit_cell(cell, flush=True).result()
                            saved = session.get(Cell, cell_id)
                            if saved is None:
                                raise RuntimeError(
                                    "Writer committed a cell that cannot be loaded"
                                )
                            cache[cache_key] = cell_id
                            return saved
                        cell_session = get_context_session(cell)
                        cell_session.add(cell)
                        cell_info.data = {**cell_info.data}
                        cell_session.add(cell_info)
                        materialize_virtual_instances(cell)
                        cell_session.flush()
                        validate_virtual_instances(cell)
                        cell_session.commit()
                        if cell.id is not None:
                            cache[cache_key] = cell.id
                        return cell

            return wrapper_pcell

        return decorate(function) if function is not None else decorate

    @overload
    def vpcell[**V](
        self,
        function: Callable[V, VirtualCell],
        /,
    ) -> Callable[V, VirtualCell]: ...

    @overload
    def vpcell[**V](
        self, function: Callable[V, VirtualCell], /, *, ray: Literal[True]
    ) -> RemoteVirtualPCell[V]: ...

    @overload
    def vpcell[**V](
        self,
        function: None = None,
        /,
        *,
        ray: Literal[True],
        **kwargs: Unpack[_PCellOptions],
    ) -> Callable[[Callable[V, VirtualCell]], RemoteVirtualPCell[V]]: ...

    @overload
    def vpcell[**V](
        self,
        function: None = None,
        /,
        *,
        drop_params: Sequence[str] = ("self", "cls"),
        type_serializers: _TypeSerializers = (
            (SymmetricCrossSection, attrgetter("id")),
        ),
        type_hints_serializer: _SerializerMap | None = None,
        use_writer: bool = False,
        ray: Literal[False] = False,
    ) -> Callable[[Callable[V, VirtualCell]], Callable[V, VirtualCell]]: ...

    def vpcell[**V](
        self,
        function: Callable[V, VirtualCell] | None = None,
        /,
        *,
        drop_params: Sequence[str] = ("self", "cls"),
        type_serializers: _TypeSerializers = (
            (SymmetricCrossSection, attrgetter("id")),
        ),
        type_hints_serializer: _SerializerMap | None = None,
        use_writer: bool = False,
        ray: bool = False,
    ) -> (
        Callable[V, VirtualCell]
        | RemoteVirtualPCell[V]
        | Callable[
            [Callable[V, VirtualCell]], Callable[V, VirtualCell] | RemoteVirtualPCell[V]
        ]
    ):
        """Register a virtual PCell and reuse virtual cells for matching inputs.

        PCell source changes invalidate the corresponding dependency registration.
        Parameters annotated with ``LayerSpec`` are keyed by their resolved layer pair.

        Args:
            function: PCell function to decorate directly. Omit it to configure a
                decorator.
            drop_params: Parameter names excluded from cache keys.
            type_serializers: Ordered (type, serializer) pairs for matching argument
                values.
            type_hints_serializer: Serializers selected by the function's annotations
                before runtime types are considered.
            use_writer: Whether to persist new cells through the batched writer.
            ray: Whether to expose Ray submissions instead of a synchronous call.

        Returns:
            The wrapped function, a remote PCell handle, or a decorator for either form
            when function is omitted.

        Raises:
            ValueError: If the PDK is unnamed or Ray and the batched writer are both
                requested.
            NotImplementedError: If the database dialect does not support registration.
        """

        def decorate(
            vpcell_function: Callable[V, VirtualCell],
        ) -> Callable[V, VirtualCell] | RemoteVirtualPCell[V]:
            """Register the PCell and build its synchronous wrapper or remote handle."""
            sig = inspect.signature(vpcell_function)
            parameter_units = _parameter_units(vpcell_function, sig)
            file = _get_path(vpcell_function)
            session = get_session()
            name = get_function_name(vpcell_function)

            if ray and use_writer:
                raise ValueError("ray=True cannot be combined with use_writer=True")
            pcell_id, registered_pdk_id = _register_pcell(
                session, self.name, file, name, VirtualPCell
            )

            hints = _parameter_hints(vpcell_function)
            serializers = (
                {SymmetricCrossSection: kcl_cross_section_serializer()}
                if type_hints_serializer is None
                else dict(type_hints_serializer)
            )
            serializers.setdefault(LayerSpec, self._layer_map.key)
            make_key = get_keys_function(
                hints=hints,
                drop_args=drop_params,
                serialize_types=type_serializers,
                serialize_hints=serializers,
            )
            if ray:
                if self.name is None:
                    raise ValueError("Ray PCells require a named PDK")
                return RemoteVirtualPCell(
                    vpcell_function,
                    self.name,
                    str(session.get_bind().engine.url),
                    sig,
                    make_key,
                    pcell_id,
                    tuple(drop_params),
                    tuple(type_serializers),
                    serializers,
                )
            cache: dict[tuple[object, Hashable], int] = {}
            lock = RLock()

            @wraps(vpcell_function)
            def wrapper_pcell(*args: V.args, **kwargs: V.kwargs) -> VirtualCell:
                """Reuse a matching cell or build and commit a new one."""
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                params = dict(bound.arguments)
                key = _variant_key(make_key, params)
                key_bytes = serialize_hashkey(key)
                session = get_session()
                cache_key = (session.get_bind(), key)
                with lock:
                    cell_id = cache.get(cache_key)
                    if cell_id is not None:
                        saved = session.get(
                            VirtualCell, cell_id, populate_existing=True
                        )
                        if (
                            saved is not None
                            and saved.pcell_id == pcell_id
                            and saved.hashkey == key_bytes
                        ):
                            return saved
                        del cache[cache_key]

                    name = get_cell_name(get_function_name(vpcell_function), **params)
                    pcell_key = identity(
                        str(session.get_bind().engine.url),
                        "virtualpcell",
                        str(pcell_id),
                        key_bytes.hex(),
                    )
                    with generation_lock(pcell_key, session.get_bind().engine):
                        with Session(session.get_bind()) as lookup:
                            existing_id = lookup.exec(
                                select(VirtualCell.id).where(
                                    VirtualCell.pcell_id == pcell_id,
                                    VirtualCell.hashkey == key_bytes,
                                )
                            ).first()
                        if existing_id is not None:
                            saved = session.get(
                                VirtualCell, existing_id, populate_existing=True
                            )
                            if saved is not None:
                                cache[cache_key] = existing_id
                                return saved

                        try:
                            with automatic_cell_name.set(name):
                                cell = vpcell_function(*args, **kwargs)
                        except Exception:
                            if not use_writer:
                                session.rollback()
                            raise
                        if not isinstance(cell, VirtualCell):
                            if not use_writer:
                                session.rollback()
                            raise TypeError("A virtual PCell must return a VirtualCell")
                        cell.pcell_id = pcell_id
                        cell.pdk_id = registered_pdk_id
                        cell.hashkey = key_bytes
                        if cell.info is None:
                            cell.info = VirtualCellInfo()
                        if cell.parameters is None:
                            cell.parameters = VirtualCellParameters()
                        if cell.parameter_units is None:
                            cell.parameter_units = VirtualCellParameterUnits()
                        cell_parameters = cell.parameters
                        cell_parameter_units = cell.parameter_units
                        cell_parameters.data = {
                            name: serialize_setting(value)
                            for name, value in params.items()
                        }
                        cell_parameter_units.data = parameter_units.copy()
                        if use_writer:
                            cell_id = submit_virtual_cell(cell, flush=True).result()
                            saved = session.get(
                                VirtualCell, cell_id, populate_existing=True
                            )
                            if saved is None:
                                raise RuntimeError(
                                    "Writer committed a cell that cannot be loaded"
                                )
                            cache[cache_key] = cell_id
                            return saved
                        cell_session = object_session(cell) or session
                        cell_session.add(cell)
                        try:
                            with cell_session.no_autoflush:
                                validate_source_hierarchy(cell)
                            cell_session.commit()
                        except Exception:
                            cell_session.rollback()
                            raise
                        if cell.id is not None:
                            cache[cache_key] = cell.id
                        return cell

            return wrapper_pcell

        return decorate(function) if function is not None else decorate

    def create_cell(self, name: str | None = None, *, persist: bool = True) -> Cell:
        """Create an empty cell associated with this PDK.

        Args:
            name: Explicit name, or None to use the active PCell's automatic name.
            persist: Whether to add the cell to the current session for a later commit.

        Returns:
            The newly initialized cell.

        Raises:
            ValueError: If the PDK has no name.
        """
        if self.name is None:
            raise ValueError("A PDK needs a name to create cells")
        pdk = get_or_create_pdk(self.name) if self.id is None else self
        return _create_cell(name=name, pdk=pdk, persist=persist)

    def create_virtual_cell(
        self, name: str | None = None, *, persist: bool = True
    ) -> VirtualCell:
        """Create a virtual cell owned by this PDK."""
        if self.name is None:
            raise ValueError("A PDK needs a name to create virtual cells")
        pdk = get_or_create_pdk(self.name) if self.id is None else self
        if persist:
            return create_virtual_cell(name, pdk=pdk)
        cell = create_virtual_cell(name, persist=False)
        cell.pdk_id = pdk.id
        return cell


def _register_pcell(
    session: Session,
    pdk_name: str | None,
    file: Path,
    name: str,
    pcell_type: type[PCell | VirtualPCell],
) -> tuple[int, int]:
    """Register a PCell or VirtualPCell and refresh stale outputs."""
    if pdk_name is None:
        raise ValueError("PCells require a named PDK")
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        insert_pcell = sqlite_insert(pcell_type)
    elif dialect == "postgresql":
        insert_pcell = postgresql_insert(pcell_type)
    else:
        raise NotImplementedError(f"Unsupported database dialect: {dialect}")

    from ..config import settings

    if settings.pcell_source_root is not None:
        root = settings.pcell_source_root.resolve()
        if file.is_relative_to(root):
            file = file.relative_to(root)
    lock_key = identity(str(session.get_bind().engine.url), file.as_posix())
    with generation_lock(lock_key, session.get_bind().engine):
        file_hash = source_hash(file)
        pdk_id = get_or_create_pdk(pdk_name).id
        assert pdk_id is not None
        dependency = session.exec(
            select(Dependency).where(Dependency.path == file)
        ).one_or_none()
        if dependency is None:
            dependency = Dependency(path=file, file_hash=file_hash)
            session.add(dependency)
            session.flush()
        elif dependency.file_hash != file_hash:
            refresh_dependencies(session, [(dependency, file_hash)])
        session.exec(
            insert_pcell.values(
                name=name, pdk_id=pdk_id, dependency_id=dependency.id
            ).on_conflict_do_nothing(index_elements=["pdk_id", "dependency_id", "name"])
        )
        pcell_id = session.exec(
            select(pcell_type.id).where(
                pcell_type.name == name,
                pcell_type.pdk_id == pdk_id,
                pcell_type.dependency_id == dependency.id,
            )
        ).one()
        session.commit()
    return pcell_id, pdk_id


def get_function_name(f: Callable[..., object]) -> str:
    """Resolve a callable name, following wrapped functions such as partials.

    Args:
        f: Callable to inspect.

    Returns:
        The first available callable name.

    Raises:
        ValueError: If neither the callable nor its wrapped function has a name.
    """
    if hasattr(f, "__name__"):
        return str(f.__name__)
    if hasattr(f, "func") and callable(f.func):
        return get_function_name(f.func)
    raise ValueError(f"Function {f} has no name.")


def get_keys_function(
    hints: dict[str, type],
    drop_args: Sequence[str],
    serialize_types: _TypeSerializers,
    serialize_hints: _SerializerMap,
) -> Callable[..., tuple[Hashable, ...]]:
    """Build a function that normalizes arguments into a PCell cache key.

    Args:
        hints: PCell function type hints keyed by parameter name.
        drop_args: Names to remove from keyword arguments before hashing.
        serialize_types: Ordered serializers matched against runtime value types.
        serialize_hints: Serializers matched against declared types with priority over
            runtime types.

    Returns:
        A callable that produces a key from the normalized arguments.
    """
    types_ = tuple(st[0] for st in serialize_types)

    def _keys_function(*args: object, **kwargs: object) -> tuple[Hashable, ...]:
        """Apply the configured serializers and build a cachetools key."""
        for arg in drop_args:
            kwargs.pop(arg, None)

        updates: dict[str, object] = {}
        for key, value in kwargs.items():
            if key in hints and hints[key] in serialize_hints:
                updates[key] = serialize_hints[hints[key]](value)
            elif isinstance(value, types_):
                for type_, serializer in serialize_types:
                    if isinstance(value, type_):
                        updates[key] = serializer(value)
                        break
            elif type(value) is int and hints.get(key) in (float, float | None):
                # Keep persisted pickle keys consistent with numeric equality in memory.
                updates[key] = float(value)
            elif isinstance(value, tuple) and get_origin(hints.get(key)) is tuple:
                args_ = get_args(hints[key])
                if args_ == (float, ...) or (
                    len(args_) == len(value) and all(t is float for t in args_)
                ):
                    updates[key] = tuple(map(float, value))
        kwargs.update(updates)
        return hashkey(*args, **kwargs)

    return _keys_function


def _get_path(f: Callable[..., object]) -> Path:
    """Resolve a callable's source path, unwrapping partials as needed."""
    if isinstance(f, FunctionType):
        # A function shipped by value can retain the driver's absolute filename.
        from ..config import settings

        if settings.pcell_source_root is not None:
            # Cloudpickle may deserialize the function before importing its module.
            parts = (f.__module__ or "").split(".")
            if all(part.isidentifier() for part in parts):
                base = settings.pcell_source_root.joinpath(*parts)
                for candidate in (base.with_suffix(".py"), base / "__init__.py"):
                    if candidate.is_file():
                        return candidate.resolve()
        return Path(f.__code__.co_filename).expanduser().resolve()
    if isinstance(f, functools.partial):
        return _get_path(f.func)
    code = getattr(f, "__code__", None)
    if code is None:
        raise ValueError(f"Failed to retrieve path of code for function {f}")
    return Path(code.co_filename).expanduser().resolve()


def get_or_create_pdk(name: str) -> Pdk:
    """Get a named PDK, registering it first if it does not exist.

    Args:
        name: Unique PDK name in the current database.

    Returns:
        The registered PDK loaded in the current session.

    Raises:
        NotImplementedError: If the database dialect does not support registration.
    """
    session = get_session()
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        stmt = sqlite_insert(Pdk)
    elif dialect == "postgresql":
        stmt = postgresql_insert(Pdk)
    else:
        raise NotImplementedError(f"Unsupported database dialect: {dialect}")
    with generation_lock(
        identity(str(session.get_bind().engine.url), "pdk", name),
        session.get_bind().engine,
    ):
        with Session(session.get_bind()) as writer:
            writer.exec(
                stmt.values(name=name).on_conflict_do_nothing(index_elements=["name"])
            )
            writer.commit()
        return session.exec(select(Pdk).where(Pdk.name == name)).one()
