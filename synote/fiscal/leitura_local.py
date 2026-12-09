"""Compara SPED no computador do usuário: leitura rápida de XML locais.

Varre as fontes escolhidas (pastas, XML soltos e ZIP, inclusive ZIP dentro de
ZIP), extrai de cada XML só o que o confronto usa e monta as notas em memória
para o mesmo motor do servidor (``confronto.confrontar``).

A leitura é dividida em lotes entre processos. Cada processo abre os próprios
arquivos: entre processos trafegam apenas caminhos e os dados já extraídos,
nunca o XML. ZIP é lido direto do arquivo, sem extrair nada para o disco.
"""

from __future__ import annotations

import io
import os
import re
import threading
import time
import zipfile
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Sequence

from lxml import etree

from . import confronto, parser
from .chave import MODELO_TIPO, formatar_documento
from .confronto import NOMES_TIPO_SPED, NotaFiscal, ResultadoConfronto
from .parser import EVENTOS_CANCELAMENTO, MANIFESTACAO_EVENTO, EventoInfo, XMLInvalido
from .sped import ArquivoSped, SpedInvalido, ler_sped

__all__ = ["ComparacaoLocal", "EstatisticaLeitura", "Leitura", "LeituraCancelada", "comparar_local", "ler_fontes",
           "montar_notas"]

# Limites contra arquivos absurdos e zip-bomb
TAMANHO_MAX_XML = 10 * 1024 * 1024            # um XML fiscal
TAMANHO_MAX_ZIP_INTERNO = 300 * 1024 * 1024   # ZIP dentro de ZIP (lido em memória)
TAMANHO_MAX_ANINHADO = 4 * 1024 ** 3          # total descompactado dentro de um ZIP interno
PROFUNDIDADE_MAX_ZIP = 3                      # ZIP dentro de ZIP dentro de ZIP dentro de ZIP
MAX_MEMBROS_ZIP = 2_000_000
RAZAO_MAX_ZIP_INTERNO = 200                   # compactação suspeita (acima de 20 MB)
MAX_ERROS = 200

_BR = timezone(timedelta(hours=-3))
_LOTE = 400                 # XML por tarefa
_LIMIAR_PARALELO = 8000     # abaixo disso abrir processos custa mais do que economiza
_XML_POR_PROCESSO = 2500    # para não abrir mais processos do que o trabalho pede
_MAX_PROCESSOS = 8           # acima disso o ganho some (medido com 100 mil XML)
_MAX_SUBPASTAS = 40
_CONCLUSIVAS = frozenset({"confirmada", "desconhecida", "nao_realizada"})
_SEM_PROTOCOLO = frozenset({"nfe", "nfce", "cte", "cteos"})


class LeituraCancelada(Exception):
    pass


# ---------------- o que sai de cada XML ----------------

class XmlNota(NamedTuple):
    chave: str
    tipo: str
    modelo: str | None
    serie: str | None
    numero: int | None
    emissao: date | None
    tp_nf: str | None
    emit_doc: str | None
    emit_nome: str | None
    dest_doc: str | None
    dest_nome: str | None
    valor: str | None
    valor_icms: str | None
    valor_st: str | None
    valor_ipi: str | None
    situacao: str
    protocolo: bool
    completo: bool
    participantes: tuple[tuple[str, str], ...]


class XmlEvento(NamedTuple):
    chave: str
    tp_evento: str
    autor_doc: str | None
    ocorrido_em: str


@dataclass
class _Lote:
    """Resultado de uma tarefa de leitura."""

    registros: list = field(default_factory=list)
    arquivos: int = 0
    invalidos: int = 0
    nao_reconhecidos: int = 0
    outros: int = 0
    erros: list[str] = field(default_factory=list)

    def erro(self, onde: str, mensagem: str) -> None:
        if len(self.erros) < MAX_ERROS:
            self.erros.append(f"{onde}: {mensagem}")


