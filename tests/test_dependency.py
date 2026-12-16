from hashlib import sha256
from os import utime
from pathlib import Path
from runpy import run_path
from textwrap import dedent

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session as SASession
from sqlmodel import Session, col, select

from maskyard import Cell, Instance, Pdk, VirtualCell, create_virtual_cell
from maskyard.engine import get_context_session, session_context
from maskyard.models.cell import (
    CellInfo,
    CellParameters,
    CellParameterUnits,
    create_cell,
)
from maskyard.models.dependency import Dependency, find_and_clean_changed_dependencies
from maskyard.models.geometry import Geometry
from maskyard.models.instance import InstanceInfo
from maskyard.models.pcell import PCell, VirtualPCell


def test_source_change_rebuilds_only_the_affected_pcell(
    test_engine: Engine, tmp_path: Path
) -> None:
    source = tmp_path / "component.py"
    other_source = tmp_path / "other_component.py"
    original = dedent("""\
        from maskyard import Cell, Pdk

        pdk = Pdk(name="source-change")

        @pdk.pcell
        def component() -> Cell:
            cell = pdk.create_cell()
            cell.info["version"] = 1
            return cell
        """)
    source.write_text(original, encoding="utf-8")
    other_source.write_text(
        original.replace("def component(", "def other_component("), encoding="utf-8"
    )
    with session_context():
        original_cell = run_path(str(source))["component"]()
        unaffected_cell = run_path(str(other_source))["other_component"]()
        assert original_cell.info["version"] == 1
        unaffected_id = unaffected_cell.id

    # Change the contents while keeping the file size and modification time.
    stat = source.stat()
    source.write_text(
        original.replace('["version"] = 1', '["version"] = 2'), encoding="utf-8"
    )
    utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with Session(test_engine) as session:
        find_and_clean_changed_dependencies(session)

    with session_context() as session:
        assert session.exec(select(col(Cell.id))).all() == [unaffected_id]
        rebuilt = run_path(str(source))["component"]()
        assert rebuilt.info["version"] == 2


@pytest.mark.parametrize("foreign_keys", [False, True])
def test_changed_dependency_evicts_generated_cells_and_ancestors(
    test_engine: Engine, tmp_path: Path, foreign_keys: bool
) -> None:
    source = tmp_path / "component.py"
    source.write_bytes(b"old")
    with test_engine.connect() as connection:
        if foreign_keys:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            connection.commit()
        with Session(connection) as session:
            dependency = Dependency(path=source, file_hash=sha256(b"old").hexdigest())
            pcell = PCell(name="component", dependency=dependency, pdk=Pdk(name="test"))
            first = create_cell("first", persist=False)
            second = create_cell("second", persist=False)
            first.pcell = second.pcell = pcell
            parent = create_cell("parent", persist=False)
            top = create_cell("top", persist=False)
            unrelated = create_cell("unrelated", persist=False)
            parent.add_instance(first).info = InstanceInfo(id=None)
            parent.add_instance(second)
            top.add_instance(parent)
            top.add_instance(unrelated)
            factory = VirtualPCell(name="virtual", dependency=dependency, pdk=pcell.pdk)
            virtual = create_virtual_cell("virtual", persist=False)
            virtual.pcell = factory
            virtual_parent = create_cell("virtual_parent", persist=False)
            virtual_parent.add_virtual_instance(virtual)
            session.add(virtual_parent)
            session.add(top)
            session.commit()
            unrelated_id = unrelated.id
            pcell_id = pcell.id
            virtual_pcell_id = factory.id

        with Session(connection) as cleanup_session:
            find_and_clean_changed_dependencies(cleanup_session)
            assert len(cleanup_session.exec(select(Cell)).all()) == 6

            source.write_bytes(b"new")
            find_and_clean_changed_dependencies(cleanup_session)

            with Session(test_engine) as session:
                assert session.exec(select(col(Cell.id))).all() == [unrelated_id]
                assert session.exec(select(col(Geometry.id))).all() == [unrelated_id]
                assert session.exec(select(col(CellInfo.id))).all() == [unrelated_id]
                assert session.exec(select(col(CellParameters.id))).all() == [
                    unrelated_id
                ]
                assert session.exec(select(col(CellParameterUnits.id))).all() == [
                    unrelated_id
                ]
                assert session.exec(select(col(Instance.id))).all() == []
                assert session.exec(select(col(InstanceInfo.id))).all() == []
                assert session.exec(select(VirtualCell)).all() == []
                assert session.get(VirtualPCell, virtual_pcell_id) is not None
                assert session.get(PCell, pcell_id) is not None
                dependency = session.exec(select(Dependency)).one()
                assert dependency.file_hash == sha256(b"new").hexdigest()

            find_and_clean_changed_dependencies(cleanup_session)
            assert cleanup_session.exec(select(col(Cell.id))).all() == [unrelated_id]


