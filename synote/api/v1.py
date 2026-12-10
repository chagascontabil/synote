"""API pública v1 (autenticação por chave no cabeçalho ``X-API-Key``).

Uso típico: integrar ERPs, alimentar o cofre pelo agente local e baixar XML.
"""

from __future__ import annotations

import base64
import binascii

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import agora, aware, get_db
from ..models import ApiKey, Documento, Empresa, Evento, Tenant
from ..security.crypto import hash_token
from ..services import consultas, exportacoes, ingestao
from ..web.deps import ip_cliente, limite_api

router = APIRouter(prefix="/api/v1")


def chave_api(request: Request, x_api_key: str = Header(default=""), db: Session = Depends(get_db)) -> ApiKey:
    if not limite_api.permitir(f"api:{ip_cliente(request)}"):
        raise HTTPException(429, "Limite de requisições excedido. Tente novamente em 1 minuto.")
    if not x_api_key or len(x_api_key) > 200:
        raise HTTPException(401, "Informe a chave no cabeçalho X-API-Key.")
    k = db.scalar(select(ApiKey).join(Tenant, Tenant.id == ApiKey.tenant_id).where(
        ApiKey.chave_hash == hash_token(x_api_key), ApiKey.ativo.is_(True), Tenant.ativo.is_(True)))
    if k is None:
        raise HTTPException(401, "Chave de API inválida.")
    if k.ultimo_uso_em is None or (agora() - aware(k.ultimo_uso_em)).total_seconds() > 300:
        k.ultimo_uso_em = agora()
        db.commit()
    return k


def _leitura(k: ApiKey = Depends(chave_api)) -> ApiKey:
    if k.somente_envio:
        raise HTTPException(403, "Esta chave só permite o envio de XML.")
    return k


def _ids(k: ApiKey) -> list[int] | None:
    return [k.empresa_id] if k.empresa_id else None


def _escrita(k: ApiKey = Depends(chave_api)) -> ApiKey:
    if k.somente_leitura:
        raise HTTPException(403, "Esta chave é somente leitura.")
    return k


def _doc_json(d: Documento) -> dict:
    return {
        "id": d.id, "chave": d.chave, "tipo": d.tipo, "modelo": d.modelo, "serie": d.serie, "numero": d.numero,
        "emissao": aware(d.emitido_em).isoformat() if d.emitido_em else None, "operacao": d.operacao,
        "papel": d.papel, "situacao": d.situacao, "xml_completo": d.completo, "manifestacao": d.manifestacao,
        "emitente": {"documento": d.emit_doc, "nome": d.emit_nome, "uf": d.emit_uf},
        "destinatario": {"documento": d.dest_doc, "nome": d.dest_nome, "uf": d.dest_uf},
        "valor": float(d.valor) if d.valor is not None else None, "cfop": d.cfop, "protocolo": d.protocolo,
        "empresa_id": d.empresa_id, "capturado_em": aware(d.capturado_em).isoformat(),
    }


@router.get("/empresas")
def empresas(k: ApiKey = Depends(_leitura), db: Session = Depends(get_db)):
    q = select(Empresa).where(Empresa.tenant_id == k.tenant_id)
    if k.empresa_id:
        q = q.where(Empresa.id == k.empresa_id)
    lista = db.scalars(q.order_by(Empresa.razao_social))
    return {"empresas": [{"id": e.id, "documento": e.documento, "razao_social": e.razao_social,
                          "uf": e.uf, "ativo": e.ativo} for e in lista]}


@router.get("/documentos")
def documentos(request: Request, pagina: int = 1, por_pagina: int = 50, capturado_apos_id: int = 0,
               k: ApiKey = Depends(_leitura), db: Session = Depends(get_db)):
    """Filtros: empresa, tipo, operacao, situacao, xml, de, ate, busca.
    Para sincronização incremental use ``capturado_apos_id`` (último id recebido)."""
    por_pagina = max(1, min(por_pagina, 200))
    f = consultas.de_parametros(request.query_params)
    q = consultas.aplicar(f, k.tenant_id, _ids(k))
    if capturado_apos_id:
        q = q.where(Documento.id > capturado_apos_id).order_by(Documento.id)
    else:
        q = q.order_by(Documento.emitido_em.desc().nulls_last(), Documento.id.desc())
    total = db.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0
    docs = db.scalars(q.offset((max(1, pagina) - 1) * por_pagina).limit(por_pagina))
    return {"total": total, "pagina": max(1, pagina), "por_pagina": por_pagina,
            "documentos": [_doc_json(d) for d in docs]}


