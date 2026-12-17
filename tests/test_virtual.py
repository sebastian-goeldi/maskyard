"""Virtual layout geometry and its persisted regular snapshots."""

from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

import maskyard as my
from maskyard import engine as database
from maskyard.materialization import (
    materialize_virtual_instances,
    validate_virtual_instances,
)
from maskyard.models.cell import create_cell

LAYER = my.kdb.LayerInfo(1, 0)


def test_virtual_hierarchy_round_trip(test_engine: Engine) -> None:
    with database.session_context() as session:
        root = create_cell("root")
        regular = create_cell("regular")
        regular.shapes(LAYER).insert(my.kdb.Box(0, 0, 1000, 1000))
        virtual = my.create_virtual_cell("virtual")
        nested = my.create_virtual_cell("nested")
        polygon = my.kdb.DPolygon(my.kdb.DBox(0.00043, 0, 2, 2))
        polygon.insert_hole(my.kdb.DBox(0.5, 0.5, 1, 1))
        nested.shapes(LAYER).insert(polygon)
        nested.add_instance(regular, trans=my.kdb.DCplxTrans(4, 0))
        virtual.add_instance(nested)
        root.add_virtual_instance(regular, trans=my.kdb.DCplxTrans(10, 0))
        trans = my.kdb.DCplxTrans(1.1, 27, True, 0.0003, 0.0004)
        root.add_virtual_instance(
            virtual,
            trans=trans,
            a=my.kdb.DVector(8, 0),
            b=my.kdb.DVector(0, 6),
            na=3,
            nb=2,
        )
        session.commit()
        root_id = root.id

    with database.session_context() as session:
        root = session.get_one(my.Cell, root_id)
        virtual = root.virtual_instances[1].cell
        assert isinstance(virtual, my.VirtualCell)
        nested = virtual.instances[0].cell
        assert isinstance(nested, my.VirtualCell)
        assert list(nested.shapes(LAYER)) == [polygon]
        assert nested.instances[0].parent is nested
        assert root.virtual_instances[0].parent is root
        assert isinstance(nested.instances[0].cell, my.Cell)
        generated = materialize_virtual_instances(root)
        assert len(generated) == 2
        assert generated[0].cell is root.virtual_instances[0].cell
        assert generated[0].cell.virtual_delta is None
        assert materialize_virtual_instances(root) == []
        row = generated[1]
        assert (row.a, row.b, row.na, row.nb) == (
            my.kdb.Vector(8000, 0),
            my.kdb.Vector(0, 6000),
            3,
            2,
        )
        assert row.cell.virtual_delta is not None
        assert not row.cell.instances
        base = row.cplx_trans.s_trans()
        expected = my.kdb.Region(polygon.transformed(trans).to_itype(root.dbu))
        box = my.kdb.DPolygon(my.kdb.DBox(4, 0, 5, 1))
        expected.insert(box.transformed(trans).to_itype(root.dbu))
        actual = my.kdb.Region(row.cell.shapes(LAYER)).transformed(base)
        assert (actual ^ expected).is_empty()
        session.commit()
        assert all(row.virtual_instance_id is not None for row in generated)
        validate_virtual_instances(root)

    with database.session_context() as session:
        root = session.get_one(my.Cell, root_id)
        source = root.virtual_instances[1]
        row = source.instance
        assert row is not None
        assert row.cell.virtual_delta is not None
        session.delete(row)
        session.commit()
        assert session.get(my.VirtualInstance, source.id) is source
        assert len(materialize_virtual_instances(root)) == 1
        session.rollback()
        assert source.instance is None


def test_invalid_virtual_instance_fks(test_engine: Engine) -> None:
    with database.session_context() as session:
        regular = create_cell("regular")
        virtual = my.create_virtual_cell("virtual")
        placement = regular.add_virtual_instance(virtual)
        session.commit()
        placement.regular_cell = regular
        with pytest.raises(IntegrityError, match="CHECK constraint"):
            session.flush()
        session.rollback()
        placement.parent_cell = None
        with pytest.raises(IntegrityError, match="CHECK constraint"):
            session.flush()


