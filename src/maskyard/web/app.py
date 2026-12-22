"""FastAPI entry point for the Maskyard web interface."""

from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from queue import Full
from typing import TypedDict

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlmodel import col, select
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from ..config import settings
from ..engine import session_context
from ..materialization import materialize_virtual_instances
from ..models.cell import Cell, CellInfo, CellParameters
from ..models.instance import Instance
from ..models.pcell import PCell
from ..models.pdk import RemotePCell
from .builds import BuildQueue, BuildStatus, PCellBuilder, PCellForm
from .layer_styles import load_layer_styles
from .layout import Placement
from .render_cache import (
    CachedLayer,
    CacheIndex,
    CellCache,
    box_data,
    cache_dir,
    get_cell_cache,
    load_cache_index,
)
from .shared_files import retry_if_in_use


class _InstancePlacement(TypedDict):
    cell: str
    transform: Placement
    a: list[int]
    b: list[int]
    na: int
    nb: int


class _ManifestCell(TypedDict):
    bbox: list[int] | None
    layers: list[CachedLayer]
    instances: list[_InstancePlacement]


_WEB_DIR = Path(__file__).resolve().parent

_viewer = APIRouter()
_templates = Jinja2Templates(directory=str(_WEB_DIR / "templates"))


@_viewer.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    """Render the cell catalog grouped by PCell.

    Args:
        request: Incoming request used to render the template and generate links.

    Returns:
        The HTML response for the catalog.
    """
    with session_context() as session:
        rows = session.exec(
            select(Cell, PCell)
            .outerjoin(PCell, col(Cell.pcell_id) == col(PCell.id))
            .order_by(
                col(PCell.name),
                col(PCell.id),
                col(Cell.name),
                col(Cell.id),
            )
        ).all()

    grouped: dict[int | None, tuple[PCell | None, list[Cell]]] = {}
    for cell, pcell in rows:
        pcell_id = pcell.id if pcell is not None else None
        if pcell_id not in grouped:
            grouped[pcell_id] = (pcell, [])
        grouped[pcell_id][1].append(cell)

    return _templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"groups": list(grouped.values())},
    )


@_viewer.get("/build", response_class=HTMLResponse)
def build_page(request: Request) -> HTMLResponse:
    """Render the parameter form for the configured PCells."""
    forms = request.app.state.pcell_forms
    if not forms:
        raise HTTPException(status_code=404, detail="No PCells configured for building")
    return _templates.TemplateResponse(
        request=request,
        name="build.html",
        context={"pcell_forms": forms},
    )


@_viewer.get("/cells/{cell_id}", response_class=HTMLResponse, name="cell_page")
def cell_page(request: Request, cell_id: int) -> HTMLResponse:
    """Render a cell's metadata, settings, and instance graph.

    Args:
        request: Incoming request used by the HTML template.
        cell_id: Database ID of the cell to display.

    Returns:
        The HTML response for the cell detail page.

    Raises:
        HTTPException: If the cell does not exist.
    """
    with session_context() as session:
        cell = session.get(Cell, cell_id)
        if cell is None:
            raise HTTPException(status_code=404, detail="Cell not found")
        info = session.get(CellInfo, cell_id)
        settings = session.get(CellParameters, cell_id)
        info_data = info.data if info is not None else None
        settings_data = settings.data if settings is not None else None

        nodes = {
            cell_id: {
                "data": {"id": str(cell_id), "label": f"{cell.name} (#{cell_id})"},
                "classes": "selected",
            }
        }
        edge_by_pair: dict[tuple[int, int], dict] = {}
        rows = []
        for instance, parent_name, child_name, _, _ in cell.instance_graph_edges():
            parent_id = instance.parent_cell_id
            child_id = instance.cell_id
            if parent_id is None or child_id is None or instance.id is None:
                continue
            nodes.setdefault(
                parent_id,
                {
                    "data": {
                        "id": str(parent_id),
                        "label": f"{parent_name} (#{parent_id})",
                    }
                },
            )
            nodes.setdefault(
                child_id,
                {"data": {"id": str(child_id), "label": f"{child_name} (#{child_id})"}},
            )
            label = instance.name or f"Instance #{instance.id}"
            edge = edge_by_pair.setdefault(
                (parent_id, child_id),
                {
                    "data": {
                        "id": f"cells-{parent_id}-{child_id}",
                        "source": str(parent_id),
                        "target": str(child_id),
                        "instances": [],
                    }
                },
            )
            transform = instance.cplx_trans
            edge["data"]["instances"].append(
                {
                    "id": instance.id,
                    "label": label,
                    "x": transform.disp.x,
                    "y": transform.disp.y,
                    "angle": transform.angle,
                    "mirror": transform.mirror,
                    "na": max(instance.na, 1),
                    "nb": max(instance.nb, 1),
                }
            )
            if parent_id == cell_id:
                rows.append((label, child_id, child_name, transform))
        edges = list(edge_by_pair.values())
        for edge in edges:
            count = len(edge["data"]["instances"])
            edge["data"]["countLabel"] = f"{count} instances" if count > 1 else ""
        graph_limited = len(edges) > 1000
        if graph_limited:
            selected = str(cell_id)
            edges = [
                edge
                for edge in edges
                if edge["data"]["source"] == selected
                or edge["data"]["target"] == selected
            ]
            visible_nodes = {selected}
            for edge in edges:
                visible_nodes.add(edge["data"]["source"])
                visible_nodes.add(edge["data"]["target"])
            nodes = {
                id_: node for id_, node in nodes.items() if str(id_) in visible_nodes
            }
    return _templates.TemplateResponse(
        request=request,
        name="cell.html",
        context={
            "cell": cell,
            "graph": list(nodes.values()) + edges,
            "graph_limited": graph_limited,
            "instance_rows": rows,
            "info_data": info_data,
            "settings_data": settings_data,
        },
    )


