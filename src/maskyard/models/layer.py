from typing import TYPE_CHECKING

import klayout.db as kdb
from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel

if TYPE_CHECKING:
    from collections.abc import Mapping

type LayerPair = tuple[int, int]
type LayerSpec = str | LayerPair | kdb.LayerInfo


def _validate_layer_pair(pair: object) -> LayerPair:
    if not isinstance(pair, tuple) or len(pair) != 2:
        raise TypeError(f"Expected a (layer, datatype) tuple, got {pair!r}")
    layer, datatype = pair
    if type(layer) is not int or type(datatype) is not int:
        raise TypeError(f"Layer and datatype must be integers, got {pair!r}")
    if layer < 0 or datatype < 0:
        raise ValueError(f"Layer and datatype must be non-negative, got {pair!r}")
    return layer, datatype


class _LayerMap:
    def __init__(self, layers: Mapping[str, LayerPair] | None = None) -> None:
        self.by_name: dict[str, LayerPair] = {}
        self.by_pair: dict[LayerPair, str] = {}
        for name, value in (layers or {}).items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError(
                    f"PDK layer names must be non-empty strings, got {name!r}"
                )
            pair = _validate_layer_pair(value)
            if pair in self.by_pair:
                raise ValueError(
                    f"PDK layers {self.by_pair[pair]!r} and {name!r} share {pair}"
                )
            self.by_name[name] = pair
            self.by_pair[pair] = name

    def key(self, value: LayerSpec) -> LayerPair:
        if isinstance(value, kdb.LayerInfo):
            value = (
                value.name
                if value.layer < 0 and value.name
                else (value.layer, value.datatype)
            )
        if isinstance(value, str):
            try:
                return self.by_name[value]
            except KeyError as exc:
                raise LookupError(f"Unknown PDK layer {value!r}") from exc
        return _validate_layer_pair(value)

    def resolve(self, value: LayerSpec) -> kdb.LayerInfo:
        pair = self.key(value)
        name = self.by_pair.get(pair)
        if name is None:
            return kdb.LayerInfo(*pair)
        return kdb.LayerInfo(*pair, name)


class Layer(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("layer", "datatype"),
        UniqueConstraint("name"),
    )
    id: int | None = Field(default=None, primary_key=True)
    layer: int
    datatype: int
    name: str | None = None
