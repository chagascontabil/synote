"""Compara SPED: motor de confronto entre a escrituração (EFD) e as notas.

Núcleo puro, sem banco de dados: recebe o ``ArquivoSped`` já lido e as notas
em memória (``NotaFiscal``) e devolve o resumo e a lista de divergências. É o
mesmo motor usado pelo servidor (notas do cofre) e pelo programa de mesa
(XML lidos do computador do usuário).

A comparação é feita por chave de acesso.
"""

from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Iterable, Sequence

from .chave import formatar_documento, limpar_documento
from .sped import (
    SIT_CANCELADAS,
    SIT_INUTILIZADA,
    SIT_REGULARES,
    SITUACOES,
    ArquivoSped,
    RegistroSped,
    SpedInvalido,
)

__all__ = ["CATEGORIAS", "INFORMATIVAS", "NOMES_CATEGORIA", "NOMES_OPERACAO", "NOMES_TIPO_SPED", "TIPOS_ESCRITURAVEIS",
           "NotaFiscal", "Plano", "ResultadoConfronto", "confrontar", "definir_papel", "gerar_excel", "mesma_pessoa",
           "nomes_categoria", "operacao_do_papel", "preparar"]

NOMES_CATEGORIA: dict[str, str] = {
    "falta_no_sped": "Falta no SPED",
    "falta_no_cofre": "Falta no cofre",
    "cancelada_escriturada": "Cancelada escriturada",
    "regular_como_cancelada": "Regular lançada como cancelada",
    "valor_divergente": "Valor divergente",
    "imposto_divergente": "Imposto divergente",
    "duplicada_no_sped": "Duplicada no SPED",
    "operacao_divergente": "Operação divergente",
    "data_divergente": "Data divergente",
    "numero_divergente": "Número/série divergente",
    "fora_do_periodo": "Fora do período",
    "resumo_sem_xml": "Só resumo (sem XML)",
    "cancelada_nao_escriturada": "Cancelada não escriturada",
}
CATEGORIAS = tuple(NOMES_CATEGORIA)
# Categorias que não são erro de escrituração: apenas avisam o usuário
INFORMATIVAS = frozenset({"resumo_sem_xml", "cancelada_nao_escriturada"})
NOMES_TIPO_SPED = {"efd_icms": "EFD ICMS/IPI", "efd_contrib": "EFD-Contribuições"}
NOMES_OPERACAO = {"entrada": "Entrada", "saida": "Saída"}
# Tipos de documento que entram no confronto (NFS-e só na EFD-Contribuições com A100)
TIPOS_ESCRITURAVEIS = frozenset({"nfe", "nfce", "cte", "cteos", "cfe"})

_TIPO_POR_MODELO = {"55": "nfe", "65": "nfce", "57": "cte", "67": "cteos", "59": "cfe", "NFSe": "nfse"}
_IND_OPER = {"entrada": "0", "saida": "1"}
_OPERACAO = {v: k for k, v in _IND_OPER.items()}
# Só quem escritura o documento: transportador, remetente etc. não entram como faltantes
_PAPEIS_ESCRITURAVEIS = frozenset({"emitente", "destinatario", "tomador"})
_IMPOSTOS = (("ICMS", "vl_icms", "valor_icms"), ("ICMS-ST", "vl_icms_st", "valor_st"), ("IPI", "vl_ipi", "valor_ipi"))

# Textos que dependem de onde vêm as notas: cofre (servidor) ou arquivos do usuário (local)
_TEXTOS = {
    "cofre": {
        "falta_no_cofre": "Falta no cofre",
        "sem_xml": "e sem XML no cofre.",
        "so_resumo": "O cofre só tem o resumo do documento; valores e impostos não foram conferidos.",
        "sem_registro": "XML autorizado no cofre sem registro no SPED.",
        "so_resumo_curto": " O cofre só tem o resumo do documento.",
        "total_notas": "Documentos no cofre (período)",
        "aba_faltam_notas": "Faltam no cofre",
    },
    "local": {
        "falta_no_cofre": "Falta nos XML",
        "sem_xml": "e sem XML nos arquivos informados.",
        "so_resumo": "Só há o resumo do documento; valores e impostos não foram conferidos.",
        "sem_registro": "XML autorizado sem registro no SPED.",
        "so_resumo_curto": " Só há o resumo do documento.",
        "total_notas": "XML no período",
        "aba_faltam_notas": "Faltam nos XML",
    },
}


