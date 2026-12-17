"""Materialize virtual placements and geometry onto the layout grid."""

from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from copy import deepcopy
from math import isclose
from typing import TYPE_CHECKING
from uuid import uuid4
from warnings import warn

from sqlalchemy import inspect
from sqlalchemy.orm import object_session

from . import kdb
from .config import settings
from .models.cell import Cell, VirtualCell, create_cell, iter_source_instances
from .models.geometry import VirtualShapes
from .models.instance import Instance, InstanceInfo, VirtualInstance
from .models.trans import as_double_transform

if TYPE_CHECKING:
    from collections.abc import Iterator


def _check_acyclic(
    cell: Cell | VirtualCell, active: set[int], checked: set[int]
) -> None:
    key = id(cell)
    if key in active:
        raise ValueError(f"Instance hierarchy contains a cycle at {cell.name!r}")
    if key in checked:
        return
    active.add(key)
    for instance in iter_source_instances(cell):
        if isinstance(instance, VirtualInstance):
            instance.array_vectors()
        _check_acyclic(instance.cell, active, checked)
    active.remove(key)
    checked.add(key)


def validate_source_hierarchy(root: Cell | VirtualCell) -> None:
    """Check for hierarchy cycles and validate virtual array pitches."""
    _check_acyclic(root, set(), set())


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
    for instance in iter_source_instances(source):
        for offset in _offsets(instance):
            _collect_shapes(
                instance.cell,
                trans * kdb.DCplxTrans(offset) * instance.dcplx_trans,
                regions,
                texts,
            )


def _flat_cell(source: Cell | VirtualCell, delta: kdb.DCplxTrans) -> Cell:
    child = create_cell(f"v_{uuid4().hex[:24]}", persist=False)
    child.virtual_delta = delta.dup()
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
        child.attach_port(
            port.name,
            port.cross_section,
            port_type=port.port_type,
            trans=delta * port.dcplx_trans,
        )
    if isinstance(source, Cell):
        for attribute in ("info", "parameters", "parameter_units"):
            data = getattr(source, attribute)
            if data is not None:
                getattr(child, attribute).data = deepcopy(data.data)
    return child


def _same_transform(left: kdb.DCplxTrans, right: kdb.DCplxTrans) -> bool:
    distance = left.disp - right.disp
    angle_error = (left.angle - right.angle + 180) % 360 - 180
    return (
        max(abs(distance.x), abs(distance.y)) <= settings.dbu * 1e-8
        and abs(angle_error) <= 1e-9
        and isclose(left.mag, right.mag, rel_tol=1e-12)
        and left.is_mirror() == right.is_mirror()
    )


def get_materialized_instance(source: VirtualInstance) -> Instance | None:
    """Return the generated instance if it still exists."""
    row = source.instance
    session = object_session(source)
    if (
        row is not None
        and not inspect(row).was_deleted
        and (session is None or row not in session.deleted)
    ):
        return row
    return None


def validate_virtual_instances(root: Cell) -> None:
    """Warn about generated placements that disagree with their virtual sources."""
    visited: set[int] = set()

    def visit(cell: Cell) -> None:
        if id(cell) in visited:
            return
        visited.add(id(cell))
        for source in cell.virtual_instances:
            row = get_materialized_instance(source)
            if row is None:
                continue
            a, b = source.array_vectors()
            # If the source already points to this regular cell, its local
            # geometry includes any delta from an earlier materialization.
            delta = row.cell.virtual_delta if row.cell is not source.cell else None
            actual = row.dcplx_trans if delta is None else row.dcplx_trans * delta
            if not _same_transform(actual, source.dcplx_trans) or (
                row.a,
                row.b,
                row.na,
                row.nb,
            ) != (a, b, source.na, source.nb):
                warn(
                    f"Virtual instance {source.id} disagrees with generated instance "
                    f"{row.id} in {cell.name!r}",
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
            if get_materialized_instance(source):
                continue
            target = source.cell
            a, b = source.array_vectors()
            precise = source.dcplx_trans
            base = kdb.ICplxTrans(precise, settings.dbu).s_trans()
            delta = as_double_transform(base).inverted() * precise
            if isinstance(target, Cell) and _same_transform(delta, kdb.DCplxTrans()):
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
                a=a,
                b=b,
                na=source.na,
                nb=source.nb,
            )
            row.virtual_instance = source
            if source.info is not None:
                row.info = InstanceInfo(id=None, data=deepcopy(source.info.data))
            created.append(row)

    with session.no_autoflush if session is not None else nullcontext():
        validate_source_hierarchy(root)
        visit(root)
    return created
