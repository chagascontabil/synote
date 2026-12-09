"""Auditoria e alertas."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import agora
from ..models import Alerta, Auditoria, Usuario


def auditar(db: Session, acao: str, *, usuario: Usuario | None = None, tenant_id: int | None = None,
            alvo: str | None = None, detalhes: dict[str, Any] | None = None, ip: str | None = None,
            email: str | None = None) -> None:
    db.add(Auditoria(
        tenant_id=tenant_id if tenant_id is not None else (usuario.tenant_id if usuario else None),
        usuario_id=usuario.id if usuario else None,
        usuario_email=(usuario.email if usuario else email),
        acao=acao, alvo=alvo, detalhes=detalhes, ip=ip,
    ))


def alertar(db: Session, tenant_id: int, chave_unica: str, tipo: str, mensagem: str,
            severidade: str = "aviso", empresa_id: int | None = None) -> None:
    """Cria ou atualiza um alerta (um por ``chave_unica``)."""
    a = db.scalar(select(Alerta).where(Alerta.tenant_id == tenant_id, Alerta.chave_unica == chave_unica))
    if a is None:
        db.add(Alerta(tenant_id=tenant_id, empresa_id=empresa_id, tipo=tipo, severidade=severidade,
                      mensagem=mensagem[:500], chave_unica=chave_unica))
    else:
        a.mensagem, a.severidade, a.resolvido, a.atualizado_em = mensagem[:500], severidade, False, agora()


def resolver_alerta(db: Session, tenant_id: int, chave_unica: str) -> None:
    a = db.scalar(select(Alerta).where(Alerta.tenant_id == tenant_id, Alerta.chave_unica == chave_unica,
                                       Alerta.resolvido.is_(False)))
    if a is not None:
        a.resolvido = True
