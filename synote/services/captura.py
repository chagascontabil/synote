"""Captura automática de documentos recebidos (NF-e, CT-e) e NFS-e.

Cada empresa tem um cursor (NSU) por serviço. As regras de consumo da SEFAZ
são respeitadas aqui: após fila vazia só se consulta de novo depois de 1 hora,
e uma rejeição 656 (consumo indevido) suspende as consultas daquele CNPJ.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware
from ..fiscal.eventos import MANIFESTACOES, PRAZO_CIENCIA_DIAS, PRAZO_CONCLUSIVA_DIAS
from ..fiscal.gateway import Gateway, abrir_gateway
from ..fiscal.soap import ErroComunicacao
from ..models import ConsultaLog, ControleNSU, Documento, Empresa, Evento, Tenant, Usuario
from . import certificados, ingestao
from .registro import alertar, auditar, resolver_alerta

log = logging.getLogger("synote.captura")
_BR_TZ = timezone(timedelta(hours=-3))

MAX_LOTES_POR_EXECUCAO = 40  # 40 x 50 = até 2.000 documentos por rodada
SERVICOS = {"nfe": "NF-e", "cte": "CT-e", "nfse": "NFS-e", "sc": "NF-e (SEF/SC)", "spnfce": "NFC-e (SEFAZ/SP)"}
# Serviços estaduais: UF atendida e intervalo mínimo entre consultas depois de ficar em dia (minutos)
ESTADUAIS = {"sc": ("SC", 12 * 60 + 10), "spnfce": ("SP", 6 * 60)}
SP_NFCE_DIAS = 99            # a SEFAZ/SP entrega NFC-e de até 100 dias
SP_NFCE_POR_RODADA = 300     # downloads por rodada (o serviço limita requisições por minuto)


class SemCertificado(Exception):
    pass


def controle_de(db: Session, empresa: Empresa, servico: str) -> ControleNSU:
    c = db.scalar(select(ControleNSU).where(ControleNSU.empresa_id == empresa.id,
                                            ControleNSU.servico == servico))
    if c is None:
        c = ControleNSU(tenant_id=empresa.tenant_id, empresa_id=empresa.id, servico=servico)
        db.add(c)
        db.flush()
    return c


def abrir_para(db: Session, empresa: Empresa) -> Gateway:
    cert = certificados.certificado_da_empresa(db, empresa)
    if cert is None:
        if get_settings().sefaz_simulado:
            return abrir_gateway(None)
        alertar(db, empresa.tenant_id, f"cert-ausente:{empresa.id}", "certificado",
                f"{empresa.nome} está sem certificado digital válido. A captura está parada.",
                "erro", empresa.id)
        raise SemCertificado(f"{empresa.nome}: sem certificado digital válido.")
    return abrir_gateway(certificados.abrir(cert))


def _adiar(controle: ControleNSU, minutos: float) -> None:
    controle.proxima_consulta_em = agora() + timedelta(minutes=minutos)


def registrar_consulta(db: Session, empresa: Empresa, servico: str, inicio: float, ok: bool,
                       cstat: str | None, mensagem: str | None, total: ingestao.Resultado | None = None) -> None:
    """Guarda a rodada no histórico de consultas, visível ao usuário em Captura."""
    db.add(ConsultaLog(
        tenant_id=empresa.tenant_id, empresa_id=empresa.id, servico=servico[:10],
        duracao_ms=int((time.monotonic() - inicio) * 1000), ok=ok, cstat=(cstat or "")[:10] or None,
        mensagem=(mensagem or "")[:500] or None,
        novos=total.novos if total else 0, atualizados=total.atualizados if total else 0,
        eventos=total.eventos if total else 0))


def capturar(db: Session, empresa: Empresa, servico: str) -> dict:
    """Executa uma rodada de captura. Faz commit a cada lote."""
    s = get_settings()
    inicio = time.monotonic()
    controle = controle_de(db, empresa, servico)
    total = ingestao.Resultado()
    try:
        gw = abrir_para(db, _titular_do_certificado(db, empresa, servico))
    except SemCertificado as e:
        controle.ultimo_motivo, controle.ultimo_cstat = str(e), "cert"
        _adiar(controle, 360)
        registrar_consulta(db, empresa, servico, inicio, False, "cert", str(e))
        db.commit()
        return {"ok": False, "mensagem": str(e)}
    except Exception as e:  # certificado ilegível etc.
        controle.ultimo_motivo, controle.ultimo_cstat = f"Certificado: {e}"[:500], "cert"
        _adiar(controle, 360)
        registrar_consulta(db, empresa, servico, inicio, False, "cert", f"Certificado: {e}")
        db.commit()
        return {"ok": False, "mensagem": str(e)}

    mensagem = ""
    try:
        if servico == "nfse":
            mensagem = _rodada_nfse(db, empresa, controle, gw, total)
        elif servico == "sc":
            mensagem = _rodada_sc(db, empresa, controle, gw, total)
        elif servico == "spnfce":
            mensagem = _rodada_sp_nfce(db, empresa, controle, gw, total)
        else:
            mensagem = _rodada_distribuicao(db, empresa, controle, gw, servico, total)
        controle.erros_seguidos = 0
        resolver_alerta(db, empresa.tenant_id, f"captura:{empresa.id}:{servico}")
        if servico == "nfe" and total.resumos and empresa.manifestacao_auto == "ciencia":
            _ciencia_automatica(db, empresa, gw, total.resumos)
    except ErroComunicacao as e:
        db.rollback()
        controle = controle_de(db, empresa, servico)
        controle.erros_seguidos = (controle.erros_seguidos or 0) + 1
        controle.ultimo_motivo, controle.ultimo_cstat = str(e)[:500], "rede"
        controle.ultima_consulta_em = agora()
        _adiar(controle, min(15 * controle.erros_seguidos, 240))
        if controle.erros_seguidos >= 4:
            alertar(db, empresa.tenant_id, f"captura:{empresa.id}:{servico}", "captura",
                    f"{empresa.nome}: falha repetida na captura de {SERVICOS[servico]} — {str(e)[:200]}",
                    "erro", empresa.id)
        mensagem = str(e)
    finally:
        gw.fechar()
        db.commit()
    bom = controle.ultimo_cstat not in ("rede", "cert") and (controle.erros_seguidos or 0) == 0
    registrar_consulta(db, empresa, servico, inicio, bom, controle.ultimo_cstat, mensagem, total)
    db.commit()
    return {"ok": controle.ultimo_cstat not in ("rede", "cert"), "mensagem": mensagem,
            "novos": total.novos, "atualizados": total.atualizados, "eventos": total.eventos}


def _rodada_distribuicao(db: Session, empresa: Empresa, controle: ControleNSU, gw: Gateway,
                         familia: str, total: ingestao.Resultado) -> str:
    s = get_settings()
    for _ in range(MAX_LOTES_POR_EXECUCAO):
        ret = gw.dist_nsu(familia, empresa.documento, empresa.uf, controle.ult_nsu)
        controle.ultima_consulta_em = agora()
        controle.ultimo_cstat, controle.ultimo_motivo = ret.cstat, ret.motivo[:500]

        if ret.consumo_indevido:
            # A SEFAZ devolve o último NSU válido; aguardar 1h sem consultar.
            if int(ret.ult_nsu or 0) > int(controle.ult_nsu or 0):
                controle.ult_nsu = ret.ult_nsu
            _adiar(controle, 75)
            db.commit()
            return "A SEFAZ pediu para aguardar 1 hora (limite de consultas)."

        if ret.cstat not in ("137", "138"):
            controle.erros_seguidos = (controle.erros_seguidos or 0) + 1
            _adiar(controle, 360)
            alertar(db, empresa.tenant_id, f"captura:{empresa.id}:{familia}", "captura",
                    f"{empresa.nome}: a SEFAZ recusou a consulta de {SERVICOS[familia]} "
                    f"({ret.cstat} — {ret.motivo[:200]}).", "erro", empresa.id)
            db.commit()
            return f"{ret.cstat} — {ret.motivo}"

        for d in ret.docs:
            r = ingestao.registrar_xml(db, empresa.tenant_id, d.xml, "distdfe", empresa, d.nsu)
            total.somar(r)
        if int(ret.ult_nsu or 0) > int(controle.ult_nsu or 0):
            controle.ult_nsu = ret.ult_nsu
        if int(ret.max_nsu or 0) > 0:
            controle.max_nsu = ret.max_nsu
        controle.total_docs = (controle.total_docs or 0) + len(ret.docs)

        if ret.fila_vazia:
            _adiar(controle, s.captura_intervalo_minutos)
            db.commit()
            return "Captura em dia."
        db.commit()
    _adiar(controle, 2)  # ainda há fila: continua na próxima passada
    db.commit()
    return "Há mais documentos na fila; a captura continua em instantes."


def escritorio_de(db: Session, tenant_id: int) -> Empresa | None:
    """Empresa cadastrada como o próprio escritório contábil (CNPJ do escritório)."""
    cnpj = db.scalar(select(Tenant.documento).where(Tenant.id == tenant_id))
    if not cnpj:
        return None
    return db.scalar(select(Empresa).where(Empresa.tenant_id == tenant_id, Empresa.documento == cnpj))


def _titular_do_certificado(db: Session, empresa: Empresa, servico: str) -> Empresa:
    """A SEF/SC atende o contabilista: a consulta usa o certificado do escritório."""
    if servico == "sc":
        escritorio = escritorio_de(db, empresa.tenant_id)
        if escritorio is None:
            raise SemCertificado("Marque qual empresa é o escritório contábil e envie o certificado dela.")
        return escritorio
    return empresa


def agendar_estaduais(db: Session) -> int:
    """Cria o controle dos serviços estaduais para as empresas das UF atendidas."""
    criados = 0
    for servico, (uf, _) in ESTADUAIS.items():
        ja = select(ControleNSU.empresa_id).where(ControleNSU.servico == servico)
        for emp in db.scalars(select(Empresa).where(Empresa.uf == uf, Empresa.ativo.is_(True),
                                                    Empresa.capt_saida.is_(True), Empresa.id.not_in(ja))):
            db.add(ControleNSU(tenant_id=emp.tenant_id, empresa_id=emp.id, servico=servico,
                               proxima_consulta_em=agora()))
            criados += 1
    return criados


def _rodada_sc(db: Session, empresa: Empresa, controle: ControleNSU, gw: Gateway,
               total: ingestao.Resultado) -> str:
    """NF-e emitidas e recebidas pelo serviço de distribuição da SEF/SC (lotes de 50)."""
    espera = ESTADUAIS["sc"][1]
    for _ in range(MAX_LOTES_POR_EXECUCAO):
        ret = gw.sc_distribuicao(empresa.documento, controle.ult_nsu)
        controle.ultima_consulta_em = agora()
        controle.ultimo_cstat, controle.ultimo_motivo = ret.cstat, ret.motivo[:500]
        if ret.cstat == "117":
            _adiar(controle, espera)
            db.commit()
            return "Captura em dia."
        if ret.cstat == "110":  # em reprocessamento: a SEF/SC pede 1 hora
            _adiar(controle, 65)
            db.commit()
            return ret.motivo
        if ret.cstat != "118":
            # 657 = bloqueio por excesso; 8002 = o escritório não é o contabilista deste CNPJ
            _adiar(controle, 24 * 60 if ret.cstat == "8002" else espera)
            if ret.cstat == "8002":
                controle.ultimo_motivo = "A SEF/SC não reconhece o escritório como contabilista desta empresa."
            db.commit()
            return controle.ultimo_motivo
        for d in ret.docs:
            total.somar(ingestao.registrar_xml(db, empresa.tenant_id, d.xml, "sefsc", empresa, d.nsu))
        if int(ret.ult_nsu or 0) > int(controle.ult_nsu or 0):
            controle.ult_nsu = ret.ult_nsu
        controle.total_docs = (controle.total_docs or 0) + len(ret.docs)
        db.commit()
        if len(ret.docs) < 50:
            _adiar(controle, espera)
            db.commit()
            return "Captura em dia."
    _adiar(controle, 2)
    db.commit()
    return "Há mais documentos na fila; a captura continua em instantes."


def _rodada_sp_nfce(db: Session, empresa: Empresa, controle: ControleNSU, gw: Gateway,
                    total: ingestao.Resultado) -> str:
    """NFC-e emitidas: lista as chaves do período e baixa o XML das que faltam no cofre."""
    from datetime import datetime

    agora_ = agora()
    piso = agora_ - timedelta(days=SP_NFCE_DIAS)
    inicio = piso
    if controle.ult_nsu and controle.ult_nsu != "0":
        try:
            inicio = max(piso, aware(datetime.fromisoformat(controle.ult_nsu)))
        except ValueError:
            inicio = piso
    lista = gw.sp_nfce_chaves(inicio.astimezone(_BR_TZ).replace(tzinfo=None))
    controle.ultima_consulta_em = agora_
    controle.ultimo_cstat, controle.ultimo_motivo = lista.cstat, lista.motivo[:500]
    if not lista.ok:
        _adiar(controle, 75 if lista.cstat == "656" else 360)
        db.commit()
        return lista.motivo
    tenho = set(db.scalars(select(Documento.chave).where(
        Documento.empresa_id == empresa.id, Documento.chave.in_(lista.chaves), Documento.completo.is_(True)))) \
        if lista.chaves else set()
    faltam = [c for c in lista.chaves if c not in tenho]
    baixadas = 0
    for chave in faltam[:SP_NFCE_POR_RODADA]:
        ret = gw.sp_nfce_xml(chave)
        if ret.cstat == "656":
            controle.ultimo_cstat, controle.ultimo_motivo = ret.cstat, ret.motivo[:500]
            _adiar(controle, 75)
            db.commit()
            return "A SEFAZ/SP pediu para aguardar (limite de consultas)."
        if ret.nota:
            total.somar(ingestao.registrar_xml(db, empresa.tenant_id, ret.nota, "sefsp", empresa))
            baixadas += 1
        for ev in ret.eventos:
            total.somar(ingestao.registrar_xml(db, empresa.tenant_id, ev, "sefsp", empresa))
        if baixadas % 25 == 0:
            db.commit()
    controle.total_docs = (controle.total_docs or 0) + baixadas
    pendentes = len(faltam) > SP_NFCE_POR_RODADA
    if not pendentes:
        # avança o ponto de partida: última emissão devolvida (lista incompleta) ou o momento desta consulta
        marco = lista.ultima_emissao if lista.incompleta and lista.ultima_emissao else agora_.isoformat()
        controle.ult_nsu = marco[:19]
    _adiar(controle, 2 if (pendentes or lista.incompleta) else ESTADUAIS["spnfce"][1])
    db.commit()
    return "Há mais notas a baixar; a captura continua em instantes." if (pendentes or lista.incompleta) \
        else "Captura em dia."


def _rodada_nfse(db: Session, empresa: Empresa, controle: ControleNSU, gw: Gateway,
                 total: ingestao.Resultado) -> str:
    s = get_settings()
    cert = certificados.certificado_da_empresa(db, empresa)
    outro_cnpj = empresa.documento if (cert is not None and cert.documento != empresa.documento) else None
    for _ in range(MAX_LOTES_POR_EXECUCAO):
        ret = gw.nfse_nsu(controle.ult_nsu, outro_cnpj)
        controle.ultima_consulta_em = agora()
        if ret.status == "erro":
            controle.ultimo_cstat, controle.ultimo_motivo = ret.codigo or "erro", ret.mensagem[:500]
            _adiar(controle, 360)
            db.commit()
            return ret.mensagem
        novos = [d for d in ret.docs if int(d.nsu) > int(controle.ult_nsu or 0)]
        controle.ultimo_cstat = "ok"
        controle.ultimo_motivo = "Documentos localizados." if novos else "Nenhum documento novo."
        if not novos:
            _adiar(controle, s.captura_intervalo_minutos)
            db.commit()
            return "Captura em dia."
        for d in sorted(novos, key=lambda x: int(x.nsu)):
            total.somar(ingestao.registrar_xml(db, empresa.tenant_id, d.xml, "adn", empresa, d.nsu))
            controle.ult_nsu = d.nsu
        controle.total_docs = (controle.total_docs or 0) + len(novos)
        db.commit()
    _adiar(controle, 2)
    db.commit()
    return "Há mais documentos na fila; a captura continua em instantes."


def _ciencia_automatica(db: Session, empresa: Empresa, gw: Gateway, resumos: list[tuple[int, str]]) -> None:
    limite = agora() - timedelta(days=PRAZO_CIENCIA_DIAS)
    chaves = [ch for emp_id, ch in resumos if emp_id == empresa.id]
    if not chaves:
        return
    docs = list(db.scalars(select(Documento).where(
        Documento.empresa_id == empresa.id, Documento.chave.in_(chaves), Documento.completo.is_(False),
        Documento.manifestacao == "", Documento.situacao == "autorizada")))
    docs = [d for d in docs if d.emitido_em is None or aware(d.emitido_em) >= limite]
    for i in range(0, len(docs), 20):
        lote = docs[i:i + 20]
        try:
            resultados = gw.manifestar(empresa.documento, [d.chave for d in lote], "ciencia")
        except ErroComunicacao as e:
            log.warning("Ciência automática falhou para %s: %s", empresa.documento, e)
            return
        _aplicar_manifestacao(db, empresa, lote, resultados, "ciencia")
        db.commit()


def _anotar_manifestacao(db: Session, empresa: Empresa, chave: str, tipo: str, protocolo: str | None) -> None:
    """Registra a manifestação no histórico da nota quando a SEFAZ não devolve o XML do evento."""
    tp_evento = MANIFESTACOES[tipo][0]
    descricao = {"ciencia": "Ciência da operação", "confirmada": "Confirmação da operação",
                 "desconhecida": "Desconhecimento da operação", "nao_realizada": "Operação não realizada"}[tipo]
    existe = db.scalar(select(Evento.id).where(Evento.empresa_id == empresa.id, Evento.chave == chave,
                                               Evento.tp_evento == tp_evento, Evento.n_seq == 1))
    if existe is None:
        db.add(Evento(tenant_id=empresa.tenant_id, empresa_id=empresa.id, chave=chave, tp_evento=tp_evento,
                      n_seq=1, descricao=descricao, ocorrido_em=agora(), protocolo=(protocolo or "")[:20] or None,
                      autor_doc=empresa.documento[:14], origem="synote"))


def _aplicar_manifestacao(db: Session, empresa: Empresa, docs: list[Documento], resultados, tipo: str) -> list[dict]:
    por_chave = {r.chave: r for r in resultados}
    saida = []
    for d in docs:
        r = por_chave.get(d.chave)
        if r is None:
            continue
        if r.ok:
            d.manifestacao = tipo
            if r.xml_proc:
                ingestao.registrar_xml(db, empresa.tenant_id, r.xml_proc, "synote", empresa)
            elif r.cstat != "573":
                _anotar_manifestacao(db, empresa, d.chave, tipo, r.protocolo)
        saida.append({"chave": d.chave, "ok": r.ok, "cstat": r.cstat, "motivo": r.motivo})
    return saida


def manifestar(db: Session, empresa: Empresa, documentos: list[Documento], tipo: str,
               justificativa: str = "", usuario: Usuario | None = None, ip: str | None = None) -> list[dict]:
    """Manifestação do destinatário solicitada pelo usuário."""
    if tipo not in MANIFESTACOES:
        raise ValueError("Tipo de manifestação inválido.")
    documentos = [d for d in documentos if d.empresa_id == empresa.id and d.tipo == "nfe"
                  and d.papel == "destinatario"]
    if not documentos:
        return []
    gw = abrir_para(db, empresa)
    saida: list[dict] = []
    try:
        for i in range(0, len(documentos), 20):
            lote = documentos[i:i + 20]
            resultados = gw.manifestar(empresa.documento, [d.chave for d in lote], tipo, justificativa)
            saida += _aplicar_manifestacao(db, empresa, lote, resultados, tipo)
    finally:
        gw.fechar()
    # Após a manifestação o XML completo é liberado: antecipa a próxima consulta,
    # sem violar o intervalo mínimo de 1 hora da SEFAZ.
    if any(x["ok"] for x in saida):
        c = controle_de(db, empresa, "nfe")
        minimo = aware(c.ultima_consulta_em) + timedelta(minutes=61) if c.ultima_consulta_em else agora()
        if c.proxima_consulta_em is None or aware(c.proxima_consulta_em) > minimo:
            c.proxima_consulta_em = max(minimo, agora())
    auditar(db, f"manifestacao.{tipo}", usuario=usuario, tenant_id=empresa.tenant_id, ip=ip,
            alvo=f"empresa:{empresa.id}", detalhes={"quantidade": len(saida),
                                                    "ok": sum(1 for x in saida if x["ok"])})
    db.commit()
    return saida


def prazo_manifestacao(doc: Documento) -> dict:
    """Dias restantes para ciência e para manifestação conclusiva."""
    if doc.emitido_em is None:
        return {"ciencia": None, "conclusiva": None}
    idade = (agora() - aware(doc.emitido_em)).days
    return {"ciencia": PRAZO_CIENCIA_DIAS - idade, "conclusiva": PRAZO_CONCLUSIVA_DIAS - idade}


def baixar_por_chave(db: Session, empresa: Empresa, chave: str) -> dict:
    """Baixa a NF-e completa pela chave (destinatário/transportador/autXML; até 90 dias)."""
    gw = abrir_para(db, empresa)
    try:
        ret = gw.dist_chave(empresa.documento, empresa.uf, chave)
    finally:
        gw.fechar()
    if ret.docs:
        total = ingestao.Resultado()
        for d in ret.docs:
            total.somar(ingestao.registrar_xml(db, empresa.tenant_id, d.xml, "chave", empresa, d.nsu))
        db.commit()
        return {"ok": True, "mensagem": "XML baixado.", "novos": total.novos + total.atualizados}
    explicacao = {
        "641": "A SEFAZ não entrega a nota ao próprio emitente por este serviço.",
        "640": "Este CNPJ não tem permissão para baixar esta nota.",
        "632": "Nota emitida há mais de 90 dias: fora do prazo de download.",
        "653": "Nota cancelada: download indisponível.",
        "654": "Nota denegada: download indisponível.",
        "656": "Limite de consultas por hora atingido. Tente novamente em 1 hora.",
        "137": "Nenhum documento localizado para esta chave.",
    }.get(ret.cstat, f"{ret.cstat} — {ret.motivo}")
    return {"ok": False, "mensagem": explicacao, "cstat": ret.cstat}


def agendar_agora(db: Session, empresa: Empresa, servico: str) -> bool:
    """Pede uma captura imediata, se o intervalo mínimo da SEFAZ já passou."""
    c = controle_de(db, empresa, servico)
    minimo = (aware(c.ultima_consulta_em) + timedelta(minutes=61)) if c.ultima_consulta_em else None
    if c.ultimo_cstat in ("137", "138", "656", "ok") and minimo and minimo > agora() \
            and int(c.ult_nsu or 0) >= int(c.max_nsu or 0):
        return False
    c.proxima_consulta_em = agora()
    return True
