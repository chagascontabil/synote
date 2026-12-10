"""Links de compartilhamento: o cliente baixa as notas de uma empresa sem ter usuário.

O endereço carrega um token aleatório de 32 bytes; no banco fica só o hash. O que o link
entrega vem apenas do registro (empresa, período, operação) — nada da URL muda o conteúdo.
"""

from __future__ import annotations

import calendar
import re
import zipfile
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...db import agora, aware, get_db
from ...models import Compartilhamento, Documento, Tenant, Usuario
from ...security.crypto import hash_token, novo_token
from ...services import consultas, exportacao
from ...services.registro import auditar
from ..deps import (LimiteTaxa, empresas_visiveis, exigir, ids_permitidos, ip_cliente, obter_empresa, render,
                    verificar_csrf, voltar)

router = APIRouter()
VALIDADES = (7, 15, 30, 60)  # dias
TETO_DOCUMENTOS = 20000
MAX_LISTA = 300
OPERACOES = {"": "Entradas e saídas", "entrada": "Entradas", "saida": "Saídas"}
_RE_MES = re.compile(r"^(20\d{2})-(0[1-9]|1[0-2])$")

# Acessos sem login, por IP (página e download somados)
limite_link = LimiteTaxa(30, 600)


# ---------------- apoio ----------------

def _dia(texto) -> date | None:
    try:
        return date.fromisoformat(str(texto)) if texto else None
    except ValueError:
        return None


def _filtros(comp: Compartilhamento) -> consultas.Filtros:
    """Filtro gravado no link. Só documentos com XML completo da empresa do link."""
    dados = comp.filtros if isinstance(comp.filtros, dict) else {}
    operacao = dados.get("operacao")
    return consultas.Filtros(empresa_id=comp.empresa_id, xml="completo", de=_dia(dados.get("de")),
                             ate=_dia(dados.get("ate")), operacao=operacao if operacao in ("entrada", "saida") else "")


def _documentos(comp: Compartilhamento):
    q = consultas.aplicar(_filtros(comp), comp.tenant_id, [comp.empresa_id])
    return q.order_by(Documento.emitido_em.asc().nulls_last(), Documento.id).limit(TETO_DOCUMENTOS)


def _periodo(f: consultas.Filtros) -> str:
    if f.de and f.ate:
        ultimo = calendar.monthrange(f.de.year, f.de.month)[1]
        if f.de.day == 1 and f.ate == f.de.replace(day=ultimo):
            return f"{f.de:%m/%Y}"
        return f"{f.de:%d/%m/%Y} a {f.ate:%d/%m/%Y}"
    if f.de:
        return f"A partir de {f.de:%d/%m/%Y}"
    if f.ate:
        return f"Até {f.ate:%d/%m/%Y}"
    return "Todo o período"


def _situacao(comp: Compartilhamento) -> str:
    if comp.revogado:
        return "revogado"
    return "expirado" if aware(comp.expira_em) <= agora() else "ativo"