@dataclass
class EstatisticaLeitura:
    arquivos: int = 0            # XML encontrados (soltos e dentro de ZIP)
    notas: int = 0               # documentos distintos
    eventos: int = 0
    duplicados: int = 0          # XML repetidos da mesma chave
    invalidos: int = 0           # XML malformado ou ilegível
    nao_reconhecidos: int = 0    # XML que não é documento fiscal conhecido
    outros: int = 0              # documentos que não são escriturados (MDF-e)
    erros: list[str] = field(default_factory=list)
    processos: int = 1
    segundos: float = 0.0


@dataclass
class Leitura:
    """XML lidos das fontes, já sem repetição de chave."""

    notas: dict[str, XmlNota] = field(default_factory=dict)
    cancelamentos: set[str] = field(default_factory=set)
    # chave -> [(manifestação, autor, quando)]
    manifestacoes: dict[str, list[tuple[str, str | None, str]]] = field(default_factory=dict)
    estatistica: EstatisticaLeitura = field(default_factory=EstatisticaLeitura)


# ---------------- extração de um XML ----------------

_N = "{http://www.portalfiscal.inf.br/nfe}"
_T_PROC, _T_NFE, _T_INF = _N + "nfeProc", _N + "NFe", _N + "infNFe"
_T_IDE, _T_EMIT, _T_DEST = _N + "ide", _N + "emit", _N + "dest"
_T_AUT = _N + "autXML"
_C_PROT = f"{_N}protNFe/{_N}infProt"
_C_TOT = f"{_N}total/{_N}ICMSTot"
_C_TRANSP = f"{_N}transp/{_N}transporta"
_T_DOCS = (_N + "CNPJ", _N + "CPF", _N + "idEstrangeiro", _N + "NIF")
_RE_NFE = re.compile(rb"<(?:[A-Za-z_][\w.\-]*:)?(?:nfeProc|NFe)[\s>]")


def _tx(el, tag: str) -> str | None:
    if el is None:
        return None
    texto = el.findtext(tag)
    if texto is None:
        return None
    return texto.strip() or None


def _doc(el) -> str | None:
    if el is None:
        return None
    for tag in _T_DOCS:
        texto = _tx(el, tag)
        if texto:
            return texto
    return None


def _emissao(emitido_em) -> date | None:
    return emitido_em.astimezone(_BR).date() if emitido_em else None


def _nfe_direto(raiz) -> XmlNota | None:
    """NF-e/NFC-e no leiaute padrão, sem percorrer os itens.

    Lê os mesmos campos de ``parser.analisar``; devolve ``None`` quando a
    estrutura foge do padrão, e então quem lê é o leitor completo.
    """
    if raiz.tag == _T_PROC:
        nfe, prot = raiz.find(_T_NFE), raiz.find(_C_PROT)
        if nfe is None or prot is None:
            return None
    elif raiz.tag == _T_NFE:
        nfe, prot = raiz, None
    else:
        return None
    inf = nfe.find(_T_INF)
    if inf is None:
        return None
    ide, emit, dest, tot = inf.find(_T_IDE), inf.find(_T_EMIT), inf.find(_T_DEST), inf.find(_C_TOT)
    if ide is None or emit is None or tot is None:
        return None
    chave = (inf.get("Id") or "").replace("NFe", "").strip()
    modelo = _tx(ide, _N + "mod") or chave[20:22]
    participantes: list[tuple[str, str]] = []
    transp = _doc(inf.find(_C_TRANSP))
    if transp:
        participantes.append(("transportador", transp))
    for aut in inf.iterchildren(_T_AUT):
        terceiro = _doc(aut)
        if terceiro:
            participantes.append(("terceiro", terceiro))
            break
    return XmlNota(
        chave=chave,
        tipo=MODELO_TIPO.get(modelo, "nfe"),
        modelo=modelo,
        serie=_tx(ide, _N + "serie"),
        numero=int(_tx(ide, _N + "nNF") or 0) or None,
        emissao=_emissao(parser._data(_tx(ide, _N + "dhEmi") or _tx(ide, _N + "dEmi"))),
        tp_nf=_tx(ide, _N + "tpNF"),
        emit_doc=_doc(emit),
        emit_nome=_tx(emit, _N + "xNome"),
        dest_doc=_doc(dest),
        dest_nome=_tx(dest, _N + "xNome"),
        valor=_tx(tot, _N + "vNF"),
        valor_icms=_tx(tot, _N + "vICMS"),
        valor_st=_tx(tot, _N + "vST"),
        valor_ipi=_tx(tot, _N + "vIPI"),
        situacao=parser._situacao_cstat(_tx(prot, _N + "cStat")) if prot is not None else "autorizada",
        protocolo=bool(_tx(prot, _N + "nProt")),
        completo=True,
        participantes=tuple(participantes),
    )


