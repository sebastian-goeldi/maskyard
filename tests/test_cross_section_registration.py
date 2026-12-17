import pytest
from sqlmodel import Session

import maskyard as m


def test_section_identity_and_conflict(test_engine):
    with Session(test_engine) as session:
        layer = m.Layer(layer=3, datatype=0)
        enclosure = m.Enclosure(
            main_layer=layer, definition={"bands": [], "bboxes": []}
        )
        session.add(enclosure)

        def resolve(width):
            return m.get_or_create_cross_section(
                session,
                canonical_name="guide",
                width=width,
                layer=layer,
                enclosure=enclosure,
            )

        first = resolve(450)
        assert resolve(450) is first
        with pytest.raises(ValueError, match="different geometry"):
            resolve(500)
        session.rollback()
        assert session.get(m.SymmetricCrossSection, first.id) is None
