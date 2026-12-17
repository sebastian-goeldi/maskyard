from functools import cached_property
from pathlib import Path
from typing import Literal, overload

from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select

from . import kdb


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MASKYARD_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_file_depth=3,
        extra="ignore",
        frozen=True,
    )

    database_url: str = "sqlite:///maskyard.db"
    layout_cache_dir: Path | None = None
    layout_layer_properties: Path | None = None
    pcell_source_root: Path | None = None
    build_backend: Literal["auto", "ray_client", "ray_jobs"] = "auto"
    ray_jobs_address: str = "http://127.0.0.1:8265"
    ray_registry: str | None = None
    max_concurrent_builds: PositiveInt = 1
    ray_working_dir: Path | None = None
    pcell_dependencies: tuple[Path, ...] = ()
    sqlite_wal: bool = True
    sqlite_busy_timeout_ms: int = 5000
    log_level: str = "INFO"

    allow_width_mismatch: bool = False
    allow_layer_mismatch: bool = False
    allow_type_mismatch: bool = False
    allow_cross_section_mismatch: bool = True
    connect_use_mirror: bool = False
    connect_use_angle: bool = True
    max_cellname_length: int = 99

    def ray_runtime_env(self) -> dict[str, object]:
        """Upload the source tree and resolve dependencies in each worker's copy."""
        import json

        if self.ray_working_dir is None:
            return {}
        root = self.ray_working_dir.resolve()
        paths = [
            path.resolve().relative_to(root).as_posix()
            for path in self.pcell_dependencies
        ]
        return {
            "working_dir": str(root),
            "excludes": ["**/__pycache__/**", "*.pyc", ".env"],
            "env_vars": {
                "MASKYARD_PCELL_SOURCE_ROOT": ".",
                "MASKYARD_PCELL_DEPENDENCIES": json.dumps(paths),
            },
        }

    @cached_property
    def dbu(self) -> float:
        """Return the database unit in micrometers from the configuration row.

        Raises:
            RuntimeError: If the configuration row has no DBU value.
        """
        from .engine import _config_table, engine

        with engine.connect() as connection:
            value = connection.scalar(
                select(_config_table.c.dbu).where(_config_table.c.id == 1)
            )
        if value is None:
            raise RuntimeError("Database configuration is missing")
        return value


def get_settings() -> Settings:
    """Return the cached Maskyard settings."""
    return Settings.settings_cached()


settings = get_settings()


@overload
def to_um(other: None) -> None: ...


@overload
def to_um(other: int) -> float: ...


@overload
def to_um(other: kdb.Point) -> kdb.DPoint: ...


@overload
def to_um(other: kdb.Vector) -> kdb.DVector: ...


@overload
def to_um(other: kdb.Box) -> kdb.DBox: ...


@overload
def to_um(other: kdb.Polygon) -> kdb.DPolygon: ...


@overload
def to_um(other: kdb.Path) -> kdb.DPath: ...


@overload
def to_um(other: kdb.Text) -> kdb.DText: ...


def to_um(
    other: int
    | kdb.Point
    | kdb.Vector
    | kdb.Box
    | kdb.Polygon
    | kdb.Path
    | kdb.Text
    | None,
) -> (
    float
    | kdb.DPoint
    | kdb.DVector
    | kdb.DBox
    | kdb.DPolygon
    | kdb.DPath
    | kdb.DText
    | None
):
    """Convert coordinates or a length from database units to micrometers.

    Args:
        other: An integer length, KLayout object with integer coordinates, or None.

    Returns:
        The scaled floating-point value or KLayout object, or None.
    """
    if other is None:
        return None
    return kdb.CplxTrans(settings.dbu) * other


@overload
def to_dbu(other: None) -> None: ...
@overload
def to_dbu(other: float) -> int: ...


@overload
def to_dbu(other: kdb.DPoint) -> kdb.Point: ...


@overload
def to_dbu(other: kdb.DVector) -> kdb.Vector: ...


@overload
def to_dbu(other: kdb.DBox) -> kdb.Box: ...


@overload
def to_dbu(other: kdb.DPolygon) -> kdb.Polygon: ...


@overload
def to_dbu(other: kdb.DPath) -> kdb.Path: ...


@overload
def to_dbu(other: kdb.DText) -> kdb.Text: ...


def to_dbu(
    other: float
    | kdb.DPoint
    | kdb.DVector
    | kdb.DBox
    | kdb.DPolygon
    | kdb.DPath
    | kdb.DText
    | None,
) -> int | kdb.Point | kdb.Vector | kdb.Box | kdb.Polygon | kdb.Path | kdb.Text | None:
    """Convert coordinates or a length from micrometers to database units.

    Args:
        other: A length, KLayout object with floating-point coordinates, or None.

    Returns:
        The integer-grid value or KLayout object, or None.
    """
    if other is None:
        return None
    return kdb.CplxTrans(settings.dbu).inverted() * other
