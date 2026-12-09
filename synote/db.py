"""Engine e sessão do banco (PostgreSQL em produção, SQLite em desenvolvimento)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import DateTime, create_engine, event
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def agora() -> datetime:
    """Data/hora atual em UTC (sempre timezone-aware)."""
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite devolve datetimes sem fuso; normaliza para UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class DataHoraUTC(TypeDecorator):
    """Data/hora sempre gravada em UTC e devolvida com fuso (SQLite não guarda fuso)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            value = value.astimezone(timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


_engine = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        url = get_settings().db_url
        kwargs: dict = {"pool_pre_ping": True, "future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        else:
            kwargs.update(pool_size=10, max_overflow=20, pool_recycle=1800)
        _engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _pragmas(dbapi_conn, _):  # pragma: no cover - trivial
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)
    return _engine


def reset_engine() -> None:
    """Usado em testes para trocar de banco."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def SessionLocal() -> Session:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal()


@contextmanager
def sessao() -> Iterator[Session]:
    """Sessão transacional para uso fora de requisições (worker, CLI)."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db() -> Iterator[Session]:
    """Dependência FastAPI."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def criar_tabelas() -> None:
    from . import models  # noqa: F401  (registra os modelos)

    motor = get_engine()
    Base.metadata.create_all(motor)
    _acrescentar_colunas(motor)


def _acrescentar_colunas(motor) -> list[str]:
    """Atualização de versão: cria nas tabelas existentes as colunas novas dos modelos.

    Só acrescenta (nunca apaga nem altera). A coluna entra sem a restrição NOT NULL e as
    linhas antigas recebem o valor padrão do modelo; coluna obrigatória sem padrão exige
    migração escrita à mão e é recusada.
    """
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateColumn

    feitas: list[str] = []
    inspetor = inspect(motor)
    with motor.begin() as con:
        for tabela in Base.metadata.sorted_tables:
            if not inspetor.has_table(tabela.name):
                continue
            existentes = {c["name"] for c in inspetor.get_columns(tabela.name)}
            for coluna in tabela.columns:
                if coluna.name in existentes:
                    continue
                padrao = None
                if coluna.default is not None:
                    padrao = coluna.default.arg(None) if coluna.default.is_callable else coluna.default.arg
                if not coluna.nullable and padrao is None:
                    raise RuntimeError(f"Coluna nova obrigatória sem padrão: {tabela.name}.{coluna.name}")
                ddl = str(CreateColumn(coluna).compile(dialect=motor.dialect)).strip().replace(" NOT NULL", "")
                con.execute(text(f'ALTER TABLE "{tabela.name}" ADD COLUMN {ddl}'))
                if padrao is not None:
                    con.execute(tabela.update().values({coluna.name: padrao}))
                feitas.append(f"{tabela.name}.{coluna.name}")
    return feitas
