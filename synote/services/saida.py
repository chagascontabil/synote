"""Captura de notas de saída (emissão própria) por varredura sequencial.

Como a distribuição nacional não entrega a NF-e ao próprio emitente, o
Synote descobre as notas emitidas assim:

1. o usuário informa UMA nota de saída de cada série (XML ou chave) — a
   "nota-base", que revela UF, modelo, série e número;
2. para cada número seguinte, monta-se uma chave candidata e consulta-se a
   situação na SEFAZ com o certificado do emitente; a rejeição 562/561/613
   devolve a chave verdadeira (ver ``fiscal.consulta``);
3. com a chave verdadeira consulta-se a situação (autorizada/cancelada,
   protocolo e eventos) e registra-se a nota no cofre;
4. o XML completo entra por autXML (certificado do escritório), agente local,
   upload ou API — e é casado automaticamente pela chave. Nas UFs autorizadas
   pela SVRS, com o A1 da própria empresa, ele também é baixado na página de
   download do portal da SVRS (``services.svrs``).

O ritmo é limitado por CNPJ/hora para nunca caracterizar consumo indevido.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware
from ..fiscal import parser
from ..fiscal.chave import MODELO_TIPO, decompor
from ..fiscal.consulta import Situacao, chave_candidata, meses_candidatos
from ..fiscal.gateway import Gateway
from ..fiscal.soap import ErroComunicacao
from ..models import ChavePendente, Documento, Empresa, SerieSaida
from . import ingestao, svrs
from .captura import SemCertificado, abrir_para
from .registro import alertar, resolver_alerta

log = logging.getLogger("synote.saida")
_BR = timezone(timedelta(hours=-3))

LACUNAS_PARA_PARAR = 4      # números seguidos inexistentes = fim da sequência
INTERVALO_EM_DIA_MIN = 240  # nova varredura quando a série está em dia
RECONFERIR_APOS_DIAS = 8    # reconsulta para pegar cancelamentos posteriores
PENDENTES_POR_RODADA = 15   # consultas por chave por empresa a cada rodada (limite oficial: 20/h)
INTERVALO_PENDENTES_MIN = 65


class NotaBaseInvalida(Exception):
    pass


def configurar_serie(db: Session, empresa: Empresa, *, xml: bytes | None = None,
                     chave: str | None = None) -> SerieSaida:
    """Cadastra/atualiza a série a partir da nota-base (XML ou chave)."""
    if xml:
        try:
            info = parser.analisar(xml)
        except parser.XMLInvalido as e:
            raise NotaBaseInvalida(str(e)) from e
        if not isinstance(info, parser.DocInfo) or info.tipo not in ("nfe", "nfce"):
            raise NotaBaseInvalida("Envie o XML de uma NF-e ou NFC-e emitida pela empresa.")
        chave = info.chave
    try:
        k = decompor(chave or "")
    except ValueError as e:
        raise NotaBaseInvalida(str(e)) from e
    if k.cnpj != empresa.documento:
        raise NotaBaseInvalida("Esta nota não foi emitida por esta empresa (o CNPJ da chave é outro).")
    if k.modelo not in ("55", "65"):
        raise NotaBaseInvalida("A nota-base precisa ser NF-e (modelo 55) ou NFC-e (modelo 65).")

    serie = db.scalar(select(SerieSaida).where(SerieSaida.empresa_id == empresa.id,
                                               SerieSaida.modelo == k.modelo, SerieSaida.serie == k.serie))
    if serie is None:
        serie = SerieSaida(tenant_id=empresa.tenant_id, empresa_id=empresa.id, modelo=k.modelo, serie=k.serie)
        db.add(serie)
    if k.numero >= (serie.ultimo_numero or 0):
        serie.ultimo_numero, serie.ultimo_aamm, serie.tp_emis = k.numero, k.aamm, k.tp_emis
    serie.ativo, serie.lacunas = True, 0
    serie.proxima_varredura_em = agora()
    serie.ultimo_status = "Aguardando a primeira busca."
    if xml:
        ingestao.registrar_xml(db, empresa.tenant_id, xml, "upload", empresa)
    db.flush()
    return serie


def _registrar_descoberta(db: Session, empresa: Empresa, chave: str, sit: Situacao) -> None:
    k = decompor(chave)
    doc = db.scalar(select(Documento).where(Documento.empresa_id == empresa.id, Documento.chave == chave))
    emitido = None
    if sit.recebido_em:
        try:
            emitido = datetime.fromisoformat(sit.recebido_em)
        except ValueError:
            emitido = None
    if emitido is None:
        emitido = datetime(k.ano, k.mes, 1, tzinfo=_BR)
    situacao = sit.situacao if sit.existe else "autorizada"
    if doc is None:
        doc = Documento(
            tenant_id=empresa.tenant_id, empresa_id=empresa.id, tipo=MODELO_TIPO.get(k.modelo, "nfe"),
            chave=chave, modelo=k.modelo, serie=str(k.serie), numero=k.numero, emitido_em=emitido,
            papel="emitente", operacao="saida", tp_nf="1", emit_doc=empresa.documento,
            emit_nome=empresa.razao_social, emit_uf=empresa.uf, situacao=situacao,
            protocolo=sit.protocolo, completo=False, origem="saida", verificado_em=agora(),
        )
        db.add(doc)
    else:
        if sit.existe:
            doc.situacao = situacao
            doc.protocolo = doc.protocolo or sit.protocolo
        doc.verificado_em = agora()
    db.flush()
    for ev in sit.eventos:
        ingestao.registrar_xml(db, empresa.tenant_id, ev, "saida", empresa)
    if not doc.completo:
        pend = db.scalar(select(ChavePendente).where(ChavePendente.empresa_id == empresa.id,
                                                     ChavePendente.chave == chave))
        if pend is None:
            db.add(ChavePendente(tenant_id=empresa.tenant_id, empresa_id=empresa.id, chave=chave,
                                 origem="saida", ultimo_status="Aguardando o XML completo."))


class _Orcamento:
    def __init__(self, n: int):
        self.restante = n

    def gastar(self) -> bool:
        if self.restante <= 0:
            return False
        self.restante -= 1
        return True


def _descobrir_numero(gw: Gateway, empresa: Empresa, serie: SerieSaida, numero: int, aamm_palpite: str,
                      orc: _Orcamento) -> tuple[str, str | None, Situacao | None]:
    """Devolve (resultado, chave, situacao):
    achou | inexistente | sem_orcamento | bloqueio | nao_revela"""
    aamm_atual = datetime.now(_BR).strftime("%y%m")
    meses = meses_candidatos(aamm_palpite, aamm_atual, limite=4)
    if len(meses) == 4 and meses[-1] != aamm_atual:
        meses[-1] = aamm_atual
    i = 0
    while i < len(meses):
        if not orc.gastar():
            return "sem_orcamento", None, None
        candidata = chave_candidata(empresa.uf, meses[i], empresa.documento, serie.modelo, serie.serie,
                                    numero, serie.tp_emis or "1")
        sit = gw.situacao(candidata)
        if sit.consumo_indevido:
            return "bloqueio", None, sit
        if sit.chave_revelada:
            return "achou", sit.chave_revelada, None
        if sit.existe:  # acertou o código numérico por acaso
            return "achou", candidata, sit
        if sit.cstat == "217":
            # pode ser mês errado em alguns autorizadores: confirma com o mês atual
            if i < len(meses) - 1:
                i = len(meses) - 1
                continue
            return "inexistente", None, sit
        if sit.cstat == "561":
            i += 1
            continue
        if sit.cstat in ("562", "613"):
            return "nao_revela", None, sit
        return "erro", None, sit
    return "inexistente", None, None


def varrer_empresa(db: Session, empresa: Empresa) -> dict:
    """Uma rodada de varredura de todas as séries ativas da empresa."""
    s = get_settings()
    series = list(db.scalars(select(SerieSaida).where(
        SerieSaida.empresa_id == empresa.id, SerieSaida.ativo.is_(True))
        .order_by(SerieSaida.ultima_varredura_em)))
    if not series:
        return {"ok": True, "encontradas": 0}
    try:
        gw = abrir_para(db, empresa)
    except SemCertificado as e:
        for serie in series:
            serie.ultimo_status = str(e)[:500]
            serie.proxima_varredura_em = agora() + timedelta(hours=6)
        db.commit()
        return {"ok": False, "mensagem": str(e)}

    orc = _Orcamento(s.saida_consultas_por_hora)
    encontradas = 0
    bloqueado = False
    try:
        for serie in series:
            if bloqueado or orc.restante <= 0:
                serie.proxima_varredura_em = agora() + timedelta(minutes=65)
                continue
            achou, estado = _varrer_serie(db, empresa, serie, gw, orc)
            encontradas += achou
            bloqueado = estado == "bloqueio"
        if not bloqueado and orc.restante > 0:
            _reconferir(db, empresa, gw, orc)
    except ErroComunicacao as e:
        db.rollback()
        for serie in db.scalars(select(SerieSaida).where(SerieSaida.empresa_id == empresa.id)):
            serie.ultimo_status = f"Falha de comunicação: {e}"[:500]
            serie.proxima_varredura_em = agora() + timedelta(minutes=30)
    finally:
        gw.fechar()
        db.commit()
    return {"ok": True, "encontradas": encontradas}


def _varrer_serie(db: Session, empresa: Empresa, serie: SerieSaida, gw: Gateway, orc: _Orcamento) -> tuple[int, str]:
    numero = (serie.ultimo_numero or 0) + 1
    palpite = serie.ultimo_aamm or datetime.now(_BR).strftime("%y%m")
    lacunas, achadas, estado = 0, 0, "em_dia"
    serie.ultima_varredura_em = agora()

    while True:
        resultado, chave, sit = _descobrir_numero(gw, empresa, serie, numero, palpite, orc)
        if resultado == "achou" and chave:
            if sit is None or not sit.existe:
                if not orc.gastar():
                    estado = "sem_orcamento"
                    break
                sit = gw.situacao(chave)
                if sit.consumo_indevido:
                    estado = "bloqueio"
                    break
            _registrar_descoberta(db, empresa, chave, sit)
            serie.ultimo_numero, serie.ultimo_aamm = numero, chave[2:6]
            serie.encontradas = (serie.encontradas or 0) + 1
            palpite, lacunas = chave[2:6], 0
            achadas += 1
            numero += 1
            db.commit()
            continue
        if resultado == "inexistente":
            lacunas += 1
            if lacunas >= LACUNAS_PARA_PARAR:
                estado = "em_dia"
                break
            numero += 1
            continue
        estado = resultado
        if resultado in ("nao_revela", "erro") and sit is not None:
            serie.ultimo_status = (f"A SEFAZ respondeu {sit.cstat} sem informar a chave. "
                                   f"Use autXML, o agente local ou o upload para esta empresa.")[:500]
        break

    if estado == "em_dia":
        serie.ultimo_status = f"Em dia até a nota {serie.ultimo_numero}."
        serie.proxima_varredura_em = agora() + timedelta(minutes=INTERVALO_EM_DIA_MIN)
        resolver_alerta(db, empresa.tenant_id, f"saida:{serie.id}")
    elif estado == "sem_orcamento":
        serie.ultimo_status = f"Buscando… última nota encontrada: {serie.ultimo_numero}."
        serie.proxima_varredura_em = agora() + timedelta(minutes=65)
    elif estado == "bloqueio":
        serie.ultimo_status = "A SEFAZ pediu para aguardar (limite de consultas). Retomando em 2 horas."
        serie.proxima_varredura_em = agora() + timedelta(hours=2)
    else:
        serie.proxima_varredura_em = agora() + timedelta(hours=24)
        alertar(db, empresa.tenant_id, f"saida:{serie.id}", "saida",
                f"{empresa.nome}: não foi possível buscar as notas de saída da série {serie.serie} pela SEFAZ.",
                "aviso", empresa.id)
    serie.lacunas = lacunas
    db.commit()
    return achadas, estado


def _reconferir(db: Session, empresa: Empresa, gw: Gateway, orc: _Orcamento) -> None:
    """Reconsulta saídas autorizadas após alguns dias, para pegar cancelamentos."""
    limite_novo = agora() - timedelta(days=RECONFERIR_APOS_DIAS)
    limite_velho = agora() - timedelta(days=45)
    docs = db.scalars(select(Documento).where(
        Documento.empresa_id == empresa.id, Documento.operacao == "saida",
        Documento.tipo.in_(("nfe", "nfce")), Documento.situacao == "autorizada",
        Documento.emitido_em <= limite_novo, Documento.emitido_em >= limite_velho,
    ).order_by(Documento.emitido_em).limit(200))
    for doc in docs:
        if doc.verificado_em and doc.emitido_em and \
                aware(doc.verificado_em) >= aware(doc.emitido_em) + timedelta(days=RECONFERIR_APOS_DIAS):
            continue
        if not orc.gastar():
            break
        sit = gw.situacao(doc.chave)
        if sit.consumo_indevido:
            break
        doc.verificado_em = agora()
        if sit.existe:
            doc.situacao = sit.situacao
            for ev in sit.eventos:
                ingestao.registrar_xml(db, empresa.tenant_id, ev, "saida", empresa)
    db.commit()


def verificar_situacao(db: Session, empresa: Empresa, documentos: list[Documento], maximo: int = 50) -> list[dict]:
    """Autenticidade: confere na SEFAZ a situação atual das notas informadas."""
    gw = abrir_para(db, empresa)
    saida = []
    try:
        for doc in documentos[:maximo]:
            if doc.tipo not in ("nfe", "nfce") or len(doc.chave) != 44:
                continue
            sit = gw.situacao(doc.chave)
            if sit.consumo_indevido:
                saida.append({"chave": doc.chave, "situacao": "limite", "motivo": "Limite de consultas atingido."})
                break
            doc.verificado_em = agora()
            if sit.existe:
                doc.situacao = sit.situacao
                for ev in sit.eventos:
                    ingestao.registrar_xml(db, empresa.tenant_id, ev, "saida", empresa)
            saida.append({"chave": doc.chave, "situacao": sit.situacao, "motivo": sit.motivo})
    finally:
        gw.fechar()
        db.commit()
    return saida


def numeros_faltantes(db: Session, empresa: Empresa, modelo: str, serie: int,
                      inicio: int | None = None, fim: int | None = None) -> list[int]:
    """Quebras de sequência numérica nas notas de saída conhecidas."""
    q = select(Documento.numero).where(
        Documento.empresa_id == empresa.id, Documento.papel == "emitente",
        Documento.modelo == modelo, Documento.serie == str(serie), Documento.numero.is_not(None))
    numeros = sorted({n for n in db.scalars(q) if n})
    if not numeros:
        return []
    ini, final = inicio or numeros[0], fim or numeros[-1]
    existentes = set(numeros)
    return [n for n in range(ini, final + 1) if n not in existentes][:5000]


# ---------------- XML completo das notas já localizadas ----------------

_STATUS_PENDENTE = {
    "641": "A SEFAZ não entrega a nota ao próprio emitente. O XML chega pelo autXML, pelo programa de envio ou por upload.",
    "632": "Nota com mais de 90 dias: a SEFAZ não disponibiliza mais o XML por este canal.",
    "640": "O certificado usado não tem permissão para baixar esta nota.",
    "653": "Nota cancelada: a SEFAZ não disponibiliza o XML.",
    "654": "Nota denegada: a SEFAZ não disponibiliza o XML.",
}


def baixar_pendentes(db: Session, empresa: Empresa, maximo: int = PENDENTES_POR_RODADA) -> dict:
    """Tenta obter o XML completo das notas localizadas na varredura (consulta por chave oficial).

    Respeita o limite de consultas por hora, para de insistir quando a SEFAZ recusa
    (641/656) e registra em cada chave o motivo, para a tela mostrar o que falta.
    """
    agora_ = agora()
    limite = agora_ + timedelta(minutes=30)  # inclui as reservadas há pouco pelo worker
    pendentes = [p for p in db.scalars(select(ChavePendente).where(
        ChavePendente.empresa_id == empresa.id, ChavePendente.resolvida.is_(False))
        .order_by(ChavePendente.tentativas, ChavePendente.id))
        if p.proxima_tentativa_em is None or aware(p.proxima_tentativa_em) <= limite]
    res = {"tentadas": 0, "baixadas": 0, "motivo": "", "portal": None}
    if not pendentes:
        return res
    # UFs da SVRS com certificado próprio: o XML vem da página de download do portal da SVRS.
    if svrs.disponivel(db, empresa):
        via_portal = [p for p in pendentes if svrs.atende(empresa, p.chave)]
        if via_portal:
            portal = svrs.baixar_pendentes(db, empresa, via_portal, maximo)
            res.update(tentadas=portal["tentadas"], baixadas=portal["baixadas"], motivo=portal["motivo"],
                       portal=portal)
            ids = {p.id for p in via_portal}
            pendentes = [p for p in pendentes if p.id not in ids]
            if not pendentes:
                db.commit()
                return res
    proxima_rodada = agora_ + timedelta(minutes=INTERVALO_PENDENTES_MIN)
    try:
        gw = abrir_para(db, empresa)
    except SemCertificado as e:
        for p in pendentes:
            p.proxima_tentativa_em = agora_ + timedelta(hours=6)
        db.commit()
        res["motivo"] = str(e)
        return res
    tratadas: set[int] = set()
    try:
        for p in pendentes[:maximo]:
            try:
                ret = gw.dist_chave(empresa.documento, empresa.uf, p.chave)
            except ErroComunicacao as e:
                res["motivo"] = str(e)
                break
            res["tentadas"] += 1
            p.tentativas = (p.tentativas or 0) + 1
            tratadas.add(p.id)
            if ret.docs:
                for d in ret.docs:
                    ingestao.registrar_xml(db, empresa.tenant_id, d.xml, "saida", empresa, d.nsu)
                db.flush()
                if p.resolvida:
                    res["baixadas"] += 1
                    p.ultimo_status = "XML baixado."
                else:
                    p.ultimo_status = "A SEFAZ devolveu só o resumo desta nota."
                    p.proxima_tentativa_em = agora_ + timedelta(days=1)
                continue
            cstat = ret.cstat or ""
            if ret.consumo_indevido:  # 656: limite de consultas atingido
                tratadas.discard(p.id)
                p.tentativas -= 1
                res["motivo"] = "Limite de consultas da SEFAZ atingido."
                break
            p.ultimo_status = (_STATUS_PENDENTE.get(cstat) or f"{cstat} {ret.motivo}".strip())[:500]
            if cstat == "641":
                # A recusa vale para o CNPJ: não gasta as consultas das demais chaves agora.
                for outro in pendentes:
                    outro.ultimo_status = p.ultimo_status
                    outro.proxima_tentativa_em = agora_ + timedelta(days=7)
                    tratadas.add(outro.id)
                res["motivo"] = p.ultimo_status
                break
            if cstat in ("632", "653", "654"):
                p.proxima_tentativa_em = agora_ + timedelta(days=365)
            else:
                p.proxima_tentativa_em = agora_ + timedelta(days=min(p.tentativas, 7))
    finally:
        gw.fechar()
    for p in pendentes:
        if p.id not in tratadas and not p.resolvida:
            p.proxima_tentativa_em = proxima_rodada
    db.commit()
    return res