def nomes_categoria(contexto: str = "cofre") -> dict[str, str]:
    """Nomes das categorias para exibição; no contexto local não existe "cofre"."""
    return {**NOMES_CATEGORIA, "falta_no_cofre": _TEXTOS[contexto]["falta_no_cofre"]}


# ---------------- estruturas ----------------

@dataclass(slots=True)
class NotaFiscal:
    """Documento fiscal em memória, com o que o confronto precisa."""

    chave: str
    tipo: str = "nfe"                  # nfe | nfce | cte | cteos | cfe | nfse
    modelo: str | None = None
    serie: str | None = None
    numero: int | None = None
    emissao: date | None = None        # data de emissão (horário de Brasília)
    # Papel do contribuinte no documento: emitente | destinatario | tomador | remetente | ... | terceiro
    papel: str = "destinatario"
    operacao: str = "entrada"          # entrada | saida (visão do contribuinte)
    situacao: str = "autorizada"       # autorizada | cancelada | denegada
    completo: bool = True              # False = só resumo
    manifestacao: str = ""             # "" | ciencia | confirmada | desconhecida | nao_realizada
    emit_doc: str | None = None
    emit_nome: str | None = None
    dest_doc: str | None = None
    dest_nome: str | None = None
    valor: Decimal | None = None
    valor_icms: Decimal | None = None
    valor_st: Decimal | None = None
    valor_ipi: Decimal | None = None


@dataclass
class Plano:
    """O que o SPED exige do confronto: registros válidos agrupados por identidade."""

    registros: list[RegistroSped]
    avisos: list[str]
    tipos: set[str]
    grupos: dict[str, list[RegistroSped]]
    ignorados_sped: int = 0

    @property
    def chaves(self) -> set[str]:
        """Chaves de acesso escrituradas (sem as NFS-e identificadas por número)."""
        return {i for i in self.grupos if ":" not in i}


@dataclass
class ResultadoConfronto:
    resumo: dict[str, Any]
    itens: list[dict[str, Any]] = field(default_factory=list)


# ---------------- utilidades ----------------

def _num(valor: Decimal | None) -> float | None:
    return None if valor is None else float(round(valor, 2))


def _moeda(valor: Decimal | None) -> str:
    texto = f"{valor or Decimal(0):,.2f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def _dia(d: date | None) -> str:
    return d.strftime("%d/%m/%Y") if d else "sem data"


def _serie(valor: str | None) -> str:
    return (valor or "").strip().lstrip("0")


def _situacao(reg: RegistroSped) -> str:
    return f"COD_SIT {reg.cod_sit or '?'} ({SITUACOES.get(reg.cod_sit, 'desconhecido')})"


def mesma_pessoa(a: str, b: str) -> bool:
    """CNPJ: mesma raiz (matriz e filiais); CPF: documento idêntico."""
    if len(a) == 14 and len(b) == 14:
        return a[:8] == b[:8]
    return bool(a) and a == b


def _pessoa(nome: str | None, doc: str | None) -> str:
    nome, doc = (nome or "").strip(), formatar_documento(doc)
    return f"{nome} ({doc})" if nome and doc else nome or doc


def _participante_nota(nota: NotaFiscal) -> str:
    if nota.papel == "emitente":
        return _pessoa(nota.dest_nome, nota.dest_doc)
    return _pessoa(nota.emit_nome, nota.emit_doc)


