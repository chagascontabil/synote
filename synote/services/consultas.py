"""Filtros de documentos, compartilhados por telas, exportações e API."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Mapping

from sqlalchemy import Select, and_, or_, select

from ..fiscal.chave import limpar_documento
from ..models import TIPOS_DOC, Documento

_BR = timezone(timedelta(hours=-3))


@dataclass
class Filtros:
    empresa_id: int | None = None
    tipo: str = ""
    operacao: str = ""       # entrada | saida
    situacao: str = ""
    xml: str = ""            # completo | resumo
    manifestacao: str = ""   # pendente | ciencia | confirmada | ...
    conferida: str = ""      # sim | nao (conferência feita pela equipe)
    de: date | None = None
    ate: date | None = None
    busca: str = ""
    ids: list[int] = field(default_factory=list)

    def ativos(self) -> dict[str, str]:
        """Filtros preenchidos, prontos para montar a query string."""
        d: dict[str, str] = {}
        for campo in ("tipo", "operacao", "situacao", "xml", "manifestacao", "conferida", "busca"):
            if getattr(self, campo):
                d[campo] = getattr(self, campo)
        if self.empresa_id:
            d["empresa"] = str(self.empresa_id)
        if self.de:
            d["de"] = self.de.isoformat()
        if self.ate:
            d["ate"] = self.ate.isoformat()
        return d


_RE_MARCADO = re.compile(r"^\s*(cfop|uf)[:\s]\s*([0-9]{4}|[A-Za-z]{2})\s*$", re.I)


def _data(valor: str | None) -> date | None:
    try:
        return date.fromisoformat(valor) if valor else None
    except ValueError:
        return None


def de_parametros(p: Mapping[str, str]) -> Filtros:
    f = Filtros()
    emp = p.get("empresa") or ""
    f.empresa_id = int(emp) if emp.isdigit() else None
    f.tipo = p.get("tipo", "") if p.get("tipo") in TIPOS_DOC else ""
    f.operacao = p.get("operacao", "") if p.get("operacao") in ("entrada", "saida") else ""
    f.situacao = p.get("situacao", "") if p.get("situacao") in ("autorizada", "cancelada", "denegada") else ""
    f.xml = p.get("xml", "") if p.get("xml") in ("completo", "resumo") else ""
    f.manifestacao = p.get("manifestacao", "") if p.get("manifestacao") in (
        "pendente", "ciencia", "confirmada", "desconhecida", "nao_realizada") else ""
    f.conferida = p.get("conferida", "") if p.get("conferida") in ("sim", "nao") else ""
    f.de, f.ate = _data(p.get("de")), _data(p.get("ate"))
    f.busca = (p.get("busca") or "").strip()[:100]
    return f


def aplicar(f: Filtros, tenant_id: int, ids_empresas: list[int] | None = None) -> Select:
    """Consulta de documentos do escritório, restrita às empresas permitidas."""
    q = select(Documento).where(Documento.tenant_id == tenant_id)
    if ids_empresas is not None:
        q = q.where(Documento.empresa_id.in_(ids_empresas or [-1]))
    if f.ids:
        q = q.where(Documento.id.in_(f.ids))
    if f.empresa_id:
        q = q.where(Documento.empresa_id == f.empresa_id)
    if f.tipo:
        q = q.where(Documento.tipo == f.tipo)
    if f.operacao:
        q = q.where(Documento.operacao == f.operacao)
    if f.situacao:
        q = q.where(Documento.situacao == f.situacao)
    if f.xml:
        q = q.where(Documento.completo.is_(f.xml == "completo"))
    if f.manifestacao == "pendente":
        q = q.where(Documento.tipo == "nfe", Documento.papel == "destinatario",
                    Documento.manifestacao.in_(("", "ciencia")))
    elif f.manifestacao:
        q = q.where(Documento.manifestacao == f.manifestacao)
    if f.conferida:
        q = q.where(Documento.conferido_em.is_not(None) if f.conferida == "sim"
                    else Documento.conferido_em.is_(None))
    if f.de:
        q = q.where(Documento.emitido_em >= datetime(f.de.year, f.de.month, f.de.day, tzinfo=_BR))
    if f.ate:
        fim = datetime(f.ate.year, f.ate.month, f.ate.day, tzinfo=_BR) + timedelta(days=1)
        q = q.where(Documento.emitido_em < fim)
    if f.busca:
        termo = f.busca
        limpo = limpar_documento(termo)
        marcado = _RE_MARCADO.match(termo)
        if marcado and marcado.group(1).lower() == "cfop" and marcado.group(2).isdigit():
            q = q.where(Documento.cfop == marcado.group(2))        # "cfop 5102"
        elif marcado and marcado.group(1).lower() == "uf" and len(marcado.group(2)) == 2:
            uf = marcado.group(2).upper()                           # "uf SE": a outra ponta da operação
            q = q.where(or_(and_(Documento.papel == "emitente", Documento.dest_uf == uf),
                            and_(Documento.papel != "emitente", Documento.emit_uf == uf)))
        elif len(limpo) in (44, 50) and limpo[:2].isdigit():
            q = q.where(Documento.chave == limpo)
        elif limpo.isdigit() and len(limpo) <= 9 and limpo == termo.strip():
            q = q.where(Documento.numero == int(limpo))
        elif len(limpo) in (11, 14) and limpo[-2:].isdigit() and any(c.isdigit() for c in termo):
            q = q.where(or_(Documento.emit_doc == limpo, Documento.dest_doc == limpo))
        else:
            padrao = f"%{termo}%"
            q = q.where(or_(Documento.emit_nome.ilike(padrao), Documento.dest_nome.ilike(padrao)))
    return q


def ordenar(q: Select) -> Select:
    """Ordem padrão das listas e dos arquivos gerados: emissão mais recente primeiro."""
    return q.order_by(Documento.emitido_em.desc().nulls_last(), Documento.id.desc())
