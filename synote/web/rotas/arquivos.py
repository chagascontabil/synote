"""Arquivos: central de downloads e histórico de importações."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import get_db
from ...models import Exportacao, Importacao, Usuario
from ...services import consultas, exportacoes
from ...services.registro import auditar
from ..deps import (MANIFESTACAO_ROTULO, TIPOS_ROTULO, _inteiro, empresas_visiveis, exigir, ids_permitidos,
                    ip_cliente, pode, render, usuario_logado, verificar_csrf, voltar)

router = APIRouter()
POR_PAGINA = 50

ROTULO_TIPO = {"zip_xml": "XML em ZIP", "zip_pdf": "PDF em ZIP", "excel": "Relatório em Excel",
               "excel_itens": "Relatório de itens em Excel"}
# situação -> (rótulo, classes do selo)
SITUACAO = {"pendente": ("Na fila", ""), "gerando": ("Gerando", "info ponto-vivo"), "pronto": ("Pronto", "ok"),
            "expirado": ("Expirado", ""), "erro": ("Erro", "erro"), "baixado": ("Baixado na hora", "marca-s")}
NOME_ARQUIVO = {"zip_xml": "synote-xml-{n}.zip", "zip_pdf": "synote-pdf-{n}.zip", "excel": "synote-notas.xlsx",
                "excel_itens": "synote-itens.xlsx"}
ORIGEM = {"upload": "Tela", "api": "API", "agente": "Programa de envio"}
_SITUACAO_DOC = {"autorizada": "Autorizadas", "cancelada": "Canceladas", "denegada": "Denegadas"}


def _ve_todos(usuario: Usuario) -> bool:
    """Gerentes e administradores sem restrição de empresas veem os downloads de toda a equipe."""
    return pode(usuario, "gerente") and ids_permitidos(usuario) is None


def _obter(db: Session, usuario: Usuario, exp_id: int) -> Exportacao:
    exp = db.get(Exportacao, exp_id)
    if exp is None or exp.tenant_id != usuario.tenant_id \
            or (exp.usuario_id != usuario.id and not _ve_todos(usuario)):
        raise HTTPException(404, "Download não encontrado.")
    return exp


def _tamanho(n: int | None) -> str:
    if n is None:
        return "—"
    valor = float(n)
    for unidade in ("B", "KB", "MB"):
        if valor < 1024:
            return f"{valor:.0f} {unidade}" if unidade == "B" else f"{valor:.1f} {unidade}".replace(".", ",")
        valor /= 1024
    return f"{valor:.1f} GB".replace(".", ",")


def _notas(n: int) -> str:
    return f"{_inteiro(n)} nota" + ("" if n == 1 else "s")


def _resumo(exp: Exportacao, empresas: dict[int, str]) -> str:
    """Resumo legível da seleção pedida: empresa, período, filtros e quantidade."""
    pedido = exp.filtros if isinstance(exp.filtros, dict) else {}
    partes: list[str] = []
    if "ids" in pedido:
        partes.append("Notas marcadas na lista")
    else:
        f = consultas.de_parametros({str(k): str(v) for k, v in (pedido.get("consulta") or {}).items()})
        partes.append(empresas.get(f.empresa_id, "Uma empresa") if f.empresa_id else "Todas as empresas")
        if f.de and f.ate:
            partes.append(f"{f.de:%d/%m/%Y} a {f.ate:%d/%m/%Y}")
        elif f.de:
            partes.append(f"desde {f.de:%d/%m/%Y}")
        elif f.ate:
            partes.append(f"até {f.ate:%d/%m/%Y}")
        if f.operacao:
            partes.append("Entradas" if f.operacao == "entrada" else "Saídas")
        if f.tipo:
            partes.append(TIPOS_ROTULO.get(f.tipo, f.tipo))
        if f.situacao:
            partes.append(_SITUACAO_DOC.get(f.situacao, f.situacao))
        if f.xml:
            partes.append("Com XML" if f.xml == "completo" else "Sem XML")
        if f.manifestacao:
            partes.append("A manifestar" if f.manifestacao == "pendente"
                          else MANIFESTACAO_ROTULO.get(f.manifestacao, f.manifestacao))
        if f.conferida:
            partes.append("Conferidas" if f.conferida == "sim" else "A conferir")
        if f.busca:
            partes.append(f"busca “{f.busca}”")
    if exp.total:
        partes.append(_notas(exp.total))
    return " · ".join(partes)


def _rotulo(exp: Exportacao) -> str:
    pedido = exp.filtros if isinstance(exp.filtros, dict) else {}
    rotulo = ROTULO_TIPO.get(exp.tipo, exp.tipo)
    if exp.tipo == "zip_xml":
        if pedido.get("por_numero"):
            rotulo += ", nomeado pelo número"
        if pedido.get("eventos") is False:
            rotulo += ", sem eventos"
    return rotulo


@router.get("/downloads")
def downloads(request: Request, pagina: int = 1, db: Session = Depends(get_db),
              usuario: Usuario = Depends(usuario_logado)):
    todos = _ve_todos(usuario)
    q = select(Exportacao).where(Exportacao.tenant_id == usuario.tenant_id)
    if not todos:
        q = q.where(Exportacao.usuario_id == usuario.id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina = min(max(1, pagina), paginas)
    pedidos = list(db.scalars(q.order_by(Exportacao.id.desc()).offset((pagina - 1) * POR_PAGINA)
                              .limit(POR_PAGINA)))
    empresas = {e.id: e.nome for e in empresas_visiveis(db, usuario)}
    nomes: dict[int, str] = {}
    if todos and pedidos:
        nomes = dict(db.execute(select(Usuario.id, Usuario.nome).where(
            Usuario.tenant_id == usuario.tenant_id,
            Usuario.id.in_({p.usuario_id for p in pedidos if p.usuario_id} or {-1}))).all())
    linhas = []
    for p in pedidos:
        sit = exportacoes.situacao(p)
        rotulo, selo = SITUACAO.get(sit, (sit, ""))
        linhas.append({
            "id": p.id, "rotulo": _rotulo(p), "resumo": _resumo(p, empresas), "situacao": sit,
            "situacao_rotulo": rotulo, "selo": selo, "tamanho": _tamanho(p.tamanho), "criado_em": p.criado_em,
            "expira_em": p.expira_em if sit == "pronto" else None,
            "observacao": p.erro if sit in ("erro", "pronto") else None,
            "quem": nomes.get(p.usuario_id, "—") if p.usuario_id != usuario.id else "Você",
        })
    em_andamento = any(l["situacao"] in ("pendente", "gerando") for l in linhas)
    resposta = render(request, "arquivos/downloads.html", db, linhas=linhas, total=total, pagina=pagina,
                      paginas=paginas, por_pagina=POR_PAGINA, mostra_quem=todos, em_andamento=em_andamento)
    if em_andamento:
        resposta.headers["Refresh"] = "10"  # a página se atualiza sozinha enquanto há arquivo em preparo
    return resposta


@router.get("/downloads/{exp_id}/arquivo")
def baixar(request: Request, exp_id: int, db: Session = Depends(get_db),
           usuario: Usuario = Depends(usuario_logado)):
    exp = _obter(db, usuario, exp_id)
    proprias = ids_permitidos(usuario)
    if proprias is not None:
        # o arquivo foi gerado com as empresas liberadas no dia do pedido: se o acesso encolheu, não sai mais
        escopo = (exp.filtros or {}).get("escopo") if isinstance(exp.filtros, dict) else None
        if not isinstance(escopo, list) or not set(escopo) <= set(proprias):
            raise HTTPException(404, "Download não encontrado.")
    caminho = exportacoes.caminho_do_arquivo(exp) if exportacoes.situacao(exp) == "pronto" else None
    if caminho is None or not caminho.is_file():
        raise HTTPException(404, "Este arquivo não está mais disponível. Peça o download de novo.")
    auditar(db, "downloads.baixar", usuario=usuario, ip=ip_cliente(request), alvo=str(exp.id),
            detalhes={"tipo": exp.tipo, "quantidade": exp.total})
    db.commit()
    extensao = exportacoes.EXTENSAO.get(exp.tipo, "zip")
    nome = NOME_ARQUIVO.get(exp.tipo, "synote.zip").format(n=exp.total or 0)
    return FileResponse(caminho, media_type=exportacoes.TIPO_MIME[extensao], filename=nome)


@router.post("/downloads/{exp_id}/excluir", dependencies=[Depends(verificar_csrf)])
def excluir(request: Request, exp_id: int, db: Session = Depends(get_db),
            usuario: Usuario = Depends(usuario_logado)):
    exp = _obter(db, usuario, exp_id)
    exportacoes.remover_arquivo(exp)
    auditar(db, "downloads.excluir", usuario=usuario, ip=ip_cliente(request), alvo=str(exp.id),
            detalhes={"tipo": exp.tipo})
    db.delete(exp)
    db.commit()
    return voltar("/downloads", "Download removido.")


@router.get("/importacoes")
def importacoes(request: Request, pagina: int = 1, db: Session = Depends(get_db),
                usuario: Usuario = Depends(exigir("leitor"))):
    q = select(Importacao).where(Importacao.tenant_id == usuario.tenant_id)
    if ids_permitidos(usuario) is not None:
        q = q.where(Importacao.usuario_id == usuario.id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina = min(max(1, pagina), paginas)
    linhas = list(db.scalars(q.order_by(Importacao.criado_em.desc(), Importacao.id.desc())
                             .offset((pagina - 1) * POR_PAGINA).limit(POR_PAGINA)))
    return render(request, "arquivos/importacoes.html", db, linhas=linhas, total=total, pagina=pagina,
                  paginas=paginas, por_pagina=POR_PAGINA, origens=ORIGEM)