def _participante_sped(arq: ArquivoSped, reg: RegistroSped) -> str:
    p = arq.participantes.get(reg.cod_part)
    return _pessoa(p["nome"], p["doc"]) if p else ""


def _item(categoria: str, arq: ArquivoSped, nota: NotaFiscal | None = None, reg: RegistroSped | None = None,
          detalhe: str = "", valores: tuple[Decimal | None, Decimal | None] | None = None) -> dict[str, Any]:
    """Linha de divergência; os dados do XML têm preferência sobre os do SPED."""
    if valores is None:
        valores = (nota.valor if nota is not None else None, reg.vl_doc if reg is not None else None)
    data = (nota.emissao if nota is not None else None) or (reg and (reg.dt_doc or reg.dt_e_s)) or None
    numero = nota.numero if nota is not None and nota.numero is not None else (reg.numero if reg else None)
    return {
        "categoria": categoria,
        "chave": nota.chave if nota is not None else reg.chave if reg else "",
        "numero": numero,
        "serie": (nota.serie if nota is not None else None) or (reg.serie if reg else "") or "",
        "modelo": (nota.modelo if nota is not None else None) or (reg.cod_mod if reg else "") or "",
        "data": data.isoformat() if data else None,
        "operacao": nota.operacao if nota is not None else _OPERACAO.get(reg.ind_oper if reg else "", ""),
        "participante": _participante_nota(nota) if nota is not None else _participante_sped(arq, reg) if reg else "",
        "valor_xml": _num(valores[0]),
        "valor_sped": _num(valores[1]),
        "detalhe": detalhe,
    }


# ---------------- papel do contribuinte ----------------

def operacao_do_papel(papel: str, tp_nf: str | None) -> str:
    """Visão do contribuinte: quem emite segue o tpNF; os demais recebem (entrada)."""
    if papel == "emitente":
        return "entrada" if tp_nf == "0" else "saida"
    return "entrada"


def definir_papel(tipo: str, emit_doc: str | None, dest_doc: str | None, participantes: dict[str, str] | None,
                  proprios: Iterable[str], aceitar_raiz: bool = False) -> tuple[str | None, bool]:
    """Papel do contribuinte (CNPJ em ``proprios``) num documento.

    Devolve ``(papel, exato)``. O CNPJ idêntico tem preferência; com
    ``aceitar_raiz`` vale também a mesma raiz de CNPJ (matriz e filiais).
    ``papel`` é ``None`` quando o contribuinte não participa do documento.
    """
    candidatos: list[tuple[str, str]] = []
    if emit_doc:
        candidatos.append(("emitente", emit_doc))
    if dest_doc:
        candidatos.append(("tomador" if tipo in ("cte", "cteos", "nfse") else "destinatario", dest_doc))
    for papel, doc in reversed(list((participantes or {}).items())):
        if doc:
            candidatos.append((papel, doc))
    proprios = set(proprios)
    for papel, doc in candidatos:
        if doc in proprios:
            return papel, True
    if aceitar_raiz:
        for papel, doc in candidatos:
            if any(mesma_pessoa(doc, p) for p in proprios):
                return papel, False
    return None, False


# ---------------- preparação ----------------

def _registros_do_contribuinte(arq: ArquivoSped, cnpj_empresa: str | None,
                               nome_empresa: str) -> tuple[list[RegistroSped], list[str]]:
    """Confere o CNPJ e devolve os registros do estabelecimento, com os avisos."""
    avisos: list[str] = []
    registros = arq.documentos
    if cnpj_empresa is not None:
        doc_emp = limpar_documento(cnpj_empresa)
        cnpjs = {arq.cnpj} | arq.estabelecimentos
        if not any(mesma_pessoa(c, doc_emp) for c in cnpjs):
            raise SpedInvalido(
                f"Este SPED é de {arq.nome or 'outro contribuinte'} (CNPJ {formatar_documento(arq.cnpj)}) e não "
                f"pertence à empresa {nome_empresa} (CNPJ {formatar_documento(doc_emp)}).")
        if doc_emp in cnpjs:
            registros = [r for r in arq.documentos if r.cnpj_estab == doc_emp]
            outros = len(arq.documentos) - len(registros)
            if outros:
                avisos.append(f"{outros} registro(s) de outros estabelecimentos do arquivo foram desconsiderados.")
        else:
            avisos.append(f"O arquivo é do CNPJ {formatar_documento(arq.cnpj)}, de mesma raiz mas diferente do CNPJ "
                          "da empresa; todos os registros foram considerados.")
    if arq.consolidado:
        avisos.append("O arquivo tem escrituração consolidada (C180/C190/C490/C860): documentos consolidados não "
                      "trazem chave e podem aparecer como faltantes no SPED.")
    return registros, avisos


