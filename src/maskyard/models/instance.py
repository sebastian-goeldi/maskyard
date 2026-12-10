from __future__ import annotations

from typing import TYPE_CHECKING, Self, overload

from sqlalchemy import CheckConstraint
from sqlalchemy.orm import relationship
from sqlmodel import Field, Relationship, SQLModel
from sqlmodel.main import SQLModelConfig

from .. import kdb
from ..config import settings
from ..engine import get_context_session
from .info import InfoBase
from .port import InstancePort, Port
from .trans import InstanceTrans, VirtualInstanceTrans
from .transformable import Transformable
from .vector import DoubleVector, Vector

if TYPE_CHECKING:
    from .cell import Cell, VirtualCell
    from .layer import Layer


class Instance(SQLModel, Transformable, table=True):
    model_config = SQLModelConfig(arbitrary_types_allowed=True)

    id: int | None = Field(default=None, primary_key=True)
    name: str | None = None
    cplx_trans: kdb.ICplxTrans = Field(sa_type=InstanceTrans)

    virtual_instance_id: int | None = Field(
        default=None,
        foreign_key="virtualinstance.id",
        ondelete="SET NULL",
        unique=True,
    )
    virtual_instance: VirtualInstance | None = Relationship(
        sa_relationship=relationship("VirtualInstance", back_populates="instance")
    )

    a: kdb.Vector = Field(default=kdb.Vector(), sa_type=Vector)
    b: kdb.Vector = Field(default=kdb.Vector(), sa_type=Vector)
    na: int = 0
    nb: int = 0

    info: InstanceInfo = Relationship(back_populates="instance", cascade_delete=True)

    cell_id: int = Field(
        default=None, foreign_key="cell.id", ondelete="CASCADE", index=True
    )
    parent_cell_id: int = Field(
        default=None, foreign_key="cell.id", ondelete="CASCADE", index=True
    )

    cell: Cell = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[Instance.cell_id]"},
    )
    parent_cell: Cell = Relationship(
        back_populates="instances",
        sa_relationship_kwargs={"foreign_keys": "[Instance.parent_cell_id]"},
    )

    def bbox(self, layer: Layer | kdb.LayerInfo | None = None) -> kdb.Box:
        """Compute the bounds of every placement in parent-cell coordinates.

        Args:
            layer: Limit the bounds to this layer, or use all layers by default.

        Returns:
            The enclosing box in database units.
        """
        if self.na == 0 and self.nb == 0:
            return self.cell.bbox(layer).transformed(self.cplx_trans)
        cell_bb = self.cell.bbox(layer).transformed(self.cplx_trans)
        aa = self.a * (self.na - 1)
        bb = self.b * (self.nb - 1)
        return (
            cell_bb
            + cell_bb.transformed(kdb.Trans(aa))
            + cell_bb.transformed(kdb.Trans(bb))
            + cell_bb.transformed(kdb.Trans(aa + bb))
        )

    def transform(self, trans: kdb.Trans | kdb.DCplxTrans) -> Self:
        """Transform the placement and array pitch in parent coordinates.

        Args:
            trans: An integer DBU transform or a complex transform in micrometers.

        Returns:
            The transformed instance.
        """
        if isinstance(trans, kdb.Trans):
            self.cplx_trans = kdb.ICplxTrans(trans) * self.cplx_trans
            if self.na and self.nb:
                self.a = trans * self.a
                self.b = trans * self.b
        else:
            dbu = settings.dbu
            self.dcplx_trans = trans * self.dcplx_trans
            if self.na and self.nb:
                self.a = (trans * self.a.to_dtype(dbu)).to_itype(dbu)
                self.b = (trans * self.b.to_dtype(dbu)).to_itype(dbu)
        return self

    def get_port(
        self, name: str, ia: int | None = None, ib: int | None = None
    ) -> InstancePort:
        """Look up a child port at a particular instance placement.

        Args:
            name: Name of the port on the referenced cell.
            ia: Index along the first array vector. Defaults to the first placement.
            ib: Index along the second array vector. Defaults to the first placement.

        Returns:
            A view of the port in parent-cell coordinates.

        Raises:
            ValueError: If a supplied index reaches or exceeds the array size.
            NoResultFound: If the referenced cell has no port with that name.
        """
        if not (0 <= (ia or 0) < max(1, self.na) and 0 <= (ib or 0) < max(1, self.nb)):
            raise ValueError(f"Port indices {(ia, ib)} are outside the array")
        return InstancePort(self, self.cell.get_port(name), ia or 0, ib or 0)

    @property
    def trans(self) -> kdb.Trans:
        """Return the simple integer form of the instance placement."""
        return self.cplx_trans.s_trans()

    @trans.setter
    def trans(self, value: kdb.Trans) -> None:
        """Replace the placement with a simple integer transform."""
        self.cplx_trans = kdb.ICplxTrans(value)

    @property
    def mirrored(self) -> bool:
        """Return whether the instance placement includes a reflection."""
        return self.cplx_trans.is_mirror()

    @mirrored.setter
    def mirrored(self, value: bool) -> None:
        """Set the reflection flag at the current placement.

        Args:
            value: Whether the placement includes a reflection.
        """
        trans = self.cplx_trans.dup()
        trans.mirror = value
        self.cplx_trans = trans

    @property
    def dcplx_trans(self) -> kdb.DCplxTrans:
        """Return the complex placement in micrometers."""
        return kdb.DCplxTrans(self.cplx_trans, dbu=settings.dbu)

    @dcplx_trans.setter
    def dcplx_trans(self, value: kdb.DCplxTrans) -> None:
        """Convert a complex micrometer transform to an integer placement."""
        self.cplx_trans = kdb.ICplxTrans(value, dbu=settings.dbu)

    @property
    def dtrans(self) -> kdb.DTrans:
        """Return the simple form of the placement in micrometers."""
        return self.cplx_trans.s_trans().to_dtype(settings.dbu)

    @dtrans.setter
    def dtrans(self, value: kdb.DTrans) -> None:
        """Convert a simple micrometer transform to an integer placement."""
        self.cplx_trans = kdb.ICplxTrans(kdb.DCplxTrans(value), dbu=settings.dbu)

    @overload
    def connect(
        self,
        port: str | Port | None,
        other: Port,
        *,
        mirror: bool = False,
        allow_width_mismatch: bool | None = None,
        allow_layer_mismatch: bool | None = None,
        allow_type_mismatch: bool | None = None,
        allow_cross_section_mismatch: bool | None = None,
        use_mirror: bool | None = None,
        use_angle: bool | None = None,
    ) -> Self: ...

    @overload
    def connect(
        self,
        port: str | Port | None,
        other: Instance | VirtualInstance,
        other_port_name: str | int | tuple[int | str, int, int] | None,
        *,
        mirror: bool = False,
        allow_width_mismatch: bool | None = None,
        allow_layer_mismatch: bool | None = None,
        allow_type_mismatch: bool | None = None,
        allow_cross_section_mismatch: bool | None = None,
        use_mirror: bool | None = None,
        use_angle: bool | None = None,
    ) -> Self: ...

    def connect(
        self,
        port: str | tuple[str, int, int],
        other: Instance | VirtualInstance | Port,
        other_port_name: str | tuple[str, int, int] | None = None,
        *,
        mirror: bool = False,
        allow_width_mismatch: bool | None = None,
        allow_layer_mismatch: bool | None = None,
        allow_type_mismatch: bool | None = None,
        allow_cross_section_mismatch: bool | None = None,
        use_mirror: bool | None = None,
        use_angle: bool | None = None,
    ) -> Self:
        """Align an instance port to a target port and commit the placement.

        Args:
            port: Source port name or a tuple of name and two array indices.
            other: Target port or instance containing the target port.
            other_port_name: Target port name or a tuple of name and two array indices
                when the target is an instance.
            mirror: Whether to reflect instead of using a half-turn for angular
                alignment.
            allow_width_mismatch: Reserved for width compatibility checks.
            allow_layer_mismatch: Reserved for layer compatibility checks.
            allow_type_mismatch: Reserved for port type compatibility checks.
            allow_cross_section_mismatch: Reserved for cross-section compatibility
                checks.
            use_mirror: Whether angular alignment uses the target port's reflection.
                Defaults to the configured behavior.
            use_angle: Whether to align orientation as well as position. Defaults to the
                configured behavior.

        Returns:
            The updated instance.

        Raises:
            ValueError: If a target instance is supplied without a port name or a
                supplied array index exceeds its upper bound.
            NoResultFound: If a named port does not exist.
        """
        if isinstance(other, VirtualInstance) or (
            isinstance(other, InstancePort)
            and isinstance(other.instance, VirtualInstance)
        ):
            session = get_context_session(self)
            _connect_precise(
                self, port, other, other_port_name, mirror, use_mirror, use_angle
            )
            session.commit()
            return self
        if allow_width_mismatch is None:
            allow_width_mismatch = settings.allow_width_mismatch
        if allow_layer_mismatch is None:
            allow_layer_mismatch = settings.allow_layer_mismatch
        if allow_type_mismatch is None:
            allow_type_mismatch = settings.allow_type_mismatch
        if allow_cross_section_mismatch is None:
            allow_cross_section_mismatch = settings.allow_cross_section_mismatch
        if use_mirror is None:
            use_mirror = settings.connect_use_mirror
        if use_angle is None:
            use_angle = settings.connect_use_angle

        if isinstance(other, Instance):
            if other_port_name is None:
                raise ValueError(
                    "If the instance and port are given as "
                    r"\`instance\`, \`port_name\`,"
                    " port_name must not be None"
                )
            if isinstance(other_port_name, str):
                op = other.get_port(other_port_name)
            else:
                op = other.get_port(*other_port_name)
        else:
            op = other
        p = self.get_port(port) if isinstance(port, str) else self.get_port(*port)
        p_istrans = isinstance(p.transformation, kdb.Trans)
        op_istrans = isinstance(op.transformation, kdb.Trans)
        if p_istrans and op_istrans:
            conn_trans = kdb.Trans.M90 if mirror else kdb.Trans.R180
            match (use_mirror, use_angle):
                case True, True:
                    trans = op.trans * conn_trans * p.trans.inverted()
                case False, True:
                    conn_trans = (
                        kdb.Trans.M90
                        if mirror ^ self.trans.mirror ^ p.trans.mirror
                        else kdb.Trans.R180
                    )
                    op_trans = op.trans
                    op_trans.mirror = False
                    trans = op_trans * conn_trans * p.trans.inverted()
                case False, False:
                    trans = kdb.Trans(op.trans.disp - p.trans.disp)
                case True, False:
                    trans = kdb.Trans(op.trans.disp - p.trans.disp)
                case _:
                    raise NotImplementedError("This shouldn't happen")
            self.trans = trans
        else:
            dconn_trans = kdb.DCplxTrans.M90 if mirror else kdb.DCplxTrans.R180
            match (use_mirror, use_angle):
                case True, True:
                    dcplx_trans = (
                        op.dcplx_trans * dconn_trans * p.dcplx_trans.inverted()
                    )
                case False, True:
                    dconn_trans = (
                        kdb.DCplxTrans.M90
                        if mirror ^ self.dcplx_trans.mirror ^ p.dcplx_trans.mirror
                        else kdb.DCplxTrans.R180
                    )
                    op_dcplx_trans = op.dcplx_trans
                    op_dcplx_trans.mirror = False
                    dcplx_trans = (
                        op_dcplx_trans * dconn_trans * p.dcplx_trans.inverted()
                    )
                case False, False:
                    dcplx_trans = kdb.DCplxTrans(
                        op.dcplx_trans.disp - p.dcplx_trans.disp
                    )
                case True, False:
                    dcplx_trans = kdb.DCplxTrans(
                        op.dcplx_trans.disp - p.dcplx_trans.disp
                    )
                case _:
                    raise NotImplementedError("This shouldn't happen")
            self.dcplx_trans = dcplx_trans
        session = get_context_session(self)
        session.add(self)
        session.commit()

        return self