def _render_index() -> CacheIndex:
    """Read the render cache index and report unavailable cache data as HTTP 503."""
    try:
        return load_cache_index()
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@_viewer.get("/cells/{cell_id}/layout", name="cell_layout_manifest")
def cell_layout_manifest(cell_id: int) -> dict:
    """Return bounds, placements, styles, and available cached layer metadata.

    The route reads the hierarchy without building descendant geometry.

    Args:
        cell_id: Database ID of the root cell.

    Returns:
        Viewer metadata keyed by cell ID.

    Raises:
        HTTPException: If the cell is missing or viewer configuration is unavailable.
    """
    index = _render_index()
    try:
        layer_styles = load_layer_styles(settings.layout_layer_properties)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    with session_context() as session:
        cell = session.get(Cell, cell_id)
        if cell is None:
            raise HTTPException(status_code=404, detail="Cell not found")
        if materialize_virtual_instances(cell):
            session.commit()
        models = {model.id: model for model in [cell, *cell.called_cells()]}
        ids = list(models)
        bounds = {id_: box_data(model.bbox()) for id_, model in models.items()}
        cells: dict[str, _ManifestCell] = {}
        for id_, bbox in bounds.items():
            cached = index["cells"].get(str(id_))
            cells[str(id_)] = {
                "bbox": bbox,
                "layers": cached.get("layers", []) if cached is not None else [],
                "instances": [],
            }
        # Keep the query below SQLite's older 999-variable limit.
        for offset in range(0, len(ids), 500):
            for instance in session.exec(
                select(Instance).where(
                    col(Instance.parent_cell_id).in_(ids[offset : offset + 500])
                )
            ):
                if instance.cell_id not in models or instance.parent_cell_id is None:
                    continue
                transform = instance.cplx_trans
                cells[str(instance.parent_cell_id)]["instances"].append(
                    {
                        "cell": str(instance.cell_id),
                        "transform": {
                            "x": transform.disp.x,
                            "y": transform.disp.y,
                            "angle": transform.angle,
                            "mag": transform.mag,
                            "mirror": transform.is_mirror(),
                        },
                        "a": [instance.a.x, instance.a.y],
                        "b": [instance.b.x, instance.b.y],
                        "na": max(instance.na, 1),
                        "nb": max(instance.nb, 1),
                    }
                )
        return {
            "root": str(cell_id),
            "dbu": settings.dbu,
            "bounds": bounds[cell_id],
            "layerStyles": layer_styles,
            "cells": cells,
        }


