"""Persistent viewer requests, kept separate from the disposable layout schema."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from sqlalchemy import JSON, DateTime, Index, String, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .. import engine as database
from ..config import settings
from ..models.pdk import RemotePCell
from ..pcell_cache import identity

ACTIVE = ("queued", "submitting", "pending", "running")
TERMINAL = ("succeeded", "failed", "cancelled")


def now() -> datetime:
    return datetime.now(UTC)


def revision(root: Path) -> str:
    """Fingerprint uploaded Python sources independently of their unpack location."""
    digest = sha256()
    # Windows paths sort without regard to case, so compare their parts as strings.
    for path in sorted(
        root.rglob("*.py"), key=lambda path: path.relative_to(root).parts
    ):
        if "__pycache__" not in path.parts:
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def variant(pcell: RemotePCell, params: dict, source: str) -> str:
    return identity(
        pcell.pdk_name,
        str(pcell.pcell_id),
        source,
        pcell.variant_key(**params).hex(),
    )


class Base(DeclarativeBase):
    pass


def _pcell_id_column() -> str:
    """Read previous Jobs tables without renaming columns or migrating history."""
    if database.engine.dialect.name == "postgresql":
        inspector = inspect(database.engine)
        if inspector.has_table("build", schema="maskyard_jobs"):
            columns = inspector.get_columns("build", schema="maskyard_jobs")
            if any(column["name"] == "factory_id" for column in columns):
                return "factory_id"
    return "pcell_id"


class Build(Base):
    __tablename__ = "build"
    __table_args__ = (
        Index(
            "one_active_variant",
            "variant",
            unique=True,
            postgresql_where=text(
                "state IN ('queued','submitting','pending','running')"
            ),
        ).ddl_if(dialect="postgresql"),
        {"schema": "maskyard_jobs"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    registry_path: Mapped[str] = mapped_column("registry")
    pdk: Mapped[str]
    pcell_id: Mapped[int] = mapped_column(_pcell_id_column())
    name: Mapped[str]
    parameters: Mapped[dict] = mapped_column(JSON)
    variant: Mapped[str]
    revision: Mapped[str]
    state: Mapped[str] = mapped_column(index=True)
    cached: Mapped[bool] = mapped_column(default=False)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    shared_with: Mapped[str | None] = mapped_column(index=True)
    retry_of: Mapped[str | None]
    submission_id: Mapped[str | None] = mapped_column(unique=True)
    ray_job_id: Mapped[str | None]
    candidate_id: Mapped[int | None]
    cell_id: Mapped[int | None]
    error: Mapped[str | None]
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now, index=True
    )
    started: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)

    def finish(self, state: str, error: str | None = None) -> None:
        self.state, self.error, self.finished = state, error, now()


def initialize() -> None:
    """Create only the auxiliary schema after normal Maskyard initialization."""
    if database.engine.dialect.name != "postgresql":
        raise ValueError("Ray Jobs builds require a PostgreSQL database")
    if not settings.ray_registry or not settings.ray_working_dir:
        raise ValueError("Configure MASKYARD_RAY_REGISTRY and MASKYARD_RAY_WORKING_DIR")
    with database.engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(220, 2)"))
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS maskyard_jobs"))
        Base.metadata.create_all(connection)