@pytest.mark.parametrize("use_writer", [False, True])
def test_pcell_materialization(test_engine: Engine, use_writer: bool) -> None:
    pdk = my.get_or_create_pdk("virtual_test")

    @pdk.pcell(use_writer=use_writer)
    def device() -> my.Cell:
        virtual = my.create_virtual_cell("virtual", persist=not use_writer)
        virtual.shapes(LAYER).insert(my.kdb.DBox(0, 0, 1, 1))
        cell = create_cell("device", persist=not use_writer)
        cell.add_virtual_instance(virtual)
        return cell

    try:
        with database.session_context() as session:
            cell = device()
            assert cell.instances[0].virtual_instance is cell.virtual_instances[0]
            cell.virtual_instances[0].dmovex(0.0003)
            session.commit()
            with pytest.warns(RuntimeWarning, match="disagrees with generated"):
                assert device() is cell
    finally:
        my.shutdown_writer()


def test_deleting_virtual_source_keeps_exported_snapshot(
    test_engine: Engine, tmp_path: Path
) -> None:
    with database.session_context() as session:
        cell = create_cell("top")
        source = my.create_virtual_cell("source")
        source.shapes(LAYER).insert(my.kdb.DBox(0, 0, 1, 1))
        placement = cell.add_virtual_instance(source)
        session.commit()
        path = tmp_path / "test.oas"
        cell.write(path)
        layout = my.kdb.Layout()
        layout.read(str(path))
        assert layout.cell("top").bbox() == my.kdb.Box(0, 0, 1000, 1000)
        session.delete(placement)
        session.commit()
        assert len(cell.instances) == 1
        assert cell.instances[0].virtual_instance_id is None


def test_virtual_ports_preserve_subgrid_connections(test_engine: Engine) -> None:
    from maskyard.models.enclosure import get_or_create_enclosure

    with database.session_context() as session:
        layer = my.Layer(layer=1, datatype=0)
        enclosure = get_or_create_enclosure(
            session, main_layer=layer, definition={}, name="test"
        )
        cross_section = my.SymmetricCrossSection(
            enclosure=enclosure,
            canonical_name="test",
            width=100,
            layer=layer,
        )
        regular = create_cell("regular")
        regular.attach_port("p", cross_section, port_type="optical")
        virtual = my.create_virtual_cell("virtual")
        virtual.attach_port(
            "p", cross_section, port_type="optical", trans=my.kdb.DCplxTrans(0.0003, 0)
        )
        root = create_cell("root")
        target = root.add_instance(regular, trans=my.kdb.Trans(2000, 0))
        source = root.add_virtual_instance(
            virtual,
            trans=my.kdb.DCplxTrans(0.5, 0),
            a=my.kdb.DVector(0.001, 0),
            na=3,
            nb=1,
        )
        source.connect(("p", 1, 0), target, "p")
        assert source.get_port("p", 1).dcplx_trans.disp.x == pytest.approx(2)
        assert source.get_port("p", 2).dcplx_trans.disp.x == pytest.approx(1.999)
        generated = materialize_virtual_instances(root)
        session.commit()
        assert source.get_port("p", 1).port_type == "optical"
        assert generated[0].get_port("p", 1).port_type == "optical"
        assert generated[0].get_port("p", 1).dcplx_trans.disp.x == pytest.approx(2)


def test_off_grid_virtual_pitches_are_rejected(test_engine: Engine) -> None:
    with database.session_context() as session:
        source = my.create_virtual_cell("source")
        root = create_cell("root")
        with pytest.raises(ValueError, match=r"pitch .* on the DBU grid"):
            root.add_virtual_instance(source, a=my.kdb.DVector(0.0004, 0), na=2, nb=1)
        assert root.virtual_instances == []

        placement = root.add_virtual_instance(
            source, a=my.kdb.DVector(0.001, 0), na=2, nb=1
        )
        with pytest.raises(ValueError, match=r"pitch .* on the DBU grid"):
            placement.transform(my.kdb.DCplxTrans(1, 45, False, 0, 0))
        assert placement.a == my.kdb.DVector(0.001, 0)
        session.commit()
        placement.b = my.kdb.DVector(0, 0.0014)
        with pytest.raises(ValueError, match=r"pitch .* on the DBU grid"):
            session.flush()


