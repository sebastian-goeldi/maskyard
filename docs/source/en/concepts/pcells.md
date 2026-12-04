# PDKs and PCells

Use `get_or_create_pdk(name)` to obtain a named process design kit (PDK) and `pdk.pcell()` to register a Python function as a parametric cell (PCell). The function takes layout parameters and returns a `Cell`. Call `pdk.create_cell()` inside the function to use its automatically assigned name.

Each PCell has a persistent identity. Equivalent normalized arguments can reuse a saved cell across sessions. On the same host, generation locks coordinate identical calls across processes. A database uniqueness constraint prevents duplicate keyed rows, including when processes on different hosts compute the same result.

PCell calls run synchronously by default. See [batched writes](../how-to/batched-writes.md) for writer-backed persistence and [Ray](../how-to/ray.md) for remote tasks.

## Layer arguments

Define named layers on the Python PDK with `Pdk(name="demo", layers={"WG_CORE": (1, 0)})`. The map belongs to that PDK definition. `pdk.layer("WG_CORE")` returns a fresh `kdb.LayerInfo` for use with `cell.shapes()`.

Annotate layer arguments with `LayerSpec` from `maskyard`. Calls with `straight(layer="WG_CORE")`, `straight(layer=(1, 0))`, and `straight(layer=kdb.LayerInfo(1, 0, "WG_CORE"))` share a cached cell when the other arguments match. In the builder, use `cell.shapes(pdk.layer(layer))` to resolve the argument for drawing. The generated name and saved arguments reflect the input that first built the cell.
