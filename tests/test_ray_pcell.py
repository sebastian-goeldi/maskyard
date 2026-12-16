"""Ray PCells return cached IDs from a shared SQLite database."""

from pathlib import Path
from typing import Annotated

import pytest
from annotated_types import Unit
from sqlalchemy.engine import Engine
from sqlmodel import Session

import maskyard as mask
import maskyard.engine as database

ray = pytest.importorskip("ray")


def test_ray_pcell_caches_refs_and_persists_cells(
    test_engine: Engine, tmp_path: Path
) -> None:
    pdk = mask.Pdk(name="ray_test", layers={"WG_CORE": (1, 0)})

    def leaf(
        width: Annotated[int, Unit("dbu")], counter_path: str, layer: mask.LayerSpec
    ) -> mask.Cell:
        """Record a worker invocation and create geometry for the requested width."""
        with Path(counter_path).open("a") as counter:
            counter.write(f"{width}\n")
        cell = mask.get_or_create_pdk("ray_test").create_cell(f"leaf_{width}")
        cell.shapes(pdk.layer(layer)).insert(mask.kdb.Box(0, 0, width, 10))
        virtual = mask.create_virtual_cell(f"virtual_{width}")
        virtual.shapes(mask.kdb.LayerInfo(2, 0)).insert(mask.kdb.DBox(0, 0, 0.1, 0.1))
        cell.add_virtual_instance(virtual, trans=mask.kdb.DCplxTrans(0.0003, 0.0))
        return cell

    database.create_db_and_tables()
    counter = tmp_path / "calls.txt"
    remote = pdk.pcell(ray=True, drop_params=("counter_path",))(leaf)
    ray.init(num_cpus=2, include_dashboard=False, logging_level="ERROR")
    try:
        first = remote.remote(10, str(counter), pdk.layer("WG_CORE"))
        assert remote.remote(10, str(counter), "WG_CORE") is first
        assert remote.remote(10, str(counter), (1, 0)) is first
        second = remote.remote(20, str(counter), "WG_CORE")
        first_id, second_id = ray.get([first, second])
        another_caller = pdk.pcell(ray=True, drop_params=("counter_path",))(leaf)
        duplicate = another_caller.remote(10, str(counter), mask.kdb.LayerInfo(1, 0))
        assert first_id != second_id
        assert ray.get(duplicate) == first_id
        loaded = remote.get_cell(first)
        assert loaded.id == first_id
        assert loaded is database.get_session().get(mask.Cell, first_id)
        assert sorted(counter.read_text().splitlines()) == ["10", "20"]
        assert another_caller.remote(10, str(counter), "WG_CORE") is duplicate
        assert len(counter.read_text().splitlines()) == 2
        with Session(test_engine) as session:
            saved = session.get(mask.Cell, first_id)
            assert saved is not None
            assert saved.name == "leaf_10"
            assert saved.instances[0].virtual_instance is saved.virtual_instances[0]
            assert saved.parameter_units.data == {
                "width": "dbu",
                "counter_path": "str",
                "layer": "LayerSpec",
            }
            assert saved.parameters["layer"] == f"!#LayerInfo {pdk.layer('WG_CORE')}"
            path = tmp_path / "leaf.gds"
            saved.write(path)
            assert path.is_file()

        @pdk.vpcell(ray=True)
        def virtual_leaf(width: Annotated[int, Unit("dbu")]) -> mask.VirtualCell:
            cell = mask.create_virtual_cell()
            child = mask.create_virtual_cell("virtual_child")
            child.shapes(mask.kdb.LayerInfo(1, 0)).insert(mask.kdb.DBox(0, 0, width, 1))
            cell.add_instance(child, trans=mask.kdb.DCplxTrans(0.0004, 0))
            return cell

        ref = virtual_leaf.remote(10)
        assert virtual_leaf.remote(width=10) is ref
        virtual = virtual_leaf.get_cell(ref)
        assert isinstance(virtual, mask.VirtualCell)
        assert virtual.parameters["width"] == 10
        assert virtual.parameter_units["width"] == "dbu"
        assert virtual.instances[0].instance is None
        assert virtual.instances[0].dcplx_trans.disp.x == pytest.approx(0.0004)
    finally:
        ray.shutdown()


def test_failed_ray_pcell_can_be_resubmitted(
    test_engine: Engine, tmp_path: Path
) -> None:
    def flaky(flag_path: str) -> mask.Cell:
        """Fail the first invocation and create a cell when retried."""
        flag = Path(flag_path)
        if not flag.exists():
            flag.write_text("failed")
            raise ValueError("first attempt")
        return mask.get_or_create_pdk("ray_test").create_cell("flaky")

    database.create_db_and_tables()
    pdk = mask.get_or_create_pdk("ray_test")
    remote = pdk.pcell(ray=True)(flaky)
    ray.init(num_cpus=1, include_dashboard=False, logging_level="ERROR")
    try:
        flag = str(tmp_path / "flaky.flag")
        failed = remote.remote(flag)
        with pytest.raises(Exception, match="first attempt"):
            ray.get(failed)
        retried = remote.remote(flag)
        assert retried is not failed
        assert ray.get(retried) > 0
    finally:
        ray.shutdown()
