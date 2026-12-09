"""Downloads em lote: ZIP de XML, ZIP de PDF e relatórios em Excel."""

from __future__ import annotations

import io
import re
import tempfile
import zipfile
from datetime import timedelta, timezone
from typing import Iterable

from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import aware
from ..fiscal import parser
from ..models import Documento, DocumentoXML, Empresa, Evento
from .ingestao import descompactar

_BR = timezone(timedelta(hours=-3))
MAX_XML_ZIP = 20000
MAX_PDF_ZIP = 300
MAX_LINHAS_EXCEL = 100000
MAX_DOCS_ITENS = 5000

_ROTULO_TIPO = {"nfe": "NFe", "nfce": "NFCe", "cte": "CTe", "cteos": "CTeOS", "mdfe": "MDFe",
                "nfse": "NFSe", "cfe": "CFe"}


_INICIO_DE_FORMULA = ("=", "+", "-", "@", chr(9), chr(13), chr(10))


def _anexar(ws, linha: list) -> None:
    """Grava a linha sem deixar texto vindo do XML virar fórmula na planilha."""
    ws.append(["'" + v if isinstance(v, str) and v.startswith(_INICIO_DE_FORMULA) else v for v in linha])


def _limpo(texto: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]", "_", texto)[:80]


def _nome_arquivo(doc: Documento, por_numero: bool) -> str:
    if por_numero and doc.numero:
        return f"{_ROTULO_TIPO.get(doc.tipo, doc.tipo)}_{doc.serie or 0}_{doc.numero}_{doc.chave[-8:]}"
    return doc.chave


def _pasta(doc: Documento, empresas: dict[int, Empresa]) -> str:
    emp = empresas.get(doc.empresa_id)
    cnpj = emp.documento if emp else "empresa"
    mes = aware(doc.emitido_em).astimezone(_BR).strftime("%Y-%m") if doc.emitido_em else "sem-data"
    lado = "Saidas" if doc.operacao == "saida" else "Entradas"
    return f"{cnpj}/{mes}/{_ROTULO_TIPO.get(doc.tipo, doc.tipo)}/{lado}"


