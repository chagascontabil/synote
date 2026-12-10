"""XML das notas emitidas pelas UFs autorizadas pela SVRS (Sergipe e demais).

As chaves vêm da localização por série (``saida``) e ficam em ``ChavePendente``.
Para a empresa com certificado A1 próprio, cada chave é baixada na página
"Download XML" do portal da SVRS (``fiscal.svrs_portal``) e gravada pelo fluxo
normal de ingestão, depois de conferir a chave e o CNPJ do emitente.

Respeito ao portal: teto de downloads por CNPJ/hora (``SYNOTE_SVRS_DOWNLOADS_POR_HORA``),
intervalo mínimo entre requisições, pausa de 6 h ao receber 403/429/bloqueio e
suspensão de 24 h, com aviso ao usuário, se o portal pedir verificação humana.
Nenhuma tentativa é repetida em laço: o que falha fica para a próxima rodada.

O estado do canal fica no ``ControleNSU`` de serviço ``svrs`` (sem agendamento
próprio: ``proxima_consulta_em`` fica vazio):
``ult_nsu`` = suspenso até (ISO), ``max_nsu`` = início da janela de 1 hora (ISO),
``total_docs`` = notas consultadas nessa janela.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware
from ..fiscal import svrs_portal
from ..fiscal.chave import CODIGO_UF
from ..fiscal.soap import ErroComunicacao
from ..fiscal.ufs import autorizada_pela_svrs
from ..models import ChavePendente, ControleNSU, Empresa
from . import certificados, ingestao
from .captura import SemCertificado, abrir_para, controle_de
from .registro import alertar, resolver_alerta

log = logging.getLogger("synote.svrs")

SERVICO = "svrs"
SUSPENSAO_DESAFIO = timedelta(hours=24)
SUSPENSAO_BLOQUEIO = timedelta(hours=6)
INTERVALO_RODADA = timedelta(minutes=65)
AVISO_DESAFIO = ("O portal da SVRS pediu verificação humana; o XML dessas notas precisa vir pelo "
                 "programa de envio ou upload.")


def atende(empresa: Empresa, chave: str) -> bool:
    """A chave é de nota emitida pela empresa e autorizada pela SVRS (NF-e ou NFC-e)?"""
    if len(chave or "") != 44 or not chave.isdigit():
        return False
    uf = CODIGO_UF.get(chave[:2], "")
    return chave[6:20] == empresa.documento and autorizada_pela_svrs(uf, chave[20:22])


def disponivel(db: Session, empresa: Empresa) -> bool:
    """Canal ligado e empresa com certificado A1 próprio (mesma raiz de CNPJ)."""
    if not get_settings().svrs_download or len(empresa.documento or "") != 14:
        return False
    cert = certificados.certificado_da_empresa(db, empresa)
    return cert is not None and (cert.documento or "")[:8] == empresa.documento[:8]


def _data(valor: str | None) -> datetime | None:
    if not valor or valor == "0":
        return None
    try:
        return aware(datetime.fromisoformat(valor))
    except ValueError:
        return None


def _iso(momento: datetime) -> str:
    return momento.replace(microsecond=0, tzinfo=None).isoformat()


def controle(db: Session, empresa: Empresa) -> ControleNSU:
    c = controle_de(db, empresa, SERVICO)
    c.proxima_consulta_em = None  # o canal anda junto com a fila de pendentes
    return c


def suspenso_ate(c: ControleNSU) -> datetime | None:
    ate = _data(c.ult_nsu)
    return ate if ate and ate > agora() else None


def _suspender(c: ControleNSU, duracao: timedelta, cstat: str, motivo: str,
               pendentes: list[ChavePendente]) -> datetime:
    ate = agora() + duracao
    c.ult_nsu = _iso(ate)
    c.ultimo_cstat, c.ultimo_motivo = cstat, motivo[:500]
    for p in pendentes:
        if not p.resolvida:
            p.proxima_tentativa_em = ate
    return ate


def baixar_pendentes(db: Session, empresa: Empresa, pendentes: list[ChavePendente], maximo: int) -> dict:
    """Uma rodada de downloads no portal. Não faz commit (quem chama faz)."""
    s = get_settings()
    res = {"tentadas": 0, "baixadas": 0, "motivo": "", "cstat": None, "ok": True,
           "total": ingestao.Resultado()}
    c = controle(db, empresa)
    agora_ = agora()

    ate = suspenso_ate(c)
    if ate is not None:
        for p in pendentes:
            p.proxima_tentativa_em = ate
        res.update(motivo=c.ultimo_motivo or "Portal da SVRS em pausa.", cstat=c.ultimo_cstat, suspenso=True)
        return res

    inicio_janela = _data(c.max_nsu)
    if inicio_janela is None or agora_ - inicio_janela >= timedelta(hours=1):
        inicio_janela = agora_
        c.max_nsu, c.total_docs = _iso(agora_), 0
    cota = s.svrs_downloads_por_hora - (c.total_docs or 0)
    if cota <= 0:
        retomar = inicio_janela + timedelta(hours=1, minutes=1)
        for p in pendentes:
            p.proxima_tentativa_em = retomar
        res.update(motivo=f"Limite de {s.svrs_downloads_por_hora} downloads por hora no portal da SVRS atingido.",
                   cstat="limite")
        return res

    try:
        gw = abrir_para(db, empresa)
    except SemCertificado as e:
        res.update(motivo=str(e), cstat="cert", ok=False)
        for p in pendentes:
            p.proxima_tentativa_em = agora_ + timedelta(hours=6)
        return res

    tratadas: set[int] = set()
    try:
        for p in pendentes[:min(maximo, cota)]:
            c.total_docs = (c.total_docs or 0) + 1
            c.ultima_consulta_em = agora()
            res["tentadas"] += 1
            p.tentativas = (p.tentativas or 0) + 1
            tratadas.add(p.id)
            try:
                xml = gw.svrs_xml(p.chave)
                svrs_portal.validar_xml(xml, p.chave, empresa.documento)
            except svrs_portal.DesafioHumano as e:
                log.warning("Portal SVRS pediu verificação humana (empresa %s): %s", empresa.documento, e)
                _suspender(c, SUSPENSAO_DESAFIO, "desafio", AVISO_DESAFIO, pendentes)
                for outra in pendentes:
                    outra.ultimo_status = AVISO_DESAFIO
                alertar(db, empresa.tenant_id, f"svrs:{empresa.id}", "saida",
                        f"{empresa.nome}: {AVISO_DESAFIO}", "aviso", empresa.id)
                res.update(motivo=AVISO_DESAFIO, cstat="desafio", ok=False)
                return res
            except svrs_portal.CertificadoRecusado as e:
                _suspender(c, SUSPENSAO_DESAFIO, "cert", str(e), pendentes)
                alertar(db, empresa.tenant_id, f"svrs:{empresa.id}", "saida",
                        f"{empresa.nome}: o portal da SVRS recusou o certificado digital. O XML das notas "
                        "emitidas precisa vir pelo programa de envio ou upload.", "aviso", empresa.id)
                res.update(motivo=str(e), cstat="cert", ok=False)
                return res
            except svrs_portal.BloqueioPortal as e:
                _suspender(c, SUSPENSAO_BLOQUEIO, "bloqueio", f"{e} Retomando em 6 horas.", pendentes)
                res.update(motivo=c.ultimo_motivo, cstat="bloqueio", ok=False)
                return res
            except svrs_portal.XMLRecusado as e:
                p.ultimo_status = str(e)[:500]
                p.proxima_tentativa_em = agora_ + timedelta(days=7)
                res.update(motivo=str(e), cstat="xml")
                continue
            except svrs_portal.ErroPortal as e:
                if e.sistemico:
                    _suspender(c, SUSPENSAO_DESAFIO, "portal", str(e), pendentes)
                    res.update(motivo=str(e), cstat="portal", ok=False)
                    return res
                p.ultimo_status = f"Portal da SVRS: {e}"[:500]
                p.proxima_tentativa_em = agora_ + timedelta(days=min(p.tentativas, 7))
                res.update(motivo=str(e), cstat="recusa")
                continue
            except ErroComunicacao as e:
                c.ultimo_cstat, c.ultimo_motivo = "rede", str(e)[:500]
                p.proxima_tentativa_em = agora_ + INTERVALO_RODADA
                res.update(motivo=str(e), cstat="rede", ok=False)
                break
            r = ingestao.registrar_xml(db, empresa.tenant_id, xml, "svrs", empresa)
            if r.erros:
                p.ultimo_status = f"XML recusado na gravação: {r.erros[0]}"[:500]
                p.proxima_tentativa_em = agora_ + timedelta(days=7)
                continue
            res["total"].somar(r)
            p.resolvida = True
            p.ultimo_status = "XML baixado pelo portal da SVRS."
            res["baixadas"] += 1
    finally:
        gw.fechar()

    for p in pendentes:
        if p.id not in tratadas and not p.resolvida:
            p.proxima_tentativa_em = agora_ + INTERVALO_RODADA
    if res["baixadas"]:
        c.ultimo_cstat = "ok"
        c.ultimo_motivo = f"{res['baixadas']} XML baixado(s) pelo portal da SVRS."
        resolver_alerta(db, empresa.tenant_id, f"svrs:{empresa.id}")
    if not res["motivo"]:
        res["motivo"] = c.ultimo_motivo or ""
    db.flush()
    return res
