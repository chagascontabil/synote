"""Rotinas periódicas chamadas pelo worker (limpeza de históricos e avisos por e-mail)."""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora
from ..models import Alerta, Auditoria, ConsultaLog, Importacao, Tenant
from . import usuarios
from .registro import auditar

log = logging.getLogger("synote.rotinas")

DIAS_HISTORICO_CONSULTAS = 90
DIAS_HISTORICO_IMPORTACOES = 400
HORAS_ENTRE_EMAILS = 20
AVISOS_NO_EMAIL = 10
ACAO_EMAIL = "avisos.email"
_ROTULO = {"erro": "Erro", "aviso": "Atenção", "info": "Informação"}


def manutencao(db: Session) -> None:
    """Executada de hora em hora pelo worker. Não faz commit: o worker confirma ao final."""
    limpar_historicos(db)
    enviar_resumos_de_avisos(db)


def limpar_historicos(db: Session) -> dict[str, int]:
    """Apaga o histórico antigo de consultas e de envios de arquivos."""
    agora_ = agora()
    consultas = db.execute(delete(ConsultaLog).where(
        ConsultaLog.iniciado_em < agora_ - timedelta(days=DIAS_HISTORICO_CONSULTAS))).rowcount or 0
    importacoes = db.execute(delete(Importacao).where(
        Importacao.criado_em < agora_ - timedelta(days=DIAS_HISTORICO_IMPORTACOES))).rowcount or 0
    return {"consultas": consultas, "importacoes": importacoes}


def _destinatario(email: str | None) -> str | None:
    """Endereço utilizável (sem espaços nem quebras de linha, que estragariam o cabeçalho)."""
    email = (email or "").strip()
    if "@" not in email or len(email) > 254 or any(c.isspace() for c in email) or any(c in email for c in ",;<>"):
        return None
    return email


def _corpo(escritorio: Tenant, avisos: list[Alerta], total: int) -> str:
    linhas = ["Olá.", "",
              f"{escritorio.nome} tem {total} aviso{'s' if total != 1 else ''} em aberto no Synote:", ""]
    linhas += [f"- [{_ROTULO.get(a.severidade, 'Atenção')}] {a.mensagem}" for a in avisos]
    if total > len(avisos):
        resto = total - len(avisos)
        linhas.append(f"- e mais {resto} aviso{'s' if resto != 1 else ''}.")
    linhas += ["", f"Veja todos em {get_settings().base_url.rstrip('/')}/avisos", "", "Synote"]
    return "\n".join(linhas)


def enviar_resumos_de_avisos(db: Session) -> int:
    """Resumo diário dos avisos em aberto para o e-mail de avisos de cada escritório ativo."""
    if not usuarios.email_configurado():
        return 0
    abertos = dict(db.execute(select(Alerta.tenant_id, func.count(Alerta.id))
                              .where(Alerta.resolvido.is_(False)).group_by(Alerta.tenant_id)).all())
    if not abertos:
        return 0
    escritorios = list(db.scalars(select(Tenant).where(
        Tenant.ativo.is_(True), Tenant.email_avisos.is_not(None), Tenant.email_avisos != "",
        Tenant.id.in_(list(abertos)))))
    if not escritorios:
        return 0
    recentes = set(db.scalars(select(Auditoria.tenant_id).where(
        Auditoria.acao == ACAO_EMAIL, Auditoria.em > agora() - timedelta(hours=HORAS_ENTRE_EMAILS),
        Auditoria.tenant_id.in_([t.id for t in escritorios]))))
    enviados = 0
    for escritorio in escritorios:
        para = _destinatario(escritorio.email_avisos)
        if para is None or escritorio.id in recentes:
            continue
        total = abertos[escritorio.id]
        avisos = list(db.scalars(select(Alerta).where(Alerta.tenant_id == escritorio.id, Alerta.resolvido.is_(False))
                                 .order_by(Alerta.atualizado_em.desc()).limit(AVISOS_NO_EMAIL * 5)))
        avisos.sort(key=lambda a: {"erro": 0, "aviso": 1}.get(a.severidade, 2))  # estável: erros primeiro
        assunto = f"Synote: {total} aviso{'s' if total != 1 else ''} em aberto"
        try:
            ok = usuarios.enviar_email(para, assunto, _corpo(escritorio, avisos[:AVISOS_NO_EMAIL], total))
        except Exception:
            log.exception("Falha ao enviar o resumo de avisos do escritório %s", escritorio.id)
            ok = False
        if ok:
            auditar(db, ACAO_EMAIL, tenant_id=escritorio.id, alvo=para[:120], detalhes={"avisos": total})
            enviados += 1
    return enviados
