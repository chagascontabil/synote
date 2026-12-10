"""Download do XML de NF-e e NFC-e na página "Download XML" do portal da SVRS.

A página fica num caminho com TLS mútuo: o portal só a abre para quem apresenta
certificado digital e só entrega a nota a quem participa dela (emitente,
destinatário ou autorizado). Não é um web service documentado: não há manual
nem leiaute, e a página pode mudar sem aviso. Fluxo: abre a página com o A1 da
empresa, preenche a chave de acesso, "Consultar" e depois "Exportar".

Regra fixa: se a página apresentar CAPTCHA, login gov.br ou qualquer outra
verificação humana, o cliente para e levanta ``DesafioHumano``. Nunca tenta
contornar o desafio. Também não segue redirecionamentos para fora do portal.
"""

from __future__ import annotations

import io
import time
import unicodedata
import zipfile
from urllib.parse import urljoin, urlsplit

import lxml.html
from lxml import etree

from . import parser
from .soap import ErroComunicacao, Transporte

BASE = "https://dfe-portal.svrs.rs.gov.br"
CAMINHOS = {"55": "/NFESSL/DownloadXMLDFe", "65": "/NFCESSL/DownloadXMLDFe"}
_HOST = urlsplit(BASE).hostname
_TAMANHO_MAX = 5 * 1024 * 1024
_MAX_REDIRECIONAMENTOS = 5

# Comparados com o texto da página em minúsculas e sem acentos.
MARCADORES_DESAFIO = (
    "captcha", "hcaptcha", "recaptcha", "g-recaptcha", "turnstile", "cf-challenge", "challenge-platform",
    "acesso.gov.br", "acesse sua conta gov.br", "entrar com gov.br", "nao sou um robo", "verificacao humana",
    "confirme que voce e humano",
)
MARCADORES_BLOQUEIO = ("ip nao autorizado", "multiplas consultas", "too many requests", "acesso bloqueado")


class ErroPortal(Exception):
    """Recusa ou resposta inesperada do portal. ``sistemico`` = vale para todas as chaves da empresa."""

    sistemico = False

    def __init__(self, mensagem: str, sistemico: bool | None = None):
        super().__init__(mensagem)
        if sistemico is not None:
            self.sistemico = sistemico


class DesafioHumano(ErroPortal):
    sistemico = True


class BloqueioPortal(ErroPortal):
    sistemico = True


class CertificadoRecusado(ErroPortal):
    sistemico = True


class XMLRecusado(ErroPortal):
    """O portal devolveu um XML que não é o da nota pedida."""


def _normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in texto if not unicodedata.combining(c))


def _parece_xml(conteudo: bytes) -> bool:
    inicio = conteudo.lstrip()[:300]
    return inicio.startswith(b"<?xml") or inicio.startswith(b"<nfeProc") or b"<nfeProc" in inicio


def _extrair_zip(conteudo: bytes) -> bytes | None:
    try:
        with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
            for nome in z.namelist():
                if nome.lower().endswith(".xml") and z.getinfo(nome).file_size <= _TAMANHO_MAX:
                    return z.read(nome)
    except zipfile.BadZipFile:
        return None
    return None


def verificar_desafio(texto: str, url: str = "") -> None:
    """Levanta ``DesafioHumano``/``BloqueioPortal`` se a página pedir verificação ou indicar bloqueio."""
    norm = _normalizar(texto) + " " + _normalizar(url)
    for marcador in MARCADORES_DESAFIO:
        if marcador in norm:
            raise DesafioHumano(f"O portal da SVRS pediu verificação humana (marcador: {marcador}).")
    for marcador in MARCADORES_BLOQUEIO:
        if marcador in norm:
            raise BloqueioPortal("O portal da SVRS bloqueou temporariamente as consultas (múltiplas consultas).")


def _campos(form) -> dict[str, str]:
    """Campos enviados pelo formulário (ocultos, texto e seleções), sem os botões."""
    dados: dict[str, str] = {}
    for el in form.iter("input", "select", "textarea"):
        nome = el.get("name")
        if not nome:
            continue
        tipo = (el.get("type") or "text").lower()
        if tipo in ("submit", "button", "image", "reset", "file"):
            continue
        if tipo in ("checkbox", "radio") and el.get("checked") is None:
            continue
        if el.tag == "select":
            opcao = next((o for o in el.iter("option") if o.get("selected") is not None), None)
            dados[nome] = (opcao.get("value") if opcao is not None else "") or ""
        elif el.tag == "textarea":
            dados[nome] = el.text or ""
        else:
            dados[nome] = el.get("value") or ""
    return dados


def _mensagem(pagina) -> str:
    for xpath in ('//*[contains(@class,"alert")]', '//*[contains(@class,"validation-summary")]',
                  '//*[contains(@class,"field-validation-error")]'):
        for el in pagina.xpath(xpath):
            texto = " ".join(el.text_content().split())
            if texto:
                return texto[:300]
    return "sem mensagem do portal"


def validar_xml(xml: bytes, chave: str, cnpj: str) -> parser.DocInfo:
    """Confere que o XML é a nota autorizada da chave pedida e do emitente esperado."""
    try:
        info = parser.analisar(xml)
    except parser.XMLInvalido as e:
        raise XMLRecusado(f"O portal devolveu um arquivo que não é XML válido ({e}).") from e
    if not isinstance(info, parser.DocInfo) or info.tipo not in ("nfe", "nfce"):
        raise XMLRecusado("O portal devolveu um documento que não é NF-e nem NFC-e.")
    if info.chave != chave:
        raise XMLRecusado("O portal devolveu o XML de outra chave; o arquivo foi descartado.")
    if (info.emit_doc or "") != cnpj:
        raise XMLRecusado("O XML devolvido é de outro emitente; o arquivo foi descartado.")
    if not info.completo or not info.protocolo:
        raise XMLRecusado("O XML devolvido não traz a nota com o protocolo de autorização.")
    return info