def _tela(request: Request, db: Session, usuario: Usuario, novo_link: str | None = None):
    q = select(Compartilhamento).where(Compartilhamento.tenant_id == usuario.tenant_id)
    ids = ids_permitidos(usuario)
    if ids is not None:
        q = q.where(Compartilhamento.empresa_id.in_(ids or [-1]))
    linhas = []
    for comp in db.scalars(q.order_by(Compartilhamento.criado_em.desc(), Compartilhamento.id.desc()).limit(MAX_LISTA)):
        f = _filtros(comp)
        linhas.append({"c": comp, "periodo": _periodo(f), "operacao": OPERACOES[f.operacao],
                       "situacao": _situacao(comp)})
    return render(request, "links/lista.html", db, linhas=linhas, novo_link=novo_link, validades=VALIDADES,
                  empresas=empresas_visiveis(db, usuario, somente_ativas=True),
                  mes_padrao=(date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m"))


# ---------------- área do escritório ----------------

@router.get("/links")
def listar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    return _tela(request, db, usuario)


@router.post("/links", dependencies=[Depends(verificar_csrf)])
def criar(request: Request, empresa_id: str = Form(""), mes: str = Form(""), de: str = Form(""),
          ate: str = Form(""), operacao: str = Form(""), validade: str = Form(""), descricao: str = Form(""),
          db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("gerente"))):
    if not empresa_id.isdigit():
        return voltar("/links", "Escolha a empresa.", "erro")
    emp = obter_empresa(db, usuario, int(empresa_id))
    if not emp.ativo:
        return voltar("/links", "Esta empresa está inativa.", "erro")
    achado = _RE_MES.match(mes.strip())
    if achado:
        ano, numero = int(achado.group(1)), int(achado.group(2))
        inicio, fim = date(ano, numero, 1), date(ano, numero, calendar.monthrange(ano, numero)[1])
    else:
        inicio, fim = _dia(de.strip()), _dia(ate.strip())
    if inicio is None or fim is None:
        return voltar("/links", "Informe o mês ou o período (de e até).", "erro")
    if inicio > fim:
        return voltar("/links", "A data inicial é depois da data final.", "erro")
    if operacao not in ("", "entrada", "saida"):
        return voltar("/links", "Escolha entradas, saídas ou todas.", "erro")
    if not validade.isdigit() or int(validade) not in VALIDADES:
        return voltar("/links", "Escolha a validade do link.", "erro")

    token = novo_token(32)
    comp = Compartilhamento(
        tenant_id=usuario.tenant_id, empresa_id=emp.id, usuario_id=usuario.id, token_hash=hash_token(token),
        descricao=" ".join(descricao.split())[:150] or None,
        filtros={"de": inicio.isoformat(), "ate": fim.isoformat(), "operacao": operacao},
        expira_em=agora() + timedelta(days=int(validade)))
    db.add(comp)
    db.flush()
    auditar(db, "link.criar", usuario=usuario, ip=ip_cliente(request), alvo=f"link:{comp.id}",
            detalhes={"empresa_id": emp.id, "validade_dias": int(validade), **comp.filtros})
    db.commit()
    # O endereço completo aparece só nesta resposta: depois disso não há como recuperá-lo.
    return _tela(request, db, usuario, novo_link=f"{get_settings().base_url.rstrip('/')}/c/{token}")


@router.post("/links/{link_id}/revogar", dependencies=[Depends(verificar_csrf)])
def revogar(request: Request, link_id: int, db: Session = Depends(get_db),
            usuario: Usuario = Depends(exigir("gerente"))):
    comp = db.get(Compartilhamento, link_id)
    ids = ids_permitidos(usuario)
    if comp is None or comp.tenant_id != usuario.tenant_id or (ids is not None and comp.empresa_id not in ids):
        raise HTTPException(404, "Link não encontrado.")
    if not comp.revogado:
        comp.revogado = True
        auditar(db, "link.revogar", usuario=usuario, ip=ip_cliente(request), alvo=f"link:{comp.id}",
                detalhes={"empresa_id": comp.empresa_id})
        db.commit()
    return voltar("/links", "Link revogado.")


# ---------------- acesso público (sem login) ----------------

def _abrir(db: Session, request: Request, token: str) -> tuple[Compartilhamento, Tenant]:
    """Link válido ou o mesmo 404 genérico para inexistente, expirado, revogado e inativo."""
    if not limite_link.permitir(ip_cliente(request)):
        raise HTTPException(429, "Muitas tentativas. Aguarde alguns minutos e tente de novo.")
    comp = None
    if 40 <= len(token) <= 64:
        comp = db.scalar(select(Compartilhamento).where(Compartilhamento.token_hash == hash_token(token)))
    if comp is None or comp.revogado or aware(comp.expira_em) <= agora():
        raise HTTPException(404)
    escritorio = db.get(Tenant, comp.tenant_id)
    emp = comp.empresa
    if escritorio is None or not escritorio.ativo or emp is None or not emp.ativo \
            or emp.tenant_id != comp.tenant_id:
        raise HTTPException(404)
    return comp, escritorio


@router.get("/c/{token}")
def pagina_publica(request: Request, token: str, db: Session = Depends(get_db)):
    comp, escritorio = _abrir(db, request, token)
    f = _filtros(comp)
    quantidade = db.scalar(select(func.count()).select_from(_documentos(comp).subquery())) or 0
    resposta = render(request, "links/publico.html", escritorio=escritorio.nome, empresa=comp.empresa,
                      periodo=_periodo(f), operacao=OPERACOES[f.operacao], quantidade=quantidade,
                      expira_em=comp.expira_em, token=token)
    resposta.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resposta


@router.get("/c/{token}/zip")
def baixar_publico(request: Request, token: str, db: Session = Depends(get_db)):
    comp, _escritorio = _abrir(db, request, token)
    q = _documentos(comp)
    arq, n = exportacao.zip_xml(db, db.scalars(q.execution_options(yield_per=500)))
    if n == 0:
        arq.close()
        return voltar(f"/c/{token}")  # a própria página avisa que não há notas
    planilha = exportacao.excel_documentos(db, db.scalars(q.execution_options(yield_per=500)))
    with zipfile.ZipFile(arq, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr("notas.xlsx", planilha)
    arq.seek(0)
    comp.acessos = Compartilhamento.acessos + 1  # soma no banco: dois downloads juntos não se perdem
    comp.ultimo_acesso_em = agora()
    auditar(db, "link.acesso", tenant_id=comp.tenant_id, ip=ip_cliente(request), alvo=f"link:{comp.id}",
            detalhes={"empresa_id": comp.empresa_id, "quantidade": n})
    nome = f"notas-{comp.empresa.documento}.zip"
    db.commit()
    return StreamingResponse(iter(lambda: arq.read(1024 * 256), b""), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{nome}"',
                                      "X-Robots-Tag": "noindex, nofollow"})
