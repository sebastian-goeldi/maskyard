"""Minimal PCell decorator behavior."""

from inspect import signature
from typing import Annotated, cast

import pytest
from annotated_types import Unit
from pydantic import Field
from sqlalchemy.engine import Engine
from sqlalchemy.orm import object_session
from sqlmodel import Session, select

import maskyard as oas
import maskyard.engine as database
from maskyard.models.cell import automatic_cell_name
from maskyard.serialization import CellNameError
from maskyard.typing import dbu


def test_pcell_preserves_signature_and_commits_cell(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.create_db_and_tables()
    monkeypatch.setattr(database, "engine", test_engine)
    pdk = oas.Pdk(name="test")

    @pdk.pcell
    def component(width: int, *, label: str = "default") -> oas.Cell:
        return pdk.create_cell(name=f"{label}-{width}")

    assert str(signature(component)) == (
        "(width: int, *, label: str = 'default') -> maskyard.models.cell.Cell"
    )

    with database.session_context() as session:
        cell = component(5, label="test")
        assert cell.id is not None
        assert session.get(oas.Cell, cell.id) is cell
        cell_id = cell.id

    with Session(test_engine) as session:
        saved = session.exec(select(oas.Cell).where(oas.Cell.id == cell_id)).one()
        assert saved.name == "test-5"

    with database.session_context():
        assert component(5, label="test").id == cell_id


def test_same_pcell_name_in_two_pdks_has_separate_cache(
    test_engine: Engine,
) -> None:
    database.create_db_and_tables()
    first_pdk = oas.Pdk(name="first")
    second_pdk = oas.Pdk(name="second")

    @first_pdk.pcell
    def component(width: int) -> oas.Cell:
        return first_pdk.create_cell(name=f"first_{width}")

    first_component = component

    @second_pdk.pcell
    def component(width: int) -> oas.Cell:
        return second_pdk.create_cell(name=f"second_{width}")

    first = first_component(5)
    second = component(5)
    assert first.id != second.id
    assert first.pcell_id != second.pcell_id
    assert first.hashkey == second.hashkey


def test_pcell_creates_and_reuses_session(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.create_db_and_tables()
    monkeypatch.setattr(database, "engine", test_engine)
    pdk = oas.Pdk(name="test")
    sessions: list[Session] = []

    @pdk.pcell
    def component() -> oas.Cell:
        sessions.append(database.get_session())
        return pdk.create_cell(name="created")

    cell = component()
    session = database.get_session()
    assert sessions == [session]
    assert object_session(cell) is session

    assert cell.id is not None
    assert cell.name == "created"
    database.close_session()
    assert object_session(cell) is None

    with Session(test_engine) as session:
        saved = session.get(oas.Cell, cell.id)
        assert saved is not None
        assert saved.name == "created"


def test_nested_pcells_reuse_cached_session(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database.create_db_and_tables()
    monkeypatch.setattr(database, "engine", test_engine)
    pdk = oas.Pdk(name="test")
    sessions: list[Session] = []

    @pdk.pcell
    def child() -> oas.Cell:
        sessions.append(database.get_session())
        return pdk.create_cell(name="child")

    @pdk.pcell
    def parent() -> oas.Cell:
        sessions.append(database.get_session())
        child()
        return pdk.create_cell(name="parent")

    parent()
    assert sessions == [database.get_session(), database.get_session()]


def test_configured_pcell_decorator_normalizes_calls_and_reloads_cell(
    test_engine: Engine,
) -> None:
    database.create_db_and_tables()
    pdk = oas.Pdk(name="test")
    calls = 0

    @pdk.pcell(drop_params=("unused",))
    def component(width: int, *, label: str = "default") -> oas.Cell:
        nonlocal calls
        calls += 1
        return pdk.create_cell()

    with database.session_context():
        first = component(5)
        assert first.name == "component_W5_Ldefault"
        assert component(width=5, label="default") is first
        cell_id = first.id

    with database.session_context() as second_session:
        restored = component(5)
        assert restored is second_session.get(oas.Cell, cell_id)
        assert restored is not first
        assert calls == 1


def test_pcell_auto_name_is_single_use_and_restored_on_error(
    test_engine: Engine,
) -> None:
    database.create_db_and_tables()
    pdk = oas.Pdk(name="test")

    @pdk.pcell()
    def component() -> oas.Cell:
        pdk.create_cell()
        with pytest.raises(CellNameError):
            pdk.create_cell()
        raise RuntimeError("PCell failed")

    with pytest.raises(RuntimeError, match="PCell failed"):
        component()
    assert automatic_cell_name.get() is None


def test_pcell_preserves_positional_only_and_original_list(
    test_engine: Engine,
) -> None:
    database.create_db_and_tables()
    pdk = oas.Pdk(name="test")
    seen: list[list[int]] = []

    @pdk.pcell
    def component(values: list[int], /) -> oas.Cell:
        seen.append(values)
        return pdk.create_cell()

    with database.session_context():
        first = component([1, 2])
        assert component([1, 2]) is first
    assert seen == [[1, 2]]
    assert type(seen[0]) is list


@pytest.mark.parametrize("use_writer", [False, True])
def test_pcell_persists_json_settings(test_engine: Engine, use_writer: bool) -> None:
    pdk = oas.get_or_create_pdk("settings")
    layer = oas.kdb.LayerInfo(1, 0)
    label_constraint = Field(min_length=2)

    @pdk.pcell(use_writer=use_writer, drop_params=("layer",))
    def component(
        widths: dict[str, list[float]],
        layer: oas.kdb.LayerInfo,
        *,
        length: Annotated[float, Unit("um")] = 1.0,
        height: dbu = 1,
        scale: float = 1.0,
        label: Annotated[str, label_constraint] = "core",
        marker=False,  # noqa: ANN001
    ) -> oas.Cell:
        cell = pdk.create_cell(persist=not use_writer)
        width = round(widths[label][0] * length * scale)
        cell.shapes(layer).insert(oas.kdb.Box(0, 0, width, height + int(marker)))
        cell.info["labels"] = {"core": ["strip", None]}
        return cell

    cell_id = component({"core": [3.0, 4.5]}, layer).id
    assert cell_id is not None
    with Session(test_engine) as session:
        saved = session.get(oas.Cell, cell_id)
        assert saved is not None
        assert saved.pcell is not None
        assert saved.pcell.name == "component"
        assert saved.info["labels"] == {"core": ["strip", None]}
        widths = saved.parameters["widths"]
        assert widths == {"core": [3.0, 4.5]}
        assert isinstance(widths, dict)
        assert isinstance(widths["core"], list)
        assert isinstance(widths["core"][0], float)
        assert saved.parameters["layer"] == f"!#LayerInfo {layer}"
        assert saved.parameter_units.data == {
            "widths": "dict[str, list[float]]",
            "layer": "klayout.dbcore.LayerInfo",
            "length": "um",
            "height": "dbu",
            "scale": "float",
            "label": str(label_constraint),
        }
        assert saved.bbox().width() == 3


def test_pcell_rejects_a_unit_with_a_non_string_payload(test_engine: Engine) -> None:
    pdk = oas.Pdk(name="units")

    def component(length: Annotated[float, Unit(cast("str", 10))]) -> oas.Cell:
        return pdk.create_cell()

    with pytest.raises(TypeError, match=r"component.*length.*string Unit"):
        pdk.pcell(component)


def test_pdk_resolves_layers_with_its_own_map() -> None:
    layers = {"WG_CORE": (1, 0)}
    pdk = oas.Pdk(name="first", layers=layers)
    layers["WG_CORE"] = (2, 0)
    other_pdk = oas.Pdk(name="second", layers=layers)

    resolved = pdk.layer("WG_CORE")
    assert (resolved.layer, resolved.datatype, resolved.name) == (1, 0, "WG_CORE")
    assert other_pdk.layer("WG_CORE").layer == 2
    resolved.name = "CHANGED"
    assert pdk.layer((1, 0)).name == "WG_CORE"
    assert pdk.layer(oas.kdb.LayerInfo("WG_CORE")).layer == 1
    assert pdk.layer((9, 0)).name == ""
    with pytest.raises(LookupError, match="MISSING"):
        pdk.layer("MISSING")
    with pytest.raises(ValueError, match="share"):
        oas.Pdk(name="duplicate", layers={"CORE": (1, 0), "WG": (1, 0)})


def test_pcell_normalizes_equivalent_layer_arguments(test_engine: Engine) -> None:
    pdk = oas.Pdk(name="layers", layers={"WG_CORE": (1, 0), "WG_PIN": (1, 1)})
    seen: list[tuple[int, int, str]] = []

    def straight(layer: oas.LayerSpec = "WG_CORE") -> oas.Cell:
        resolved = pdk.layer(layer)
        seen.append((resolved.layer, resolved.datatype, resolved.name))
        cell = pdk.create_cell()
        cell.shapes(resolved).insert(oas.kdb.Box(0, 0, 10, 10))
        return cell

    component = pdk.pcell(straight)
    with database.session_context():
        first_id = component("WG_CORE").id
        assert first_id is not None
    # A fresh wrapper and session also reuse the persisted cache entry.
    component = pdk.pcell(straight)
    with database.session_context():
        for layer in (
            (1, 0),
            oas.kdb.LayerInfo(1, 0, "WG_CORE"),
            oas.kdb.LayerInfo(1, 0, "OTHER"),
        ):
            assert component(layer=layer).id == first_id
        saved = component()
        assert saved.id == first_id
        assert saved.name == "straight_LWG_CORE"
        assert saved.parameters["layer"] == "WG_CORE"
        with pytest.raises(LookupError, match="MISSING"):
            component(layer="MISSING")
        assert component(layer="WG_PIN").id != first_id
    assert seen == [(1, 0, "WG_CORE"), (1, 1, "WG_PIN")]


def test_nested_pcell_restores_outer_automatic_name(test_engine: Engine) -> None:
    database.create_db_and_tables()
    pdk = oas.Pdk(name="test")

    @pdk.pcell
    def child() -> oas.Cell:
        return pdk.create_cell()

    @pdk.pcell
    def parent() -> oas.Cell:
        assert child().name == "child"
        return pdk.create_cell()

    with database.session_context():
        assert parent().name == "parent"


def test_float_keys_agree_across_pcell_registrations(test_engine: Engine) -> None:
    from maskyard import Cell, Pdk

    pdk = Pdk(name="numeric_keys")

    def sample(length: float = 24, size: tuple[float, float] = (3, 4)) -> Cell:
        return pdk.create_cell()

    first = pdk.pcell()(sample)()
    assert pdk.pcell()(sample)(24.0, (3.0, 4.0)).id == first.id
