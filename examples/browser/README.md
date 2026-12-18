# Maskyard in the browser

## Mach–Zehnder interferometer

[Open the notebook source](mzi.py) to see how the two arms connect by port
name. The splitter, straights and Euler transitions are Maskyard PCells from
[the chip example](../chip_30_mzis.py). Pyodide uses synchronous writes.
The desktop chip example keeps its threaded writer.

[Open it on marimo.app](https://marimo.app/github.com/sebastian-goeldi/maskyard/blob/main/examples/browser/mzi.py).
marimo.app mounts this repository, so the notebook imports the PDK from
`examples/chip_30_mzis.py`. It installs Maskyard 0.0.3 from PyPI and the
KLayout WebAssembly wheel from the
[pepijndevos anaconda channel](https://anaconda.org/channels/pepijndevos/packages/klayout/overview).
Locally, `uv run --with marimo marimo edit examples/browser/mzi.py` runs the
same notebook with the desktop packages.

The first load downloads Marimo's Python runtime, SciPy and other packages.
Try ΔL of 0, 40 and 80 µm while keeping the shared straight at 240 µm.
The estimated free spectral range uses an assumed group index of 4.2.
The MMI geometry is illustrative and has not been validated for fabrication.

Each change exports a hierarchical GDS and reads it back. The notebook checks
that the waveguide layer merges into one polygon with one hole. KLayout draws
the full layout and a splitter detail using `get_pixels_with_options` and
`to_png_data()`. The downloads contain the GDS and the full-layout PNG.
