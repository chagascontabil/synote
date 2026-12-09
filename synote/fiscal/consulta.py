"""Consulta de situação (NFeConsultaProtocolo4) e descoberta de chaves de saída.

Regras J04/J05/J06 do Manual de Orientação do Contribuinte: quando a chave
consultada tem número/série/emitente de uma NF-e existente mas difere em
código numérico (562), mês (561) ou outro campo (613), a SEFAZ devolve a
chave correta no ``xMotivo`` — ``[chNFe:...]`` — **desde que o certificado
de transmissão seja do próprio emitente** (mesmo CNPJ-base). É o mecanismo
oficial para o emitente recuperar as chaves das próprias notas.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field

from lxml import etree

from .chave import CODIGO_UF, montar, validar_chave
from .soap import Transporte, achar, texto
from .ufs import url_consulta_protocolo

_NS = "http://www.portalfiscal.inf.br/nfe"
_WSDL = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeConsultaProtocolo4"
_RE_CHAVE_MOTIVO = re.compile(r"chNFe\s*[:=]?\s*([0-9A-Z]{44})", re.I)

CSTAT_AUTORIZADA = {"100", "150"}
CSTAT_CANCELADA = {"101", "151", "155"}
CSTAT_DENEGADA = {"110", "301", "302", "303"}
CSTAT_INEXISTENTE = {"217"}
CSTAT_CHAVE_DIFERE = {"561", "562", "613", "614", "615", "616", "617"}
CSTAT_CONSUMO = {"656"}


@dataclass
class Situacao:
    chave_consultada: str
    cstat: str
    motivo: str
    protocolo: str | None = None
    recebido_em: str | None = None
    chave_revelada: str | None = None
    eventos: list[bytes] = field(default_factory=list)  # procEventoNFe
    xml_prot: bytes | None = None                      # protNFe

    @property
    def situacao(self) -> str:
        if self.cstat in CSTAT_AUTORIZADA:
            return "autorizada"
        if self.cstat in CSTAT_CANCELADA:
            return "cancelada"
        if self.cstat in CSTAT_DENEGADA:
            return "denegada"
        if self.cstat in CSTAT_INEXISTENTE:
            return "inexistente"
        return "desconhecida"

    @property
    def existe(self) -> bool:
        return self.cstat in CSTAT_AUTORIZADA | CSTAT_CANCELADA | CSTAT_DENEGADA

    @property
    def consumo_indevido(self) -> bool:
        return self.cstat in CSTAT_CONSUMO


def consultar_situacao(tr: Transporte, chave: str, ambiente: int = 1) -> Situacao:
    uf = CODIGO_UF[chave[:2]]
    modelo = chave[20:22]
    url = url_consulta_protocolo(uf, modelo, ambiente)
    corpo = (
        f'<nfeDadosMsg xmlns="{_WSDL}"><consSitNFe xmlns="{_NS}" versao="4.00">'
        f"<tpAmb>{ambiente}</tpAmb><xServ>CONSULTAR</xServ><chNFe>{chave}</chNFe>"
        "</consSitNFe></nfeDadosMsg>"
    )
    resp = tr.soap(url, f"{_WSDL}/nfeConsultaNF", corpo)
    ret = achar(resp, "retConsSitNFe")
    if ret is None:
        return Situacao(chave, "999", "Resposta sem retConsSitNFe")
    # cStat/xMotivo do nível raiz (não os de protNFe/eventos)
    cstat = motivo = ""
    for filho in ret:
        if not isinstance(filho.tag, str):
            continue
        nome = etree.QName(filho).localname
        if nome == "cStat":
            cstat = (filho.text or "").strip()
        elif nome == "xMotivo":
            motivo = (filho.text or "").strip()
    sit = Situacao(chave, cstat or "999", motivo)
    m = _RE_CHAVE_MOTIVO.search(motivo)
    if m and validar_chave(m.group(1).upper()) and m.group(1).upper() != chave:
        sit.chave_revelada = m.group(1).upper()
    prot = achar(ret, "protNFe")
    if prot is not None:
        sit.protocolo = texto(prot, "nProt")
        sit.recebido_em = texto(prot, "dhRecbto")
        sit.xml_prot = etree.tostring(prot, encoding="utf-8")
    for filho in ret:
        if isinstance(filho.tag, str) and etree.QName(filho).localname == "procEventoNFe":
            sit.eventos.append(etree.tostring(filho, encoding="utf-8", xml_declaration=True))
    return sit


def chave_candidata(uf: str, aamm: str, cnpj: str, modelo: str, serie: int, numero: int,
                    tp_emis: str = "1") -> str:
    """Chave com código numérico arbitrário, usada só para provocar a
    rejeição que revela a chave verdadeira."""
    cnf = secrets.randbelow(89_999_999) + 10_000_000
    return montar(uf, aamm, cnpj, modelo, serie, numero, tp_emis, cnf)


def meses_candidatos(aamm_inicial: str, aamm_atual: str, limite: int = 6) -> list[str]:
    """Meses a testar, do último conhecido até o atual (no máximo ``limite``)."""
    a, m = int(aamm_inicial[:2]), int(aamm_inicial[2:])
    fim = (int(aamm_atual[:2]), int(aamm_atual[2:]))
    meses = []
    while (a, m) <= fim and len(meses) < limite:
        meses.append(f"{a:02d}{m:02d}")
        m += 1
        if m > 12:
            a, m = a + 1, 1
    return meses or [aamm_atual]