@pytest.mark.parametrize("use_context", [False, True])
def test_session_delete_cascades_to_ancestors(
    test_engine: Engine, use_context: bool
) -> None:
    session_manager = session_context() if use_context else SASession(test_engine)
    with session_manager as session:
        leaf = Cell(name="leaf")
        parent = Cell(name="parent")
        top = Cell(name="top")
        sibling = Cell(name="sibling")
        parent.add_instance(leaf).info = InstanceInfo(id=None)
        top.add_instance(parent)
        top.add_instance(sibling)
        session.add(top)
        session.commit()

        attached_session = get_context_session(leaf)
        assert attached_session is session
        attached_session.delete(leaf)
        assert session.scalars(select(Cell)).all() == [sibling]
        session.rollback()
        assert len(session.scalars(select(Cell)).all()) == 4

        attached_session.delete(leaf)
        session.commit()

    with Session(test_engine) as session:
        assert session.exec(select(col(Cell.name))).all() == ["sibling"]
        assert session.exec(select(Instance)).all() == []
        assert session.exec(select(InstanceInfo)).all() == []


@pytest.mark.parametrize("stage", ["pending", "flushed", "committed"])
@pytest.mark.parametrize("kind", ["regular", "virtual", "mixed"])
def test_parent_invalidation_uses_committed_placements(
    test_engine: Engine, kind: str, stage: str
) -> None:
    from maskyard import VirtualCell, VirtualInstance, create_virtual_cell
    from maskyard.models.instance import VirtualInstanceInfo

    committed = stage == "committed"
    with session_context() as session:
        target = (
            create_virtual_cell("target")
            if kind == "virtual"
            else create_cell("target")
        )
        parent = (
            create_virtual_cell("parent") if kind == "mixed" else create_cell("parent")
        )
        root = create_cell("root")
        session.commit()
        target_id, parent_id, root_id = target.id, parent.id, root.id
        target_type, parent_type = type(target), type(parent)

        if kind == "regular":
            parent.add_instance(target).info = InstanceInfo(id=None)
            root.add_instance(parent)
        elif kind == "virtual":
            parent.add_virtual_instance(target).info = VirtualInstanceInfo(id=None)
            root.add_instance(parent)
        else:
            parent.add_instance(target).info = VirtualInstanceInfo(id=None)
            root.add_virtual_instance(parent)

        if committed:
            session.commit()
        elif stage == "flushed":
            session.flush()
        session.delete(target)
        session.commit()

    with Session(test_engine) as session:
        assert session.get(target_type, target_id) is None
        assert (session.get(parent_type, parent_id) is None) == committed
        assert (session.get(Cell, root_id) is None) == committed
        assert session.exec(select(InstanceInfo)).all() == []
        assert session.exec(select(VirtualInstanceInfo)).all() == []
        if committed:
            assert session.exec(select(Instance)).all() == []
            assert session.exec(select(VirtualInstance)).all() == []
            assert session.exec(select(VirtualCell)).all() == []


def test_shared_sqlite_connection_ignores_uncommitted_placements(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlmodel import create_engine

    from maskyard import engine as database

    memory_engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "engine", memory_engine)
    database._register_engine(memory_engine)
    try:
        with database.session_context(expire_on_commit=False) as session:
            parent = create_cell("parent")
            target = create_cell("target")
            session.commit()
            parent_id = parent.id
            target_id = target.id
            parent.add_instance(target)
            session.flush()
            assert len(parent.instances) == 1
            session.delete(target)
            session.commit()
            assert session.get(Cell, parent_id) is parent
            assert session.get(Cell, target_id) is None
            assert parent.instances == []
    finally:
        memory_engine.dispose()
