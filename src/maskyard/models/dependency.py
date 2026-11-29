from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy.orm import relationship
from sqlmodel import Field, Relationship, Session, SQLModel, col, select

from .cell import Cell
from .path import PathType
from .pcell import PCell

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
    creation_time: datetime = Field(default_factory=_utc_now)
    update_time: datetime = Field(
        default_factory=_utc_now, sa_column_kwargs={"onupdate": _utc_now}
    )


def find_and_clean_changed_dependencies(session: Session) -> None:
    """Evict affected cells and commit the deletions and new hashes together.

    Pass a dedicated session so the commit applies only to cleanup work.
    """
    changed: list[tuple[Dependency, str]] = []
    for dependency in session.exec(select(Dependency)).all():
        with dependency.path.open("rb") as f:
            file_hash = sha256(f.read()).hexdigest()
        if file_hash != dependency.file_hash:
            changed.append((dependency, file_hash))

    if not changed:
        return

    dependency_ids = [dependency.id for dependency, _ in changed]
    generated_cells = session.exec(
        select(Cell)
        .join(PCell, col(Cell.pcell_id) == col(PCell.id))
        .where(col(PCell.dependency_id).in_(dependency_ids))
    ).all()
    with session.no_autoflush:
        for cell in generated_cells:
            session.delete(cell)

    for dependency, file_hash in changed:
        dependency.file_hash = file_hash
    session.commit()
