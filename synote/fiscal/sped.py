"""Leitura de arquivos SPED: EFD ICMS/IPI e EFD-Contribuições.

Extrai apenas o necessário para confrontar a escrituração com os XML do
cofre: abertura (0000), participantes (0150) e os documentos fiscais
(C100, D100, C800 e A100) com os CFOP dos registros filhos.

Chaves e CNPJ são tratados como texto: o leiaute de 2027 admite
caracteres alfanuméricos.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from .chave import limpar_documento

TAMANHO_MAX_SPED = 300 * 1024 * 1024
MAX_DOCUMENTOS_SPED = 1_000_000

SITUACOES = {
    "00": "Documento regular",
    "01": "Regular extemporâneo",
    "02": "Cancelado",
    "03": "Cancelado extemporâneo",
    "04": "Denegado",
    "05": "Numeração inutilizada",
    "06": "Complementar",
    "07": "Complementar extemporâneo",
    "08": "Regime especial ou norma específica",
    "09": "Situação 09 (leiaute 2027)",
    "10": "Situação 10 (leiaute 2027)",
}
SIT_REGULARES = frozenset({"00", "01", "06", "07", "08"})
SIT_CANCELADAS = frozenset({"02", "03", "04"})
SIT_INUTILIZADA = "05"

# Registros filhos que trazem CFOP: {tipo do SPED: {registro: (registro pai, campo)}}
_CFOP_FILHOS = {
    "efd_icms": {"C190": ("C100", 3), "D190": ("D100", 3), "C850": ("C800", 3)},
    "efd_contrib": {"C170": ("C100", 11), "C810": ("C800", 2)},
}
# No Contribuições estes registros consolidam documentos sem identificar a chave
_CONSOLIDADOS = frozenset({"C180", "C190", "C490", "C860"})


class SpedInvalido(Exception):
    pass


@dataclass
class RegistroSped:
    """Documento fiscal escriturado (C100, D100, C800 ou A100)."""

    reg: str
    linha: int
    ind_oper: str = ""             # 0 entrada | 1 saída
    ind_emit: str = ""             # 0 emissão própria | 1 terceiros
    cod_part: str = ""
    cod_mod: str = ""
    cod_sit: str = ""
    serie: str = ""
    numero: int | None = None
    chave: str = ""
    dt_doc: date | None = None
    dt_e_s: date | None = None
    vl_doc: Decimal | None = None
    vl_icms: Decimal | None = None
    vl_icms_st: Decimal | None = None
    vl_ipi: Decimal | None = None
    vl_pis: Decimal | None = None
    vl_cofins: Decimal | None = None
    cnpj_estab: str = ""
    cfops: set[str] = field(default_factory=set)


@dataclass
class ArquivoSped:
    tipo: str                      # efd_icms | efd_contrib
    cnpj: str
    nome: str
    uf: str
    ie: str | None
    dt_ini: date
    dt_fim: date
    cod_ver: str = ""
    # COD_PART -> {"nome": ..., "doc": ...}
    participantes: dict[str, dict[str, str]] = field(default_factory=dict)
    # CNPJ dos estabelecimentos do Contribuições (0140 e C010/A010/D010)
    estabelecimentos: set[str] = field(default_factory=set)
    # True quando há registros consolidados, sem chave por documento (Contribuições)
    consolidado: bool = False
    documentos: list[RegistroSped] = field(default_factory=list)


# ---------------- utilidades ----------------

def _c(campos: list[str], n: int) -> str:
    """Campo ``n`` do leiaute (01 = REG); vazio quando a linha é mais curta."""
    return campos[n].strip() if n < len(campos) else ""


def _data(valor: str) -> date | None:
    if len(valor) != 8 or not valor.isdigit():
        return None
    try:
        return date(int(valor[4:]), int(valor[2:4]), int(valor[:2]))
    except ValueError:
        return None


def _dec(valor: str) -> Decimal | None:
    if not valor:
        return None
    if "," in valor:
        valor = valor.replace(".", "").replace(",", ".")
    try:
        numero = Decimal(valor)
    except InvalidOperation:
        return None
    return numero if numero.is_finite() else None


def _int(valor: str) -> int | None:
    return int(valor) if valor.isdigit() else None


def _chave(valor: str) -> str:
    return "".join(valor.split()).upper()


def _sit(valor: str) -> str:
    return valor.zfill(2) if valor.isdigit() else valor


# ---------------- registros ----------------

def _abertura(c: list[str]) -> ArquivoSped:
    cod_ver = _c(c, 2)
    if cod_ver.isdigit():
        ini, fim = _data(_c(c, 4)), _data(_c(c, 5))
        if ini and fim:
            return ArquivoSped(
                tipo="efd_icms", cnpj=limpar_documento(_c(c, 7) or _c(c, 8)), nome=_c(c, 6), uf=_c(c, 9).upper(),
                ie=_c(c, 10) or None, dt_ini=ini, dt_fim=fim, cod_ver=cod_ver)
        ini, fim = _data(_c(c, 6)), _data(_c(c, 7))
        if ini and fim:
            return ArquivoSped(
                tipo="efd_contrib", cnpj=limpar_documento(_c(c, 9)), nome=_c(c, 8), uf=_c(c, 10).upper(),
                ie=None, dt_ini=ini, dt_fim=fim, cod_ver=cod_ver)
    raise SpedInvalido("Registro 0000 não reconhecido: o arquivo não é uma EFD ICMS/IPI nem uma EFD-Contribuições.")


def _c100(c: list[str], linha: int, estab: str) -> RegistroSped:
    return RegistroSped(
        reg="C100", linha=linha, ind_oper=_c(c, 2), ind_emit=_c(c, 3), cod_part=_c(c, 4), cod_mod=_c(c, 5),
        cod_sit=_sit(_c(c, 6)), serie=_c(c, 7), numero=_int(_c(c, 8)), chave=_chave(_c(c, 9)),
        dt_doc=_data(_c(c, 10)), dt_e_s=_data(_c(c, 11)), vl_doc=_dec(_c(c, 12)), vl_icms=_dec(_c(c, 22)),
        vl_icms_st=_dec(_c(c, 24)), vl_ipi=_dec(_c(c, 25)), vl_pis=_dec(_c(c, 26)), vl_cofins=_dec(_c(c, 27)),
        cnpj_estab=estab)


def _d100(c: list[str], linha: int, estab: str) -> RegistroSped:
    return RegistroSped(
        reg="D100", linha=linha, ind_oper=_c(c, 2), ind_emit=_c(c, 3), cod_part=_c(c, 4), cod_mod=_c(c, 5),
        cod_sit=_sit(_c(c, 6)), serie=_c(c, 7), numero=_int(_c(c, 9)), chave=_chave(_c(c, 10)),
        dt_doc=_data(_c(c, 11)), dt_e_s=_data(_c(c, 12)), vl_doc=_dec(_c(c, 15)), vl_icms=_dec(_c(c, 20)),
        cnpj_estab=estab)


def _c800(c: list[str], linha: int, estab: str) -> RegistroSped:
    """CF-e SAT: sempre saída de emissão própria; a série é o número do equipamento."""
    return RegistroSped(
        reg="C800", linha=linha, ind_oper="1", ind_emit="0", cod_mod=_c(c, 2), cod_sit=_sit(_c(c, 3)),
        serie=_c(c, 10), numero=_int(_c(c, 4)), chave=_chave(_c(c, 11)), dt_doc=_data(_c(c, 5)),
        vl_doc=_dec(_c(c, 6)), vl_pis=_dec(_c(c, 7)), vl_cofins=_dec(_c(c, 8)), vl_icms=_dec(_c(c, 15)),
        cnpj_estab=estab)


def _a100(c: list[str], linha: int, estab: str) -> RegistroSped:
    """Serviços (Contribuições): contratado = entrada, prestado = saída."""
    return RegistroSped(
        reg="A100", linha=linha, ind_oper=_c(c, 2), ind_emit=_c(c, 3), cod_part=_c(c, 4), cod_mod="NFSe",
        cod_sit=_sit(_c(c, 5)), serie=_c(c, 6), numero=_int(_c(c, 8)), chave=_chave(_c(c, 9)),
        dt_doc=_data(_c(c, 10)), dt_e_s=_data(_c(c, 11)), vl_doc=_dec(_c(c, 12)), vl_pis=_dec(_c(c, 16)),
        vl_cofins=_dec(_c(c, 18)), cnpj_estab=estab)


_DOCUMENTOS = {"C100": _c100, "D100": _d100, "C800": _c800}


# ---------------- entrada principal ----------------

def ler_sped(conteudo: bytes) -> ArquivoSped:
    """Lê uma EFD (texto delimitado por ``|``). Linhas malformadas são ignoradas."""
    if len(conteudo) > TAMANHO_MAX_SPED:
        raise SpedInvalido("Arquivo SPED acima de 300 MB.")
    codificacao = "latin-1"
    fluxo = io.BytesIO(conteudo)
    if conteudo.startswith(b"\xef\xbb\xbf"):
        codificacao = "utf-8"
        fluxo.seek(3)

    arq: ArquivoSped | None = None
    atual: RegistroSped | None = None
    estab = ""
    filhos: dict[str, tuple[str, int]] = {}
    contrib = False

    for n, bruta in enumerate(fluxo, start=1):
        if b"\x00" in bruta:
            bruta = bruta.replace(b"\x00", b"")
        bruta = bruta.strip()
        if bruta[:1] != b"|" or bruta[5:6] != b"|":
            continue
        reg = bruta[1:5].decode("ascii", "replace").upper()

        if arq is None:
            if reg == "0000":
                arq = _abertura(bruta.decode(codificacao, "replace").split("|"))
                contrib = arq.tipo == "efd_contrib"
                filhos = _CFOP_FILHOS[arq.tipo]
            continue
        if reg == "9999":  # o que vem depois é a assinatura digital
            break
        if reg[1:] == "001":  # abertura de bloco
            atual, estab = None, ""
            continue

        if reg in filhos:
            pai, campo = filhos[reg]
            if atual is not None and atual.reg == pai:
                cfop = _c(bruta.decode(codificacao, "replace").split("|"), campo)
                if len(cfop) == 4 and cfop.isdigit():
                    atual.cfops.add(cfop)
            continue
        if contrib and reg in _CONSOLIDADOS:
            arq.consolidado = True
            atual = None
            continue
        if not (reg in _DOCUMENTOS or reg in ("0150", "0140", "A100", "A010", "C010", "D010")):
            continue

        if len(arq.documentos) >= MAX_DOCUMENTOS_SPED:
            raise SpedInvalido("Arquivo com documentos demais para uma única comparação.")
        c = bruta.decode(codificacao, "replace").split("|")
        if reg in _DOCUMENTOS:
            atual = _DOCUMENTOS[reg](c, n, estab or arq.cnpj)
            arq.documentos.append(atual)
        elif reg == "A100":
            if contrib:
                atual = _a100(c, n, estab or arq.cnpj)
                arq.documentos.append(atual)
        elif reg == "0150":
            cod = _c(c, 2)
            if cod:
                arq.participantes[cod] = {"nome": _c(c, 3), "doc": limpar_documento(_c(c, 5) or _c(c, 6))}
        elif contrib:  # 0140 e C010/A010/D010
            cnpj = limpar_documento(_c(c, 4 if reg == "0140" else 2))
            if cnpj:
                arq.estabelecimentos.add(cnpj)
            if reg != "0140":
                atual, estab = None, cnpj

    if arq is None:
        raise SpedInvalido("Registro 0000 não encontrado: o arquivo não parece ser um SPED.")
    return arq
