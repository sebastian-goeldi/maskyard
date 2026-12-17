"""Build, validate, and open PCell variants through the viewer."""

from functools import partial
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from sys import modules
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Annotated, Literal, cast

import pytest
from annotated_types import Unit
from pydantic import Field
from sqlalchemy.engine import Engine

from maskyard import Cell, Pdk, get_or_create_pdk, kdb
from maskyard.engine import get_session
from maskyard.typing import dbu, um
from maskyard.writer import shutdown_writer

pytest.importorskip("fastapi")
if find_spec("httpx2") is None:
    pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from maskyard.web import app, create_app, render_cache
from maskyard.web.builds import BuildQueue, BuildStatus, PCellBuilder


def wait_for_build(client: TestClient, job_id: str) -> BuildStatus:
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/builds/{job_id}")
        response.raise_for_status()
        job = BuildStatus.model_validate(response.json())
        if job.status in ("succeeded", "failed"):
            return job
        sleep(0.01)
    pytest.fail(f"Build {job_id} did not finish")


@pytest.mark.parametrize("use_writer", [False, True])
def test_build_opens_saved_variant_and_validates_parameters(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_writer: bool,
) -> None:
    monkeypatch.setattr(render_cache, "cache_dir", lambda: tmp_path / "cache")
    pdk = Pdk(name="viewer")
    calls = []

    @pdk.pcell(use_writer=use_writer)
    def straight(
        length: Annotated[float, Unit("um"), Field(gt=0, title="Core length")] = 10.0,
        *,
        width: Annotated[dbu, Field(ge=1)],
        label: Annotated[str, Field(min_length=2)] = "strip",
        marker: bool = False,
    ) -> Cell:
        calls.append((length, width, label, marker))
        cell = get_or_create_pdk("viewer").create_cell(persist=not use_writer)
        cell.shapes(kdb.LayerInfo(1, 0)).insert(kdb.Box(0, 0, round(length), width))
        return cell

    try:
        with TestClient(create_app(pcells={"straight": straight})) as client:
            catalog = client.get("/")
            catalog.raise_for_status()
            assert "No cells yet." in catalog.text
            assert 'href="http://testserver/build">Build PCell</a>' in catalog.text
            assert 'id="pcell-build-form"' not in catalog.text
            build_page = client.get("/build")
            build_page.raise_for_status()
            assert 'href="http://testserver/">Cells</a>' in build_page.text
            assert 'id="pcell-build-form"' in build_page.text
            assert '<option value="straight">straight</option>' in build_page.text
            assert "Core length (um)" in build_page.text
            assert "Width (dbu)" in build_page.text
            assert 'value="10.0"' in build_page.text
            path = "/api/pcells/straight/builds"
            for invalid in (
                {},
                {"length": 0, "width": 3},
                {"width": 0},
                {"width": "3"},
                {"width": True},
                {"width": 3, "label": "x"},
                {"width": 3, "marker": "false"},
                {"width": 3, "unknown": 1},
            ):
                assert client.post(path, json=invalid).status_code == 422
            assert client.post("/api/pcells/missing/builds", json={}).status_code == 404
            assert client.get("/api/builds/missing").status_code == 404
            assert not calls

            submission = client.post(path, json={"width": 3})
            assert submission.status_code == 202
            built = wait_for_build(client, submission.json()["id"])
            assert built.status == "succeeded"
            assert built.cell_id is not None
            cell_url = f"/cells/{built.cell_id}"
            assert not (tmp_path / "cache").exists()
            cell_page = client.get(cell_url)
            cell_page.raise_for_status()
            assert 'href="http://testserver/build">Build PCell</a>' in cell_page.text
            assert client.get(f"{cell_url}/layout").json()["bounds"] == [0, 0, 10, 3]
            geometry = client.get(f"{cell_url}/layout/geometry")
            assert geometry.json()["layers"][0]["id"] == "1/0"
            assert client.get(f"{cell_url}/layout/chunks/0/0").content

            repeat = client.post(
                path, json={"width": 3, "length": 10, "label": "strip", "marker": False}
            )
            assert repeat.status_code == 202
            assert wait_for_build(client, repeat.json()["id"]).cell_id == built.cell_id
            assert calls == [(10.0, 3, "strip", False)]
    finally:
        if use_writer:
            shutdown_writer()

    with TestClient(app) as client:
        assert "Build PCell" not in client.get("/").text
        assert client.get("/build").status_code == 404
        assert client.get(cell_url).status_code == 200
        assert client.get(f"/api/builds/{submission.json()['id']}").status_code == 404


def test_create_app_rejects_unsupported_builders(
    test_engine: Engine,
) -> None:
    pdk = Pdk(name="viewer")

    @pdk.pcell
    def positional_only(width: int, /) -> Cell:
        return pdk.create_cell()

    @pdk.pcell
    def complex_parameter(width: list[int]) -> Cell:
        return pdk.create_cell()

    for builder in (positional_only, complex_parameter):
        with pytest.raises(TypeError, match="width"):
            create_app(pcells={"unsupported": builder})