def test_generated_array_stays_an_array_in_gds(
    test_engine: Engine, tmp_path: Path
) -> None:
    with database.session_context() as session:
        root = create_cell("root")
        source = my.create_virtual_cell("source")
        source.shapes(LAYER).insert(my.kdb.DBox(0, 0, 1, 1))
        trans = my.kdb.DCplxTrans(1, 25, False, 0.0004, 0)
        placement = root.add_virtual_instance(
            source,
            trans=trans,
            a=my.kdb.DVector(4, 0),
            b=my.kdb.DVector(0, 6),
            na=3,
            nb=2,
        )
        second = root.add_virtual_instance(source, trans=trans)
        path = tmp_path / "array.gds"
        root.write(path)

        assert placement.instance is not None
        assert second.instance is not None
        assert placement.instance.cell is second.instance.cell
        delta = placement.instance.cell.virtual_delta
        assert delta is not None
        assert (placement.instance.dcplx_trans * delta).angle == pytest.approx(
            trans.angle
        )
        assert (placement.instance.dcplx_trans * delta).disp.x == pytest.approx(
            trans.disp.x
        )
        assert (
            session.get_one(my.Cell, placement.instance.cell.id).virtual_delta == delta
        )

        layout = my.kdb.Layout()
        layout.read(str(path))
        instances = list(layout.cell("root").each_inst())
        assert len(instances) == 2
        array = next(instance for instance in instances if instance.is_regular_array())
        assert sorted((array.na, array.nb)) == [2, 3]
        assert sorted((array.a.length(), array.b.length())) == [4000, 6000]


def test_writer_round_trips_a_materialized_array(test_engine: Engine) -> None:
    database.create_db_and_tables()
    root = create_cell("root", persist=False)
    virtual = my.create_virtual_cell("virtual", persist=False)
    virtual.shapes(LAYER).insert(my.kdb.DBox(0, 0, 1, 1))
    root.add_virtual_instance(
        virtual,
        trans=my.kdb.DCplxTrans(0.0004, 0),
        a=my.kdb.DVector(2, 0),
        na=2,
        nb=1,
    )
    row = materialize_virtual_instances(root)[0]
    expected_delta = row.cell.virtual_delta
    writer = my.CellWriter(test_engine)
    try:
        root_id = writer.submit_cell(my.CellWrite.from_cell(root), flush=True).result(
            timeout=3
        )
    finally:
        writer.shutdown()
    with database.session_context() as session:
        saved = session.get_one(my.Cell, root_id)
        assert len(saved.instances) == 1
        assert saved.instances[0].cell.virtual_delta == expected_delta
        assert saved.instances[0].na == 2
        assert saved.instances[0].virtual_instance is saved.virtual_instances[0]
        validate_virtual_instances(saved)


@pytest.mark.parametrize("persisted", [False, True])
def test_transform_rejects_materialized_virtual_instances(
    test_engine: Engine, persisted: bool
) -> None:
    with database.session_context() as session:
        root = create_cell("root")
        root.shapes(LAYER).insert(my.kdb.Box(0, 0, 100, 200))
        source = my.create_virtual_cell("source")
        source.shapes(LAYER).insert(my.kdb.DBox(0, 0, 1, 1))
        root.add_virtual_instance(
            source, trans=my.kdb.DCplxTrans(1, 25, False, 0.0004, 0)
        )
        root.transform(my.kdb.Trans.R90)
        materialize_virtual_instances(root)
        if persisted:
            session.commit()

        shapes = root.geometry.kdb_cell.bbox()
        virtual_trans = root.virtual_instances[0].dcplx_trans.dup()
        regular_trans = root.instances[0].cplx_trans.dup()

        with pytest.raises(RuntimeError, match="materialized virtual instances"):
            root.transform(my.kdb.Trans.R90)

        assert root.geometry.kdb_cell.bbox() == shapes
        assert root.virtual_instances[0].dcplx_trans == virtual_trans
        assert root.instances[0].cplx_trans == regular_trans


