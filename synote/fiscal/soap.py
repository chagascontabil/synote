"""Cliente HTTP com TLS mútuo (certificado A1) para os webservices fiscais."""

from __future__ import annotations

import logging
import threading
from functools import lru_cache
from pathlib import Path

import certifi
import requests
from lxml import etree
from requests.adapters import HTTPAdapter

from ..config import get_settings
from .certificado import CertificadoA1

log = logging.getLogger("synote.fiscal")

NS_SOAP12 = "http://www.w3.org/2003/05/soap-envelope"
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


class ErroComunicacao(Exception):
    """Falha de rede/TLS/HTTP ao falar com o webservice (tentar de novo depois)."""


@lru_cache
def cadeia_confiavel() -> str:
    """Bundle de ACs: certifi + raízes ICP-Brasil (``synote/fiscal/cadeias/*``)."""
    pasta = Path(__file__).parent / "cadeias"
    extras = sorted(pasta.glob("*.pem")) + sorted(pasta.glob("*.crt")) if pasta.exists() else []
    if not extras:
        return certifi.where()
    destino = get_settings().data_dir / "ca-bundle.pem"
    partes = [Path(certifi.where()).read_text(encoding="utf-8")]
    partes += [p.read_text(encoding="utf-8", errors="ignore") for p in extras]
    conteudo = "\n".join(partes)
    if not destino.exists() or destino.read_text(encoding="utf-8") != conteudo:
        destino.write_text(conteudo, encoding="utf-8")
    return str(destino)


class _AdaptadorSSL(HTTPAdapter):
    def __init__(self, contexto, **kw):
        self._ctx = contexto
        super().__init__(**kw)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ctx
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ctx
        return super().proxy_manager_for(*args, **kwargs)


class Transporte:
    """Sessão HTTP autenticada com um certificado A1."""

    def __init__(self, cert: CertificadoA1):
        self.cert = cert
        self._sessao = requests.Session()
        self._sessao.mount("https://", _AdaptadorSSL(cert.contexto_ssl(cadeia_confiavel()), max_retries=0))
        self._sessao.headers["User-Agent"] = "Synote/1.0"
        self._trava = threading.Lock()

    def soap(self, url: str, acao: str, corpo_xml: str) -> etree._Element:
        """Envia um envelope SOAP 1.2 e devolve o primeiro elemento do Body."""
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<soap12:Envelope xmlns:soap12="{NS_SOAP12}"><soap12:Body>{corpo_xml}</soap12:Body></soap12:Envelope>'
        )
        cabecalhos = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{acao}"'}
        try:
            with self._trava:
                r = self._sessao.post(url, data=envelope.encode("utf-8"), headers=cabecalhos,
                                      timeout=get_settings().sefaz_timeout)
        except requests.exceptions.SSLError as e:
            raise ErroComunicacao(f"Falha TLS com {url}: {e}") from e
        except requests.exceptions.RequestException as e:
            raise ErroComunicacao(f"Falha de comunicação com {url}: {e}") from e
        if r.status_code == 403:
            raise ErroComunicacao("Acesso negado (HTTP 403): certificado não aceito pelo webservice.")
        if r.status_code >= 500 and b"Envelope" not in r.content[:2000]:
            raise ErroComunicacao(f"Webservice indisponível (HTTP {r.status_code}).")
        try:
            raiz = etree.fromstring(r.content, parser=_PARSER)
        except etree.XMLSyntaxError as e:
            raise ErroComunicacao(f"Resposta inválida do webservice (HTTP {r.status_code}).") from e
        corpo = raiz.find(f"{{{NS_SOAP12}}}Body")
        if corpo is None:
            corpo = raiz.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        if corpo is None or len(corpo) == 0:
            raise ErroComunicacao("Resposta SOAP sem corpo.")
        falha = corpo.find(f"{{{NS_SOAP12}}}Fault")
        if falha is not None:
            texto = " ".join(t.strip() for t in falha.itertext() if t.strip())
            raise ErroComunicacao(f"SOAP Fault: {texto[:300]}")
        return corpo[0]

    def get(self, url: str, **kw) -> requests.Response:
        try:
            with self._trava:
                return self._sessao.get(url, timeout=get_settings().sefaz_timeout, **kw)
        except requests.exceptions.RequestException as e:
            raise ErroComunicacao(f"Falha de comunicação com {url}: {e}") from e

    def requisitar(self, metodo: str, url: str, timeout: float | None = None, **kw) -> requests.Response:
        """Requisição HTTP genérica (páginas web com TLS mútuo). Não segue redirecionamentos."""
        kw.setdefault("allow_redirects", False)
        try:
            with self._trava:
                return self._sessao.request(metodo, url, timeout=timeout or get_settings().sefaz_timeout, **kw)
        except requests.exceptions.SSLError as e:
            raise ErroComunicacao(f"Falha TLS com {url}: {e}") from e
        except requests.exceptions.RequestException as e:
            raise ErroComunicacao(f"Falha de comunicação com {url}: {e}") from e

    def fechar(self) -> None:
        self._sessao.close()


def achar(el: etree._Element, nome: str) -> etree._Element | None:
    """Primeiro descendente (ou o próprio) com o nome local informado."""
    if isinstance(el.tag, str) and etree.QName(el).localname == nome:
        return el
    for sub in el.iter():
        if isinstance(sub.tag, str) and etree.QName(sub).localname == nome:
            return sub
    return None


def texto(el: etree._Element | None, nome: str) -> str | None:
    if el is None:
        return None
    alvo = achar(el, nome)
    if alvo is None or alvo.text is None:
        return None
    return alvo.text.strip()
