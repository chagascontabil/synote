"""Chave de acesso de DF-e (44 posições) e validação de CNPJ/CPF.

Layout:  cUF(2) AAMM(4) CNPJ(14) mod(2) série(3) nNF(9) tpEmis(1) cNF(8) cDV(1)

Já contempla o CNPJ alfanumérico (vigente desde julho/2026): nas posições
do CNPJ podem aparecer letras maiúsculas, e os dígitos verificadores usam
o valor ``ord(caractere) - 48``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

UF_CODIGO = {
    "RO": "11", "AC": "12", "AM": "13", "RR": "14", "PA": "15", "AP": "16", "TO": "17",
    "MA": "21", "PI": "22", "CE": "23", "RN": "24", "PB": "25", "PE": "26", "AL": "27",
    "SE": "28", "BA": "29", "MG": "31", "ES": "32", "RJ": "33", "SP": "35", "PR": "41",
    "SC": "42", "RS": "43", "MS": "50", "MT": "51", "GO": "52", "DF": "53",
}
CODIGO_UF = {v: k for k, v in UF_CODIGO.items()}

MODELO_TIPO = {"55": "nfe", "65": "nfce", "57": "cte", "67": "cteos", "58": "mdfe", "59": "cfe"}

_RE_CHAVE = re.compile(r"^\d{6}[0-9A-Z]{12}\d{2}\d{2}\d{3}\d{9}\d{1}\d{8}\d$")


def _valor(c: str) -> int:
    return ord(c) - 48


def so_digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def limpar_documento(texto: str | None) -> str:
    """Remove máscara de CNPJ/CPF preservando letras (CNPJ alfanumérico)."""
    return re.sub(r"[^0-9A-Za-z]", "", texto or "").upper()


def dv_chave(chave43: str) -> str:
    pesos = (2, 3, 4, 5, 6, 7, 8, 9)
    soma = sum(_valor(c) * pesos[i % 8] for i, c in enumerate(reversed(chave43)))
    resto = soma % 11
    return "0" if resto in (0, 1) else str(11 - resto)


def validar_chave(chave: str) -> bool:
    chave = (chave or "").strip().upper()
    return bool(_RE_CHAVE.match(chave)) and dv_chave(chave[:43]) == chave[43]


@dataclass(frozen=True)
class Chave:
    uf: str
    aamm: str
    cnpj: str
    modelo: str
    serie: int
    numero: int
    tp_emis: str
    cnf: str
    dv: str

    @property
    def texto(self) -> str:
        return (
            f"{self.uf}{self.aamm}{self.cnpj}{self.modelo}{self.serie:03d}"
            f"{self.numero:09d}{self.tp_emis}{self.cnf}{self.dv}"
        )

    @property
    def tipo(self) -> str:
        return MODELO_TIPO.get(self.modelo, "nfe")

    @property
    def sigla_uf(self) -> str:
        return CODIGO_UF.get(self.uf, "")

    @property
    def ano(self) -> int:
        return 2000 + int(self.aamm[:2])

    @property
    def mes(self) -> int:
        return int(self.aamm[2:])


def decompor(chave: str) -> Chave:
    chave = (chave or "").strip().upper()
    chave = re.sub(r"[^0-9A-Z]", "", chave)
    if chave.startswith("NFE") or chave.startswith("CTE"):
        chave = chave[3:]
    if not validar_chave(chave):
        raise ValueError("Chave de acesso inválida (formato ou dígito verificador).")
    return Chave(
        uf=chave[0:2], aamm=chave[2:6], cnpj=chave[6:20], modelo=chave[20:22],
        serie=int(chave[22:25]), numero=int(chave[25:34]), tp_emis=chave[34],
        cnf=chave[35:43], dv=chave[43],
    )


def montar(uf: str, aamm: str, cnpj: str, modelo: str, serie: int, numero: int,
           tp_emis: str = "1", cnf: str | int = 0) -> str:
    """Monta uma chave completa, calculando o DV."""
    cuf = UF_CODIGO.get(uf.upper(), uf)
    cnf_txt = f"{int(cnf):08d}" if not isinstance(cnf, str) else cnf.zfill(8)
    base = f"{cuf}{aamm}{cnpj}{modelo}{int(serie):03d}{int(numero):09d}{tp_emis}{cnf_txt}"
    if len(base) != 43:
        raise ValueError("Componentes da chave com tamanho inválido.")
    return base + dv_chave(base)


# ---------- CNPJ / CPF ----------

def validar_cnpj(cnpj: str) -> bool:
    cnpj = limpar_documento(cnpj)
    if not re.fullmatch(r"[0-9A-Z]{12}\d{2}", cnpj) or len(set(cnpj)) == 1:
        return False

    def dv(base: str) -> str:
        pesos = list(range(len(base) - 7, 1, -1)) + list(range(9, 1, -1))
        soma = sum(_valor(c) * p for c, p in zip(base, pesos))
        r = soma % 11
        return "0" if r < 2 else str(11 - r)

    d1 = dv(cnpj[:12])
    return cnpj[12:] == d1 + dv(cnpj[:12] + d1)


def validar_cpf(cpf: str) -> bool:
    cpf = so_digitos(cpf)
    if len(cpf) != 11 or len(set(cpf)) == 1:
        return False
    for n in (9, 10):
        soma = sum(int(cpf[i]) * (n + 1 - i) for i in range(n))
        if str((soma * 10) % 11 % 10) != cpf[n]:
            return False
    return True


def validar_documento(doc: str) -> bool:
    doc = limpar_documento(doc)
    return validar_cnpj(doc) if len(doc) == 14 else validar_cpf(doc)


def formatar_documento(doc: str | None) -> str:
    doc = limpar_documento(doc)
    if len(doc) == 14:
        return f"{doc[:2]}.{doc[2:5]}.{doc[5:8]}/{doc[8:12]}-{doc[12:]}"
    if len(doc) == 11:
        return f"{doc[:3]}.{doc[3:6]}.{doc[6:9]}-{doc[9:]}"
    return doc


def formatar_chave(chave: str | None) -> str:
    chave = chave or ""
    return " ".join(chave[i:i + 4] for i in range(0, len(chave), 4))
