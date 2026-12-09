"""Compara SPED e integrações (Domínio, chaves de API, agente local)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...db import get_db
from ...models import ApiKey, ComparacaoSped, DominioEmpresa, Empresa, IntegracaoDominio, Usuario
from ...security.crypto import hash_token, novo_token
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, ids_permitidos, ip_cliente, obter_empresa, render,
                    usuario_logado, verificar_csrf, voltar)

router = APIRouter()
RAIZ = Path(__file__).resolve().parents[3]
TAMANHO_MAX_SPED = 300 * 1024 * 1024


# ---------------- Compara SPED ----------------

def _obter_comparacao(db: Session, usuario: Usuario, comp_id: int) -> ComparacaoSped:
    c = db.get(ComparacaoSped, comp_id)
    ids = ids_permitidos(usuario)
    if c is None or c.tenant_id != usuario.tenant_id or (ids is not None and c.empresa_id not in ids):
        raise HTTPException(404, "Comparação não encontrada.")
    return c


@router.get("/sped")
def sped(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    q = select(ComparacaoSped).where(ComparacaoSped.tenant_id == usuario.tenant_id)
    ids = ids_permitidos(usuario)
    if ids is not None:
        q = q.where(ComparacaoSped.empresa_id.in_(ids or [-1]))
    historico = list(db.scalars(q.order_by(ComparacaoSped.id.desc()).limit(30)))
    return render(request, "sped/lista.html", db, historico=historico,
                  empresas=empresas_visiveis(db, usuario, somente_ativas=True),
                  programa_disponivel=_programa_sped() is not None)


def _programa_sped() -> Path | None:
    """Instalador (ou executável) do Compara SPED para Windows, quando já foi gerado."""
    pasta = RAIZ / "dist"
    if not pasta.is_dir():
        return None
    achados = sorted(pasta.glob("SynoteComparaSPED*.exe"),
                     key=lambda p: ("instal" not in p.name.lower() and "setup" not in p.name.lower(), p.name))
    return achados[0] if achados else None


@router.get("/sped/programa")
def sped_programa(usuario: Usuario = Depends(usuario_logado)):
    arq = _programa_sped()
    if arq is None:
        raise HTTPException(404, "O programa ainda não está disponível nesta instalação.")
    return FileResponse(arq, filename=arq.name, media_type="application/octet-stream")


@router.post("/sped", dependencies=[Depends(verificar_csrf)])
def sped_comparar(request: Request, empresa_id: int = Form(...), arquivo: UploadFile = File(...),
                        db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    from ...services import sped as svc

    emp = obter_empresa(db, usuario, empresa_id)
    conteudo = arquivo.file.read(TAMANHO_MAX_SPED + 1)
    if not conteudo:
        return voltar("/sped", "Escolha o arquivo do SPED (.txt).", "erro")
    if len(conteudo) > TAMANHO_MAX_SPED:
        return voltar("/sped", "Arquivo acima de 300 MB.", "erro")
    nome = (arquivo.filename or "sped.txt").replace("\\", "/").split("/")[-1][:250]
    try:
        comp = svc.comparar(db, emp, nome, conteudo, usuario)
    except svc.SpedInvalido as e:
        db.rollback()
        return voltar("/sped", str(e), "erro")
    auditar(db, "sped.comparar", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}",
            detalhes={"arquivo": nome})
    db.commit()
    return voltar(f"/sped/{comp.id}")


@router.get("/sped/{comp_id}")
def sped_resultado(request: Request, comp_id: int, categoria: str = "", db: Session = Depends(get_db),
                   usuario: Usuario = Depends(usuario_logado)):
    from ...services import sped as svc

    comp = _obter_comparacao(db, usuario, comp_id)
    divergencias = svc.carregar_divergencias(comp)
    contagem: dict[str, int] = {}
    for d in divergencias:
        contagem[d.get("categoria", "")] = contagem.get(d.get("categoria", ""), 0) + 1
    if categoria:
        divergencias = [d for d in divergencias if d.get("categoria") == categoria]
    return render(request, "sped/resultado.html", db, comp=comp, divergencias=divergencias[:500],
                  total=len(divergencias), contagem=contagem, nomes=svc.NOMES_CATEGORIA, categoria=categoria)


@router.get("/sped/{comp_id}/excel")
def sped_excel(comp_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    from ...services import sped as svc

    comp = _obter_comparacao(db, usuario, comp_id)
    return Response(svc.gerar_excel(db, comp), headers={
        "Content-Disposition": f'attachment; filename="compara-sped-{comp.id}.xlsx"'},
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@router.post("/sped/{comp_id}/excluir", dependencies=[Depends(verificar_csrf)])
def sped_excluir(comp_id: int, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("operador"))):
    comp = _obter_comparacao(db, usuario, comp_id)
    db.delete(comp)
    db.commit()
    return voltar("/sped", "Comparação excluída.")


# ---------------- Integrações ----------------

def _contexto_integracoes(db: Session, usuario: Usuario, **extra) -> dict:
    integ = db.get(IntegracaoDominio, usuario.tenant_id)
    ativadas = {d.empresa_id: d for d in db.scalars(select(DominioEmpresa).where(
        DominioEmpresa.tenant_id == usuario.tenant_id))}
    chaves = list(db.scalars(select(ApiKey).where(ApiKey.tenant_id == usuario.tenant_id,
                                                  ApiKey.ativo.is_(True)).order_by(ApiKey.id.desc())))
    return {"integ": integ, "ativadas": ativadas, "chaves": chaves,
            "nomes_empresas": dict(db.execute(select(Empresa.id, Empresa.razao_social).where(
                Empresa.tenant_id == usuario.tenant_id)).all()),
            "empresas": empresas_visiveis(db, usuario, somente_ativas=True), **extra}


@router.get("/integracoes")
def integracoes(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("admin"))):
    return render(request, "integracoes.html", db, **_contexto_integracoes(db, usuario))


@router.post("/integracoes/dominio", dependencies=[Depends(verificar_csrf)])
def dominio_salvar(request: Request, modo: str = Form("pasta"), client_id: str = Form(""),
                   client_secret: str = Form(""), pasta_destino: str = Form(""),
                   envio_automatico: str = Form(""), db: Session = Depends(get_db),
                   usuario: Usuario = Depends(exigir("admin"))):
    from ...services import dominio

    if modo not in ("api", "pasta"):
        raise HTTPException(400)
    atual = db.get(IntegracaoDominio, usuario.tenant_id)
    if modo == "api" and not (client_id and client_secret) and (atual is None or atual.client_id is None):
        return voltar("/integracoes", "Informe o client_id e o client_secret fornecidos pela Thomson Reuters.", "erro")
    # A pasta é um caminho do servidor: só o administrador da instalação pode defini-la ou trocá-la.
    pasta_nova = pasta_destino.strip() or None
    if pasta_nova != (atual.pasta_destino if atual else None) and pasta_nova and not usuario.superadmin:
        return voltar("/integracoes", "A pasta do servidor é definida pelo administrador do Synote.", "erro")
    try:
        integ = dominio.salvar_credenciais(
            db, usuario.tenant_id, client_id.strip() or None, client_secret.strip() or None, modo=modo,
            pasta_destino=pasta_destino.strip() or None, envio_automatico=bool(envio_automatico))
    except dominio.ErroDominio as e:
        db.rollback()
        return voltar("/integracoes", str(e), "erro")
    integ.ativo = True
    auditar(db, "integracao.dominio", usuario=usuario, ip=ip_cliente(request), detalhes={"modo": modo})
    db.commit()
    return voltar("/integracoes", "Integração com o Domínio salva.")


@router.post("/integracoes/dominio/empresa", dependencies=[Depends(verificar_csrf)])
def dominio_ativar(request: Request, empresa_id: int = Form(...), chave: str = Form(""),
                   db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("admin"))):
    from ...services import dominio

    emp = obter_empresa(db, usuario, empresa_id)
    if len(chave.strip()) < 8:
        return voltar("/integracoes", "Cole a chave de integração gerada no Onvio para esta empresa.", "erro")
    try:
        dominio.ativar_empresa(db, emp, chave.strip())
    except dominio.ErroDominio as e:
        db.rollback()
        return voltar("/integracoes", str(e), "erro")
    auditar(db, "integracao.dominio", usuario=usuario, ip=ip_cliente(request), alvo=f"empresa:{emp.id}")
    db.commit()
    return voltar("/integracoes", f"{emp.nome} conectada ao Domínio.")


@router.post("/integracoes/chaves", dependencies=[Depends(verificar_csrf)])
def chave_criar(request: Request, nome: str = Form(""), tipo: str = Form("envio"), empresa_id: str = Form(""),
                db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("admin"))):
    nome = " ".join(nome.split())[:100] or "Chave de API"
    if ids_permitidos(usuario) is not None:
        raise HTTPException(403, "Sem permissão para criar chaves de API.")
    emp = obter_empresa(db, usuario, int(empresa_id)) if empresa_id.isdigit() else None
    if tipo not in ("envio", "consulta", "completa"):
        tipo = "envio"
    segredo = "syn_" + novo_token(32)
    db.add(ApiKey(tenant_id=usuario.tenant_id, nome=nome, prefixo=segredo[:10], chave_hash=hash_token(segredo),
                  somente_leitura=tipo == "consulta", somente_envio=tipo == "envio",
                  empresa_id=emp.id if emp else None, criado_por=usuario.id))
    auditar(db, "api.chave_criar", usuario=usuario, ip=ip_cliente(request), alvo=nome)
    db.commit()
    return render(request, "integracoes.html", db, **_contexto_integracoes(db, usuario, nova_chave=segredo))


@router.post("/integracoes/chaves/{chave_id}/excluir", dependencies=[Depends(verificar_csrf)])
def chave_excluir(request: Request, chave_id: int, db: Session = Depends(get_db),
                  usuario: Usuario = Depends(exigir("admin"))):
    k = db.get(ApiKey, chave_id)
    if k is None or k.tenant_id != usuario.tenant_id:
        raise HTTPException(404)
    auditar(db, "api.chave_excluir", usuario=usuario, ip=ip_cliente(request), alvo=k.nome)
    db.delete(k)
    db.commit()
    return voltar("/integracoes", "Chave excluída.")


@router.get("/integracoes/agente")
def agente(usuario: Usuario = Depends(exigir("admin"))):
    arq = RAIZ / "agente" / "synote_agente.py"
    if not arq.exists():
        raise HTTPException(404, "Agente indisponível nesta instalação.")
    return FileResponse(arq, filename="synote_agente.py", media_type="text/x-python")
