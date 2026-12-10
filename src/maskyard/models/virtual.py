"""Persist micrometer geometry and materialize it onto the layout grid."""

from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from math import isclose
from typing import TYPE_CHECKING, Self
from uuid import uuid4
from warnings import warn

from sqlalchemy import inspect
from sqlalchemy.exc import MultipleResultsFound, NoResultFound
from sqlalchemy.orm import object_session, relationship
from sqlmodel import JSON, Field, Relationship, SQLModel

from .. import kdb
from ..config import settings
from ..engine import get_session
from .cell import Cell, automatic_cell_name, create_cell
from .instance import Instance, InstanceInfo, VirtualInstance
from .port import VirtualCellPort
from .transformable import Transformable

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .cross_section import SymmetricCrossSection
    from .layer import Layer


def _layer_key(layer: Layer | kdb.LayerInfo) -> str:
    return f"{layer.layer}/{layer.datatype}"


@dataclass
class VirtualShapes:
    """An editable view of the polygons on one virtual layer."""

    cell: VirtualCell
    layer: str

    def insert(
        self, shape: kdb.DBox | kdb.DPolygon | kdb.DSimplePolygon | kdb.DPath
    ) -> None:
        if isinstance(shape, kdb.DPath):
            shape = shape.polygon()
        polygon = shape if isinstance(shape, kdb.DPolygon) else kdb.DPolygon(shape)
        encoded = polygon.to_bytes().hex()
        self.cell.polygons = {
            **self.cell.polygons,
            self.layer: [*self.cell.polygons.get(self.layer, ()), encoded],
        }

    def __iter__(self) -> Iterator[kdb.DPolygon]:
        return (
            kdb.DPolygon.from_bytes(bytes.fromhex(polygon))
            for polygon in self.cell.polygons.get(self.layer, ())
        )

    def clear(self) -> None:
        self.cell.polygons = {
            layer: polygons
            for layer, polygons in self.cell.polygons.items()
            if layer != self.layer
        }