@pytest.mark.parametrize("use_writer", [False, True])
def test_virtual_pcell_persists_virtual_root(
    test_engine: Engine, use_writer: bool
) -> None:
    from sqlmodel import select

    from maskyard.models.pcell import PCell, VirtualPCell

    pdk = my.Pdk(name="virtual_pcell")

    @pdk.vpcell(use_writer=use_writer)
    def device(width: float = 0.25) -> my.VirtualCell:
        cell = pdk.create_virtual_cell(persist=not use_writer)
        cell.info["description"] = "virtual"
        child = my.create_virtual_cell("child", persist=not use_writer)
        child.shapes(LAYER).insert(my.kdb.DBox(0, 0, width, 1))
        cell.add_instance(child, trans=my.kdb.DCplxTrans(0.0004, 0))
        return cell

    with database.session_context() as session:
        saved = device()
        saved_id = saved.id
        assert saved_id is not None
        assert device(width=0.25) is saved
        assert saved.pdk is not None
        assert saved.pdk.name == "virtual_pcell"
        assert saved.info["description"] == "virtual"
        assert saved.parameters["width"] == 0.25
        assert saved.parameter_units["width"] == "float"
        assert session.exec(select(PCell)).all() == []
        assert session.exec(select(VirtualPCell)).one().id == saved.pcell_id
        assert session.exec(select(my.Cell)).all() == []
    with database.session_context() as session:
        loaded = device(0.25)
        assert loaded is session.get(my.VirtualCell, saved_id)
        assert loaded.instances[0].dcplx_trans.disp.x == pytest.approx(0.0004)
        root = create_cell("materialized")
        root.add_virtual_instance(loaded)
        assert len(materialize_virtual_instances(root)) == 1


@pytest.mark.parametrize("virtual_source", [False, True])
@pytest.mark.parametrize("virtual_target", [False, True])
@pytest.mark.parametrize("port_api", [False, True])
@pytest.mark.parametrize(
    ("use_angle", "mirror", "orientation"),
    [(True, False, 180), (True, True, 180), (False, False, 0)],
)
def test_connect_instance_port_pairs(
    test_engine: Engine,
    virtual_source: bool,
    virtual_target: bool,
    port_api: bool,
    use_angle: bool,
    mirror: bool,
    orientation: int,
) -> None:
    from maskyard.models.enclosure import get_or_create_enclosure

    with database.session_context() as session:
        layer = my.Layer(layer=1, datatype=0)
        enclosure = get_or_create_enclosure(
            session, main_layer=layer, definition={}, name="connect"
        )
        section = my.SymmetricCrossSection(
            enclosure=enclosure, canonical_name="connect", width=100, layer=layer
        )
        regular = create_cell("regular")
        regular.attach_port(
            "p", section, port_type="optical", trans=my.kdb.Trans(100, 0)
        )
        virtual = my.create_virtual_cell("virtual")
        virtual.attach_port(
            "p", section, port_type="optical", trans=my.kdb.Trans(100, 0)
        )
        session.commit()

        parent = create_cell("parent", persist=False)
        if virtual_source:
            source = parent.add_virtual_instance(
                virtual,
                trans=my.kdb.DCplxTrans(0.5, 0),
                a=my.kdb.DVector(0.1, 0),
                na=2,
                nb=1,
            )
        else:
            source = parent.add_instance(
                regular,
                trans=my.kdb.Trans(500, 0),
                a=my.kdb.Vector(100, 0),
                na=2,
                nb=1,
            )
        if virtual_target:
            target = parent.add_virtual_instance(
                virtual, trans=my.kdb.DCplxTrans(1.9, 0)
            )
        else:
            target = parent.add_instance(regular, trans=my.kdb.Trans(1900, 0))
        source_port = source.get_port("p", 1)
        target_port = target.get_port("p")
        if port_api:
            assert (
                source_port.connect(target_port, mirror=mirror, use_angle=use_angle)
                is source_port
            )
        else:
            assert (
                source.connect(
                    ("p", 1, 0), target, "p", mirror=mirror, use_angle=use_angle
                )
                is source
            )
        assert source_port.dcenter == pytest.approx(target_port.dcenter)
        assert source_port.orientation == pytest.approx(orientation)
        assert source_port.dcplx_trans.is_mirror() is mirror

        if not virtual_source and virtual_target:
            target.dcplx_trans = my.kdb.DCplxTrans(1.9, 0)
            virtual.get_port("p").dcplx_trans = my.kdb.DCplxTrans(0.1004, 0)
            session.add(parent)
            session.flush()
            before = source.dcplx_trans
            with pytest.raises(ValueError, match="off the DBU grid"):
                if port_api:
                    source_port.connect(target_port, use_angle=False)
                else:
                    source.connect(("p", 1, 0), target, "p", use_angle=False)
            assert source.dcplx_trans == before
            session.rollback()
            assert parent.id is not None
            assert session.get(my.Cell, parent.id) is None