def _texto(valor: Decimal | None) -> str | None:
    return None if valor is None else str(valor)


def _do_parser(info) -> XmlNota | XmlEvento | None:
    """Converte o resultado do leitor completo; ``None`` = documento não escriturado."""
    if isinstance(info, EventoInfo):
        return XmlEvento(info.chave, info.tp_evento, info.autor_doc,
                         info.ocorrido_em.isoformat() if info.ocorrido_em else "")
    if info.tipo == "mdfe":
        return None
    return XmlNota(
        chave=info.chave, tipo=info.tipo, modelo=info.modelo, serie=info.serie, numero=info.numero,
        emissao=_emissao(info.emitido_em), tp_nf=info.tp_nf, emit_doc=info.emit_doc, emit_nome=info.emit_nome,
        dest_doc=info.dest_doc, dest_nome=info.dest_nome, valor=_texto(info.valor),
        valor_icms=_texto(info.valor_icms), valor_st=_texto(info.valor_st), valor_ipi=_texto(info.valor_ipi),
        situacao=info.situacao, protocolo=bool(info.protocolo), completo=info.completo,
        participantes=tuple((papel, doc) for papel, doc in info.participantes.items() if doc),
    )


def extrair(xml: bytes) -> XmlNota | XmlEvento | None:
    """Dados de um XML fiscal para o confronto.

    NF-e e NFC-e no leiaute padrão seguem um caminho direto (uma leitura só,
    sem percorrer itens); todo o resto passa por ``parser.analisar``. Levanta
    ``XMLInvalido`` para XML malformado ou de tipo desconhecido.
    """
    if xml[:1] != b"<":
        xml = xml.lstrip(b"\xef\xbb\xbf \t\r\n")
    registro = None
    if _RE_NFE.search(xml, 0, 400):
        try:
            raiz = etree.fromstring(xml, parser._PARSER)
        except etree.XMLSyntaxError as e:
            raise XMLInvalido(f"XML malformado: {e}") from e
        registro = _nfe_direto(raiz)
    if registro is None:
        registro = _do_parser(parser.analisar(xml))
        if registro is None:
            return None
    if not registro.chave or len(registro.chave) > 60:
        raise XMLInvalido("Documento sem chave de acesso válida.")
    return registro


def _acumular(lote: _Lote, onde: str, xml: bytes) -> None:
    lote.arquivos += 1
    try:
        registro = extrair(xml)
    except XMLInvalido as e:
        if str(e).startswith("Tipo de XML não reconhecido"):
            lote.nao_reconhecidos += 1
        else:
            lote.invalidos += 1
            lote.erro(onde, str(e))
    except Exception as e:  # um XML estranho nunca interrompe a leitura
        lote.invalidos += 1
        lote.erro(onde, f"não foi possível ler ({type(e).__name__}: {e})")
    else:
        if registro is None:
            lote.outros += 1
        else:
            lote.registros.append(registro)


# ---------------- tarefas (executadas nos processos de leitura) ----------------

_ERROS_ZIP = (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, OSError, EOFError, ValueError)
_zips: dict[str, tuple[zipfile.ZipFile, list[zipfile.ZipInfo]]] = {}


def _iniciar_processo() -> None:
    """Processo de leitura: prioridade abaixo do normal e sem tratar Ctrl+C."""
    try:
        import signal
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):
        pass
    if os.name == "nt":
        try:
            import ctypes
            nucleo = ctypes.windll.kernel32
            nucleo.GetCurrentProcess.restype = ctypes.c_void_p
            nucleo.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            nucleo.SetPriorityClass(nucleo.GetCurrentProcess(), 0x00004000)  # BELOW_NORMAL_PRIORITY_CLASS
        except Exception:
            pass


