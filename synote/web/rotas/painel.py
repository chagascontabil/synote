"""Início: visão geral do escritório."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import agora, get_db
from ...models import Alerta, Certificado, ChavePendente, ControleNSU, Documento, Empresa, Usuario
from ..deps import exigir, ids_permitidos, render, usuario_logado, verificar_csrf, voltar

router = APIRouter()
_BR = timezone(timedelta(hours=-3))
_MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
          "novembro", "dezembro")


@router.get("/")
def inicio(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    t = usuario.tenant_id
    ids = ids_permitidos(usuario)

    def base(*cond):
        q = select(func.count(Documento.id)).where(Documento.tenant_id == t, *cond)
        if ids is not None:
            q = q.where(Documento.empresa_id.in_(ids or [-1]))
        return db.scalar(q) or 0

    def soma(*cond):
        q = select(func.sum(Documento.valor)).where(Documento.tenant_id == t, Documento.situacao == "autorizada", *cond)
        if ids is not None:
            q = q.where(Documento.empresa_id.in_(ids or [-1]))
        return db.scalar(q) or 0

    hoje = datetime.now(_BR)
    inicio_mes = hoje.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    ultimas_24h = agora() - timedelta(hours=24)

    q_emp = select(func.count(Empresa.id)).where(Empresa.tenant_id == t, Empresa.ativo.is_(True))
    if ids is not None:
        q_emp = q_emp.where(Empresa.id.in_(ids or [-1]))
    n_empresas = db.scalar(q_emp) or 0

    numeros = {
        "empresas": n_empresas,
        "mes": base(Documento.emitido_em >= inicio_mes),
        "entradas": base(Documento.emitido_em >= inicio_mes, Documento.operacao == "entrada"),
        "saidas": base(Documento.emitido_em >= inicio_mes, Documento.operacao == "saida"),
        "novas": base(Documento.capturado_em >= ultimas_24h),
        "manifestar": base(Documento.tipo == "nfe", Documento.papel == "destinatario",
                           Documento.manifestacao.in_(("", "ciencia")), Documento.situacao == "autorizada",
                           Documento.emitido_em >= agora() - timedelta(days=90)),
        "sem_xml": base(Documento.completo.is_(False)),
        "valor_entradas": soma(Documento.emitido_em >= inicio_mes, Documento.operacao == "entrada"),
        "valor_saidas": soma(Documento.emitido_em >= inicio_mes, Documento.operacao == "saida"),
    }

    # volume por dia (14 dias) para o gráfico
    dias = [(hoje - timedelta(days=i)).date() for i in range(13, -1, -1)]
    q_dias = select(Documento.emitido_em, Documento.operacao).where(
        Documento.tenant_id == t, Documento.emitido_em >= agora() - timedelta(days=14))
    if ids is not None:
        q_dias = q_dias.where(Documento.empresa_id.in_(ids or [-1]))
    por_dia = {d: [0, 0] for d in dias}
    for emitido, operacao in db.execute(q_dias):
        dia = emitido.astimezone(_BR).date()
        if dia in por_dia:
            por_dia[dia][1 if operacao == "saida" else 0] += 1
    maximo = max([sum(v) for v in por_dia.values()] + [1])
    grafico = [{"dia": d.strftime("%d/%m"), "entradas": v[0], "saidas": v[1],
                "h_e": round(v[0] / maximo * 96), "h_s": round(v[1] / maximo * 96)} for d, v in por_dia.items()]

    q_alertas = select(Alerta).where(Alerta.tenant_id == t, Alerta.resolvido.is_(False))
    if ids is not None:
        q_alertas = q_alertas.where(Alerta.empresa_id.in_(ids or [-1]))
    alertas = list(db.scalars(q_alertas
                              .order_by(Alerta.atualizado_em.desc()).limit(8)))
    vencendo = 0 if ids is not None else db.scalar(select(func.count(Certificado.id)).where(
        Certificado.tenant_id == t, Certificado.ativo.is_(True),
        Certificado.valido_ate <= agora() + timedelta(days=30))) or 0
    q_ultima = select(func.max(ControleNSU.ultima_consulta_em)).where(ControleNSU.tenant_id == t)
    if ids is not None:
        q_ultima = q_ultima.where(ControleNSU.empresa_id.in_(ids or [-1]))
    ultima = db.scalar(q_ultima)
    recentes = list(db.scalars(
        (select(Documento).where(Documento.tenant_id == t) if ids is None else
         select(Documento).where(Documento.tenant_id == t, Documento.empresa_id.in_(ids or [-1])))
        .order_by(Documento.capturado_em.desc()).limit(6)))
    q_pend = select(func.count(ChavePendente.id)).where(ChavePendente.tenant_id == t, ChavePendente.resolvida.is_(False))
    if ids is not None:
        q_pend = q_pend.where(ChavePendente.empresa_id.in_(ids or [-1]))
    pendentes_saida = db.scalar(q_pend) or 0
    return render(request, "painel.html", db, n=numeros, grafico=grafico, alertas=alertas,
                  vencendo=vencendo, ultima=ultima, mes_ini=inicio_mes.strftime("%Y-%m-%d"), recentes=recentes,
                  pendentes_saida=pendentes_saida, primeiro_nome=(usuario.nome.split() or [""])[0],
                  mes_nome=_MESES[inicio_mes.month - 1])


@router.post("/alertas/{alerta_id}/resolver", dependencies=[Depends(verificar_csrf)])
def resolver(alerta_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    a = db.get(Alerta, alerta_id)
    proprias = ids_permitidos(usuario)
    if a is not None and a.tenant_id == usuario.tenant_id and (proprias is None or a.empresa_id in proprias):
        a.resolvido = True
        db.commit()
    return voltar("/")
