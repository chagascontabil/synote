"""Web services estaduais oficiais que entregam o XML completo ao contribuinte ou ao contabilista.

* SEF/SC — Serviço de Distribuição de NF-e (Boletim Técnico SC-2026/003, v2.02-1):
  NF-e emitidas e recebidas, com o certificado do contabilista vinculado ao CNPJ.
* SEFAZ/SP — Serviços de Apoio à Escrituração da NFC-e (Nota Técnica 2026, v1.00):
  lista de chaves e XML das NFC-e emitidas, com o e-CNPJ do próprio contribuinte.

O envelope SOAP é montado a partir do WSDL do próprio serviço (lido com o certificado);
se o WSDL não puder ser lido, usa-se o padrão dos web services da NF-e.
"""

from __future__ import annotations

import base64
import gzip
import io
import threading
from dataclasses import dataclass, field
from datetime import datetime

from lxml import etree

from .distribuicao import DocDistribuido, RetornoDistribuicao
from .soap import ErroComunicacao, Transporte, achar, texto

NS_NFE = "http://www.portalfiscal.inf.br/nfe"
NS_SC = "http://www.satnfe.sef.sc.gov.br/ws/distribuicao-v2"
URL_SC = "https://satnfe.sef.sc.gov.br/ws/distribuicao/nfedownloadV2.asmx"
URL_SP = {
    1: ("https://nfce.fazenda.sp.gov.br/ws/NFCeListagemChaves.asmx",
        "https://nfce.fazenda.sp.gov.br/ws/NFCeDownloadXML.asmx"),
    2: ("https://homologacao.nfce.fazenda.sp.gov.br/ws/NFCeListagemChaves.asmx",
        "https://homologacao.nfce.fazenda.sp.gov.br/ws/NFCeDownloadXML.asmx"),
}
VERSAO_APLIC = "Synote 1.0"
TAMANHO_MAX_LOTE = 80 * 1024 * 1024

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
_NS_WSDL = "http://schemas.xmlsoap.org/wsdl/"
_NS_SOAP12 = "http://schemas.xmlsoap.org/wsdl/soap12/"
_NS_XSD = "http://www.w3.org/2001/XMLSchema"
_contratos: dict[str, "Contrato"] = {}
_trava = threading.Lock()


@dataclass(frozen=True)
class Contrato:
    """Como chamar a operação: namespace, ação SOAP e os elementos que embrulham os dados."""

    namespace: str
    acao: str
    raiz: str            # elemento do corpo SOAP
    parametro: str = ""  # elemento interno que recebe os dados (vazio = dados direto na raiz)

    def corpo(self, dados: str) -> str:
        if self.parametro:
            return (f'<{self.raiz} xmlns="{self.namespace}"><{self.parametro}>{dados}'
                    f'</{self.parametro}></{self.raiz}>')
        return f'<{self.raiz} xmlns="{self.namespace}">{dados}</{self.raiz}>'


def interpretar_wsdl(conteudo: bytes, operacao: str | None = None) -> Contrato | None:
    """Extrai do WSDL o contrato da operação (a primeira, se o nome não for informado)."""
    try:
        raiz = etree.fromstring(conteudo, parser=_PARSER)
    except etree.XMLSyntaxError:
        return None
    ns = raiz.get("targetNamespace")
    if not ns:
        return None
    acao = nome_op = None
    for op in raiz.iter(f"{{{_NS_WSDL}}}operation"):
        soap = op.find(f"{{{_NS_SOAP12}}}operation")
        if soap is None or not soap.get("soapAction"):
            continue
        if operacao is None or (op.get("name") or "").lower() == operacao.lower():
            acao, nome_op = soap.get("soapAction"), op.get("name")
            break
    if not acao or not nome_op:
        return None
    # elemento de entrada: mensagem <op>SoapIn -> part element
    elemento = nome_op
    for porta in raiz.iter(f"{{{_NS_WSDL}}}portType"):
        for op in porta.findall(f"{{{_NS_WSDL}}}operation"):
            entrada = op.find(f"{{{_NS_WSDL}}}input")
            if op.get("name") != nome_op or entrada is None:
                continue
            nome_msg = (entrada.get("message") or "").split(":")[-1]
            for msg in raiz.findall(f"{{{_NS_WSDL}}}message"):
                parte = msg.find(f"{{{_NS_WSDL}}}part")
                if msg.get("name") == nome_msg and parte is not None and parte.get("element"):
                    elemento = parte.get("element").split(":")[-1]
    parametro = ""
    for el in raiz.iter(f"{{{_NS_XSD}}}element"):
        if el.get("name") == elemento and el.getparent().tag == f"{{{_NS_XSD}}}schema":
            filho = el.find(f".//{{{_NS_XSD}}}element")
            if filho is not None and filho.get("name"):
                parametro = filho.get("name")
            break
    return Contrato(ns, acao, elemento, parametro)