def _membros(z: zipfile.ZipFile) -> tuple[list[zipfile.ZipInfo], list[zipfile.ZipInfo]]:
    """Separa os XML e os ZIP internos de um ZIP, na ordem do arquivo."""
    xmls, internos = [], []
    for info in z.infolist():
        nome = info.filename.lower()
        if info.is_dir() or nome.startswith("__macosx/") or nome.rsplit("/", 1)[-1].startswith("._"):
            continue
        if nome.endswith(".xml"):
            xmls.append(info)
        elif nome.endswith(".zip"):
            internos.append(info)
    return xmls, internos


def _zip_aberto(caminho: str) -> tuple[zipfile.ZipFile, list[zipfile.ZipInfo]]:
    """ZIP do disco aberto uma vez por processo (o índice de um ZIP grande é caro)."""
    achado = _zips.get(caminho)
    if achado is None:
        while len(_zips) >= 2:
            _zips.pop(next(iter(_zips)))[0].close()
        z = zipfile.ZipFile(caminho)
        achado = _zips[caminho] = (z, _membros(z)[0])
    return achado


def _ler_membro(z: zipfile.ZipFile, info: zipfile.ZipInfo, lote: _Lote, onde: str) -> None:
    if info.file_size > TAMANHO_MAX_XML:
        lote.arquivos += 1
        lote.invalidos += 1
        lote.erro(onde, "arquivo grande demais.")
        return
    try:
        xml = z.read(info)  # a leitura para no tamanho declarado, já conferido
    except _ERROS_ZIP as e:
        lote.arquivos += 1
        lote.invalidos += 1
        lote.erro(onde, f"não foi possível descompactar ({e}).")
        return
    _acumular(lote, onde, xml)


def _ler_zip_interno(z: zipfile.ZipFile, info: zipfile.ZipInfo, lote: _Lote, onde: str, nivel: int,
                     saldo: list[int]) -> None:
    """ZIP dentro de ZIP: descompactado em memória, dentro dos limites."""
    if nivel > PROFUNDIDADE_MAX_ZIP:
        lote.erro(onde, "ZIP dentro de ZIP além do limite de níveis.")
        return
    if info.file_size > TAMANHO_MAX_ZIP_INTERNO:
        lote.erro(onde, "ZIP interno acima de 300 MB; extraia-o e adicione a pasta.")
        return
    if info.file_size > 20 * 1024 * 1024 and info.file_size > RAZAO_MAX_ZIP_INTERNO * max(info.compress_size, 1):
        lote.erro(onde, "ZIP interno com compactação suspeita; ignorado.")
        return
    saldo[0] -= info.file_size
    if saldo[0] < 0:
        lote.erro(onde, "limite de dados descompactados atingido; ZIP interno ignorado.")
        return
    try:
        dados = z.read(info)  # a leitura para no tamanho declarado, já conferido
        interno = zipfile.ZipFile(io.BytesIO(dados))
    except _ERROS_ZIP as e:
        lote.erro(onde, f"ZIP interno inválido ({e}).")
        return
    del dados
    with interno:
        if len(interno.filelist) > MAX_MEMBROS_ZIP:
            lote.erro(onde, "ZIP interno com arquivos demais; ignorado.")
            return
        xmls, internos = _membros(interno)
        for membro in xmls:
            saldo[0] -= membro.file_size
            if saldo[0] < 0:
                lote.erro(onde, "limite de dados descompactados atingido; restante ignorado.")
                return
            _ler_membro(interno, membro, lote, f"{onde}/{membro.filename}")
        for membro in internos:
            _ler_zip_interno(interno, membro, lote, f"{onde}/{membro.filename}", nivel + 1, saldo)


def _tarefa_arquivos(caminhos: list[str]) -> _Lote:
    lote = _Lote()
    for caminho in caminhos:
        try:
            with open(caminho, "rb", buffering=0) as f:
                # o tamanho é conferido antes: pedir um bloco enorme ao sistema custa caro a cada arquivo
                grande = os.fstat(f.fileno()).st_size > TAMANHO_MAX_XML
                xml = b"" if grande else f.read()
        except OSError as e:
            lote.arquivos += 1
            lote.invalidos += 1
            lote.erro(caminho, f"não foi possível abrir ({e.strerror or e}).")
            continue
        if grande:
            lote.arquivos += 1
            lote.invalidos += 1
            lote.erro(caminho, "arquivo grande demais.")
            continue
        _acumular(lote, caminho, xml)
    return lote


