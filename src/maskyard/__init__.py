from importlib.metadata import version

import klayout.db as kdb
from klayout import lay

from . import models
from .config import settings
from .models.cell import Cell, VirtualCell, create_virtual_cell
from .models.cross_section import SymmetricCrossSection, get_or_create_cross_section
from .models.enclosure import Enclosure
from .models.instance import Instance, VirtualInstance
from .models.layer import Layer, LayerSpec
from .models.pdk import Pdk, get_or_create_pdk
from .models.port import CellPort, InstancePort
from .writer import (
    CellWrite,
    CellWriter,
    InstanceWrite,
    PortWrite,
    shutdown_writer,
    submit_cell,
)

__version__ = version("maskyard")

__all__ = [
    "Cell",
    "CellPort",
    "CellWrite",
    "CellWriter",
    "Enclosure",
    "Instance",
    "InstancePort",
    "InstanceWrite",
    "Layer",
    "LayerSpec",
    "Pdk",
    "PortWrite",
    "SymmetricCrossSection",
    "VirtualCell",
    "VirtualInstance",
    "__version__",
    "create_virtual_cell",
    "get_or_create_cross_section",
    "get_or_create_pdk",
    "kdb",
    "lay",
    "models",
    "settings",
    "shutdown_writer",
    "submit_cell",
]