class VirtualCell(SQLModel, Transformable, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str
    polygons: dict[str, list[str]] = Field(default_factory=dict, sa_type=JSON)
    ports: list[VirtualCellPort] = Relationship(
        sa_relationship=relationship(
            "VirtualCellPort", back_populates="cell", cascade="all, delete-orphan"
        )
    )
    instances: list[VirtualInstance] = Relationship(
        sa_relationship=relationship(
            "VirtualInstance",
            back_populates="parent_virtual_cell",
            cascade="all, delete-orphan",
            foreign_keys="[VirtualInstance.parent_virtual_cell_id]",
        ),
    )
    virtual_references: list[VirtualInstance] = Relationship(
        sa_relationship=relationship(
            "VirtualInstance",
            back_populates="virtual_cell",
            foreign_keys="[VirtualInstance.virtual_cell_id]",
            cascade="all, delete",
        ),
    )

    def shapes(self, layer: Layer | kdb.LayerInfo) -> VirtualShapes:
        return VirtualShapes(self, _layer_key(layer))

    def add_instance(
        self,
        cell: Cell | VirtualCell,
        *,
        name: str | None = None,
        trans: kdb.DCplxTrans | None = None,
        a: kdb.DVector | None = None,
        b: kdb.DVector | None = None,
        na: int = 0,
        nb: int = 0,
    ) -> VirtualInstance:
        instance = make_virtual_instance(
            cell, name=name, trans=trans, a=a, b=b, na=na, nb=nb
        )
        self.instances.append(instance)
        return instance

    def attach_port(
        self,
        name: str,
        cross_section: SymmetricCrossSection,
        *,
        trans: kdb.Trans | kdb.DCplxTrans = kdb.Trans.R0,
    ) -> VirtualCellPort:
        port = VirtualCellPort(
            name=name, cross_section=cross_section, transformation=_as_double(trans)
        )
        self.ports.append(port)
        return port

    def get_port(self, name: str) -> VirtualCellPort:
        matches = [port for port in self.ports if port.name == name]
        if not matches:
            raise NoResultFound(f"Port {name!r} does not exist on {self.name!r}")
        if len(matches) > 1:
            raise MultipleResultsFound(
                f"Multiple ports named {name!r} on {self.name!r}"
            )
        return matches[0]

    def dbbox(self, layer: Layer | kdb.LayerInfo | None = None) -> kdb.DBox:
        return source_bounds(self, layer)

    def bbox(self, layer: Layer | kdb.LayerInfo | None = None) -> kdb.Box:
        return self.dbbox(layer).to_itype(settings.dbu)

    def transform(self, trans: kdb.Trans | kdb.DCplxTrans) -> Self:
        trans = _as_double(trans)
        self.polygons = {
            key: [
                poly.transformed(trans).to_bytes().hex()
                for poly in VirtualShapes(self, key)
            ]
            for key in self.polygons
        }
        for port in self.ports:
            port.transform(trans)
        for instance in self.instances:
            instance.transform(trans)
        return self


def create_virtual_cell(
    name: str | None = None, *, persist: bool = True
) -> VirtualCell:
    """Create a virtual cell and optionally attach it to the current session."""
    if name is None:
        name = automatic_cell_name.get()
        if name is None:
            raise ValueError("A virtual cell requires a name")
        automatic_cell_name.set(None)
    cell = VirtualCell(name=name)
    if persist:
        get_session().add(cell)
    return cell


def make_virtual_instance(
    cell: Cell | VirtualCell,
    *,
    name: str | None,
    trans: kdb.DCplxTrans | None,
    a: kdb.DVector | None,
    b: kdb.DVector | None,
    na: int,
    nb: int,
) -> VirtualInstance:
    if na < 0 or nb < 0 or bool(na) != bool(nb):
        raise ValueError("Array counts must both be positive or both be zero")
    return VirtualInstance(
        name=name,
        dcplx_trans=trans.dup() if trans is not None else kdb.DCplxTrans(),
        a=a.dup() if a is not None else kdb.DVector(),
        b=b.dup() if b is not None else kdb.DVector(),
        na=na,
        nb=nb,
        regular_cell=cell if isinstance(cell, Cell) else None,
        virtual_cell=cell if isinstance(cell, VirtualCell) else None,
    )


def _as_double(trans: kdb.Trans | kdb.DCplxTrans) -> kdb.DCplxTrans:
    return (
        kdb.DCplxTrans(trans.to_dtype(settings.dbu))
        if isinstance(trans, kdb.Trans)
        else trans.dup()
    )


def _source_instances(cell: Cell | VirtualCell) -> Iterator[Instance | VirtualInstance]:
    if isinstance(cell, Cell):
        yield from (inst for inst in cell.instances if inst.virtual_instance is None)
        yield from cell.virtual_instances
    else:
        yield from cell.instances


def source_bounds(
    cell: Cell | VirtualCell,
    layer: Layer | kdb.LayerInfo | None,
) -> kdb.DBox:
    """Bound source geometry and pending placements in micrometers."""
    box = kdb.DBox()
    if isinstance(cell, VirtualCell):
        keys = cell.polygons if layer is None else [_layer_key(layer)]
        for key in keys:
            for polygon in VirtualShapes(cell, key):
                box += polygon.bbox()
    elif cell.geometry is not None:
        geometry = cell.geometry
        if layer is None:
            box = geometry.kdb_cell.dbbox()
        else:
            index = geometry.layout.find_layer(layer.layer, layer.datatype)
            if index is not None:
                box = geometry.kdb_cell.dbbox(index)
    for instance in _source_instances(cell):
        if isinstance(instance, VirtualInstance):
            box += instance.dbbox(layer)
        else:
            child = source_bounds(instance.cell, layer).transformed(
                instance.dcplx_trans
            )
            a = instance.a.to_dtype(settings.dbu) * max(0, instance.na - 1)
            b = instance.b.to_dtype(settings.dbu) * max(0, instance.nb - 1)
            box += child + child.moved(a.x, a.y) + child.moved(b.x, b.y)
            box += child.moved(a.x + b.x, a.y + b.y)
    return box


def _check_acyclic(
    cell: Cell | VirtualCell, active: set[int], checked: set[int]
) -> None:
    key = id(cell)
    if key in active:
        raise ValueError(f"Instance hierarchy contains a cycle at {cell.name!r}")
    if key in checked:
        return
    active.add(key)
    for instance in _source_instances(cell):
        _check_acyclic(instance.cell, active, checked)
    active.remove(key)
    checked.add(key)


def _offsets(instance: Instance | VirtualInstance) -> Iterator[kdb.DVector]:
    if isinstance(instance, Instance):
        a = instance.a.to_dtype(settings.dbu)
        b = instance.b.to_dtype(settings.dbu)
    else:
        a, b = instance.a, instance.b
    for ia in range(max(1, instance.na)):
        for ib in range(max(1, instance.nb)):
            yield ia * a + ib * b


def _collect_shapes(
    source: Cell | VirtualCell,
    trans: kdb.DCplxTrans,
    regions: dict[tuple[int, int], kdb.Region],
    texts: dict[tuple[int, int], list[kdb.Text]],
) -> None:
    dbu = settings.dbu
    if isinstance(source, VirtualCell):
        for layer in source.polygons:
            number, datatype = map(int, layer.split("/"))
            for polygon in VirtualShapes(source, layer):
                regions[number, datatype].insert(
                    polygon.transformed(trans).to_itype(dbu)
                )
    elif source.geometry is not None:
        layout = source.geometry.layout
        cell = source.geometry.kdb_cell
        for index in layout.layer_indexes():
            layer = layout.get_info(index)
            key = layer.layer, layer.datatype
            for shape in cell.shapes(index):
                if shape.is_text():
                    texts[key].append(shape.dtext.transformed(trans).to_itype(dbu))
                elif (
                    shape.is_box()
                    or shape.is_polygon()
                    or shape.is_simple_polygon()
                    or shape.is_path()
                ):
                    regions[key].insert(shape.dpolygon.transformed(trans).to_itype(dbu))
    for instance in _source_instances(source):
        for offset in _offsets(instance):
            _collect_shapes(
                instance.cell,
                trans * kdb.DCplxTrans(offset) * instance.dcplx_trans,
                regions,
                texts,
            )


def _flat_cell(source: Cell | VirtualCell, delta: kdb.DCplxTrans) -> Cell:
    child = create_cell(f"v_{uuid4().hex[:24]}", persist=False)
    regions: dict[tuple[int, int], kdb.Region] = defaultdict(kdb.Region)
    texts: dict[tuple[int, int], list[kdb.Text]] = defaultdict(list)
    _collect_shapes(source, delta, regions, texts)
    for (layer, datatype), region in regions.items():
        child.shapes(kdb.LayerInfo(layer, datatype)).insert(region.merged())
    for (layer, datatype), labels in texts.items():
        shapes = child.shapes(kdb.LayerInfo(layer, datatype))
        for label in labels:
            shapes.insert(label)
    for port in source.ports:
        child.attach_port(port.name, port.cross_section, trans=delta * port.dcplx_trans)
    if isinstance(source, Cell):
        for attribute in ("info", "parameters", "parameter_units"):
            data = getattr(source, attribute)
            if data is not None:
                getattr(child, attribute).data = deepcopy(data.data)
    return child


@dataclass
class _Placement:
    transform: kdb.DCplxTrans
    a: kdb.Vector
    b: kdb.Vector
    na: int
    nb: int


def _placements(instance: VirtualInstance) -> Iterator[_Placement]:
    dbu = settings.dbu
    a, b = instance.a.to_itype(dbu), instance.b.to_itype(dbu)
    for exact, snapped, count in (
        (instance.a, a, instance.na),
        (instance.b, b, instance.nb),
    ):
        diff = exact - snapped.to_dtype(dbu)
        if count > 1 and max(abs(diff.x), abs(diff.y)) > dbu * 1e-8:
            for offset in _offsets(instance):
                yield _Placement(
                    kdb.DCplxTrans(offset) * instance.dcplx_trans,
                    kdb.Vector(),
                    kdb.Vector(),
                    0,
                    0,
                )
            return
    yield _Placement(instance.dcplx_trans, a, b, instance.na, instance.nb)


def _same_transform(left: kdb.DCplxTrans, right: kdb.DCplxTrans) -> bool:
    distance = left.disp - right.disp
    angle_error = (left.angle - right.angle + 180) % 360 - 180
    return (
        max(abs(distance.x), abs(distance.y)) <= settings.dbu * 1e-8
        and abs(angle_error) <= 1e-9
        and isclose(left.mag, right.mag, rel_tol=1e-12)
        and left.is_mirror() == right.is_mirror()
    )


def _generated(source: VirtualInstance) -> list[Instance]:
    session = object_session(source)
    return [
        row
        for row in source.instances
        if not inspect(row).was_deleted
        and (session is None or row not in session.deleted)
    ]


def validate_virtual_instances(root: Cell) -> None:
    """Warn about generated placements that disagree with their virtual sources."""
    visited: set[int] = set()

    def visit(cell: Cell) -> None:
        if id(cell) in visited:
            return
        visited.add(id(cell))
        for source in cell.virtual_instances:
            generated = _generated(source)
            if not generated:
                continue
            expected = list(_placements(source))
            actual = {row.virtual_element: row for row in generated}
            mismatch = set(actual) != set(range(len(expected)))
            for element, placement in enumerate(expected):
                row = actual.get(element)
                if (
                    row is None
                    or row.virtual_delta is None
                    or not _same_transform(
                        row.dcplx_trans * row.virtual_delta, placement.transform
                    )
                    or (row.a, row.b, row.na, row.nb)
                    != (placement.a, placement.b, placement.na, placement.nb)
                ):
                    mismatch = True
                    break
            if mismatch:
                warn(
                    f"Virtual instance {source.id} disagrees with generated instances "
                    f"{[row.id for row in generated]} in {cell.name!r}",
                    RuntimeWarning,
                    stacklevel=3,
                )
        for row in cell.instances:
            visit(row.cell)

    visit(root)


def materialize_virtual_instances(root: Cell) -> list[Instance]:
    """Stage pending regular placements, retaining the virtual hierarchy."""
    created: list[Instance] = []
    visited: set[int] = set()
    variants: dict[tuple[int, bytes], Cell] = {}
    session = object_session(root)

    def visit(cell: Cell) -> None:
        if id(cell) in visited:
            return
        visited.add(id(cell))
        for row in list(cell.instances):
            visit(row.cell)
        for source in cell.virtual_instances:
            if _generated(source):
                continue
            target = source.cell
            for element, placement in enumerate(_placements(source)):
                precise = placement.transform
                base = kdb.ICplxTrans(precise, settings.dbu).s_trans()
                delta = _as_double(base).inverted() * precise
                if isinstance(target, Cell) and _same_transform(
                    delta, kdb.DCplxTrans()
                ):
                    delta = kdb.DCplxTrans()
                    child = target
                    visit(child)
                else:
                    key = id(target), delta.to_bytes()
                    if key not in variants:
                        variants[key] = _flat_cell(target, delta)
                    child = variants[key]
                row = cell.add_instance(
                    child,
                    name=source.name,
                    trans=base,
                    a=placement.a,
                    b=placement.b,
                    na=placement.na,
                    nb=placement.nb,
                )
                row.virtual_instance = source
                row.virtual_delta = delta
                row.virtual_element = element
                if source.info is not None:
                    row.info = InstanceInfo(id=None, data=deepcopy(source.info.data))
                created.append(row)

    with session.no_autoflush if session is not None else nullcontext():
        _check_acyclic(root, set(), set())
        visit(root)
    return created
