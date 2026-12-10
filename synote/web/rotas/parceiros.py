"""Fornecedores e clientes: quem aparece nas notas do escritório, com o cadastro público do CNPJ."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from ...db import agora, aware, get_db
from ...fiscal.chave import formatar_documento, limpar_documento
from ...models import CadastroCNPJ, Documento, Empresa, Usuario
from ...services import cnpj as consulta_cnpj
from ...services import exportacao
from ...services.registro import auditar
from ..deps import (LimiteTaxa, empresas_visiveis, exigir, ids_permitidos, ip_cliente, render, verificar_csrf,
                    voltar)

router = APIRouter()
POR_PAGINA = 50
MAX_LINHAS_EXCEL = 100000
TIPOS = ("fornecedor", "cliente")
ORDENS = ("valor", "nome", "notas", "ultima")
_BR = timezone(timedelta(hours=-3))
_MESES = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")

# Consultas ao cadastro público, por usuário (vale também para o cadastro de empresa)
limite_consulta = LimiteTaxa(20, 600)


# ---------------- apoio ----------------

def _colunas(tipo: str):
    """Colunas do outro lado da nota: emitente nas entradas, destinatário nas saídas."""
    if tipo == "cliente":
        return Documento.dest_doc, Documento.dest_nome, Documento.dest_uf, "saida"
    return Documento.emit_doc, Documento.emit_nome, Documento.emit_uf, "entrada"


def _escopo(usuario: Usuario, tipo: str) -> list:
    """Condições que prendem a consulta ao escritório e às empresas permitidas do usuário."""
    col_doc, _nome, _uf, operacao = _colunas(tipo)
    cond = [Documento.tenant_id == usuario.tenant_id, Documento.operacao == operacao,
            col_doc.is_not(None), col_doc != ""]
    ids = ids_permitidos(usuario)
    if ids is not None:
        cond.append(Documento.empresa_id.in_(ids or [-1]))
    return cond


def _inicio(dia: date) -> datetime:
    return datetime(dia.year, dia.month, dia.day, tzinfo=_BR)


def _valor_autorizado():
    """Soma só o valor das notas autorizadas."""
    return func.coalesce(func.sum(case((Documento.situacao == "autorizada", Documento.valor), else_=0)), 0)


def _dia(texto: str | None) -> date | None:
    try:
        return date.fromisoformat(texto) if texto else None
    except ValueError:
        return None


def _curinga(texto: str) -> str:
    """Termo de busca para LIKE, sem deixar % e _ digitados virarem curingas."""
    return "%" + texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _ler_filtro(p) -> dict:
    f = {
        "tipo": p.get("tipo") if p.get("tipo") in TIPOS else "fornecedor",
        "busca": (p.get("busca") or "").strip()[:100],
        "empresa_id": int(p.get("empresa")) if (p.get("empresa") or "").isdigit() else None,
        "de": _dia(p.get("de")), "ate": _dia(p.get("ate")),
        "ordem": p.get("ordem") if p.get("ordem") in ORDENS else "valor",
    }
    if "de" not in p and "ate" not in p:  # padrão: últimos 12 meses
        f["de"] = datetime.now(_BR).date() - timedelta(days=365)
    return f


def _consulta(f: dict, **troca) -> str:
    """Query string do filtro atual, com trocas pontuais (aba, ordem, página)."""
    d = {"tipo": f["tipo"], "busca": f["busca"], "empresa": f["empresa_id"] or "",
         "de": f["de"].isoformat() if f["de"] else "", "ate": f["ate"].isoformat() if f["ate"] else "",
         "ordem": f["ordem"] if f["ordem"] != "valor" else None}
    d.update(troca)
    d = {k: v for k, v in d.items() if v is not None and (v != "" or k in ("de", "ate"))}
    return urlencode(d)


def _agregado(usuario: Usuario, f: dict):
    """Uma linha por CNPJ/CPF, agregada no banco dentro do escopo do usuário."""
    col_doc, col_nome, col_uf, _op = _colunas(f["tipo"])
    cond = _escopo(usuario, f["tipo"])
    if f["empresa_id"]:
        cond.append(Documento.empresa_id == f["empresa_id"])
    if f["de"]:
        cond.append(Documento.emitido_em >= _inicio(f["de"]))
    if f["ate"]:
        cond.append(Documento.emitido_em < _inicio(f["ate"]) + timedelta(days=1))
    if f["busca"]:
        partes = [col_nome.ilike(_curinga(f["busca"]), escape="\\")]
        limpo = limpar_documento(f["busca"])
        if limpo and any(c.isdigit() for c in limpo):
            partes.append(col_doc.like(_curinga(limpo), escape="\\"))
        cond.append(or_(*partes))
    return (select(col_doc.label("doc"), func.max(col_nome).label("nome"), func.max(col_uf).label("uf"),
                   func.count(Documento.id).label("notas"), _valor_autorizado().label("valor"),
                   func.max(Documento.emitido_em).label("ultima"))
            .where(*cond).group_by(col_doc))


def _ordenado(q, ordem: str):
    c = q.selected_columns
    criterio = {"nome": [func.lower(c.nome).asc().nulls_last()], "notas": [c.notas.desc(), c.valor.desc()],
                "ultima": [c.ultima.desc().nulls_last()]}.get(ordem, [c.valor.desc(), c.notas.desc()])
    return q.order_by(*criterio, c.doc)


def _situacoes(db: Session, documentos: list[str]) -> dict[str, str]:
    cnpjs = [d for d in documentos if d and len(d) == 14]
    if not cnpjs:
        return {}
    return {c: s for c, s in db.execute(select(CadastroCNPJ.cnpj, CadastroCNPJ.situacao)
                                        .where(CadastroCNPJ.cnpj.in_(cnpjs))) if s}


def _documento_valido(documento: str) -> str:
    doc = limpar_documento(documento)
    if len(doc) not in (11, 14):
        raise HTTPException(404, "Fornecedor ou cliente não encontrado.")
    return doc


def _resumo(db: Session, usuario: Usuario, doc: str, tipo: str):
    """(quantidade, valor, primeira, última) das notas do parceiro no escopo do usuário."""
    col_doc = _colunas(tipo)[0]
    return db.execute(select(func.count(Documento.id), _valor_autorizado(), func.min(Documento.emitido_em),
                             func.max(Documento.emitido_em))
                      .where(*_escopo(usuario, tipo), col_doc == doc)).one()


def _tipo_com_notas(db: Session, usuario: Usuario, doc: str, pedido: str) -> tuple[str, tuple]:
    """Acha o parceiro no escopo do usuário (no tipo pedido ou no outro). 404 se não aparece em nota nenhuma."""
    preferido = pedido if pedido in TIPOS else "fornecedor"
    for tipo in (preferido, *[t for t in TIPOS if t != preferido]):
        resumo = _resumo(db, usuario, doc, tipo)
        if resumo[0]:
            return tipo, resumo
    raise HTTPException(404, "Fornecedor ou cliente não encontrado.")


def _doze_meses(hoje: date) -> list[tuple[date, date]]:
    ano, mes, lista = hoje.year, hoje.month, []
    for _ in range(12):
        lista.append((date(ano, mes, 1), date(ano + (mes == 12), mes % 12 + 1, 1)))
        ano, mes = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
    return lista[::-1]


def _cnae_formatado(cnae: str | None) -> str:
    c = cnae or ""
    return f"{c[:4]}-{c[4]}/{c[5:]}" if len(c) == 7 and c.isdigit() else c


# ---------------- lista ----------------

@router.get("/parceiros")
def listar(request: Request, pagina: int = 1, db: Session = Depends(get_db),
           usuario: Usuario = Depends(exigir("leitor"))):
    f = _ler_filtro(request.query_params)
    q = _agregado(usuario, f)
    sub = q.subquery()
    total, soma, notas = db.execute(select(func.count(), func.coalesce(func.sum(sub.c.valor), 0),
                                           func.coalesce(func.sum(sub.c.notas), 0))).one()
    paginas = max(1, (total + POR_PAGINA - 1) // POR_PAGINA)
    pagina = min(max(1, pagina), paginas)
    linhas = db.execute(_ordenado(q, f["ordem"]).offset((pagina - 1) * POR_PAGINA).limit(POR_PAGINA)).all()
    return render(request, "parceiros/lista.html", db, f=f, linhas=linhas, total=total, soma=soma, notas=notas,
                  situacoes=_situacoes(db, [p.doc for p in linhas]), pagina=pagina, paginas=paginas,
                  por_pagina=POR_PAGINA, empresas=empresas_visiveis(db, usuario),
                  consulta=_consulta(f), aba_fornecedores=_consulta(f, tipo="fornecedor", busca=""),
                  aba_clientes=_consulta(f, tipo="cliente", busca=""),
                  ordens={o: _consulta(f, ordem=o) for o in ORDENS},
                  tem_filtro=bool(f["busca"] or f["empresa_id"] or f["ate"]) or "de" in request.query_params)


@router.get("/parceiros/excel")
def excel(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("leitor"))):
    f = _ler_filtro(request.query_params)
    linhas = db.execute(_ordenado(_agregado(usuario, f), f["ordem"]).limit(MAX_LINHAS_EXCEL)).all()
    situacoes: dict[str, str] = {}
    for i in range(0, len(linhas), 500):
        situacoes.update(_situacoes(db, [p.doc for p in linhas[i:i + 500]]))
    plural = "Clientes" if f["tipo"] == "cliente" else "Fornecedores"
    wb, ws = exportacao._planilha(plural, ["Nome", "CNPJ/CPF", "UF", "Notas", "Valor total", "Última nota",
                                           "Situação cadastral"])
    for p in linhas:
        ultima = aware(p.ultima).astimezone(_BR).replace(tzinfo=None) if p.ultima else None
        exportacao._anexar(ws, [p.nome, formatar_documento(p.doc), p.uf, p.notas, float(p.valor or 0), ultima,
                                situacoes.get(p.doc, "")])
    auditar(db, "parceiros.relatorio_excel", usuario=usuario, ip=ip_cliente(request),
            detalhes={"tipo": f["tipo"], "quantidade": len(linhas)})
    db.commit()
    return Response(exportacao._salvar(wb),
                    headers={"Content-Disposition": f'attachment; filename="synote-{plural.lower()}.xlsx"'},
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------------- detalhe ----------------

@router.get("/parceiros/{documento}")
def detalhe(request: Request, documento: str, tipo: str = "", db: Session = Depends(get_db),
            usuario: Usuario = Depends(exigir("leitor"))):
    doc = _documento_valido(documento)
    tipo, (quantidade, valor, primeira, ultima) = _tipo_com_notas(db, usuario, doc, tipo)
    col_doc, col_nome, col_uf, _op = _colunas(tipo)
    cond = [*_escopo(usuario, tipo), col_doc == doc]
    nome, uf = db.execute(select(col_nome, col_uf).where(*cond)
                          .order_by(Documento.emitido_em.desc().nulls_last(), Documento.id.desc()).limit(1)).one()

    meses = _doze_meses(datetime.now(_BR).date())
    somas = db.execute(select(*[
        func.coalesce(func.sum(case((and_(Documento.emitido_em >= _inicio(ini), Documento.emitido_em < _inicio(fim),
                                          Documento.situacao == "autorizada"), Documento.valor), else_=0)), 0)
        for ini, fim in meses]).where(*cond, Documento.emitido_em >= _inicio(meses[0][0]))).one()
    valores = [float(v or 0) for v in somas]
    teto = max(valores) or 1
    grafico = [{"rotulo": f"{_MESES[ini.month - 1]}/{ini.year % 100:02d}", "valor": v,
                "altura": max(2, round(v / teto * 92)) if v > 0 else 0}
               for (ini, _fim), v in zip(meses, valores)]

    por_empresa = db.execute(select(Documento.empresa_id, func.count(Documento.id), _valor_autorizado())
                             .where(*cond).group_by(Documento.empresa_id)).all()
    nomes = {e.id: e for e in db.scalars(select(Empresa).where(
        Empresa.tenant_id == usuario.tenant_id, Empresa.id.in_([l[0] for l in por_empresa] or [-1])))}
    empresas = sorted(({"empresa": nomes[i], "notas": n, "valor": v} for i, n, v in por_empresa if i in nomes),
                      key=lambda l: (-float(l["valor"] or 0), l["empresa"].razao_social))

    outro = next(t for t in TIPOS if t != tipo)
    cadastro = consulta_cnpj.guardado(db, doc)
    return render(request, "parceiros/detalhe.html", db, doc=doc, tipo=tipo, nome=nome or formatar_documento(doc),
                  uf=uf, quantidade=quantidade, valor=valor, primeira=primeira, ultima=ultima, grafico=grafico,
                  empresas=empresas, cadastro=cadastro, eh_cnpj=len(doc) == 14,
                  cnae=_cnae_formatado(cadastro.cnae) if cadastro else "",
                  outro=outro if _resumo(db, usuario, doc, outro)[0] else None)


@router.post("/parceiros/{documento}/consultar", dependencies=[Depends(verificar_csrf)])
def consultar(request: Request, documento: str, tipo: str = Form(""), db: Session = Depends(get_db),
              usuario: Usuario = Depends(exigir("operador"))):
    doc = _documento_valido(documento)
    tipo, _resumo_ = _tipo_com_notas(db, usuario, doc, tipo)  # só consulta quem aparece nas notas do usuário
    destino = f"/parceiros/{doc}?tipo={tipo}"
    if len(doc) != 14:
        return voltar(destino, "A consulta na Receita vale só para CNPJ.", "erro")
    if not limite_consulta.permitir(f"u{usuario.id}"):
        return voltar(destino, "Muitas consultas seguidas. Tente de novo em alguns minutos.", "erro")
    inicio = agora()
    cadastro = consulta_cnpj.consultar(db, doc, forcar=True)
    atualizado = cadastro is not None and aware(cadastro.consultado_em) >= inicio
    auditar(db, "parceiro.consultar", usuario=usuario, ip=ip_cliente(request), alvo=f"cnpj:{doc}",
            detalhes={"atualizado": atualizado})
    db.commit()
    if atualizado:
        return voltar(destino, "Cadastro atualizado.")
    return voltar(destino, "Não foi possível consultar agora.", "erro")
