# Maskyard in the browser

## Mach–Zehnder interferometer

[Open it on marimo.app](https://marimo.app/github.com/sebastian-goeldi/maskyard/blob/main/examples/browser/mzi.py).

[The notebook](mzi.py) connects a splitter, Euler transitions and straights
from [the chip example](../chip_30_mzis.py) by port name and renders the GDS
with KLayout. Change `delta_um` and run the cell to rebuild it.

marimo.app mounts this repository, so the notebook imports the PDK from
`examples/chip_30_mzis.py`. It installs Maskyard 0.0.3 from PyPI and the
KLayout WebAssembly wheel from the
[pepijndevos anaconda channel](https://anaconda.org/channels/pepijndevos/packages/klayout/overview).
The first load takes a while. Locally,
`uv run --with marimo marimo edit examples/browser/mzi.py` runs the same notebook.

The MMI geometry is illustrative and has not been validated for fabrication.