class InstanceInfo(InfoBase, table=True):
    id: int | None = Field(
        foreign_key="instance.id", primary_key=True, ondelete="CASCADE"
    )
    instance: Instance = Relationship(back_populates="info")


class VirtualInstance(SQLModel, Transformable, table=True):
    __table_args__ = (
        CheckConstraint("(cell_id IS NULL) <> (virtual_cell_id IS NULL)"),
        CheckConstraint("(parent_cell_id IS NULL) <> (parent_virtual_cell_id IS NULL)"),
    )
    model_config = SQLModelConfig(arbitrary_types_allowed=True)

    id: int | None = Field(default=None, primary_key=True)
    name: str | None = None
    dcplx_trans: kdb.DCplxTrans = Field(
        default_factory=kdb.DCplxTrans, sa_type=VirtualInstanceTrans
    )
    a: kdb.DVector = Field(default_factory=kdb.DVector, sa_type=DoubleVector)
    b: kdb.DVector = Field(default_factory=kdb.DVector, sa_type=DoubleVector)
    na: int = 0
    nb: int = 0

    cell_id: int | None = Field(
        default=None,
        foreign_key="cell.id",
        ondelete="CASCADE",
        index=True,
    )
    virtual_cell_id: int | None = Field(
        default=None,
        foreign_key="virtualcell.id",
        ondelete="CASCADE",
        index=True,
    )
    parent_cell_id: int | None = Field(
        default=None,
        foreign_key="cell.id",
        ondelete="CASCADE",
        index=True,
    )
    parent_virtual_cell_id: int | None = Field(
        default=None,
        foreign_key="virtualcell.id",
        ondelete="CASCADE",
        index=True,
    )
    regular_cell: Cell | None = Relationship(
        sa_relationship=relationship("Cell", foreign_keys="[VirtualInstance.cell_id]"),
    )
    virtual_cell: VirtualCell | None = Relationship(
        sa_relationship=relationship(
            "VirtualCell", foreign_keys="[VirtualInstance.virtual_cell_id]"
        ),
    )
    parent_cell: Cell | None = Relationship(
        sa_relationship=relationship(
            "Cell",
            back_populates="virtual_instances",
            foreign_keys="[VirtualInstance.parent_cell_id]",
        ),
    )
    parent_virtual_cell: VirtualCell | None = Relationship(
        sa_relationship=relationship(
            "VirtualCell",
            back_populates="instances",
            foreign_keys="[VirtualInstance.parent_virtual_cell_id]",
        ),
    )
    instance: Instance | None = Relationship(
        sa_relationship=relationship(
            "Instance", back_populates="virtual_instance", uselist=False
        )
    )
    info: VirtualInstanceInfo = Relationship(
        back_populates="instance", cascade_delete=True
    )

    @property
    def cell(self) -> Cell | VirtualCell:
        child = (
            self.regular_cell if self.regular_cell is not None else self.virtual_cell
        )
        if child is None:
            raise ValueError("A virtual instance requires a target cell")
        return child

    @property
    def parent(self) -> Cell | VirtualCell:
        parent = (
            self.parent_cell
            if self.parent_cell is not None
            else self.parent_virtual_cell
        )
        if parent is None:
            raise ValueError("A virtual instance requires a parent cell")
        return parent

    @property
    def mirrored(self) -> bool:
        return self.dcplx_trans.is_mirror()

    @mirrored.setter
    def mirrored(self, value: bool) -> None:
        trans = self.dcplx_trans.dup()
        trans.mirror = value
        self.dcplx_trans = trans

    def dbbox(self, layer: Layer | kdb.LayerInfo | None = None) -> kdb.DBox:
        from .cell import source_bounds

        box = source_bounds(self.cell, layer).transformed(self.dcplx_trans)
        a = self.a * max(0, self.na - 1)
        b = self.b * max(0, self.nb - 1)
        return (
            box
            + box.moved(a.x, a.y)
            + box.moved(b.x, b.y)
            + box.moved(a.x + b.x, a.y + b.y)
        )

    def bbox(self, layer: Layer | kdb.LayerInfo | None = None) -> kdb.Box:
        return self.dbbox(layer).to_itype(settings.dbu)

    def array_vectors(
        self,
        trans: kdb.Trans | kdb.DCplxTrans | None = None,
    ) -> tuple[kdb.Vector, kdb.Vector]:
        """Return the array pitches in DBU, rejecting fractional steps."""
        if isinstance(trans, kdb.Trans):
            trans = kdb.DCplxTrans(trans.to_dtype(settings.dbu))
        a, b = (
            (trans * self.a, trans * self.b) if trans is not None else (self.a, self.b)
        )
        return _grid_array_vectors(a, b, self.na, self.nb)

    def transform(self, trans: kdb.Trans | kdb.DCplxTrans) -> Self:
        if isinstance(trans, kdb.Trans):
            trans = kdb.DCplxTrans(trans.to_dtype(settings.dbu))
        a, b = trans * self.a, trans * self.b
        _grid_array_vectors(a, b, self.na, self.nb)
        self.dcplx_trans = trans * self.dcplx_trans
        self.a, self.b = a, b
        return self

    def get_port(self, name: str, ia: int = 0, ib: int = 0) -> InstancePort:
        if not (0 <= ia < max(1, self.na) and 0 <= ib < max(1, self.nb)):
            raise ValueError(f"Port indices {(ia, ib)} are outside the array")
        return InstancePort(self, self.cell.get_port(name), ia, ib)

    def connect(
        self,
        port: str | tuple[str, int, int],
        other: Instance | VirtualInstance | Port,
        other_port_name: str | tuple[str, int, int] | None = None,
        *,
        mirror: bool = False,
        use_mirror: bool | None = None,
        use_angle: bool | None = None,
    ) -> Self:
        _connect_precise(
            self, port, other, other_port_name, mirror, use_mirror, use_angle
        )
        return self


