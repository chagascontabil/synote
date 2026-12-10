"""Administração do Synote: cadastro e controle dos escritórios (clientes do sistema).

Só o administrador da instalação entra aqui. Ele enxerga números agregados de cada
escritório — nunca as notas, os certificados ou os relatórios de outro escritório.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ... import __version__
from ...config import get_settings
from ...db import agora, get_db
from ...fiscal.chave import limpar_documento, validar_documento
from ...models import (ConsultaLog, ControleNSU, Documento, DocumentoXML, Empresa, Exportacao, Tenant, Usuario)
from ...services import usuarios as svc
from ...services.registro import auditar
from ..deps import exigir_superadmin, ip_cliente, render, verificar_csrf, voltar

router = APIRouter()


def _inteiro(texto: str, maximo: int = 1_000_000) -> int:
    texto = (texto or "").strip()
    return min(int(texto), maximo) if texto.isdigit() else 0


def _por_escritorio(db: Session, coluna, *cond) -> dict[int, int]:
    return dict(db.execute(select(coluna, func.count()).where(*cond).group_by(coluna)).all())


def _linhas(db: Session) -> list[dict]:
    empresas = _por_escritorio(db, Empresa.tenant_id)
    pessoas = _por_escritorio(db, Usuario.tenant_id)
    notas = _por_escritorio(db, Documento.tenant_id)
    acessos = dict(db.execute(select(Usuario.tenant_id, func.max(Usuario.ultimo_login_em))
                              .group_by(Usuario.tenant_id)).all())
    donos = {u.tenant_id: u for u in db.scalars(select(Usuario).where(Usuario.papel == "dono"))}
    return [{"t": t, "dono": donos.get(t.id), "empresas": empresas.get(t.id, 0), "usuarios": pessoas.get(t.id, 0),
             "notas": notas.get(t.id, 0), "acesso": acessos.get(t.id)}
            for t in db.scalars(select(Tenant).order_by(Tenant.ativo.desc(), Tenant.nome))]


def _sistema(db: Session) -> dict:
    s = get_settings()
    dia = agora() - timedelta(hours=24)
    return {
        "versao": __version__,
        "ambiente": "Demonstração (SEFAZ simulada)" if s.sefaz_simulado else
                    ("Produção" if s.sefaz_ambiente == 1 else "Homologação"),
        "banco": "PostgreSQL" if s.db_url.startswith("postgresql") else "SQLite",
        "email": svc.email_configurado(),
        "consultas_24h": db.scalar(select(func.count(ConsultaLog.id)).where(ConsultaLog.iniciado_em >= dia)) or 0,
        "erros_24h": db.scalar(select(func.count(ConsultaLog.id)).where(ConsultaLog.iniciado_em >= dia,
                                                                         ConsultaLog.ok.is_(False))) or 0,
        "atrasadas": db.scalar(select(func.count(ControleNSU.id)).where(
            ControleNSU.proxima_consulta_em < agora() - timedelta(minutes=45))) or 0,
        "ultima_consulta": db.scalar(select(func.max(ControleNSU.ultima_consulta_em))),
        "downloads_fila": db.scalar(select(func.count(Exportacao.id)).where(
            Exportacao.status.in_(("pendente", "gerando")))) or 0,
        "armazenado": db.scalar(select(func.sum(DocumentoXML.tamanho))) or 0,
    }


def _tamanho(octetos: int) -> str:
    valor = float(octetos or 0)
    for unidade in ("B", "KB", "MB", "GB", "TB"):
        if valor < 1024 or unidade == "TB":
            return f"{valor:.0f} {unidade}" if unidade == "B" else f"{valor:.1f} {unidade}".replace(".", ",")
        valor /= 1024
    return ""


@router.get("/escritorios")
def antigo(usuario: Usuario = Depends(exigir_superadmin)):
    return RedirectResponse("/admin", status_code=303)


@router.get("/admin")
def painel(request: Request, busca: str = "", db: Session = Depends(get_db),
           usuario: Usuario = Depends(exigir_superadmin)):
    linhas = _linhas(db)
    totais = {"escritorios": sum(1 for l in linhas if l["t"].ativo), "suspensos": sum(1 for l in linhas if not l["t"].ativo),
              "empresas": sum(l["empresas"] for l in linhas), "usuarios": sum(l["usuarios"] for l in linhas),
              "notas": sum(l["notas"] for l in linhas)}
    termo = busca.strip().lower()
    if termo:
        linhas = [l for l in linhas if termo in l["t"].nome.lower() or termo in (l["t"].documento or "")
                  or (l["dono"] and termo in l["dono"].email)]
    sistema = _sistema(db)
    return render(request, "admin/painel.html", db, linhas=linhas, totais=totais, sistema=sistema, busca=busca,
                  armazenado=_tamanho(sistema["armazenado"]), link=None)


@router.get("/admin/escritorios/novo")
def novo_form(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir_superadmin)):
    return render(request, "admin/novo.html", db, dados={})


@router.post("/admin/escritorios", dependencies=[Depends(verificar_csrf)])
def criar(request: Request, nome: str = Form(""), documento: str = Form(""), dono_nome: str = Form(""),
          dono_email: str = Form(""), plano: str = Form("padrao"), max_empresas: str = Form("0"),
          max_usuarios: str = Form("0"), db: Session = Depends(get_db),
          usuario: Usuario = Depends(exigir_superadmin)):
    dados = {"nome": nome, "documento": documento, "dono_nome": dono_nome, "dono_email": dono_email,
             "plano": plano, "max_empresas": max_empresas, "max_usuarios": max_usuarios}
    doc = limpar_documento(documento)
    if doc and not validar_documento(doc):
        return render(request, "admin/novo.html", db, status_code=400, dados=dados, erro="CNPJ ou CPF inválido.")
    try:
        t, dono = svc.criar_escritorio(db, nome, dono_nome, dono_email, documento=doc or None)
    except svc.ErroUsuario as e:
        db.rollback()
        return render(request, "admin/novo.html", db, status_code=400, dados=dados, erro=str(e))
    t.plano = " ".join(plano.split())[:30] or "padrao"
    t.max_empresas, t.max_usuarios = _inteiro(max_empresas), _inteiro(max_usuarios)
    t.email_avisos = dono.email
    link = svc.gerar_link_senha(db, dono)
    auditar(db, "escritorio.criado", usuario=usuario, ip=ip_cliente(request), alvo=f"escritorio:{t.id}",
            detalhes={"nome": t.nome})
    db.commit()
    if svc.enviar_link_senha(dono, link, convite=True):
        return voltar(f"/admin/escritorios/{t.id}", f"Escritório criado. Convite enviado para {dono.email}.")
    return _detalhe(request, db, t, link=link)


def _obter(db: Session, tenant_id: int) -> Tenant:
    t = db.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "Escritório não encontrado.")
    return t


def _detalhe(request: Request, db: Session, t: Tenant, link: str | None = None, status_code: int = 200, **extra):
    pessoas = list(db.scalars(select(Usuario).where(Usuario.tenant_id == t.id)
                              .order_by(Usuario.papel != "dono", Usuario.nome)))
    dia = agora() - timedelta(hours=24)
    uso = {
        "empresas": db.scalar(select(func.count(Empresa.id)).where(Empresa.tenant_id == t.id)) or 0,
        "ativas": db.scalar(select(func.count(Empresa.id)).where(Empresa.tenant_id == t.id,
                                                                  Empresa.ativo.is_(True))) or 0,
        "notas": db.scalar(select(func.count(Documento.id)).where(Documento.tenant_id == t.id)) or 0,
        "armazenado": _tamanho(db.scalar(
            select(func.sum(DocumentoXML.tamanho)).join(Documento, Documento.id == DocumentoXML.documento_id)
            .where(Documento.tenant_id == t.id)) or 0),
        "ultima_consulta": db.scalar(select(func.max(ControleNSU.ultima_consulta_em))
                                     .where(ControleNSU.tenant_id == t.id)),
        "erros_24h": db.scalar(select(func.count(ConsultaLog.id)).where(
            ConsultaLog.tenant_id == t.id, ConsultaLog.iniciado_em >= dia, ConsultaLog.ok.is_(False))) or 0,
    }
    dono = next((p for p in pessoas if p.papel == "dono"), None)
    return render(request, "admin/escritorio.html", db, status_code=status_code, t=t, pessoas=pessoas, uso=uso,
                  dono=dono, link=link, **extra)


@router.get("/admin/escritorios/{tenant_id}")
def detalhe(request: Request, tenant_id: int, db: Session = Depends(get_db),
            usuario: Usuario = Depends(exigir_superadmin)):
    return _detalhe(request, db, _obter(db, tenant_id))


@router.post("/admin/escritorios/{tenant_id}", dependencies=[Depends(verificar_csrf)])
def salvar(request: Request, tenant_id: int, nome: str = Form(""), documento: str = Form(""),
           plano: str = Form(""), max_empresas: str = Form("0"), max_usuarios: str = Form("0"),
           email_avisos: str = Form(""), telefone: str = Form(""), observacoes: str = Form(""),
           db: Session = Depends(get_db), usuario: Usuario = Depends(exigir_superadmin)):
    t = _obter(db, tenant_id)
    nome = " ".join(nome.split())
    doc = limpar_documento(documento)
    if len(nome) < 2:
        return voltar(f"/admin/escritorios/{t.id}", "Informe o nome do escritório.", "erro")
    if doc and not validar_documento(doc):
        return voltar(f"/admin/escritorios/{t.id}", "CNPJ ou CPF inválido.", "erro")
    email = svc.normalizar_email(email_avisos)
    if email and ("@" not in email or len(email) > 254):
        return voltar(f"/admin/escritorios/{t.id}", "E-mail de avisos inválido.", "erro")
    t.nome, t.documento = nome[:200], doc or None
    t.plano = " ".join(plano.split())[:30] or "padrao"
    t.max_empresas, t.max_usuarios = _inteiro(max_empresas), _inteiro(max_usuarios)
    t.email_avisos, t.telefone = email or None, telefone.strip()[:30] or None
    t.observacoes = observacoes.strip()[:4000] or None
    auditar(db, "escritorio.editar", usuario=usuario, ip=ip_cliente(request), alvo=f"escritorio:{t.id}",
            detalhes={"plano": t.plano, "max_empresas": t.max_empresas, "max_usuarios": t.max_usuarios})
    db.commit()
    return voltar(f"/admin/escritorios/{t.id}", "Alterações salvas.")


@router.post("/admin/escritorios/{tenant_id}/situacao", dependencies=[Depends(verificar_csrf)])
def situacao(request: Request, tenant_id: int, ativo: str = Form(""), db: Session = Depends(get_db),
             usuario: Usuario = Depends(exigir_superadmin)):
    t = _obter(db, tenant_id)
    if t.id == usuario.tenant_id and not ativo:
        return voltar(f"/admin/escritorios/{t.id}", "Você não pode suspender o próprio escritório.", "erro")
    t.ativo = bool(ativo)
    if not t.ativo:  # encerra os acessos abertos na hora
        for pessoa in db.scalars(select(Usuario.id).where(Usuario.tenant_id == t.id)):
            svc.encerrar_sessoes(db, pessoa)
    auditar(db, "escritorio.reativar" if t.ativo else "escritorio.suspender", usuario=usuario,
            ip=ip_cliente(request), alvo=f"escritorio:{t.id}")
    db.commit()
    return voltar(f"/admin/escritorios/{t.id}",
                  "Escritório reativado. A captura volta a rodar." if t.ativo
                  else "Escritório suspenso. Ninguém entra e a captura fica parada; os dados continuam guardados.")


@router.post("/admin/escritorios/{tenant_id}/link", dependencies=[Depends(verificar_csrf)])
def link_senha(request: Request, tenant_id: int, db: Session = Depends(get_db),
               usuario: Usuario = Depends(exigir_superadmin)):
    t = _obter(db, tenant_id)
    dono = db.scalar(select(Usuario).where(Usuario.tenant_id == t.id, Usuario.papel == "dono"))
    if dono is None:
        return voltar(f"/admin/escritorios/{t.id}", "Este escritório está sem e-mail principal.", "erro")
    link = svc.gerar_link_senha(db, dono)
    auditar(db, "usuario.link_senha", usuario=usuario, ip=ip_cliente(request), alvo=dono.email)
    db.commit()
    if svc.enviar_link_senha(dono, link):
        return voltar(f"/admin/escritorios/{t.id}", f"Link de nova senha enviado para {dono.email}.")
    return _detalhe(request, db, t, link=link)