@_viewer.get(
    "/cells/{cell_id}/layout/geometry", name="cell_layout_geometry", response_model=dict
)
def cell_layout_geometry(cell_id: int) -> CellCache:
    """Return one cell's geometry chunk manifest, building it on demand.

    Args:
        cell_id: Database ID of the cell whose local geometry is requested.

    Returns:
        The available layers and their binary chunk descriptors.

    Raises:
        HTTPException: If the cell does not exist.
    """
    try:
        return get_cell_cache(cell_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@_viewer.get("/cells/{cell_id}/layout/chunks/{layer_number}/{chunk_number}")
def cell_layout_chunk(cell_id: int, layer_number: int, chunk_number: int) -> Response:
    """Serve a compressed geometry chunk from the render cache.

    Args:
        cell_id: Database ID of the cell owning the chunk.
        layer_number: Zero-based index into the cell's cached layers.
        chunk_number: Zero-based index into the layer's cached chunks.

    Returns:
        The binary chunk response.

    Raises:
        HTTPException: If the cell, layer, chunk, or chunk file is missing.
    """
    try:
        layers = get_cell_cache(cell_id)["layers"]
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not 0 <= layer_number < len(layers):
        raise HTTPException(status_code=404, detail="Layer not found")
    chunks = layers[layer_number]["chunks"]
    if not 0 <= chunk_number < len(chunks):
        raise HTTPException(status_code=404, detail="Chunk not found")
    path = cache_dir() / str(cell_id) / Path(chunks[chunk_number]["file"]).name
    if not path.is_file():
        layers = get_cell_cache(cell_id, force=True)["layers"]
        if not 0 <= layer_number < len(layers):
            raise HTTPException(status_code=404, detail="Layer not found")
        chunks = layers[layer_number]["chunks"]
        if not 0 <= chunk_number < len(chunks):
            raise HTTPException(status_code=404, detail="Chunk not found")
        path = cache_dir() / str(cell_id) / Path(chunks[chunk_number]["file"]).name
        if not path.is_file():
            raise HTTPException(
                status_code=503, detail="Could not generate render chunk"
            )
    return Response(
        content=retry_if_in_use(path.read_bytes),
        media_type="application/octet-stream",
        headers={"Content-Encoding": "gzip"},
    )


def create_app(pcells: Mapping[str, PCellBuilder] | None = None) -> FastAPI:
    """Create a viewer with local or Ray builders that return saved cells."""
    forms = {name: PCellForm(name, builder) for name, builder in (pcells or {}).items()}
    uses_ray = any(isinstance(form.builder, RemotePCell) for form in forms.values())

    jobs_mode = uses_ray and settings.build_backend == "ray_jobs"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[dict[str, BuildQueue | None]]:
        async with AsyncExitStack() as cleanup:
            if uses_ray and not jobs_mode:
                try:
                    import ray
                except ModuleNotFoundError as exc:
                    if exc.name != "ray":
                        raise
                    raise RuntimeError(
                        "Install maskyard[ray] to use Ray PCells in the viewer"
                    ) from exc
                if not ray.is_initialized():
                    # Keep Ray from replacing Uvicorn's SIGTERM handler.
                    import os

                    kwargs = {}
                    if settings.ray_working_dir:
                        kwargs["runtime_env"] = settings.ray_runtime_env()
                    token = os.getenv("RAY_AUTH_TOKEN")
                    token_path = os.getenv("RAY_AUTH_TOKEN_PATH")
                    if not token and token_path:
                        token = (
                            await run_in_threadpool(Path(token_path).read_text)
                        ).strip()
                    if token and os.getenv("RAY_ADDRESS", "").startswith("ray://"):
                        kwargs["_metadata"] = [("authorization", f"Bearer {token}")]
                    await run_in_threadpool(ray.init, **kwargs)
                    cleanup.push_async_callback(run_in_threadpool, ray.shutdown)
            if jobs_mode:
                from .jobs import JobsQueue

                builds = await run_in_threadpool(JobsQueue, forms)
            else:
                builds = BuildQueue() if forms else None
            if builds is not None:
                cleanup.push_async_callback(run_in_threadpool, builds.close)
            yield {"pcell_builds": builds}

    viewer = FastAPI(title="Maskyard", lifespan=lifespan)
    viewer.state.pcell_forms = {name: form.parameters for name, form in forms.items()}
    viewer.add_middleware(GZipMiddleware, minimum_size=1024)
    viewer.mount("/static", StaticFiles(directory=_WEB_DIR / "static"), name="static")
    viewer.include_router(_viewer)
    viewer.state.jobs_mode = jobs_mode

    if jobs_mode:

        @viewer.get("/builds", response_class=HTMLResponse)
        def build_history(request: Request) -> HTMLResponse:
            return _templates.TemplateResponse(
                request=request, name="history.html", context={}
            )

        @viewer.get("/api/builds")
        def list_builds(request: Request, offset: int = 0) -> list[dict[str, object]]:
            return request.state.pcell_builds.history(max(0, offset))

        @viewer.post("/api/builds/{job_id}/cancel", response_model_exclude_none=True)
        def cancel_build(request: Request, job_id: str) -> BuildStatus:
            return request.state.pcell_builds.cancel(job_id)

        @viewer.post(
            "/api/builds/{job_id}/retry",
            status_code=202,
            response_model_exclude_none=True,
        )
        def retry_build(request: Request, job_id: str) -> BuildStatus:
            try:
                return request.state.pcell_builds.retry(job_id)
            except Full as exc:
                raise HTTPException(503, "PCell build queue is full") from exc

    @viewer.post(
        "/api/pcells/{name}/builds", status_code=202, response_model_exclude_none=True
    )
    def build_pcell(
        request: Request, name: str, parameters: dict[str, object]
    ) -> BuildStatus:
        form = forms.get(name)
        if form is None:
            raise HTTPException(status_code=404, detail="PCell not found")
        try:
            validated = form.validate(parameters)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=exc.errors(
                    include_context=False, include_input=False, include_url=False
                ),
            ) from exc
        builds: BuildQueue | None = getattr(request.state, "pcell_builds", None)
        if builds is None:
            raise HTTPException(
                status_code=503, detail="PCell build worker is unavailable"
            )
        try:
            if jobs_mode:
                return builds.submit_request(name, validated)
            return builds.submit(form.builder, validated)
        except Full as exc:
            raise HTTPException(
                status_code=503, detail="PCell build queue is full"
            ) from exc

    @viewer.get("/api/builds/{job_id}", response_model_exclude_none=True)
    def build_status(request: Request, job_id: str) -> BuildStatus:
        builds: BuildQueue | None = getattr(request.state, "pcell_builds", None)
        job = builds.get(job_id) if builds is not None else None
        if job is None:
            raise HTTPException(status_code=404, detail="Build not found")
        return job

    return viewer


app = create_app()
