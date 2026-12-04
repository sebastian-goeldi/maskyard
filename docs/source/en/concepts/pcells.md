# PDKs and PCells

Use `get_or_create_pdk(name)` to obtain a named process design kit (PDK) and `pdk.pcell()` to register a Python function as a parametric cell (PCell). The function takes layout parameters and returns a `Cell`. Call `pdk.create_cell()` inside the function to use its automatically assigned name.

Each PCell has a persistent identity. Equivalent normalized arguments can reuse a saved cell across sessions. On the same host, generation locks coordinate identical calls across processes. A database uniqueness constraint prevents duplicate keyed rows, including when processes on different hosts compute the same result.

PCell calls run synchronously by default. See [batched writes](../how-to/batched-writes.md) for writer-backed persistence and [Ray](../how-to/ray.md) for remote tasks.

## Layer arguments

Define named layers on the Python PDK with `Pdk(name="demo", layers={"WG_CORE": (1, 0)})`. The map belongs to that PDK definition. `pdk.layer("WG_CORE")` returns a fresh `kdb.LayerInfo` for use with `cell.shapes()`.

For a parameter annotated with `kdb.LayerInfo`, a PCell accepts a PDK name, a `(layer, datatype)` pair, or a `kdb.LayerInfo`. For example, `straight(layer="WG_CORE")`, `straight(layer=(1, 0))`, and `straight(layer=pdk.layer("WG_CORE"))` share a cached cell when the other arguments match. The builder receives the resolved `kdb.LayerInfo`. An unregistered numeric pair is usable as an unnamed layer.