def make_virtual_instance(
    cell: Cell | VirtualCell,
    *,
    name: str | None,
    trans: kdb.DCplxTrans | None,
    a: kdb.DVector | None,
    b: kdb.DVector | None,
    na: int,
    nb: int,
) -> VirtualInstance:
    from .cell import Cell, VirtualCell

    instance = VirtualInstance(
        name=name,
        dcplx_trans=trans.dup() if trans is not None else kdb.DCplxTrans(),
        a=a.dup() if a is not None else kdb.DVector(),
        b=b.dup() if b is not None else kdb.DVector(),
        na=na,
        nb=nb,
        regular_cell=cell if isinstance(cell, Cell) else None,
        virtual_cell=cell if isinstance(cell, VirtualCell) else None,
    )
    instance.array_vectors()
    return instance


def _grid_array_vectors(
    a: kdb.DVector,
    b: kdb.DVector,
    na: int,
    nb: int,
) -> tuple[kdb.Vector, kdb.Vector]:
    if na < 0 or nb < 0 or bool(na) != bool(nb):
        raise ValueError("Array counts must both be positive or both be zero")
    if not na:
        return kdb.Vector(), kdb.Vector()
    dbu = settings.dbu
    a_grid, b_grid = a.to_itype(dbu), b.to_itype(dbu)
    for exact, grid in ((a, a_grid), (b, b_grid)):
        error = exact - grid.to_dtype(dbu)
        tolerance = dbu * 1e-8
        if not (abs(error.x) <= tolerance and abs(error.y) <= tolerance):
            raise ValueError(f"Virtual array pitch {exact} must be on the DBU grid")
    return a_grid, b_grid