def _tarefa_zip(caminho: str, inicio: int, fim: int) -> _Lote:
    lote = _Lote()
    try:
        z, xmls = _zip_aberto(caminho)
    except _ERROS_ZIP as e:
        lote.erro(caminho, f"ZIP inválido ({e}).")
        return lote
    for info in xmls[inicio:fim]:
        _ler_membro(z, info, lote, f"{caminho}/{info.filename}")
    return lote


def _tarefa_zip_interno(caminho: str, membro: str) -> _Lote:
    lote = _Lote()
    try:
        z = _zip_aberto(caminho)[0]
        info = z.getinfo(membro)
    except (*_ERROS_ZIP, KeyError) as e:
        lote.erro(caminho, f"ZIP inválido ({e}).")
        return lote
    _ler_zip_interno(z, info, lote, f"{caminho}/{membro}", 1, [TAMANHO_MAX_ANINHADO])
    return lote


# ---------------- varredura das fontes ----------------

def _varrer_pasta(pasta: str, arquivos: list[str], zips: list[str], cancelado: Callable[[], bool]) -> None:
    pendentes = [(pasta, 0)]
    while pendentes:
        if cancelado():
            raise LeituraCancelada()
        atual, nivel = pendentes.pop()
        try:
            with os.scandir(atual) as it:
                entradas = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subpastas = []
        for entrada in entradas:
            nome = entrada.name.lower()
            try:
                if entrada.is_dir():
                    if nivel < _MAX_SUBPASTAS:  # atalhos que apontam para a própria pasta
                        subpastas.append((entrada.path, nivel + 1))
                elif nome.endswith(".xml"):
                    arquivos.append(entrada.path)
                elif nome.endswith(".zip"):
                    zips.append(entrada.path)
            except OSError:
                continue
        pendentes.extend(reversed(subpastas))


def _planejar(fontes: Iterable[str | os.PathLike], cancelado: Callable[[], bool],
              erros: list[str]) -> tuple[list[tuple[int, Callable[..., _Lote], tuple]], int]:
    """Tarefas de leitura — (quantidade de XML, função, argumentos) — e a estimativa de XML ao todo."""
    arquivos: list[str] = []
    zips: list[str] = []
    for fonte in fontes:
        caminho = os.path.abspath(os.fspath(fonte))
        if os.path.isdir(caminho):
            _varrer_pasta(caminho, arquivos, zips, cancelado)
        elif not os.path.isfile(caminho):
            erros.append(f"{caminho}: não encontrado.")
        elif caminho.lower().endswith(".zip"):
            zips.append(caminho)
        else:
            arquivos.append(caminho)
    arquivos = list(dict.fromkeys(arquivos))
    tarefas: list[tuple[int, Callable[..., _Lote], tuple]] = []
    estimativa = 0
    for i in range(0, len(arquivos), _LOTE):
        parte = arquivos[i:i + _LOTE]
        tarefas.append((len(parte), _tarefa_arquivos, (parte,)))
    for caminho in dict.fromkeys(zips):
        if cancelado():
            raise LeituraCancelada()
        try:
            with zipfile.ZipFile(caminho) as z:
                if len(z.filelist) > MAX_MEMBROS_ZIP:
                    erros.append(f"{caminho}: ZIP com arquivos demais; ignorado.")
                    continue
                xmls, internos = _membros(z)
        except _ERROS_ZIP as e:
            erros.append(f"{caminho}: ZIP inválido ({e}).")
            continue
        for i in range(0, len(xmls), _LOTE):
            fim = min(i + _LOTE, len(xmls))
            tarefas.append((fim - i, _tarefa_zip, (caminho, i, fim)))
        for info in internos:
            tarefas.append((1, _tarefa_zip_interno, (caminho, info.filename)))
            estimativa += info.file_size // 4096  # o conteúdo só é conhecido depois de aberto
    return tarefas, estimativa + sum(t[0] for t in tarefas)


# ---------------- leitura ----------------

