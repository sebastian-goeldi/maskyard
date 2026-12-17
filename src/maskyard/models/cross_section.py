from __future__ import annotations

from typing import TYPE_CHECKING

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from sqlmodel import Session

    from .enclosure import Enclosure
    from .layer import Layer


class SymmetricCrossSection(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)

    name: str | None = None
    canonical_name: str

    width: int
    layer: Layer = Relationship()
    layer_id: int = Field(default=None, foreign_key="layer.id", ondelete="CASCADE")

    enclosure_id: int = Field(
        default=None, foreign_key="enclosure.id", ondelete="CASCADE"
    )
    enclosure: Enclosure = Relationship(back_populates="cross_sections")


def get_or_create_cross_section(
    session: Session,
    *,
    canonical_name: str,
    width: int,
    layer: Layer,
    enclosure: Enclosure,
) -> SymmetricCrossSection:
    """Resolve a section in the caller's session without committing its transaction.

    Layer and enclosure must be staged or persistent in the same session.
    Width is in database units. A name cannot be reused with different geometry.
    """
    from sqlmodel import select

    if width <= 0 or not canonical_name:
        raise ValueError("Expected a positive width and a canonical name")
    session.flush()
    if layer.id is None or enclosure.id is None:
        raise ValueError("Stage the layer and enclosure before registration")
    if enclosure.main_layer_id not in (None, layer.id):
        raise ValueError("Enclosure belongs to a different layer")
    model = SymmetricCrossSection
    existing = session.exec(
        select(model).where(model.canonical_name == canonical_name)
    ).one_or_none()
    if existing is not None:
        if (existing.width, existing.layer_id, existing.enclosure_id) != (
            width,
            layer.id,
            enclosure.id,
        ):
            raise ValueError("Cross-section name already identifies different geometry")
        return existing
    section = model(
        canonical_name=canonical_name,
        width=width,
        layer_id=layer.id,
        enclosure_id=enclosure.id,
    )
    session.add(section)
    return section
