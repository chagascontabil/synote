"""Entrada de XML no cofre: identifica, roteia para a(s) empresa(s) e grava.

Usado por todas as origens: distribuição da SEFAZ, varredura de saídas,
upload, API e agente local.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import agora
from ..fiscal import parser
from ..fiscal.chave import MODELO_TIPO, decompor
from ..fiscal.parser import DocInfo, EventoInfo, XMLInvalido
from ..models import ChavePendente, Documento, DocumentoXML, Empresa, Evento

TAMANHO_MAX_XML = 5 * 1024 * 1024
TAMANHO_MAX_ZIP = 200 * 1024 * 1024
MAX_ARQUIVOS_ZIP = 20000
TOTAL_MAX_ZIP = 2 * 1024 ** 3      # teto de conteúdo descompactado por ZIP
ORIGENS_EXTERNAS = {"upload", "api", "agente"}  # XML que não veio direto da SEFAZ
_CHAVE = re.compile(r"[0-9A-Z]{44}|[0-9A-Z]{50}")
_TP_EVENTO = re.compile(r"[0-9A-Za-z]{1,8}")


@dataclass
class Resultado:
    novos: int = 0
    atualizados: int = 0
    ignorados: int = 0
    eventos: int = 0
    sem_empresa: int = 0
    erros: list[str] = field(default_factory=list)
    # resumos recém-chegados que aguardam manifestação: (empresa_id, chave)
    resumos: list[tuple[int, str]] = field(default_factory=list)
    documentos: list[Documento] = field(default_factory=list)

    def somar(self, outro: "Resultado") -> None:
        self.novos += outro.novos
        self.atualizados += outro.atualizados
        self.ignorados += outro.ignorados
        self.eventos += outro.eventos
        self.sem_empresa += outro.sem_empresa
        self.erros.extend(outro.erros[: max(0, 50 - len(self.erros))])
        self.resumos.extend(outro.resumos)

    @property
    def total(self) -> int:
        return self.novos + self.atualizados + self.eventos


def compactar(xml: bytes) -> bytes:
    return zlib.compress(xml, 6)


def descompactar(blob: bytes) -> bytes:
    return zlib.decompress(blob)


def _papeis(info: DocInfo) -> dict[str, str]:
    """documento -> papel, do menos ao mais específico (o último vence)."""
    papeis: dict[str, str] = {}
    for papel, doc in info.participantes.items():
        if doc:
            papeis[doc] = papel
    if info.dest_doc:
        papeis[info.dest_doc] = "tomador" if info.tipo in ("cte", "cteos", "nfse") else "destinatario"
    if info.emit_doc:
        papeis[info.emit_doc] = "emitente"
    return papeis


def _operacao(info: DocInfo, papel: str) -> str:
    if papel == "emitente":
        return "entrada" if info.tp_nf == "0" else "saida"
    return "entrada"


def _alvos(db: Session, tenant_id: int, info: DocInfo, empresa: Empresa | None) -> list[tuple[Empresa, str]]:
    papeis = _papeis(info)
    if empresa is not None:
        if empresa.documento in papeis:
            return [(empresa, papeis[empresa.documento])]
        if not info.completo:  # resumo só é distribuído ao destinatário
            return [(empresa, "destinatario")]
    # Sem empresa definida (upload/API) ou captura como terceiro (autXML):
    # entrega a todas as empresas do escritório que participam do documento.
    alvos = []
    if papeis:
        for emp in db.scalars(select(Empresa).where(Empresa.tenant_id == tenant_id,
                                                    Empresa.documento.in_(list(papeis)))):
            alvos.append((emp, papeis[emp.documento]))
    if not alvos and empresa is not None:
        alvos.append((empresa, "terceiro"))
    return alvos


def _aplicar(doc: Documento, info: DocInfo, papel: str) -> None:
    doc.tipo, doc.modelo = info.tipo, info.modelo
    doc.serie = (info.serie or "")[:10] or None
    doc.numero, doc.emitido_em = info.numero, info.emitido_em
    doc.papel, doc.operacao, doc.tp_nf = papel, _operacao(info, papel), info.tp_nf
    doc.natureza, doc.cfop = info.natureza, info.cfop
    doc.emit_doc, doc.emit_nome, doc.emit_uf = info.emit_doc, (info.emit_nome or "")[:250] or None, info.emit_uf
    doc.dest_doc, doc.dest_nome, doc.dest_uf = info.dest_doc, (info.dest_nome or "")[:250] or None, info.dest_uf
    doc.valor, doc.valor_icms, doc.valor_st = info.valor, info.valor_icms, info.valor_st
    doc.valor_ipi, doc.valor_pis, doc.valor_cofins = info.valor_ipi, info.valor_pis, info.valor_cofins
    doc.valor_iss = info.valor_iss
    if info.protocolo:
        doc.protocolo = info.protocolo
    doc.completo = info.completo


def _gravar_doc(db: Session, tenant_id: int, empresa: Empresa, papel: str, info: DocInfo, xml: bytes,
                origem: str, nsu: str | None, res: Resultado) -> None:
    if info.completo:
        pend = db.scalar(select(ChavePendente).where(ChavePendente.empresa_id == empresa.id,
                                                     ChavePendente.chave == info.chave))
        if pend is not None:
            pend.resolvida = True
    doc = db.scalar(select(Documento).where(Documento.empresa_id == empresa.id, Documento.chave == info.chave))
    if doc is None:
        doc = Documento(tenant_id=tenant_id, empresa_id=empresa.id, chave=info.chave, origem=origem, nsu=nsu)
        _aplicar(doc, info, papel)
        doc.situacao = info.situacao
        # evento de cancelamento pode ter chegado antes da nota
        if db.scalar(select(Evento.id).where(Evento.empresa_id == empresa.id, Evento.chave == info.chave,
                                             Evento.tp_evento.in_(list(parser.EVENTOS_CANCELAMENTO)))):
            doc.situacao = "cancelada"
        db.add(doc)
        db.flush()
        db.add(DocumentoXML(documento_id=doc.id, conteudo=compactar(xml), tamanho=len(xml),
                            sha256=hashlib.sha256(xml).hexdigest()))
        res.novos += 1
        res.documentos.append(doc)
        if not info.completo and papel == "destinatario":
            res.resumos.append((empresa.id, info.chave))
        return

    if info.completo and not doc.completo:
        situacao_anterior, manif = doc.situacao, doc.manifestacao
        _aplicar(doc, info, papel)
        doc.situacao = "cancelada" if situacao_anterior == "cancelada" else info.situacao
        doc.manifestacao, doc.origem, doc.atualizado_em = manif, origem, agora()
        if nsu:
            doc.nsu = nsu
        registro = db.get(DocumentoXML, doc.id)
        if registro is None:
            db.add(DocumentoXML(documento_id=doc.id, conteudo=compactar(xml), tamanho=len(xml),
                                sha256=hashlib.sha256(xml).hexdigest()))
        else:
            registro.conteudo, registro.tamanho = compactar(xml), len(xml)
            registro.sha256 = hashlib.sha256(xml).hexdigest()
        res.atualizados += 1
        res.documentos.append(doc)
        return

    # mesmo nível de detalhe: só propaga mudança de situação
    if info.situacao in ("cancelada", "denegada") and doc.situacao != info.situacao:
        doc.situacao = info.situacao
        res.atualizados += 1
    else:
        res.ignorados += 1


def _gravar_evento(db: Session, tenant_id: int, empresa: Empresa, info: EventoInfo, xml: bytes,
                   origem: str, res: Resultado) -> None:
    ev = db.scalar(select(Evento).where(Evento.empresa_id == empresa.id, Evento.chave == info.chave,
                                        Evento.tp_evento == info.tp_evento, Evento.n_seq == info.n_seq))
    if ev is None:
        ev = Evento(tenant_id=tenant_id, empresa_id=empresa.id, chave=info.chave, tp_evento=info.tp_evento,
                    n_seq=info.n_seq, origem=origem)
        db.add(ev)
        res.eventos += 1
    elif ev.conteudo is not None and not info.completo:
        res.ignorados += 1
        return
    ev.descricao = (info.descricao or "")[:120] or None
    ev.ocorrido_em, ev.protocolo, ev.autor_doc = info.ocorrido_em, info.protocolo, info.autor_doc
    ev.conteudo = compactar(xml)

    doc = db.scalar(select(Documento).where(Documento.empresa_id == empresa.id, Documento.chave == info.chave))
    if doc is None:
        doc = _descobrir_saida(db, tenant_id, empresa, info.chave)
    if doc is None:
        return
    if origem in ORIGENS_EXTERNAS and not info.protocolo:
        return  # evento enviado por arquivo, sem protocolo da SEFAZ: guarda, mas não muda a nota
    if info.tp_evento in parser.EVENTOS_CANCELAMENTO:
        doc.situacao = "cancelada"
    elif info.tp_evento in parser.MANIFESTACAO_EVENTO and info.autor_doc in (None, empresa.documento):
        novo = parser.MANIFESTACAO_EVENTO[info.tp_evento]
        if not (novo == "ciencia" and doc.manifestacao in ("confirmada", "desconhecida", "nao_realizada")):
            doc.manifestacao = novo


def _descobrir_saida(db: Session, tenant_id: int, empresa: Empresa, chave: str) -> Documento | None:
    """Evento de uma nota que a própria empresa emitiu e o cofre ainda não conhece
    (manifestação do destinatário, CT-e, MDF-e, registro de passagem...): registra a
    nota como localizada e põe a chave na fila do XML completo."""
    try:
        k = decompor(chave)
    except ValueError:
        return None
    if k.cnpj != empresa.documento or k.modelo not in ("55", "65"):
        return None
    try:
        emitido = datetime(2000 + int(k.aamm[:2]), int(k.aamm[2:]), 1, tzinfo=timezone.utc)
    except ValueError:
        emitido = None
    doc = Documento(tenant_id=tenant_id, empresa_id=empresa.id, tipo=MODELO_TIPO.get(k.modelo, "nfe"),
                    chave=chave, modelo=k.modelo, serie=str(k.serie), numero=k.numero, emitido_em=emitido,
                    papel="emitente", operacao="saida", tp_nf="1", emit_doc=empresa.documento,
                    emit_nome=empresa.razao_social, emit_uf=empresa.uf, situacao="autorizada",
                    completo=False, origem="evento")
    db.add(doc)
    db.flush()
    if db.scalar(select(ChavePendente.id).where(ChavePendente.empresa_id == empresa.id,
                                                ChavePendente.chave == chave)) is None:
        db.add(ChavePendente(tenant_id=tenant_id, empresa_id=empresa.id, chave=chave, origem="evento",
                             ultimo_status="Aguardando o XML completo."))
    return doc


def registrar_xml(db: Session, tenant_id: int, xml: bytes, origem: str,
                  empresa: Empresa | None = None, nsu: str | None = None,
                  permitidas: set[int] | None = None) -> Resultado:
    """Grava um XML. Não faz commit. `permitidas` limita as empresas que podem receber o documento."""
    res = Resultado()
    if len(xml) > TAMANHO_MAX_XML:
        res.erros.append("XML acima do tamanho máximo.")
        return res
    try:
        info = parser.analisar(xml)
    except XMLInvalido as e:
        res.erros.append(str(e))
        return res
    if not info.chave or not _CHAVE.fullmatch(info.chave):
        res.erros.append("Documento sem chave de acesso válida.")
        return res
    if isinstance(info, EventoInfo) and not _TP_EVENTO.fullmatch(info.tp_evento or ""):
        res.erros.append("Evento com tipo inválido.")
        return res

    if isinstance(info, EventoInfo):
        if empresa is not None:
            alvos = [empresa]
        else:
            alvos = list(db.scalars(
                select(Empresa).join(Documento, Documento.empresa_id == Empresa.id)
                .where(Empresa.tenant_id == tenant_id, Documento.chave == info.chave)))
        if permitidas is not None:
            alvos = [e for e in alvos if e.id in permitidas]
        if not alvos:
            res.sem_empresa += 1
        for emp in alvos:
            _gravar_evento(db, tenant_id, emp, info, xml, origem, res)
        return res

    alvos_doc = _alvos(db, tenant_id, info, empresa)
    if permitidas is not None:
        alvos_doc = [(e, p) for e, p in alvos_doc if e.id in permitidas]
    if not alvos_doc:
        res.sem_empresa += 1
        return res
    for emp, papel in alvos_doc:
        _gravar_doc(db, tenant_id, emp, papel, info, xml, origem, nsu, res)
    return res


def registrar_arquivo(db: Session, tenant_id: int, nome: str, conteudo: bytes, origem: str = "upload",
                      empresa: Empresa | None = None, permitidas: set[int] | None = None) -> Resultado:
    """Aceita um XML solto ou um ZIP de XMLs (com proteção contra zip-bomb)."""
    total = Resultado()
    if nome.lower().endswith(".zip") or conteudo[:2] == b"PK":
        if len(conteudo) > TAMANHO_MAX_ZIP:
            total.erros.append(f"{nome}: ZIP acima de 200 MB.")
            return total
        try:
            with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
                itens = [i for i in z.infolist() if not i.is_dir() and i.filename.lower().endswith(".xml")]
                if len(itens) > MAX_ARQUIVOS_ZIP:
                    total.erros.append(f"{nome}: mais de {MAX_ARQUIVOS_ZIP} arquivos no ZIP.")
                    return total
                lidos = 0
                for n, item in enumerate(itens, start=1):
                    if item.file_size > TAMANHO_MAX_XML:
                        total.erros.append(f"{item.filename}: arquivo grande demais.")
                        continue
                    with z.open(item) as f:
                        xml = f.read(TAMANHO_MAX_XML + 1)
                    lidos += len(xml)
                    if lidos > TOTAL_MAX_ZIP:
                        total.erros.append(f"{nome}: conteúdo grande demais; divida em arquivos menores.")
                        break
                    r = registrar_xml(db, tenant_id, xml, origem, empresa, permitidas=permitidas)
                    r.erros = [f"{item.filename}: {e}" for e in r.erros]
                    total.somar(r)
                    if n % 200 == 0:
                        db.flush()
        except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, OSError):
            total.erros.append(f"{nome}: arquivo ZIP inválido ou protegido por senha.")
        return total
    r = registrar_xml(db, tenant_id, conteudo, origem, empresa, permitidas=permitidas)
    r.erros = [f"{nome}: {e}" for e in r.erros]
    total.somar(r)
    return total


def xml_do_documento(db: Session, doc: Documento) -> bytes | None:
    registro = db.get(DocumentoXML, doc.id)
    return descompactar(registro.conteudo) if registro else None