class ClientePortalSVRS:
    """Sessão no portal com o A1 da empresa. Respeita um intervalo mínimo entre requisições."""

    def __init__(self, tr: Transporte, intervalo: float = 5, timeout: float = 30,
                 dormir=time.sleep, relogio=time.monotonic):
        self.tr = tr
        self.intervalo = max(0.0, float(intervalo))
        self.timeout = timeout
        self._dormir, self._relogio = dormir, relogio
        self._ultima: float | None = None

    def _esperar(self) -> None:
        if self._ultima is not None:
            falta = self.intervalo - (self._relogio() - self._ultima)
            if falta > 0:
                self._dormir(falta)

    def _requisitar(self, metodo: str, url: str, **kw):
        for _ in range(_MAX_REDIRECIONAMENTOS + 1):
            self._esperar()
            try:
                r = self.tr.requisitar(metodo, url, timeout=self.timeout, **kw)
            finally:
                self._ultima = self._relogio()
            if r.status_code in (403, 429):
                raise BloqueioPortal(f"O portal da SVRS recusou o acesso (HTTP {r.status_code}).")
            if r.status_code in (301, 302, 303, 307, 308):
                destino = urljoin(url, r.headers.get("Location", ""))
                partes = urlsplit(destino)
                if "/erro/forbidden" in partes.path.lower():
                    raise CertificadoRecusado("O portal da SVRS recusou o certificado digital da empresa.")
                verificar_desafio("", destino)
                if partes.hostname != _HOST:
                    raise ErroPortal(f"O portal redirecionou para outro endereço ({partes.hostname}).", True)
                metodo, url, kw = "GET", destino, {}
                continue
            if r.status_code >= 500:
                raise ErroComunicacao(f"Portal da SVRS indisponível (HTTP {r.status_code}).")
            if r.status_code >= 400:
                raise ErroPortal(f"O portal da SVRS respondeu HTTP {r.status_code}.")
            if len(r.content) > _TAMANHO_MAX:
                raise ErroPortal("Resposta do portal acima do tamanho esperado.")
            if not _parece_xml(r.content) and not r.content.startswith(b"PK"):
                verificar_desafio(r.text, url)
            return r
        raise ErroPortal("Redirecionamentos demais no portal da SVRS.", True)

    def _pagina(self, r):
        try:
            return lxml.html.fromstring(r.content)
        except (etree.ParserError, ValueError) as e:
            raise ErroPortal("O portal devolveu uma página ilegível.", True) from e

    @staticmethod
    def _conteudo_xml(r) -> bytes | None:
        if r.content.startswith(b"PK"):
            return _extrair_zip(r.content)
        return r.content if _parece_xml(r.content) else None

    def baixar(self, chave: str) -> bytes:
        """Devolve o XML (procNFe) da chave. Levanta ``ErroPortal`` e subclasses."""
        caminho = CAMINHOS.get(chave[20:22])
        if caminho is None:
            raise ErroPortal("Modelo de documento não atendido pelo download da SVRS.")
        url = BASE + caminho
        r = self._requisitar("GET", url)
        pagina = self._pagina(r)
        forms = pagina.xpath('//form[@id="frmDownloadXmlDfe"]') or \
            pagina.xpath('//form[.//input[@name="ChaveAcessoDfe"]]')
        if not forms:
            raise ErroPortal("A página de download não trouxe o formulário esperado; o portal pode ter mudado.", True)
        form = forms[0]
        dados = _campos(form)
        dados["ChaveAcessoDfe"] = chave
        botao = next((b for b in form.xpath('.//button|.//input[@type="submit"]')
                      if "consultar" in _normalizar(b.text_content() or b.get("value") or "")), None)
        if botao is not None and botao.get("name"):
            dados[botao.get("name")] = botao.get("value") or ""
        r = self._enviar(form, url, dados, botao)
        xml = self._conteudo_xml(r)
        if xml is not None:
            return xml

        pagina = self._pagina(r)
        exportar = pagina.xpath('//*[@id="btnExportar"]')
        if not exportar:
            raise ErroPortal(f"O portal não liberou o XML desta chave: {_mensagem(pagina)}")
        el = exportar[0]
        href = el.get("href")
        if el.tag == "a" and href and not href.startswith(("#", "javascript")):
            r = self._requisitar("GET", urljoin(url, href))
        else:
            form_exp = next(iter(el.xpath("ancestor::form")), None)
            if form_exp is None and el.get("form"):
                form_exp = next(iter(pagina.xpath(f'//form[@id="{el.get("form")}"]')), None)
            if form_exp is None:
                raise ErroPortal("A exportação do XML depende de recursos que o Synote não executa.", True)
            dados = _campos(form_exp)
            if el.get("name"):
                dados[el.get("name")] = el.get("value") or ""
            r = self._enviar(form_exp, url, dados, el)
        xml = self._conteudo_xml(r)
        if xml is None:
            raise ErroPortal("O portal não devolveu o arquivo XML da nota.")
        return xml

    def _enviar(self, form, url_pagina: str, dados: dict[str, str], botao=None):
        acao = (botao.get("formaction") if botao is not None else None) or form.get("action") or url_pagina
        destino = urljoin(url_pagina, acao)
        if urlsplit(destino).hostname != _HOST:
            raise ErroPortal("O formulário aponta para fora do portal da SVRS.", True)
        if (form.get("method") or "post").lower() == "get":
            return self._requisitar("GET", destino, params=dados)
        return self._requisitar("POST", destino, data=dados)
