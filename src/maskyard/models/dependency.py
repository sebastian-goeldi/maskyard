from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy.orm import relationship
from sqlmodel import Field, Relationship, Session, SQLModel, col, select

from .cell import Cell, VirtualCell
from .path import PathType
from .pcell import PCell, VirtualPCell

if TYPE_CHECKING:
    from pathlib import Path


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Dependency(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    path: Path = Field(unique=True, sa_type=PathType)
    file_hash: str = Field()

    pcells: list[PCell] = Relationship(
        sa_relationship=relationship("PCell", back_populates="dependency")
    )
    virtual_pcells: list[VirtualPCell] = Relationship(
        sa_relationship=relationship("VirtualPCell", back_populates="dependency")
    )
    creation_time: datetime = Field(default_factory=_utc_now)
    update_time: datetime = Field(
        default_factory=_utc_now, sa_column_kwargs={"onupdate": _utc_now}
    )


def source_hash(source: Path) -> str:
    """Include configured shared geometry helpers in each PCell fingerprint."""
    from ..config import settings

    if settings.pcell_source_root is not None:
        source = settings.pcell_source_root / source
    digest = sha256(source.read_bytes())
    for path in settings.pcell_dependencies:
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def find_and_clean_changed_dependencies(session: Session) -> None:
    """Evict affected cells and commit the deletions and new hashes together.

    Pass a dedicated session so the commit applies only to cleanup work.
    """
    changed: list[tuple[Dependency, str]] = []
    for dependency in session.exec(select(Dependency)).all():
        file_hash = source_hash(dependency.path)
        if file_hash != dependency.file_hash:
            changed.append((dependency, file_hash))

    if changed:
        refresh_dependencies(session, changed)
        session.commit()


def refresh_dependencies(
    session: Session, changed: list[tuple[Dependency, str]]
) -> None:
    """Stage eviction for PCells and VirtualPCells and record the new source hashes."""
    dependency_ids = [dependency.id for dependency, _ in changed]
    generated_cells = session.exec(
        select(Cell)
        .join(PCell, col(Cell.pcell_id) == col(PCell.id))
        .where(col(PCell.dependency_id).in_(dependency_ids))
    ).all()
    generated_virtual_cells = session.exec(
        select(VirtualCell)
        .join(VirtualPCell, col(VirtualCell.pcell_id) == col(VirtualPCell.id))
        .where(col(VirtualPCell.dependency_id).in_(dependency_ids))
    ).all()
    with session.no_autoflush:
        for cell in [*generated_cells, *generated_virtual_cells]:
            session.delete(cell)

    for dependency, file_hash in changed:
        dependency.file_hash = file_hash