def _emitente_sped(arq: ArquivoSped, reg: RegistroSped) -> str:
    if reg.ind_emit == "0":
        return reg.cnpj_estab
    return arq.participantes.get(reg.cod_part, {}).get("doc", "")


def _identidade(arq: ArquivoSped, reg: RegistroSped) -> str | None:
    """Chave de acesso; NFS-e sem chave é identificada por prestador e número."""
    if reg.chave:
        return reg.chave
    if reg.reg == "A100" and reg.numero is not None:
        return f"nfse:{_emitente_sped(arq, reg)}:{reg.numero}"
    return None


def _fora_do_periodo(arq: ArquivoSped, reg: RegistroSped) -> bool:
    """Documento regular com emissão e entrada/saída (quando informada) fora do período."""
    if reg.cod_sit != "00" or reg.dt_doc is None:
        return False
    return all(not arq.dt_ini <= d <= arq.dt_fim for d in (reg.dt_doc, reg.dt_e_s) if d is not None)


def preparar(arq: ArquivoSped, cnpj_empresa: str | None = None, nome_empresa: str = "") -> Plano:
    """Seleciona os registros do contribuinte e os agrupa por identidade (chave).

    Com ``cnpj_empresa`` o arquivo precisa ser da mesma pessoa (mesma raiz de
    CNPJ) e, havendo vários estabelecimentos, ficam só os registros do CNPJ
    informado; sem ele, valem todos os registros do arquivo. Levanta
    ``SpedInvalido`` quando o arquivo é de outro contribuinte.
    """
    registros, avisos = _registros_do_contribuinte(arq, cnpj_empresa, nome_empresa)
    tipos = set(TIPOS_ESCRITURAVEIS)
    if arq.tipo == "efd_contrib" and any(r.reg == "A100" for r in registros):
        tipos.add("nfse")
    grupos: dict[str, list[RegistroSped]] = defaultdict(list)
    ignorados = 0
    for reg in registros:
        ident = _identidade(arq, reg) if _TIPO_POR_MODELO.get(reg.cod_mod) in tipos else None
        if ident is None:
            ignorados += 1
        else:
            grupos[ident].append(reg)
    return Plano(registros=registros, avisos=avisos, tipos=tipos, grupos=dict(grupos), ignorados_sped=ignorados)


# ---------------- comparação ----------------

