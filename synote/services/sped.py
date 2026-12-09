"""Compara SPED: confronta a escrituração (EFD) com os XML do cofre.

O confronto em si fica em ``fiscal.confronto`` (motor sem banco, o mesmo do
programa de mesa); aqui as notas são buscadas no cofre e o resultado é gravado
em ``ComparacaoSped`` (resumo em JSON e divergências em JSON comprimido).
"""

from __future__ import annotations

import json
import zlib
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..fiscal import confronto
from ..fiscal.chave import formatar_documento
from ..fiscal.confronto import CATEGORIAS, INFORMATIVAS, NOMES_CATEGORIA, NOMES_TIPO_SPED, NotaFiscal
from ..fiscal.sped import ArquivoSped, SpedInvalido, ler_sped
from ..models import ComparacaoSped, Documento, Empresa, Usuario

__all__ = ["CATEGORIAS", "INFORMATIVAS", "NOMES_CATEGORIA", "NOMES_TIPO_SPED", "SpedInvalido", "comparar",
           "carregar_divergencias", "gerar_excel"]

_BR = timezone(timedelta(hours=-3))
_LOTE = 500


# ---------------- notas do cofre ----------------

def _nota(doc: Documento) -> NotaFiscal:
    """Documento do cofre no formato do motor de confronto."""
    return NotaFiscal(
        chave=doc.chave, tipo=doc.tipo, modelo=doc.modelo, serie=doc.serie, numero=doc.numero,
        emissao=doc.emitido_em.astimezone(_BR).date() if doc.emitido_em else None,
        papel=doc.papel, operacao=doc.operacao, situacao=doc.situacao, completo=bool(doc.completo),
        manifestacao=doc.manifestacao or "",
        emit_doc=doc.emit_doc, emit_nome=doc.emit_nome, dest_doc=doc.dest_doc, dest_nome=doc.dest_nome,
        valor=doc.valor, valor_icms=doc.valor_icms, valor_st=doc.valor_st, valor_ipi=doc.valor_ipi,
    )


def _buscar_documentos(db: Session, empresa: Empresa, tipos: set[str], arq: ArquivoSped,
                       chaves: set[str]) -> list[Documento]:
    """Documentos do período, seguidos dos de fora do período citados no SPED."""
    inicio = datetime.combine(arq.dt_ini, time.min, _BR)
    fim = datetime.combine(arq.dt_fim + timedelta(days=1), time.min, _BR)
    documentos = list(db.scalars(
        select(Documento).where(Documento.empresa_id == empresa.id, Documento.tipo.in_(sorted(tipos)),
                                Documento.emitido_em >= inicio, Documento.emitido_em < fim)
        .order_by(Documento.emitido_em, Documento.id)))
    restantes = sorted(chaves - {d.chave for d in documentos})
    for i in range(0, len(restantes), _LOTE):
        documentos.extend(db.scalars(select(Documento).where(Documento.empresa_id == empresa.id,
                                                             Documento.chave.in_(restantes[i:i + _LOTE]))))
    return documentos


# ---------------- comparação ----------------

def comparar(db: Session, empresa: Empresa, arquivo_nome: str, conteudo: bytes, usuario: Usuario | None = None,
             tolerancia: Decimal = Decimal("0.02")) -> ComparacaoSped:
    """Compara um SPED com o cofre e grava o resultado. Não faz commit."""
    arq = ler_sped(conteudo)
    plano = confronto.preparar(arq, empresa.documento, empresa.razao_social)
    documentos = _buscar_documentos(db, empresa, plano.tipos, arq, plano.chaves)
    resultado = confronto.confrontar(arq, [_nota(d) for d in documentos], plano=plano, tolerancia=tolerancia)

    comparacao = ComparacaoSped(
        tenant_id=empresa.tenant_id, empresa=empresa, usuario_id=usuario.id if usuario is not None else None,
        tipo_sped=arq.tipo, arquivo_nome=(arquivo_nome or "sped.txt")[:250],
        periodo_ini=datetime.combine(arq.dt_ini, time.min, _BR),
        periodo_fim=datetime.combine(arq.dt_fim, time(23, 59, 59), _BR),
        resumo=resultado.resumo,
        divergencias=zlib.compress(
            json.dumps(resultado.itens, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6),
    )
    db.add(comparacao)
    db.flush()
    return comparacao


def carregar_divergencias(comparacao: ComparacaoSped) -> list[dict[str, Any]]:
    if not comparacao.divergencias:
        return []
    return json.loads(zlib.decompress(comparacao.divergencias).decode("utf-8"))


# ---------------- Excel ----------------

def gerar_excel(db: Session, comparacao: ComparacaoSped) -> bytes:
    """Planilha da comparação: resumo, faltantes e demais divergências."""
    empresa = comparacao.empresa or db.get(Empresa, comparacao.empresa_id)

    def dia(dt: datetime | None, formato: str = "%d/%m/%Y") -> str:
        return dt.astimezone(_BR).strftime(formato) if dt else ""

    identificacao = [
        ("Empresa", empresa.razao_social if empresa else ""),
        ("CNPJ", formatar_documento(empresa.documento) if empresa else ""),
        ("Período", f"{dia(comparacao.periodo_ini)} a {dia(comparacao.periodo_fim)}"),
        ("Arquivo", comparacao.arquivo_nome),
        ("Tipo de SPED", NOMES_TIPO_SPED.get(comparacao.tipo_sped, comparacao.tipo_sped)),
        ("Comparado em", dia(comparacao.criado_em, "%d/%m/%Y %H:%M")),
    ]
    return confronto.gerar_excel(identificacao, comparacao.resumo or {}, carregar_divergencias(comparacao))