def _connect_precise(
    instance: Instance | VirtualInstance,
    port: str | tuple[str, int, int],
    other: Instance | VirtualInstance | Port,
    other_port_name: str | tuple[str, int, int] | None,
    mirror: bool,
    use_mirror: bool | None,
    use_angle: bool | None,
) -> None:
    if isinstance(other, (Instance, VirtualInstance)):
        if other_port_name is None:
            raise ValueError("A target instance requires a port name")
        args = (
            (other_port_name,) if isinstance(other_port_name, str) else other_port_name
        )
        target = other.get_port(*args).dcplx_trans
    else:
        target = other.dcplx_trans
    args = (port,) if isinstance(port, str) else port
    source = instance.get_port(*args).dcplx_trans
    current = instance.dcplx_trans
    use_angle = settings.connect_use_angle if use_angle is None else use_angle
    use_mirror = settings.connect_use_mirror if use_mirror is None else use_mirror
    if use_angle:
        if not use_mirror:
            mirror ^= current.is_mirror() ^ source.is_mirror()
            target.mirror = False
        facing = kdb.DCplxTrans.M90 if mirror else kdb.DCplxTrans.R180
        correction = target * facing * source.inverted()
    else:
        correction = kdb.DCplxTrans(target.disp - source.disp)
    instance.transform(correction)


class VirtualInstanceInfo(InfoBase, table=True):
    id: int | None = Field(
        default=None,
        foreign_key="virtualinstance.id",
        primary_key=True,
        ondelete="CASCADE",
    )
    instance: VirtualInstance = Relationship(back_populates="info")