def _conferir(arq: ArquivoSped, reg: RegistroSped, nota: NotaFiscal, tolerancia: Decimal,
              textos: dict[str, str]) -> list[dict[str, Any]]:
    """Divergências entre um registro do SPED e o XML correspondente."""
    itens: list[dict[str, Any]] = []
    regular = reg.cod_sit in SIT_REGULARES
    onde = f"{reg.reg}, linha {reg.linha}"

    if nota.situacao in ("cancelada", "denegada") and regular:
        itens.append(_item("cancelada_escriturada", arq, nota, reg,
                           f"XML {nota.situacao} e SPED com {_situacao(reg)} ({onde})."))
    elif nota.situacao == "autorizada" and reg.cod_sit in SIT_CANCELADAS:
        itens.append(_item("regular_como_cancelada", arq, nota, reg,
                           f"XML autorizado e SPED com {_situacao(reg)} ({onde})."))

    if regular and not nota.completo:
        itens.append(_item("resumo_sem_xml", arq, nota, reg, textos["so_resumo"]))
    elif regular:
        if reg.vl_doc is not None and nota.valor is not None and abs(reg.vl_doc - nota.valor) > tolerancia:
            itens.append(_item("valor_divergente", arq, nota, reg,
                               f"Valor do documento: XML {_moeda(nota.valor)} x SPED {_moeda(reg.vl_doc)} "
                               f"(diferença {_moeda(reg.vl_doc - nota.valor)}; {onde})."))
        for nome, campo_sped, campo_nota in _IMPOSTOS:
            v_sped = getattr(reg, campo_sped)
            if v_sped is None:
                continue
            v_xml = getattr(nota, campo_nota) or Decimal(0)
            if abs(v_sped - v_xml) > tolerancia:
                itens.append(_item("imposto_divergente", arq, nota, reg,
                                   f"{nome}: XML {_moeda(v_xml)} x SPED {_moeda(v_sped)} ({onde}).",
                                   valores=(v_xml, v_sped)))

    esperado = _IND_OPER.get(nota.operacao)
    if esperado and reg.ind_oper in _OPERACAO and reg.ind_oper != esperado:
        itens.append(_item("operacao_divergente", arq, nota, reg,
                           f"XML é {NOMES_OPERACAO[nota.operacao].lower()} e o SPED informa "
                           f"IND_OPER {reg.ind_oper} ({NOMES_OPERACAO[_OPERACAO[reg.ind_oper]].lower()}; {onde})."))

    if reg.dt_doc and nota.emissao and reg.dt_doc != nota.emissao:
        itens.append(_item("data_divergente", arq, nota, reg,
                           f"Emissão no XML em {_dia(nota.emissao)} e DT_DOC {_dia(reg.dt_doc)} no SPED ({onde})."))

    if reg.numero is not None and nota.numero is not None:
        serie_difere = nota.tipo != "nfse" and _serie(reg.serie) != _serie(nota.serie)
        if reg.numero != nota.numero or serie_difere:
            itens.append(_item("numero_divergente", arq, nota, reg,
                               f"XML nº {nota.numero} série {nota.serie or '0'} e SPED nº {reg.numero} "
                               f"série {reg.serie or '0'} ({onde})."))
    return itens