def _por_chave(db: Session, k: ApiKey, chave: str) -> Documento:
    q = select(Documento).where(Documento.tenant_id == k.tenant_id, Documento.chave == chave)
    if k.empresa_id:
        q = q.where(Documento.empresa_id == k.empresa_id)
    d = db.scalar(q.order_by(Documento.completo.desc()))
    if d is None:
        raise HTTPException(404, "Documento não encontrado.")
    return d


@router.get("/documentos/{chave}")
def documento(chave: str, k: ApiKey = Depends(_leitura), db: Session = Depends(get_db)):
    d = _por_chave(db, k, chave)
    eventos = db.scalars(select(Evento).where(Evento.empresa_id == d.empresa_id, Evento.chave == chave))
    dados = _doc_json(d)
    dados["eventos"] = [{"tipo": e.tp_evento, "sequencia": e.n_seq, "descricao": e.descricao,
                         "data": aware(e.ocorrido_em).isoformat() if e.ocorrido_em else None,
                         "protocolo": e.protocolo} for e in eventos]
    return dados


@router.get("/documentos/{chave}/xml")
def documento_xml(chave: str, k: ApiKey = Depends(_leitura), db: Session = Depends(get_db)):
    d = _por_chave(db, k, chave)
    xml = ingestao.xml_do_documento(db, d)
    if xml is None:
        raise HTTPException(404, "XML ainda não disponível.")
    return Response(xml, media_type="application/xml")


@router.get("/documentos/{chave}/pdf")
def documento_pdf(chave: str, k: ApiKey = Depends(_leitura), db: Session = Depends(get_db)):
    from ..services.pdf import PdfIndisponivel, gerar_pdf

    d = _por_chave(db, k, chave)
    xml = ingestao.xml_do_documento(db, d) if d.completo else None
    if xml is None:
        raise HTTPException(404, "XML completo ainda não disponível.")
    try:
        return Response(gerar_pdf(d.tipo, xml, cancelado=d.situacao == "cancelada"), media_type="application/pdf")
    except PdfIndisponivel as e:
        raise HTTPException(422, str(e)) from e


class _Arquivo(BaseModel):
    nome: str = Field(default="arquivo.xml", max_length=260)
    xml_base64: str = Field(max_length=8_000_000)


class _Envio(BaseModel):
    arquivos: list[_Arquivo] = Field(max_length=50)


@router.post("/xml")
def enviar_xml(envio: _Envio, k: ApiKey = Depends(_escrita), db: Session = Depends(get_db)):
    """Recebe até 50 XML por chamada (usado pelo agente local)."""
    total = ingestao.Resultado()
    for a in envio.arquivos:
        try:
            xml = base64.b64decode(a.xml_base64, validate=True)
        except (binascii.Error, ValueError):
            total.erros.append(f"{a.nome}: base64 inválido.")
            continue
        r = ingestao.registrar_xml(db, k.tenant_id, xml, "api", permitidas={k.empresa_id} if k.empresa_id else None)
        r.erros = [f"{a.nome}: {e}" for e in r.erros]
        total.somar(r)
    if envio.arquivos:
        # histórico de importações: uma linha por chave e por hora, não uma por chamada
        exportacoes.registrar_importacao(db, k.tenant_id, "agente" if k.somente_envio else "api", k.nome,
                                         len(envio.arquivos), total, quem=f"Chave {k.prefixo}", acumular=True)
    db.commit()
    return {"novos": total.novos, "atualizados": total.atualizados, "ignorados": total.ignorados,
            "eventos": total.eventos, "sem_empresa": total.sem_empresa, "erros": total.erros[:50]}
