"""Distribuição de DF-e do Ambiente Nacional (NF-e: NT 2014.002; CT-e: NT 2015.002).

Regras de consumo respeitadas por quem chama (ver ``services.captura``):
* após cStat 137 ou ``ultNSU == maxNSU`` aguardar 1 hora;
* sempre continuar do ``ultNSU`` devolvido na chamada anterior;
* ``consChNFe``/``consNSU``: no máximo 20 por hora por CNPJ;
* cStat 656 = consumo indevido → aguardar 1 hora sem consultar.
"""

from __future__ import annotations

import base64
import gzip
from dataclasses import dataclass, field

from .chave import UF_CODIGO, limpar_documento
from .soap import Transporte, achar, texto
from .ufs import AN

_FAMILIAS = {
    "nfe": {
        "url": "nfe_dist",
        "ns": "http://www.portalfiscal.inf.br/nfe",
        "wsdl": "http://www.portalfiscal.inf.br/nfe/wsdl/NFeDistribuicaoDFe",
        "metodo": "nfeDistDFeInteresse",
        "dados": "nfeDadosMsg",
        "versao": "1.01",
    },
    "cte": {
        "url": "cte_dist",
        "ns": "http://www.portalfiscal.inf.br/cte",
        "wsdl": "http://www.portalfiscal.inf.br/cte/wsdl/CTeDistribuicaoDFe",
        "metodo": "cteDistDFeInteresse",
        "dados": "cteDadosMsg",
        "versao": "1.00",
    },
}


@dataclass
class DocDistribuido:
    nsu: str
    schema: str
    xml: bytes


@dataclass
class RetornoDistribuicao:
    cstat: str
    motivo: str
    ult_nsu: str = "0"
    max_nsu: str = "0"
    docs: list[DocDistribuido] = field(default_factory=list)

    @property
    def tem_documentos(self) -> bool:
        return self.cstat == "138"

    @property
    def consumo_indevido(self) -> bool:
        return self.cstat == "656"

    @property
    def fila_vazia(self) -> bool:
        return self.cstat == "137" or int(self.ult_nsu or 0) >= int(self.max_nsu or 0)


def _pedido(familia: str, documento: str, uf: str, ambiente: int, miolo: str) -> tuple[str, str, str]:
    f = _FAMILIAS[familia]
    documento = limpar_documento(documento)
    tag_doc = "CNPJ" if len(documento) == 14 else "CPF"
    corpo = (
        f'<{f["metodo"]} xmlns="{f["wsdl"]}"><{f["dados"]}>'
        f'<distDFeInt xmlns="{f["ns"]}" versao="{f["versao"]}">'
        f"<tpAmb>{ambiente}</tpAmb><cUFAutor>{UF_CODIGO[uf.upper()]}</cUFAutor>"
        f"<{tag_doc}>{documento}</{tag_doc}>{miolo}"
        f'</distDFeInt></{f["dados"]}></{f["metodo"]}>'
    )
    return AN[ambiente][f["url"]], f'{f["wsdl"]}/{f["metodo"]}', corpo


def _interpretar(resposta) -> RetornoDistribuicao:
    ret = achar(resposta, "retDistDFeInt")
    if ret is None:
        return RetornoDistribuicao(cstat="999", motivo="Resposta sem retDistDFeInt")
    saida = RetornoDistribuicao(
        cstat=texto(ret, "cStat") or "999",
        motivo=texto(ret, "xMotivo") or "",
        ult_nsu=(texto(ret, "ultNSU") or "0").lstrip("0") or "0",
        max_nsu=(texto(ret, "maxNSU") or "0").lstrip("0") or "0",
    )
    lote = achar(ret, "loteDistDFeInt")
    if lote is not None:
        for dz in lote:
            if not isinstance(dz.tag, str) or not dz.text:
                continue
            try:
                xml = gzip.decompress(base64.b64decode(dz.text))
            except (OSError, ValueError):
                continue
            saida.docs.append(DocDistribuido(
                nsu=(dz.get("NSU") or "0").lstrip("0") or "0",
                schema=dz.get("schema") or "",
                xml=xml,
            ))
    return saida


def consultar_nsu(tr: Transporte, familia: str, documento: str, uf: str, ult_nsu: str,
                  ambiente: int = 1) -> RetornoDistribuicao:
    """distNSU: próximos documentos a partir do último NSU conhecido."""
    miolo = f"<distNSU><ultNSU>{int(ult_nsu or 0):015d}</ultNSU></distNSU>"
    url, acao, corpo = _pedido(familia, documento, uf, ambiente, miolo)
    return _interpretar(tr.soap(url, acao, corpo))


def consultar_nsu_especifico(tr: Transporte, familia: str, documento: str, uf: str, nsu: str,
                             ambiente: int = 1) -> RetornoDistribuicao:
    miolo = f"<consNSU><NSU>{int(nsu):015d}</NSU></consNSU>"
    url, acao, corpo = _pedido(familia, documento, uf, ambiente, miolo)
    return _interpretar(tr.soap(url, acao, corpo))


def consultar_chave(tr: Transporte, documento: str, uf: str, chave: str,
                    ambiente: int = 1) -> RetornoDistribuicao:
    """consChNFe: NF-e completa por chave (destinatário, transportador ou autXML).

    Não atende o emitente (rejeição 641) nem notas com mais de 90 dias (632).
    """
    miolo = f"<consChNFe><chNFe>{chave}</chNFe></consChNFe>"
    url, acao, corpo = _pedido("nfe", documento, uf, ambiente, miolo)
    return _interpretar(tr.soap(url, acao, corpo))
