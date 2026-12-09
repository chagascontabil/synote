"""Manifestação do Destinatário (NFeRecepcaoEvento4 no Ambiente Nacional).

Prazos (NT 2020.001 v1.60, vigente desde 01/06/2026): Ciência em até 10 dias
da autorização; Confirmação, Desconhecimento e Operação não Realizada em até
90 dias.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from lxml import etree

from .certificado import CertificadoA1
from .chave import limpar_documento
from .soap import Transporte, achar, texto
from .ufs import AN
from .xmlsig import assinar

NS_NFE = "http://www.portalfiscal.inf.br/nfe"
_WSDL = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeRecepcaoEvento4"

MANIFESTACOES = {
    "ciencia": ("210210", "Ciencia da Operacao"),
    "confirmada": ("210200", "Confirmacao da Operacao"),
    "desconhecida": ("210220", "Desconhecimento da Operacao"),
    "nao_realizada": ("210240", "Operacao nao Realizada"),
}
PRAZO_CIENCIA_DIAS = 10
PRAZO_CONCLUSIVA_DIAS = 90


@dataclass
class ResultadoEvento:
    chave: str
    cstat: str
    motivo: str
    protocolo: str | None = None
    xml_proc: bytes | None = None  # procEventoNFe montado

    @property
    def ok(self) -> bool:
        # 135/136 registrado; 573 duplicidade (já manifestado antes)
        return self.cstat in ("135", "136", "573")


def _el(pai, nome, texto_=None, **attrs):
    e = etree.SubElement(pai, f"{{{NS_NFE}}}{nome}", **attrs)
    if texto_ is not None:
        e.text = texto_
    return e


def montar_evento(cert: CertificadoA1, documento: str, chave: str, tipo: str, ambiente: int,
                  justificativa: str = "", n_seq: int = 1) -> etree._Element:
    tp_evento, descricao = MANIFESTACOES[tipo]
    documento = limpar_documento(documento)
    agora = datetime.now(timezone(timedelta(hours=-3))).replace(microsecond=0)
    evento = etree.Element(f"{{{NS_NFE}}}evento", nsmap={None: NS_NFE}, versao="1.00")
    inf = _el(evento, "infEvento", Id=f"ID{tp_evento}{chave}{n_seq:02d}")
    _el(inf, "cOrgao", "91")
    _el(inf, "tpAmb", str(ambiente))
    _el(inf, "CNPJ" if len(documento) == 14 else "CPF", documento)
    _el(inf, "chNFe", chave)
    _el(inf, "dhEvento", agora.isoformat())
    _el(inf, "tpEvento", tp_evento)
    _el(inf, "nSeqEvento", str(n_seq))
    _el(inf, "verEvento", "1.00")
    det = _el(inf, "detEvento", versao="1.00")
    _el(det, "descEvento", descricao)
    if tipo == "nao_realizada":
        just = " ".join((justificativa or "").split())
        if len(just) < 15:
            raise ValueError("A justificativa de Operação não Realizada precisa de ao menos 15 caracteres.")
        _el(det, "xJust", just[:255])
    assinar(evento, "infEvento", cert)
    return evento


def manifestar(tr: Transporte, documento: str, chaves: list[str], tipo: str, ambiente: int = 1,
               justificativa: str = "") -> list[ResultadoEvento]:
    """Envia até 20 eventos de manifestação em um lote."""
    if not chaves:
        return []
    if len(chaves) > 20:
        raise ValueError("Máximo de 20 eventos por lote.")
    eventos = [montar_evento(tr.cert, documento, ch, tipo, ambiente, justificativa) for ch in chaves]
    env = etree.Element(f"{{{NS_NFE}}}envEvento", nsmap={None: NS_NFE}, versao="1.00")
    _el(env, "idLote", datetime.now().strftime("%y%m%d%H%M%S%f")[:15])
    for ev in eventos:
        env.append(ev)
    corpo = f'<nfeDadosMsg xmlns="{_WSDL}">{etree.tostring(env, encoding="unicode")}</nfeDadosMsg>'
    resp = tr.soap(AN[ambiente]["nfe_evento"], f"{_WSDL}/nfeRecepcaoEventoNF", corpo)

    ret = achar(resp, "retEnvEvento")
    if ret is None:
        return [ResultadoEvento(ch, "999", "Resposta sem retEnvEvento") for ch in chaves]
    cstat_lote, motivo_lote = texto(ret, "cStat") or "999", texto(ret, "xMotivo") or ""
    por_chave: dict[str, etree._Element] = {}
    for re_ in ret:
        if isinstance(re_.tag, str) and etree.QName(re_).localname == "retEvento":
            ch = texto(re_, "chNFe")
            if ch:
                por_chave[ch] = re_
    resultados = []
    for ch, ev in zip(chaves, eventos):
        re_ = por_chave.get(ch)
        if re_ is None:
            resultados.append(ResultadoEvento(ch, cstat_lote, motivo_lote))
            continue
        res = ResultadoEvento(ch, texto(re_, "cStat") or "999", texto(re_, "xMotivo") or "",
                              protocolo=texto(re_, "nProt"))
        if res.cstat in ("135", "136"):
            proc = etree.Element(f"{{{NS_NFE}}}procEventoNFe", nsmap={None: NS_NFE}, versao="1.00")
            proc.append(ev)
            proc.append(re_)
            res.xml_proc = etree.tostring(proc, encoding="utf-8", xml_declaration=True)
        resultados.append(res)
    return resultados
