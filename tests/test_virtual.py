"""Virtual layout geometry and its persisted regular snapshots."""

from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

import maskyard as my
from maskyard import engine as database
from maskyard.models.cell import create_cell
from maskyard.models.virtual import validate_virtual_instances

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
            virtual, trans=trans, a=my.kdb.DVector(8.0004, 0), na=3, nb=1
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
        generated = root.materialize_virtual_instances()
        assert len(generated) == 4
        assert generated[0].cell is root.virtual_instances[0].cell
        assert root.materialize_virtual_instances() == []
        for index, row in enumerate(generated[1:]):
            transform = my.kdb.DCplxTrans(index * 8.0004, 0) * trans
            base = row.cplx_trans.s_trans()
            expected = my.kdb.Region(polygon.transformed(transform).to_itype(root.dbu))
            box = my.kdb.DPolygon(my.kdb.DBox(4, 0, 5, 1))
            expected.insert(box.transformed(transform).to_itype(root.dbu))
            assert not row.cell.instances
            actual = my.kdb.Region(row.cell.shapes(LAYER)).transformed(base)
            assert (actual ^ expected).is_empty()
        session.commit()
        assert all(row.virtual_instance_id is not None for row in generated)
        validate_virtual_instances(root)

    with database.session_context() as session:
        root = session.get_one(my.Cell, root_id)
        source = root.virtual_instances[1]
        for row in source.instances:
            session.delete(row)
        session.commit()
        assert session.get(my.VirtualInstance, source.id) is source
        assert len(root.materialize_virtual_instances()) == 3
        session.rollback()
        assert not source.instances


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
        regular.attach_port("p", cross_section)
        virtual = my.create_virtual_cell("virtual")
        virtual.attach_port("p", cross_section, trans=my.kdb.DCplxTrans(0.0003, 0))
        root = create_cell("root")
        target = root.add_instance(regular, trans=my.kdb.Trans(2000, 0))
        source = root.add_virtual_instance(
            virtual,
            trans=my.kdb.DCplxTrans(0.5, 0),
            a=my.kdb.DVector(0.0004, 0),
            na=3,
            nb=1,
        )
        source.connect(("p", 1, 0), target, "p")
        assert source.get_port("p", 1).dcplx_trans.disp.x == pytest.approx(2)
        assert source.get_port("p", 2).dcplx_trans.disp.x == pytest.approx(1.9996)
        generated = root.materialize_virtual_instances()
        session.commit()
        assert generated[1].get_port("p").dcplx_trans.disp.x == pytest.approx(2)