def _contrato(tr: Transporte, url: str, operacao: str | None, padrao: Contrato) -> Contrato:
    with _trava:
        if url in _contratos:
            return _contratos[url]
    contrato = None
    try:
        r = tr.get(url + "?WSDL")
        if r.status_code == 200:
            contrato = interpretar_wsdl(r.content, operacao)
    except ErroComunicacao:
        contrato = None
    with _trava:
        if contrato is not None:
            _contratos[url] = contrato
    return contrato or padrao


def _so_digitos(valor: str) -> str:
    return "".join(c for c in (valor or "") if c.isalnum()).upper()


# ---------------------------------------------------------------- SEF/SC

def sc_pedido(documento: str, ambiente: int, *, ult_nsu: str | None = None, chave: str | None = None,
              ator: int = 3) -> str:
    doc = _so_digitos(documento)
    marca = "CPF" if len(doc) == 11 else "CNPJ"
    if chave:
        miolo = f"<solDFe><chAcesso>{_so_digitos(chave)}</chAcesso></solDFe>"
    else:
        miolo = (f"<solRel><indXML>1</indXML><indAtor>{int(ator)}</indAtor>"
                 f"<ultNuNSU>{int(ult_nsu or 0)}</ultNuNSU></solRel>")
    return (f'<distNFeSC versao="2.00" xmlns="{NS_SC}"><tpAmb>{int(ambiente)}</tpAmb>'
            f"<verAplic>{VERSAO_APLIC}</verAplic><cUF>42</cUF><{marca}>{doc}</{marca}>{miolo}</distNFeSC>")


def sc_interpretar(resposta: etree._Element) -> RetornoDistribuicao:
    ret = achar(resposta, "retDistNFeSC")
    if ret is None:
        raise ErroComunicacao("Resposta da SEF/SC sem retDistNFeSC.")
    cstat, motivo = texto(ret, "cStat") or "999", texto(ret, "xMotivo") or ""
    ult = texto(ret, "ultNuNSURet") or texto(ret, "ultNuNSU") or "0"
    docs: list[DocDistribuido] = []
    comp = texto(ret, "loteDistComp")
    if comp:
        try:
            bruto = gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(comp))).read(TAMANHO_MAX_LOTE + 1)
            if len(bruto) > TAMANHO_MAX_LOTE:
                raise ErroComunicacao("Lote da SEF/SC acima do tamanho máximo.")
            lote = etree.fromstring(bruto, parser=_PARSER)
        except (OSError, ValueError, etree.XMLSyntaxError) as e:
            raise ErroComunicacao("Lote da SEF/SC ilegível.") from e
        for item in lote.iter():
            if not isinstance(item.tag, str) or etree.QName(item).localname != "distNFeSC":
                continue
            nsu = item.get("NSU") or "0"
            for filho in item:
                if isinstance(filho.tag, str):
                    docs.append(DocDistribuido(nsu, etree.QName(filho).localname,
                                               etree.tostring(filho, encoding="utf-8")))
            if int(nsu) > int(ult or 0):
                ult = nsu
    return RetornoDistribuicao(cstat, motivo, str(ult), str(ult), docs)


