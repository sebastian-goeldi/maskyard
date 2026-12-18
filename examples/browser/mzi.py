import marimo

__generated_with = "0.26.1"
app = marimo.App(width="medium")


@app.cell(hide_code=True)
def _():
    import marimo as mo

    mo.md(r"""
    # Mach–Zehnder interferometer
    A tapered 1×2 MMI splits the input into two 500 nm waveguides.
    Four Euler bends in each arm bring the light back to a second, reversed MMI.

    **Try this:** set ΔL to zero for equal arms. Increase it to 80 µm and
    watch the lower arm move down by 40 µm. Both vertical legs lengthen.
    Changing the shared straight length stretches the device without changing ΔL.
    """)
    return (mo,)


@app.cell(hide_code=True)
async def _(mo):
    from contextvars import copy_context
    import os
    import sys
    from pathlib import Path

    # The PDK lives in examples/chip_30_mzis.py. Locally and on marimo.app
    # (which mounts the GitHub repository) it sits one folder up.
    _pdk_dir = mo.notebook_dir().parent
    with mo.status.spinner(title="Loading KLayout, Maskyard and the Euler bend library…"):
        if sys.platform == "emscripten":
            import micropip
            from pyodide_js import loadPackage

            # KLayout WebAssembly build from https://anaconda.org/pepijndevos/klayout
            _klayout = (
                "https://pypi.anaconda.org/pepijndevos/simple/klayout/0.30.14/"
                "klayout-0.30.14-cp314-cp314-pyemscripten_2026_0_wasm32.whl"
            )
            await loadPackage(["numpy", "scipy", "pydantic", "sqlalchemy", "toolz", "cachetools"])
            await micropip.install(
                [
                    "python-dotenv==1.2.4",
                    "pydantic-settings==2.16.2",
                    "sqlmodel==0.0.48",
                    "maskyard==0.0.3",
                    _klayout,
                ],
                deps=False,
            )
            os.environ["MASKYARD_DATABASE_URL"] = "sqlite:///:memory:"
            os.environ["MASKYARD_SQLITE_WAL"] = "false"

        # Maskyard hashes the PCell definitions, so import them from a real file.
        sys.path.insert(0, str(_pdk_dir))
        import chip_30_mzis as kit
        from maskyard import kdb, lay

    # Marimo runs each cell in its own context. Keep the PDK and its SQLModel
    # objects in the session that registered the PCells.
    kit_context = copy_context()
    return Path, kdb, kit, kit_context, lay


@app.cell(hide_code=True)
def _(mo):
    delta = mo.ui.slider(
        0, 120, step=5, value=40, label="Extra path ΔL (µm)", show_value=True, debounce=True
    )
    span = mo.ui.slider(
        80, 400, step=10, value=240, label="Shared straight (µm)", show_value=True, debounce=True
    )
    mo.hstack([delta, span], justify="space-around", wrap=True)
    return delta, span


@app.cell
def _(kit):
    def build_mzi(delta_um, straight_um):
        """Route by port name. All dimensions are in micrometres."""
        splitter = kit.mmi1x2()
        arm = kit.straight(float(straight_um))
        rise = kit.ARM_Y - kit.PORT_Y
        upper = kit.arm_transition(rise)
        lower = kit.arm_transition(rise + delta_um / 2)

        device = kit.pdk.create_cell(f"MZI_L{straight_um}_D{delta_um}")
        source = device.add_instance(splitter, name="splitter")
        sink = device.add_instance(splitter, name="combiner")
        for side, port, transition, flip in [
            ("upper", "o2", upper, False),
            ("lower", "o3", lower, True),
        ]:
            start = device.add_instance(transition, name=f"{side}_out")
            start.connect("o1", source, port, mirror=flip)
            run = device.add_instance(arm, name=f"{side}_arm")
            run.connect("o1", start, "o2")
            end = device.add_instance(transition, name=f"{side}_in")
            end.connect("o1", run, "o2", mirror=not flip)

            # Place the combiner once. The second arm must close on its free port.
            if side == "upper":
                sink.connect("o3", end, "o2")
            else:
                assert sink.get_port("o2").trans.disp == end.get_port("o2").trans.disp

        device.add_port(source.get_port("o1"), name="o1")
        device.add_port(sink.get_port("o1"), name="o2")
        return device

    return (build_mzi,)


