"""NFS-e Padrão Nacional — distribuição pelo ADN (API de contribuintes).

``GET /contribuintes/DFe/{NSU}`` com TLS mútuo (A1). Entrega os documentos em
que o contribuinte é emitente (prestador), tomador ou intermediário — ou seja,
cobre notas de serviço tomadas **e** prestadas.

``cnpjConsulta`` permite consultar outro CNPJ: do mesmo CNPJ-base sem
procuração, ou de terceiros mediante procuração no Portal de Serviços da RFB
(o que viabiliza o uso do certificado do próprio escritório).
"""

from __future__ import annotations

import base64
import gzip
from dataclasses import dataclass, field

from .chave import limpar_documento
from .soap import ErroComunicacao, Transporte
from .ufs import AN


@dataclass
class DocNFSe:
    nsu: str
    chave: str
    tipo: str  # NFSE | EVENTO | ...
    xml: bytes


@dataclass
class RetornoNFSe:
    status: str  # ok | vazio | erro
    mensagem: str = ""
    codigo: str = ""
    docs: list[DocNFSe] = field(default_factory=list)

    @property
    def ult_nsu(self) -> str | None:
        return max((d.nsu for d in self.docs), key=int) if self.docs else None


def consultar_nsu(tr: Transporte, nsu_inicial: str, ambiente: int = 1,
                  cnpj_consulta: str | None = None) -> RetornoNFSe:
    """Busca o lote (até 50 documentos) a partir de ``nsu_inicial`` (inclusive)."""
    url = f"{AN[ambiente]['nfse_adn']}/contribuintes/DFe/{int(nsu_inicial or 0)}"
    params = {"lote": "true"}
    if cnpj_consulta:
        doc = limpar_documento(cnpj_consulta)
        params["cnpjConsulta" if len(doc) == 14 else "cpfConsulta"] = doc
    r = tr.get(url, params=params, headers={"Accept": "application/json"})
    try:
        dados = r.json()
    except ValueError:
        if r.status_code == 404:
            return RetornoNFSe("vazio", "Nenhum documento localizado.")
        raise ErroComunicacao(f"ADN NFS-e respondeu HTTP {r.status_code} sem JSON.")

    erros = dados.get("Erros") or dados.get("erros") or []
    codigo = (erros[0].get("Codigo") or erros[0].get("codigo") or "") if erros else ""
    descricao = (erros[0].get("Descricao") or erros[0].get("descricao") or "") if erros else ""
    status_txt = str(dados.get("StatusProcessamento") or dados.get("statusProcessamento") or "")
    lote = dados.get("LoteDFe") or dados.get("loteDFe") or []

    if r.status_code == 404 or "NENHUM_DOCUMENTO" in status_txt.upper() or codigo in ("E2220", "E2230"):
        return RetornoNFSe("vazio", descricao or "Nenhum documento localizado.", codigo)
    if r.status_code >= 400 or (erros and not lote):
        return RetornoNFSe("erro", descricao or f"HTTP {r.status_code}", codigo)

    ret = RetornoNFSe("ok" if lote else "vazio")
    for item in lote:
        bruto = item.get("ArquivoXml") or item.get("arquivoXml")
        if not bruto:
            continue
        try:
            xml = gzip.decompress(base64.b64decode(bruto))
        except (OSError, ValueError):
            continue
        ret.docs.append(DocNFSe(
            nsu=str(item.get("NSU") or item.get("nsu") or "0"),
            chave=str(item.get("ChaveAcesso") or item.get("chaveAcesso") or ""),
            tipo=str(item.get("TipoDocumento") or item.get("tipoDocumento") or "NFSE").upper(),
            xml=xml,
        ))
    return ret