@pytest.mark.parametrize("already_initialized", [False, True])
def test_viewer_runs_remote_builds_and_manages_ray_lifespan(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    already_initialized: bool,
) -> None:
    events = []
    reference = object()
    pdk = Pdk(name="viewer")

    @pdk.pcell(ray=True)
    def rectangle(width: Annotated[int, Field(gt=0)]) -> Cell:
        return pdk.create_cell()

    def submit(*, width: int) -> object:
        events.append("submit")
        assert width == 5
        return reference

    def resolve(ref: object) -> Cell:
        events.append("resolve")
        assert ref is reference
        cell = get_or_create_pdk("viewer").create_cell("rectangle")
        get_session().commit()
        return cell

    monkeypatch.setattr(rectangle, "remote", submit)
    monkeypatch.setattr(rectangle, "get_cell", resolve)
    monkeypatch.setitem(
        modules,
        "ray",
        SimpleNamespace(
            is_initialized=lambda: already_initialized,
            init=lambda: events.append("init"),
            shutdown=lambda: events.append("shutdown"),
        ),
    )

    with TestClient(create_app(pcells={"rectangle": rectangle})) as client:
        build_page = client.get("/build")
        assert '<option value="rectangle">rectangle</option>' in build_page.text
        url = "/api/pcells/rectangle/builds"
        assert client.post(url, json={"width": 0}).status_code == 422
        response = client.post(url, json={"width": 5})
        assert response.status_code == 202
        result = wait_for_build(client, response.json()["id"])
        assert result.status == "succeeded"
        assert client.get(f"/cells/{result.cell_id}").status_code == 200
    build_events = ["submit", "resolve"]
    if already_initialized:
        assert events == build_events
    else:
        assert events == ["init", *build_events, "shutdown"]


def test_viewer_accepts_plain_builders_that_return_saved_cells(
    test_engine: Engine,
) -> None:
    def saved() -> Cell:
        cell = get_or_create_pdk("viewer").create_cell("saved")
        get_session().commit()
        return cell

    def uncommitted() -> Cell:
        cell = get_or_create_pdk("viewer").create_cell("uncommitted")
        get_session().flush()
        return cell

    def wrong_type() -> object:
        return object()

    viewer = create_app(
        pcells={
            "saved": saved,
            "uncommitted": uncommitted,
            "wrong_type": cast("PCellBuilder", wrong_type),
        }
    )
    with TestClient(viewer) as client:
        for name, expected in (
            ("saved", "succeeded"),
            ("uncommitted", "failed"),
            ("wrong_type", "failed"),
        ):
            response = client.post(f"/api/pcells/{name}/builds", json={})
            assert response.status_code == 202
            result = wait_for_build(client, response.json()["id"])
            assert result.status == expected
            if expected == "succeeded":
                assert client.get(f"/cells/{result.cell_id}").status_code == 200


def test_build_queue_saturates_recovers_and_evicts_completed_jobs(
    test_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        import_module("maskyard.web.app"),
        "BuildQueue",
        partial(BuildQueue, queue_size=1, history_size=2),
    )
    pdk = Pdk(name="viewer")
    started = Event()
    release = Event()

    @pdk.pcell
    def component(width: int) -> Cell:
        cell = pdk.create_cell()
        if width == 1:
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the PCell builder")
            raise ValueError("intentional build failure")
        return cell

    with TestClient(create_app(pcells={"component": component})) as client:
        try:
            path = "/api/pcells/component/builds"
            running = client.post(path, json={"width": 1})
            assert running.status_code == 202
            assert started.wait(5)
            running_id = running.json()["id"]
            assert client.get(f"/api/builds/{running_id}").json()["status"] == "running"
            queued = client.post(path, json={"width": 2})
            assert queued.status_code == 202
            queued_id = queued.json()["id"]
            assert client.get(f"/api/builds/{queued_id}").json()["status"] == "queued"
            assert client.post(path, json={"width": 3}).status_code == 503
            assert "No cells yet." in client.get("/").text
        finally:
            release.set()

        failed = wait_for_build(client, running_id)
        assert failed.status == "failed"
        assert failed.error == "PCell build failed."
        assert "intentional build failure" in caplog.text
        assert wait_for_build(client, queued_id).status == "succeeded"
        assert "component_W1" not in client.get("/").text
        third = client.post(path, json={"width": 3})
        assert third.status_code == 202
        assert wait_for_build(client, third.json()["id"]).status == "succeeded"
        assert client.get(f"/api/builds/{running_id}").status_code == 404
        assert client.get(f"/api/builds/{queued_id}").status_code == 200


def test_optional_dimensions_and_pair() -> None:
    from maskyard.web.builds import PCellForm

    def bend(
        radius: float | None = None, size: tuple[float, float] = (5.0, 2.0)
    ) -> Cell:
        raise AssertionError

    form = PCellForm("bend", bend)
    assert form.validate({"size": [1, 2]}) == {"size": (1.0, 2.0), "radius": None}


def test_nullable_dimensions_and_choice_fields() -> None:

    from pydantic import ValidationError

    from maskyard.web.builds import PCellForm

    def wire(width: um | None = None, layer: Literal["a", "b"] = "a") -> Cell:
        raise AssertionError

    form = PCellForm("wire", wire)
    assert form.parameters[0].unit == "um"
    assert form.parameters[1].choices == ("a", "b")
    with pytest.raises(ValidationError):
        form.validate({"layer": "absent"})
