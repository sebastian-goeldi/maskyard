# Run PCells with Ray

From the repository root, install the optional Ray dependency and run the example with a fresh SQLite database. The driver and workers must share the same absolute database path.

```sh
scratch="$(mktemp -d)"
MASKYARD_DATABASE_URL="sqlite:///$scratch/ray.db" \
  uv run --locked --extra ray python docs/examples/ray_pcell.py
```

```python
--8<-- "ray_pcell.py"
```

With `@pdk.pcell(ray=True)`, `.remote(...)` returns an `ObjectRef[int]` for the saved cell ID. Equivalent calls in one process reuse the same reference. `.get_cell(ref)` waits for the task and loads the result in the caller's session. Pass plain parameters to tasks and keep ORM objects and sessions in their owning processes.

## Look up a saved variant

Use `pcell.get_cached_cell(**parameters)` inside the caller's database session. It returns the saved cell or `None` without initializing Ray or generating geometry. The lookup and worker use the same normalized key. Workers still lock and recheck the database before generating a missing variant.

## Submit viewer builds as Ray jobs

The default viewer retains its existing queue. To give each uncached top-level build a separate driver, install the web dependencies, `ray[default,client]` and a PostgreSQL driver in both environments. Configure a dedicated PostgreSQL database accessible by the viewer and the cluster. Set the same `RAY_AUTH_TOKEN` and database credentials in both environments.

For an application exposing its remote PCell dictionary as `my_pdk.registry.cells`, configure the viewer with these example values.

```sh
export MASKYARD_BUILD_BACKEND=ray_jobs
export MASKYARD_RAY_JOBS_ADDRESS=http://ray:8265
export MASKYARD_RAY_REGISTRY=my_pdk.registry:cells
export MASKYARD_RAY_WORKING_DIR="$PWD/src"
export MASKYARD_PCELL_SOURCE_ROOT="$PWD/src"
export MASKYARD_MAX_CONCURRENT_BUILDS=1
```

Pass that same dictionary to `create_app(pcells=cells)`. Set `app.state.dashboard_url` to the dashboard URL reachable from the browser. Keep all credentials outside the uploaded source directory. Register shared source dependencies under the workspace root. Only a trusted registry can supply the job's import path.

The backend needs permission to create the separate `maskyard_jobs` schema. Visit `/builds` for saved requests, active submissions, cancellation and retry. The dispatcher resumes monitoring existing submissions after a viewer restart. The web process does not need a Ray Client connection in this mode.