def sc_consultar(tr: Transporte, documento: str, ambiente: int = 1, *, ult_nsu: str | None = None,
                 chave: str | None = None, ator: int = 3) -> RetornoDistribuicao:
    """Lote (até 50) de NF-e e eventos do CNPJ consultado; o certificado é o do contabilista."""
    padrao = Contrato("http://www.portalfiscal.inf.br/nfe/wsdl/NfeDownload",
                      "http://www.portalfiscal.inf.br/nfe/wsdl/NfeDownload/nfeDownloadContab", "nfeDadosMsg")
    contrato = _contrato(tr, URL_SC, "nfeDownloadContab", padrao)
    dados = sc_pedido(documento, ambiente, ult_nsu=ult_nsu, chave=chave, ator=ator)
    return sc_interpretar(tr.soap(URL_SC, contrato.acao, contrato.corpo(dados)))


# ---------------------------------------------------------------- SEFAZ/SP (NFC-e)

@dataclass
class ListaChavesSP:
    cstat: str
    motivo: str
    chaves: list[str] = field(default_factory=list)
    ultima_emissao: str | None = None

    @property
    def incompleta(self) -> bool:
        return self.cstat == "101"

    @property
    def ok(self) -> bool:
        return self.cstat in ("100", "101", "107")


@dataclass
class XmlNFCeSP:
    cstat: str
    motivo: str
    nota: bytes | None = None
    eventos: list[bytes] = field(default_factory=list)


def _data_sp(momento: datetime) -> str:
    return momento.strftime("%Y-%m-%dT%H:%M")


def sp_listar_chaves(tr: Transporte, inicio: datetime, fim: datetime | None = None,
                     ambiente: int = 1) -> ListaChavesSP:
    """Chaves das NFC-e emitidas pelo CNPJ do certificado no período (até 2.000 por consulta)."""
    url = URL_SP[2 if ambiente == 2 else 1][0]
    ns = "http://www.portalfiscal.inf.br/nfe/wsdl/NFCeListagemChaves"
    contrato = _contrato(tr, url, None, Contrato(ns, ns + "/nfceListagemChaves", "nfeDadosMsg"))
    final = f"<dataHoraFinal>{_data_sp(fim)}</dataHoraFinal>" if fim else ""
    dados = (f'<nfceListagemChaves versao="1.00" xmlns="{NS_NFE}"><tpAmb>{int(ambiente)}</tpAmb>'
             f"<dataHoraInicial>{_data_sp(inicio)}</dataHoraInicial>{final}</nfceListagemChaves>")
    ret = achar(tr.soap(url, contrato.acao, contrato.corpo(dados)), "retNfceListagemChaves")
    if ret is None:
        raise ErroComunicacao("Resposta da SEFAZ/SP sem retNfceListagemChaves.")
    chaves = [el.text.strip() for el in ret.iter()
              if isinstance(el.tag, str) and etree.QName(el).localname == "chNFCe" and el.text]
    return ListaChavesSP(texto(ret, "cStat") or "999", texto(ret, "xMotivo") or "", chaves,
                         texto(ret, "dhEmisUltNfce"))


def sp_baixar_xml(tr: Transporte, chave: str, ambiente: int = 1) -> XmlNFCeSP:
    """XML da NFC-e e dos eventos ligados a ela."""
    url = URL_SP[2 if ambiente == 2 else 1][1]
    ns = "http://www.portalfiscal.inf.br/nfe/wsdl/NFCeDownloadXML"
    contrato = _contrato(tr, url, None, Contrato(ns, ns + "/nfceDownloadXML", "nfeDadosMsg"))
    dados = (f'<nfceDownloadXML versao="1.00" xmlns="{NS_NFE}"><tpAmb>{int(ambiente)}</tpAmb>'
             f"<chNFCe>{_so_digitos(chave)}</chNFCe></nfceDownloadXML>")
    ret = achar(tr.soap(url, contrato.acao, contrato.corpo(dados)), "retNfceDownloadXML")
    if ret is None:
        raise ErroComunicacao("Resposta da SEFAZ/SP sem retNfceDownloadXML.")
    saida = XmlNFCeSP(texto(ret, "cStat") or "999", texto(ret, "xMotivo") or "")
    proc = achar(ret, "proc")
    if proc is not None:
        for filho in proc:
            if not isinstance(filho.tag, str):
                continue
            nome = etree.QName(filho).localname
            if nome == "nfeProc":
                saida.nota = etree.tostring(filho, encoding="utf-8")
            elif nome == "procEventoNFe":
                saida.eventos.append(etree.tostring(filho, encoding="utf-8"))
    return saida
