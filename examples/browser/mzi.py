import marimo

__generated_with = "0.26.1"
app = marimo.App(width="medium")


@app.cell
def _():
    import marimo as mo

    mo.md(r"""
    # Mach–Zehnder interferometer
    Change `delta_um` below and run the cell to rebuild the MZI.
    """)
    return (mo,)


@app.cell
async def _(mo):
    import os
    import sys
    from contextvars import copy_context

    if sys.platform == "emscripten":
        import micropip
        from pyodide_js import loadPackage

        await loadPackage(["numpy", "scipy", "pydantic", "sqlalchemy", "toolz", "cachetools"])
        await micropip.install(
            [
                "python-dotenv==1.2.4",
                "pydantic-settings==2.16.2",
                "sqlmodel==0.0.48",
                "maskyard==0.0.3",
                # KLayout WebAssembly build from https://anaconda.org/pepijndevos/klayout
                "https://pypi.anaconda.org/pepijndevos/simple/klayout/0.30.14/"
                "klayout-0.30.14-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
            ],
            deps=False,
        )
        os.environ["MASKYARD_DATABASE_URL"] = "sqlite:///:memory:"
        os.environ["MASKYARD_SQLITE_WAL"] = "false"

    # The PDK is examples/chip_30_mzis.py, one folder up.
    sys.path.insert(0, str(mo.notebook_dir().parent))
    import chip_30_mzis as kit

    from maskyard import lay

    # Keep the PDK in the context that registered the PCells.
    kit_context = copy_context()
    return kit, kit_context, lay


@app.cell
def _():
    delta_um = 40  # extra path length of the lower arm in µm
    return (delta_um,)


@app.cell
def _(kit):
    def build_mzi(delta_um, straight_um=240.0):
        splitter = kit.mmi1x2()
        arm = kit.straight(straight_um)
        rise = kit.ARM_Y - kit.PORT_Y
        upper = kit.arm_transition(rise)
        lower = kit.arm_transition(rise + delta_um / 2)

        device = kit.pdk.create_cell(f"MZI_D{delta_um}")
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
            if side == "upper":
                sink.connect("o3", end, "o2")
        return device

    return (build_mzi,)


@app.cell
def _(build_mzi, delta_um, kit_context):
    mzi = kit_context.run(build_mzi, delta_um)
    gds_path = "mzi.gds"
    kit_context.run(mzi.write, gds_path)
    return (gds_path,)


@app.cell
def _(gds_path, lay, mo):
    view = lay.LayoutView()
    view.set_config("drawing-workers", "0")
    view.load_layout(gds_path)
    view.max_hier()
    view.zoom_fit()
    mo.image(src=bytes(view.get_pixels_with_options(1600, 600).to_png_data()), width="100%")


if __name__ == "__main__":
    app.run()
