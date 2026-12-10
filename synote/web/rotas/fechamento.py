"""Fechamento mensal: o que falta em cada empresa, pacote do mês e encerramento da competência."""

from __future__ import annotations

from collections import Counter

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...db import get_db
from ...fiscal.chave import limpar_documento
from ...models import Usuario
from ...services import relatorios as svc
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, ids_permitidos, ip_cliente, obter_empresa, render,
                    verificar_csrf, voltar)

router = APIRouter()

MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro")
SITUACOES = (("pendencias", "Com pendências"), ("pronto", "Prontas para fechar"), ("fechado", "Fechadas"),
             ("sem_movimento", "Sem movimento"))


def _mes(texto: str) -> tuple[int, int]:
    """Mês pedido ou, na falta dele, o mês anterior ao atual."""
    hoje = svc.hoje()
    return svc.ler_mes(texto) or svc.mes_anterior(hoje.year, hoje.month)


def _contexto_mes(ano: int, mes: int) -> dict:
    de, ate = svc.primeiro_dia(ano, mes), svc.ultimo_dia(ano, mes)
    hoje = svc.hoje()
    seguinte = svc.mes_seguinte(ano, mes)
    return {
        "mes": f"{ano:04d}-{mes:02d}", "mes_rotulo": f"{MESES[mes - 1]} de {ano}",
        "periodo": f"de={de.isoformat()}&ate={ate.isoformat()}",
        "mes_antes": "{:04d}-{:02d}".format(*svc.mes_anterior(ano, mes)),
        "mes_depois": "{:04d}-{:02d}".format(*seguinte) if seguinte <= (hoje.year, hoje.month) else "",
    }


@router.get("/fechamento")
def painel(request: Request, mes: str = "", busca: str = "", situacao: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(exigir("leitor"))):
    ano, m = _mes(mes)
    empresas = empresas_visiveis(db, usuario, somente_ativas=True)
    linhas = svc.situacao_do_mes(db, usuario.tenant_id, ids_permitidos(usuario), empresas, ano, m)
    contagem = Counter(l["situacao"] for l in linhas)
    if situacao not in dict(SITUACOES):
        situacao = ""
    if situacao:
        linhas = [l for l in linhas if l["situacao"] == situacao]
    busca = busca.strip()[:100]
    if busca:
        termo, limpo = busca.lower(), limpar_documento(busca)
        linhas = [l for l in linhas if termo in l["empresa"].razao_social.lower()
                  or termo in (l["empresa"].fantasia or "").lower() or (limpo and limpo in l["empresa"].documento)]
    return render(request, "fechamento/lista.html", db, linhas=linhas, contagem=contagem, busca=busca,
                  situacao=situacao, situacoes=SITUACOES, tem_empresas=bool(empresas), **_contexto_mes(ano, m))


@router.get("/fechamento/pacote")
def pacote(request: Request, empresa_id: int = 0, mes: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(exigir("leitor"))):
    emp = obter_empresa(db, usuario, empresa_id)
    ano, m = _mes(mes)
    arq, n, linha = svc.pacote_do_mes(db, emp, ano, m)
    if linha["total"] == 0:
        arq.close()
        return voltar(f"/fechamento?mes={ano:04d}-{m:02d}", f"{emp.nome} não tem notas em {MESES[m - 1]} de {ano}.",
                      "info")
    auditar(db, "fechamento.pacote", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"competencia": svc.competencia(ano, m), "xml": n, "notas": linha["total"]})
    db.commit()
    nome = f"fechamento-{emp.documento}-{ano:04d}-{m:02d}.zip"
    return StreamingResponse(iter(lambda: arq.read(1024 * 256), b""), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{nome}"'})


@router.get("/fechamento/empresa/{empresa_id}")
def empresa(request: Request, empresa_id: int, mes: str = "", db: Session = Depends(get_db),
            usuario: Usuario = Depends(exigir("leitor"))):
    emp = obter_empresa(db, usuario, empresa_id)
    ano, m = _mes(mes)
    return render(request, "fechamento/empresa.html", db, l=svc.situacao_da_empresa(db, emp, ano, m),
                  rotulos=svc.ROTULO_SITUACAO, **_contexto_mes(ano, m))


def _destino(origem: str, empresa_id: int, mes: str) -> str:
    return f"/fechamento/empresa/{empresa_id}?mes={mes}" if origem == "empresa" else f"/fechamento?mes={mes}"


@router.post("/fechamento/fechar", dependencies=[Depends(verificar_csrf)])
def fechar(request: Request, empresa_id: int = Form(...), mes: str = Form(""), observacao: str = Form(""),
           origem: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    periodo = svc.ler_mes(mes)
    if periodo is None:
        return voltar("/fechamento", "Escolha o mês que será fechado.", "erro")
    ano, m = periodo
    destino = _destino(origem, emp.id, f"{ano:04d}-{m:02d}")
    hoje = svc.hoje()
    if periodo > (hoje.year, hoje.month):
        return voltar(destino, "Este mês ainda não começou.", "erro")
    fe = svc.fechar(db, emp, ano, m, usuario, observacao)
    auditar(db, "fechamento.fechar", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"competencia": fe.competencia, "pendencias": fe.resumo["pendencias"]})
    try:
        db.commit()
    except IntegrityError:  # outra pessoa fechou o mesmo mês no mesmo instante
        db.rollback()
        return voltar(destino, "Este mês já foi fechado.", "info")
    return voltar(destino, f"{emp.nome}: {MESES[m - 1]} de {ano} fechado.")


@router.post("/fechamento/reabrir", dependencies=[Depends(verificar_csrf)])
def reabrir(request: Request, empresa_id: int = Form(...), mes: str = Form(""), origem: str = Form(""),
            db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    emp = obter_empresa(db, usuario, empresa_id)
    periodo = svc.ler_mes(mes)
    if periodo is None:
        return voltar("/fechamento", "Escolha o mês que será reaberto.", "erro")
    ano, m = periodo
    destino = _destino(origem, emp.id, f"{ano:04d}-{m:02d}")
    if not svc.reabrir(db, emp, ano, m):
        return voltar(destino, "Este mês não está fechado.", "info")
    auditar(db, "fechamento.reabrir", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"competencia": svc.competencia(ano, m)})
    db.commit()
    return voltar(destino, f"{emp.nome}: {MESES[m - 1]} de {ano} reaberto.")