def confrontar(arq: ArquivoSped, notas: Iterable[NotaFiscal], *, plano: Plano | None = None,
               cnpj_empresa: str | None = None, nome_empresa: str = "",
               tolerancia: Decimal = Decimal("0.02"), contexto: str = "cofre") -> ResultadoConfronto:
    """Confronta a escrituração com as notas e devolve resumo e divergências.

    ``notas`` deve trazer, sem chave repetida, as notas do período e as de
    fora dele que o SPED cita; o período é separado aqui pela data de emissão.
    A ordem recebida define a ordem das notas faltantes no resultado.
    ``contexto`` ajusta só os textos: "cofre" (servidor) ou "local" (arquivos).
    """
    if plano is None:
        plano = preparar(arq, cnpj_empresa, nome_empresa)
    textos = _TEXTOS[contexto]
    tipos, grupos = plano.tipos, plano.grupos

    por_chave: dict[str, NotaFiscal] = {}
    do_periodo: list[NotaFiscal] = []
    for nota in notas:
        por_chave[nota.chave] = nota
        if nota.tipo in tipos and nota.emissao is not None and arq.dt_ini <= nota.emissao <= arq.dt_fim:
            do_periodo.append(nota)
    nfse_por_numero = {(n.emit_doc or "", n.numero): n for n in do_periodo
                       if n.tipo == "nfse" and n.numero is not None}

    itens: list[dict[str, Any]] = []
    casados: set[str] = set()
    for ident, regs in grupos.items():
        reg = regs[0]
        if len(regs) > 1:
            linhas = ", ".join(str(r.linha) for r in regs)
            itens.append(_item("duplicada_no_sped", arq, por_chave.get(ident), reg,
                               f"Chave escriturada {len(regs)} vezes (linhas {linhas})."))
        if _fora_do_periodo(arq, reg):
            itens.append(_item("fora_do_periodo", arq, por_chave.get(ident), reg,
                               f"DT_DOC {_dia(reg.dt_doc)} e DT_E_S {_dia(reg.dt_e_s)} fora do período da "
                               f"escrituração ({reg.reg}, linha {reg.linha})."))

        nota = por_chave.get(ident)
        if nota is None and reg.reg == "A100":
            nota = nfse_por_numero.get((_emitente_sped(arq, reg), reg.numero))
        if nota is None:
            if reg.cod_sit != SIT_INUTILIZADA:
                itens.append(_item("falta_no_cofre", arq, None, reg,
                                   f"Escriturado com {_situacao(reg)} ({reg.reg}, linha {reg.linha}) "
                                   f"{textos['sem_xml']}"))
            continue
        casados.add(nota.chave)
        itens.extend(_conferir(arq, reg, nota, tolerancia, textos))

    ignorados_notas = 0
    for nota in do_periodo:
        if nota.chave in casados:
            continue
        cancelada = nota.situacao in ("cancelada", "denegada")
        if cancelada and nota.papel == "emitente":
            itens.append(_item("cancelada_nao_escriturada", arq, nota, None,
                               f"Documento de emissão própria {nota.situacao} sem registro no SPED."))
        elif (nota.situacao == "autorizada" and nota.papel in _PAPEIS_ESCRITURAVEIS
              and nota.manifestacao not in ("desconhecida", "nao_realizada")):
            itens.append(_item("falta_no_sped", arq, nota, None,
                               textos["sem_registro"] + ("" if nota.completo else textos["so_resumo_curto"])))
        else:
            ignorados_notas += 1

    resumo: dict[str, Any] = {c: 0 for c in CATEGORIAS}
    for cat in ("falta_no_sped", "falta_no_cofre"):
        resumo[f"{cat}_entradas"] = resumo[f"{cat}_saidas"] = 0
    for item in itens:
        resumo[item["categoria"]] += 1
        chave_oper = f"{item['categoria']}_{item['operacao']}s"
        if chave_oper in resumo:
            resumo[chave_oper] += 1
    resumo.update(
        total_divergencias=sum(resumo[c] for c in CATEGORIAS if c not in INFORMATIVAS),
        total_informativas=sum(resumo[c] for c in INFORMATIVAS),
        total_sped=len(grupos),
        total_cofre=len(do_periodo),
        conferidos=len(casados),
        ignorados_sped=plano.ignorados_sped,
        ignorados_cofre=ignorados_notas,
        cnpj_arquivo=arq.cnpj,
        avisos=list(plano.avisos),
    )
    return ResultadoConfronto(resumo=resumo, itens=itens)


# ---------------- Excel ----------------

# (título, campo do item, formato): formato "@" grava como texto
_COL = {
    "tipo": ("Tipo", "categoria", None),
    "operacao": ("Operação", "operacao", None),
    "modelo": ("Modelo", "modelo", "@"),
    "serie": ("Série", "serie", "@"),
    "numero": ("Número", "numero", "0"),
    "data": ("Data", "data", "DD/MM/YYYY"),
    "participante": ("Participante", "participante", None),
    "valor_xml": ("Valor XML", "valor_xml", "#,##0.00"),
    "valor_sped": ("Valor SPED", "valor_sped", "#,##0.00"),
    "chave": ("Chave", "chave", "@"),
    "detalhe": ("Detalhe", "detalhe", None),
}
# (título ou texto variável, categorias, colunas)
_ABAS = (
    ("Faltam no SPED", ("falta_no_sped",),
     ("operacao", "modelo", "serie", "numero", "data", "participante", "valor_xml", "chave", "detalhe")),
    ("aba_faltam_notas", ("falta_no_cofre",),
     ("operacao", "modelo", "serie", "numero", "data", "participante", "valor_sped", "chave", "detalhe")),
    ("Divergências", tuple(c for c in CATEGORIAS if c not in ("falta_no_sped", "falta_no_cofre")),
     ("tipo", "operacao", "modelo", "serie", "numero", "data", "participante", "valor_xml", "valor_sped",
      "chave", "detalhe")),
)


