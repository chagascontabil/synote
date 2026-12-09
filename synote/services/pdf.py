"""PDF auxiliar dos documentos fiscais (DANFE, DANFCE, DACTE, DAMDFE e DANFSE).

O desenho fica por conta da biblioteca ``brazilfiscalreport``; aqui só se
escolhe o modelo certo, confere se o XML serve (resumo não tem dados para
imprimir) e se traduz qualquer falha em ``PdfIndisponivel``, com mensagem
que pode ser mostrada ao usuário.
"""

from __future__ import annotations

import logging
import warnings

from lxml import etree

from ..fiscal import parser
from ..fiscal.parser import XMLInvalido

log = logging.getLogger("synote.pdf")

# tipo do documento -> (módulo, classe, classe de configuração, rótulo, raízes aceitas)
_MODELOS: dict[str, tuple[str, str, str, str, tuple[str, ...]]] = {
    "nfe": ("brazilfiscalreport.danfe", "Danfe", "DanfeConfig", "DANFE", ("nfeProc", "NFe")),
    "nfce": ("brazilfiscalreport.danfce", "Danfce", "DanfceConfig", "DANFCE", ("nfeProc", "NFe")),
    "cte": ("brazilfiscalreport.dacte", "Dacte", "DacteConfig", "DACTE", ("cteProc", "CTe")),
    "mdfe": ("brazilfiscalreport.damdfe", "Damdfe", "DamdfeConfig", "DAMDFE", ("mdfeProc", "MDFe")),
    "nfse": ("brazilfiscalreport.danfse", "Danfse", "DanfseConfig", "DANFSE", ("NFSe", "nfseProc")),
}
_ROTULOS = {"cteos": "CT-e OS", "cfe": "CF-e SAT"}
_NS_NFE = "http://www.portalfiscal.inf.br/nfe"


class PdfIndisponivel(Exception):
    """O PDF não pode ser gerado; a mensagem é própria para o usuário."""


def tipos_suportados() -> tuple[str, ...]:
    return tuple(_MODELOS)


def _localizar(raiz: etree._Element, aceitas: tuple[str, ...]) -> etree._Element | None:
    """A raiz esperada ou, em envelopes desconhecidos, o documento dentro dela."""
    if parser._nome(raiz) in aceitas:
        return raiz
    for nome in aceitas:
        for el in raiz.iter():
            if isinstance(el.tag, str) and parser._nome(el) == nome:
                return el
    return None


def _completar_nfe(doc: etree._Element) -> None:
    """A biblioteca exige o grupo <transp> (obrigatório no leiaute da NF-e).

    XML enxuto — como os do simulador — pode vir sem ele; nesse caso entra um
    <transp> "sem frete" só para a impressão. O XML guardado não é alterado.
    """
    inf = parser._busca(doc, "infNFe")
    if inf is None or parser._f(inf, "transp") is not None:
        return
    ns = etree.QName(inf).namespace or _NS_NFE
    transp = etree.Element(f"{{{ns}}}transp")
    etree.SubElement(transp, f"{{{ns}}}modFrete").text = "9"
    total = parser._f(inf, "total")
    if total is not None:
        total.addnext(transp)
    else:
        inf.append(transp)


def gerar_pdf(tipo: str, xml: bytes, cancelado: bool = False) -> bytes:
    """Devolve os bytes do PDF do documento.

    ``cancelado=True`` imprime a marca d'água de cancelamento (quando o modelo
    tem esse recurso). Levanta ``PdfIndisponivel`` se o tipo não for
    suportado, se o XML for só resumo ou se a biblioteca não conseguir
    desenhar o documento.
    """
    tipo = (tipo or "").strip().lower()
    if tipo not in _MODELOS:
        rotulo = _ROTULOS.get(tipo, tipo.upper() or "desconhecido")
        raise PdfIndisponivel(f"Ainda não há PDF para documentos do tipo {rotulo}. Baixe o XML.")
    modulo, classe, classe_config, rotulo, aceitas = _MODELOS[tipo]

    if not xml:
        raise PdfIndisponivel("O XML deste documento não está no cofre; não há como gerar o PDF.")
    if b"<!DOCTYPE" in xml[:4096] or b"<!ENTITY" in xml[:4096]:
        raise PdfIndisponivel("O XML deste documento tem um formato inesperado; não foi possível gerar o PDF.")
    try:
        raiz = parser.carregar(xml)
    except XMLInvalido as e:
        raise PdfIndisponivel("O XML deste documento está corrompido; não foi possível gerar o PDF.") from e

    nome = parser._nome(raiz)
    if nome.startswith("res"):
        raise PdfIndisponivel(
            f"Este documento ainda está só como resumo. O {rotulo} fica disponível assim que o XML "
            "completo for capturado (para NF-e de entrada, depois da ciência da operação)."
        )
    if "vento" in nome:  # procEventoNFe, evento, eventoCTe...
        raise PdfIndisponivel("Este XML é de um evento, não do documento fiscal; não há PDF para ele.")
    doc = _localizar(raiz, aceitas)
    if doc is None:
        raise PdfIndisponivel(f"O XML não parece ser de um documento do tipo {tipo.upper()}; "
                              f"não foi possível gerar o {rotulo}.")
    if tipo == "nfe":
        _completar_nfe(doc)
    texto = etree.tostring(doc, encoding="unicode")

    try:
        import importlib

        mod = importlib.import_module(modulo)
        gerador, config_cls = getattr(mod, classe), getattr(mod, classe_config)
    except Exception as e:  # biblioteca ausente ou versão incompatível
        log.error("Biblioteca de PDF indisponível (%s): %s", modulo, e)
        raise PdfIndisponivel("A geração de PDF não está instalada neste servidor. Avise o suporte.") from e

    try:
        config = config_cls()
        if cancelado and hasattr(config, "watermark_cancelled"):
            config.watermark_cancelled = True
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            pdf = bytes(gerador(texto, config=config).output())
    except Exception as e:
        # sem o conteúdo do XML no log: pode ter dados de terceiros
        log.warning("Falha ao gerar %s: %s: %s", rotulo, type(e).__name__, str(e)[:200])
        raise PdfIndisponivel(
            f"Não foi possível gerar o {rotulo} deste documento: o XML não tem todos os dados "
            "que a impressão exige. O XML continua disponível para download."
        ) from e
    if not pdf.startswith(b"%PDF"):
        raise PdfIndisponivel(f"Não foi possível gerar o {rotulo} deste documento.")
    return pdf
