"""Expose a PCell in the local Maskyard viewer."""

from typing import Annotated

from pydantic import Field

from maskyard import Cell, Pdk, get_or_create_pdk, kdb
from maskyard.config import to_dbu
from maskyard.typing import um
from maskyard.web import create_app

pdk = Pdk(name="viewer_example")


@pdk.pcell
def straight(
    length: Annotated[um, Field(gt=0)] = 10.0,
    *,
    width: Annotated[um, Field(gt=0)] = 0.5,
) -> Cell:
    cell = get_or_create_pdk("viewer_example").create_cell()
    cell.shapes(kdb.LayerInfo(1, 0)).insert(
        kdb.Box(0, 0, to_dbu(length), to_dbu(width))
    )
    return cell


app = create_app(pcells={"straight": straight})