@app.cell(hide_code=True)
def _(kdb, lay):
    def render_gds(path):
        """Check the exported hierarchy and rasterize it inside the WASM worker."""
        view = lay.LayoutView()
        view.set_config("drawing-workers", "0")
        view.set_config("background-color", "#0b1e30")
        view.set_config("grid-visible", "false")
        cv = view.cellview(view.create_layout(True))
        layout = cv.layout()
        layout.read(str(path))
        cv.cell = layout.top_cell()
        region = kdb.Region(cv.cell.begin_shapes_rec(layout.layer(1, 0))).merged()
        assert region.count() == 1, "Waveguide layer is disconnected"
        assert next(region.each()).holes() == 1, "Expected one closed MZI loop"

        view.max_hier()
        view.add_missing_layers()
        for layer in view.each_layer():
            layer.fill_color = 0x57E5CA
            layer.frame_color = 0x57E5CA
            layer.dither_pattern = 0
        view.zoom_fit()
        box = cv.cell.dbbox()
        height = round(2000 * box.height() / box.width()) + 80
        png = bytes(view.get_pixels_with_options(2000, height).to_png_data())

        # Same GDS, zoomed in on the splitter and its three tapers.
        view.zoom_box(kdb.DBox(-12, -7, 32, 7))
        detail = bytes(view.get_pixels_with_options(1100, 350).to_png_data())
        return png, detail, box, layout.cells()

    return (render_gds,)


@app.cell
def _(Path, build_mzi, delta, kit_context, render_gds, span):
    mzi = kit_context.run(build_mzi, delta.value, span.value)
    _path = Path("mzi.gds")
    kit_context.run(mzi.write, str(_path))
    gds = _path.read_bytes()
    png, detail, footprint, cells = render_gds(_path)
    return cells, detail, footprint, gds, mzi, png


@app.cell(hide_code=True)
def _(cells, delta, footprint, gds, mo, mzi, png):
    _fsr = 1550**2 / (4.2 * delta.value * 1000) if delta.value else None
    mo.vstack([
        mo.image(src=png, width="100%", alt="KLayout rendering of both MZI arms"),
        mo.hstack([
            mo.stat(label="Footprint (µm)", value=f"{footprint.width():.1f} × {footprint.height():.1f}"),
            mo.stat(label="GDS cells", value=str(cells)),
            mo.stat(label="Estimated FSR", value=f"{_fsr:.2f} nm" if _fsr else "Balanced"),
        ], justify="space-around"),
        mo.hstack([
            mo.download(data=gds, filename=f"{mzi.name}.gds", label="Download GDS"),
            mo.download(data=png, filename=f"{mzi.name}.png", label="Download PNG"),
        ], justify="center"),
        mo.md(r"""
        The free spectral range near 1550 nm is approximately
        $\lambda^2/(n_g\,\Delta L)$ for an assumed group index of 4.2.
        Doubling ΔL halves the fringe spacing. Equal arms have no path-induced fringes.
        """),
    ])
    return


@app.cell(hide_code=True)
def _(detail, mo):
    mo.vstack([
        mo.md("### Input splitter · layer 1/0"),
        mo.image(src=detail, width="100%", alt="Tapered 1×2 MMI in the exported GDS"),
        mo.md("""
        The MMI body measures **20 × 6 µm**. Its two output ports are 3 µm apart.
        The combiner reuses this same cell rotated 180°. Both images come from
        KLayout pixel buffers after reading the GDS back.

        The geometry check requires one connected waveguide region with one hole.
        The splitter dimensions are illustrative and require optical validation.
        """),
    ])
    return


if __name__ == "__main__":
    app.run()
