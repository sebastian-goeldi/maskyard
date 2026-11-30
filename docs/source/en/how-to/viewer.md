# Open the layout viewer

Use the same SQLite file as your layout generation script. From the repository root, replace the path below with the absolute path of that database.

```sh
MASKYARD_DATABASE_URL=sqlite:////absolute/path/to/layout.db \
  uv run --locked --extra web uvicorn maskyard.web:app
```

Open <http://127.0.0.1:8000/> and select a cell. The cell page shows its hierarchy and layout. Use **Fit layout**, the grid control, and the layer toggles to inspect the geometry. Try the [30-MZI example](../examples/mzi.md) for a hierarchy with multiple layers.

The web app serves bundled assets and generates compressed geometry chunks as needed. SQLite writes invalidate cached cells on their next request. Set `MASKYARD_LAYOUT_CACHE_DIR` to choose the output directory, or warm the cache with `uv run --locked --extra web maskyard-build-render-cache` using the same database environment.

Set `MASKYARD_LAYOUT_LAYER_PROPERTIES` to a KLayout `.lyp` file to customize layer colors, visibility, outlines, and fills. Unmatched layers retain the default styles. Built-in stipples beyond solid and hollow use a default pattern. Reload the viewer after editing the file.

## Build PCell variants { #build-pcell-variants }

Pass builders to `create_app` to expose them in the viewer. **Build PCell** appears in the navigation bar as soon as you configure a builder, even if the database has no saved cells. A builder must produce a `Cell` saved to the viewer database. The `@pdk.pcell` wrapper handles saving and variant reuse. Plain synchronous functions must save the cell themselves.

```python
--8<-- "viewer_pcell.py"
```

Run the example from the repository root with one local Uvicorn worker.

```sh
MASKYARD_DATABASE_URL=sqlite:////absolute/path/to/layout.db \
  uv run --locked --extra web uvicorn --app-dir docs/examples viewer_pcell:app --workers 1
```

Open <http://127.0.0.1:8000/>, select **Build PCell** in the navigation bar, choose `straight`, and submit the form. The viewer opens the saved cell when the build finishes. Submitting equivalent parameters reuses the same cell.

Annotate keyword-capable parameters with `int`, `float`, `str`, or `bool`. The form uses Python defaults and reads units from `Annotated` metadata, including `um`, `dbu`, `deg`, and `rad` from `maskyard.typing`. Use Pydantic `Field` for optional labels, descriptions, and validation constraints. Retrieve ORM objects inside the PCell function so they belong to the build session. Both ordinary PCells and `use_writer=True` PCells are supported. With the writer, create the cell with `persist=False`.

Builds run one at a time. The viewer keeps a limited history of recent jobs in memory, and restarting Uvicorn clears that history. Saved cells remain in the configured database.

You can also register PCells decorated with `@pdk.pcell(ray=True)`. Install the `web` and `ray` extras, and make sure the Ray workers and viewer can access the same database. With `uv run`, use `--extra web --extra ray`. The viewer calls `ray.init()` on startup when you register a Ray PCell and Ray is uninitialized. To connect to an existing cluster, set `RAY_ADDRESS`. A `ray://` address also requires `ray[client]`. On shutdown, the viewer finishes accepted builds before closing any Ray connection it opened.