def _como_funcao(cancelar) -> Callable[[], bool]:
    if cancelar is None:
        return lambda: False
    if isinstance(cancelar, threading.Event):
        return cancelar.is_set
    return cancelar


def _processos(pedido: int | None, tarefas: int, estimativa: int) -> int:
    if pedido is None:
        if estimativa < _LIMIAR_PARALELO:
            return 1
        pedido = min(os.cpu_count() or 1, _MAX_PROCESSOS, estimativa // _XML_POR_PROCESSO)
    return max(1, min(pedido, tarefas, 61))


def _juntar(leitura: Leitura, lote: _Lote) -> None:
    """Soma um lote à leitura, ficando com o melhor XML de cada chave."""
    est = leitura.estatistica
    est.arquivos += lote.arquivos
    est.invalidos += lote.invalidos
    est.nao_reconhecidos += lote.nao_reconhecidos
    est.outros += lote.outros
    est.erros.extend(lote.erros[:max(0, MAX_ERROS - len(est.erros))])
    notas = leitura.notas
    for reg in lote.registros:
        if type(reg) is XmlEvento:
            est.eventos += 1
            if reg.tp_evento in EVENTOS_CANCELAMENTO:
                leitura.cancelamentos.add(reg.chave)
            elif reg.tp_evento in MANIFESTACAO_EVENTO:
                leitura.manifestacoes.setdefault(reg.chave, []).append(
                    (MANIFESTACAO_EVENTO[reg.tp_evento], reg.autor_doc, reg.ocorrido_em))
            continue
        atual = notas.get(reg.chave)
        if atual is None:
            notas[reg.chave] = reg
            continue
        est.duplicados += 1
        # XML completo vale mais que resumo; com protocolo, mais que sem
        melhor, outro = (reg, atual) if (reg.completo, reg.protocolo) > (atual.completo, atual.protocolo) \
            else (atual, reg)
        if melhor.situacao == "autorizada" and outro.situacao != "autorizada":
            melhor = melhor._replace(situacao=outro.situacao)  # cancelamento ou denegação prevalece
        notas[reg.chave] = melhor


def ler_fontes(fontes: Iterable[str | os.PathLike], *, processos: int | None = None,
               progresso: Callable[[int, int], None] | None = None,
               cancelar: Callable[[], bool] | threading.Event | None = None) -> Leitura:
    """Lê todos os XML das fontes: pastas (com subpastas), XML soltos e ZIP.

    ``processos``: quantidade de processos de leitura (padrão: um por núcleo,
    ou nenhum processo extra quando há poucos arquivos). ``progresso(lidos,
    total)`` é chamado a cada lote; ``cancelar`` (função ou ``Event``)
    interrompe com ``LeituraCancelada``. XML inválido não interrompe: é
    contado em ``estatistica.invalidos``.
    """
    inicio = time.perf_counter()
    cancelado = _como_funcao(cancelar)
    leitura = Leitura()
    est = leitura.estatistica
    tarefas, estimativa = _planejar(fontes, cancelado, est.erros)
    total = sum(t[0] for t in tarefas)
    feitos = 0
    if progresso:
        progresso(0, total)
    lotes: list[_Lote | None] = [None] * len(tarefas)

    def concluir(indice: int, lote: _Lote) -> None:
        nonlocal feitos, total
        lotes[indice] = lote
        previsto = tarefas[indice][0]
        feitos += lote.arquivos
        total += lote.arquivos - previsto  # ZIP interno: a quantidade só aparece depois de aberto
        if progresso:
            progresso(feitos, max(total, feitos))

    est.processos = _processos(processos, len(tarefas), estimativa)
    if est.processos <= 1:
        try:
            for i, (_, funcao, args) in enumerate(tarefas):
                if cancelado():
                    raise LeituraCancelada()
                concluir(i, funcao(*args))
        finally:
            for z, _ in _zips.values():
                z.close()
            _zips.clear()
    else:
        executor = ProcessPoolExecutor(max_workers=est.processos, initializer=_iniciar_processo)
        try:
            pendentes: dict[Future, int] = {executor.submit(funcao, *args): i
                                            for i, (_, funcao, args) in enumerate(tarefas)}
            while pendentes:
                prontos, _ = wait(pendentes, timeout=0.2, return_when=FIRST_COMPLETED)
                if cancelado():
                    raise LeituraCancelada()
                for futuro in prontos:
                    concluir(pendentes.pop(futuro), futuro.result())
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        executor.shutdown(wait=True)

    for lote in lotes:  # na ordem das fontes, para o resultado não depender de qual processo terminou antes
        if lote is not None:
            _juntar(leitura, lote)
    est.notas = len(leitura.notas)
    est.segundos = time.perf_counter() - inicio
    return leitura


# ---------------- notas para o confronto ----------------

def _dec(valor: str | None) -> Decimal | None:
    return parser._dec(valor)


def _manifestacao(eventos: list[tuple[str, str | None, str]] | None, proprios: set[str]) -> str:
    """Manifestação do contribuinte; a conclusiva mais recente prevalece sobre a ciência."""
    if not eventos:
        return ""
    meus = [e for e in eventos if e[1] is None or any(confronto.mesma_pessoa(e[1], p) for p in proprios)]
    conclusivas = [e for e in meus if e[0] in _CONCLUSIVAS]
    if conclusivas:
        return max(conclusivas, key=lambda e: e[2])[0]
    return meus[0][0] if meus else ""


def montar_notas(leitura: Leitura, arq: ArquivoSped) -> tuple[list[NotaFiscal], list[str]]:
    """Notas para o confronto, com papel e operação definidos pelo CNPJ do SPED.

    O contribuinte é o CNPJ do arquivo (e os estabelecimentos da
    EFD-Contribuições). CNPJ idêntico tem preferência. Mesma raiz de CNPJ:
    na EFD-Contribuições vale sempre (a escrituração é centralizada); na EFD
    ICMS/IPI vale o critério do servidor — havendo XML do CNPJ exato, os de
    outros estabelecimentos são desconsiderados; não havendo, todos os de
    mesma raiz são considerados. Em ambos os casos fica um aviso.
    Devolve ``(notas, avisos)``.
    """
    proprios = {c for c in ({arq.cnpj} | arq.estabelecimentos) if c}
    papeis: dict[str, tuple[str | None, bool]] = {}
    ha_exato = False
    for chave, x in leitura.notas.items():
        papel = confronto.definir_papel(x.tipo, x.emit_doc, x.dest_doc, dict(x.participantes), proprios,
                                        aceitar_raiz=True)
        papeis[chave] = papel
        ha_exato = ha_exato or papel[1]
    so_exato = arq.tipo != "efd_contrib" and ha_exato

    notas: list[NotaFiscal] = []
    outros_estab = por_raiz = sem_relacao = sem_protocolo = 0
    for chave, x in leitura.notas.items():
        papel, exato = papeis[chave]
        if papel is not None and not exato:
            if so_exato:
                papel, outros_estab = None, outros_estab + 1
            else:
                por_raiz += 1
        elif papel is None and not x.completo:
            papel = "destinatario"  # como no servidor: resumo só é distribuído ao destinatário
        elif papel is None:
            sem_relacao += 1
        if x.completo and not x.protocolo and x.tipo in _SEM_PROTOCOLO and x.situacao == "autorizada":
            sem_protocolo += 1
        papel = papel or "terceiro"
        notas.append(NotaFiscal(
            chave=chave, tipo=x.tipo, modelo=x.modelo, serie=x.serie, numero=x.numero, emissao=x.emissao,
            papel=papel, operacao=confronto.operacao_do_papel(papel, x.tp_nf),
            situacao="cancelada" if chave in leitura.cancelamentos else x.situacao,
            completo=x.completo, manifestacao=_manifestacao(leitura.manifestacoes.get(chave), proprios),
            emit_doc=x.emit_doc, emit_nome=x.emit_nome, dest_doc=x.dest_doc, dest_nome=x.dest_nome,
            valor=_dec(x.valor), valor_icms=_dec(x.valor_icms), valor_st=_dec(x.valor_st),
            valor_ipi=_dec(x.valor_ipi),
        ))
    notas.sort(key=lambda n: (n.emissao or date.min, n.chave))

    avisos: list[str] = []
    if outros_estab:
        avisos.append(f"XML de outros estabelecimentos (mesma raiz de CNPJ), desconsiderados: {outros_estab}.")
    if por_raiz and arq.tipo != "efd_contrib":
        avisos.append(f"Nenhum XML é do CNPJ {formatar_documento(arq.cnpj)}. XML de outro estabelecimento, de "
                      f"mesma raiz, considerados: {por_raiz}.")
    if sem_relacao:
        avisos.append(f"XML sem o CNPJ do SPED como emitente, destinatário ou tomador: {sem_relacao}.")
    if sem_protocolo:
        avisos.append(f"XML sem protocolo de autorização, tratados como autorizados: {sem_protocolo}.")
    return notas, avisos


# ---------------- comparação completa ----------------

@dataclass
class ComparacaoLocal:
    """Resultado do Compara SPED feito com XML locais."""

    arquivo_nome: str
    tipo_sped: str
    cnpj: str
    nome: str
    periodo_ini: date
    periodo_fim: date
    resumo: dict[str, Any]
    itens: list[dict[str, Any]]
    leitura: EstatisticaLeitura
    comparado_em: str = ""
    segundos: float = 0.0

    def identificacao(self) -> list[tuple[str, Any]]:
        return [
            ("Empresa", self.nome),
            ("CNPJ", formatar_documento(self.cnpj)),
            ("Período", f"{self.periodo_ini:%d/%m/%Y} a {self.periodo_fim:%d/%m/%Y}"),
            ("Arquivo", self.arquivo_nome),
            ("Tipo de SPED", NOMES_TIPO_SPED.get(self.tipo_sped, self.tipo_sped)),
            ("Comparado em", self.comparado_em),
            ("XML lidos", self.leitura.arquivos),
        ]

    def excel(self) -> bytes:
        """Planilha no mesmo formato do servidor."""
        return confronto.gerar_excel(self.identificacao(), self.resumo, self.itens, contexto="local")


def comparar_local(caminho_sped: str | os.PathLike, fontes: Sequence[str | os.PathLike], *,
                   tolerancia: Decimal = Decimal("0.02"), processos: int | None = None,
                   progresso: Callable[[str, int, int], None] | None = None,
                   cancelar: Callable[[], bool] | threading.Event | None = None) -> ComparacaoLocal:
    """Compara um arquivo SPED com os XML das fontes locais.

    ``progresso(etapa, feitos, total)``: etapa "sped", "leitura" ou
    "confronto". Levanta ``SpedInvalido`` (arquivo que não é EFD),
    ``LeituraCancelada`` ou ``OSError`` (arquivo do SPED ilegível).
    """
    from datetime import datetime

    inicio = time.perf_counter()
    avisar = progresso or (lambda etapa, feitos, total: None)
    avisar("sped", 0, 0)
    caminho = Path(caminho_sped)
    arq = ler_sped(caminho.read_bytes())
    plano = confronto.preparar(arq)
    leitura = ler_fontes(fontes, processos=processos, cancelar=cancelar,
                         progresso=lambda feitos, total: avisar("leitura", feitos, total))
    avisar("confronto", 0, 0)
    notas, avisos = montar_notas(leitura, arq)
    resultado: ResultadoConfronto = confronto.confrontar(arq, notas, plano=plano, tolerancia=tolerancia,
                                                         contexto="local")
    est = leitura.estatistica
    if est.invalidos:
        avisos.append(f"Arquivos XML ilegíveis: {est.invalidos}.")
    if not resultado.resumo["total_cofre"]:
        avisos.insert(0, "Nenhum XML com emissão no período do SPED foi encontrado nas fontes informadas.")
    resultado.resumo["avisos"] = resultado.resumo["avisos"] + avisos
    return ComparacaoLocal(
        arquivo_nome=caminho.name, tipo_sped=arq.tipo, cnpj=arq.cnpj, nome=arq.nome,
        periodo_ini=arq.dt_ini, periodo_fim=arq.dt_fim, resumo=resultado.resumo, itens=resultado.itens,
        leitura=est, comparado_em=datetime.now().strftime("%d/%m/%Y %H:%M"),
        segundos=time.perf_counter() - inicio,
    )