def _celula(item: dict[str, Any], campo: str, nomes: dict[str, str]) -> Any:
    valor = item.get(campo)
    if campo == "categoria":
        return nomes.get(valor, valor)
    if campo == "operacao":
        return NOMES_OPERACAO.get(valor, valor or "")
    if campo == "data" and valor:
        return date.fromisoformat(valor)
    return valor


def _preencher(ws, cabecalho: list[str], linhas: list[list[Any]], formatos: list[str | None]) -> None:
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    negrito = Font(bold=True)
    for i, titulo in enumerate(cabecalho, start=1):
        ws.cell(row=1, column=i, value=titulo).font = negrito
    ws.freeze_panes = "A2"
    larguras = [len(t) for t in cabecalho]
    for n, linha in enumerate(linhas, start=2):
        for i, valor in enumerate(linha):
            if valor is None or valor == "":
                continue
            if isinstance(valor, str):
                valor = ILLEGAL_CHARACTERS_RE.sub("", valor)
            celula = ws.cell(row=n, column=i + 1, value=valor)
            if isinstance(valor, str):
                celula.data_type = "s"  # texto vindo de arquivo nunca vira fórmula
            if formatos[i]:
                celula.number_format = formatos[i]
            if isinstance(valor, date):
                tamanho = 10
            else:
                tamanho = len(f"{valor:,.2f}" if isinstance(valor, float) else str(valor))
            larguras[i] = max(larguras[i], tamanho)
    for i, largura in enumerate(larguras, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(largura + 2, 70)


def gerar_excel(identificacao: Sequence[tuple[str, Any]], resumo: dict[str, Any], itens: Sequence[dict[str, Any]],
                contexto: str = "cofre") -> bytes:
    """Planilha da comparação: resumo, faltantes e demais divergências.

    ``identificacao`` são as primeiras linhas do resumo, como
    ``[("Empresa", ...), ("CNPJ", ...), ("Período", ...)]``.
    """
    from openpyxl import Workbook

    textos, nomes = _TEXTOS[contexto], nomes_categoria(contexto)
    linhas: list[list[Any]] = [[rotulo, valor] for rotulo, valor in identificacao]
    linhas += [
        ["Documentos no SPED", resumo.get("total_sped", 0)],
        [textos["total_notas"], resumo.get("total_cofre", 0)],
        ["Documentos conferidos", resumo.get("conferidos", 0)],
        ["Total de divergências", resumo.get("total_divergencias", 0)],
        [None, None],
    ]
    for cat in CATEGORIAS:
        linhas.append([nomes[cat], resumo.get(cat, 0)])
        if f"{cat}_entradas" in resumo:
            linhas.append([f"{nomes[cat]} - entradas", resumo[f"{cat}_entradas"]])
            linhas.append([f"{nomes[cat]} - saídas", resumo[f"{cat}_saidas"]])
    for aviso in resumo.get("avisos") or []:
        linhas.append(["Aviso", aviso])

    wb = Workbook()
    ws = wb.active
    ws.title = "Resumo"
    _preencher(ws, ["Item", "Valor"], linhas, [None, None])
    for titulo, categorias, colunas in _ABAS:
        selecionados = [i for i in itens if i.get("categoria") in categorias]
        _preencher(wb.create_sheet(textos.get(titulo, titulo)), [_COL[c][0] for c in colunas],
                   [[_celula(i, _COL[c][1], nomes) for c in colunas] for i in selecionados],
                   [_COL[c][2] for c in colunas])
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()