def zip_xml(db: Session, documentos: Iterable[Documento], incluir_eventos: bool = True,
            por_numero: bool = False) -> tuple[tempfile.SpooledTemporaryFile, int]:
    """ZIP organizado por CNPJ/mês/tipo/entradas-saídas. Devolve (arquivo, quantidade)."""
    arq = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    empresas: dict[int, Empresa] = {}
    n = 0
    with zipfile.ZipFile(arq, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        usados: set[str] = set()
        for doc in documentos:
            if n >= MAX_XML_ZIP:
                break
            if not doc.completo:
                continue
            reg = db.get(DocumentoXML, doc.id)
            if reg is None:
                continue
            if doc.empresa_id not in empresas:
                empresas[doc.empresa_id] = db.get(Empresa, doc.empresa_id)
            pasta = _pasta(doc, empresas)
            nome = f"{pasta}/{_limpo(_nome_arquivo(doc, por_numero))}.xml"
            if nome in usados:
                continue
            usados.add(nome)
            z.writestr(nome, descompactar(reg.conteudo))
            n += 1
            if incluir_eventos:
                for ev in db.scalars(select(Evento).where(Evento.empresa_id == doc.empresa_id,
                                                          Evento.chave == doc.chave)):
                    if ev.conteudo:
                        z.writestr(f"{pasta}/{doc.chave}-evento-{ev.tp_evento}-{ev.n_seq}.xml",
                                   descompactar(ev.conteudo))
            db.expunge(reg)
    arq.seek(0)
    return arq, n


def zip_pdf(db: Session, documentos: Iterable[Documento]) -> tuple[io.BytesIO, int, int]:
    """ZIP com DANFE/DACTE/DANFSE. Devolve (arquivo, gerados, falhas)."""
    from .pdf import PdfIndisponivel, gerar_pdf

    buf = io.BytesIO()
    ok = falhas = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for doc in documentos:
            if ok + falhas >= MAX_PDF_ZIP:
                break
            reg = db.get(DocumentoXML, doc.id) if doc.completo else None
            if reg is None:
                falhas += 1
                continue
            try:
                pdf = gerar_pdf(doc.tipo, descompactar(reg.conteudo), cancelado=doc.situacao == "cancelada")
            except PdfIndisponivel:
                falhas += 1
                continue
            z.writestr(f"{_limpo(_nome_arquivo(doc, True))}.pdf", pdf)
            ok += 1
    buf.seek(0)
    return buf, ok, falhas


def _planilha(titulo: str, cabecalho: list[str]):
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(titulo)
    ws.freeze_panes = "A2"
    from openpyxl.cell import WriteOnlyCell

    linha = []
    for texto in cabecalho:
        c = WriteOnlyCell(ws, value=texto)
        c.font = Font(bold=True)
        linha.append(c)
    ws.append(linha)
    return wb, ws


def _salvar(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _dh(valor):
    return aware(valor).astimezone(_BR).replace(tzinfo=None) if valor else None


def _num(valor):
    return float(valor) if valor is not None else None


_SIT = {"autorizada": "Autorizada", "cancelada": "Cancelada", "denegada": "Denegada"}
_MANIF = {"": "", "ciencia": "Ciência", "confirmada": "Confirmada", "desconhecida": "Desconhecida",
          "nao_realizada": "Não realizada"}


def excel_documentos(db: Session, documentos: Iterable[Documento]) -> bytes:
    wb, ws = _planilha("Notas", [
        "Empresa", "CNPJ da empresa", "Tipo", "Operação", "Número", "Série", "Emissão", "Situação",
        "Emitente", "CNPJ/CPF emitente", "UF emitente", "Destinatário/Tomador", "CNPJ/CPF destinatário",
        "UF destinatário", "Valor total", "ICMS", "ICMS ST", "IPI", "PIS", "COFINS", "ISS", "CFOP",
        "Natureza da operação", "Chave de acesso", "Protocolo", "Manifestação", "XML completo", "Capturado em",
    ])
    empresas: dict[int, Empresa] = {}
    for i, d in enumerate(documentos):
        if i >= MAX_LINHAS_EXCEL:
            break
        if d.empresa_id not in empresas:
            empresas[d.empresa_id] = db.get(Empresa, d.empresa_id)
        emp = empresas[d.empresa_id]
        _anexar(ws, [
            emp.razao_social if emp else "", emp.documento if emp else "",
            _ROTULO_TIPO.get(d.tipo, d.tipo), "Saída" if d.operacao == "saida" else "Entrada",
            d.numero, d.serie, _dh(d.emitido_em), _SIT.get(d.situacao, d.situacao),
            d.emit_nome, d.emit_doc, d.emit_uf, d.dest_nome, d.dest_doc, d.dest_uf,
            _num(d.valor), _num(d.valor_icms), _num(d.valor_st), _num(d.valor_ipi), _num(d.valor_pis),
            _num(d.valor_cofins), _num(d.valor_iss), d.cfop, d.natureza, d.chave, d.protocolo,
            _MANIF.get(d.manifestacao, d.manifestacao), "Sim" if d.completo else "Não", _dh(d.capturado_em),
        ])
    return _salvar(wb)


def excel_itens(db: Session, documentos: Iterable[Documento]) -> bytes:
    """Relatório por item (produtos) das NF-e/NFC-e/CF-e completas."""
    wb, ws = _planilha("Itens", [
        "Empresa", "Operação", "Número", "Série", "Emissão", "Emitente", "CNPJ/CPF emitente", "Destinatário",
        "Item", "Código", "Descrição", "NCM", "CFOP", "CST/CSOSN", "Unidade", "Quantidade", "Valor unitário",
        "Valor total", "ICMS", "IPI", "EAN", "Chave de acesso",
    ])
    empresas: dict[int, Empresa] = {}
    usados = 0
    for d in documentos:
        if usados >= MAX_DOCS_ITENS:
            break
        if not d.completo or d.tipo not in ("nfe", "nfce", "cfe"):
            continue
        reg = db.get(DocumentoXML, d.id)
        if reg is None:
            continue
        usados += 1
        if d.empresa_id not in empresas:
            empresas[d.empresa_id] = db.get(Empresa, d.empresa_id)
        emp = empresas[d.empresa_id]
        try:
            itens = parser.itens_nfe(descompactar(reg.conteudo))
        except parser.XMLInvalido:
            continue
        db.expunge(reg)
        for it in itens:
            _anexar(ws, [
                emp.razao_social if emp else "", "Saída" if d.operacao == "saida" else "Entrada",
                d.numero, d.serie, _dh(d.emitido_em), d.emit_nome, d.emit_doc, d.dest_nome,
                it.n_item, it.codigo, it.descricao, it.ncm, it.cfop, it.cst, it.unidade,
                _num(it.quantidade), _num(it.valor_unitario), _num(it.valor_total), _num(it.valor_icms),
                _num(it.valor_ipi), it.ean, d.chave,
            ])
    return _salvar(wb)
