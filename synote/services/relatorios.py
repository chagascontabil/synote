"""Relatórios fiscais e fechamento mensal, calculados a partir das notas guardadas.

Só notas autorizadas entram nas somas de valores e impostos. Períodos e meses seguem o
horário de Brasília (as datas ficam em UTC no banco). As agregações são feitas no banco;
só a numeração (lacunas) e os produtos (itens dentro do XML) são calculados aqui.
"""

from __future__ import annotations

import re
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Mapping

from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from sqlalchemy import Select, and_, case, func, literal_column, select
from sqlalchemy.orm import Session

from ..db import agora, aware
from ..fiscal import parser
from ..fiscal.chave import formatar_documento
from ..models import TIPOS_DOC, Documento, DocumentoXML, Empresa, Fechamento, Usuario
from . import consultas
from .consultas import Filtros
from .exportacao import MAX_XML_ZIP, _ROTULO_TIPO, _anexar, _limpo, _planilha, _salvar, excel_documentos
from .ingestao import descompactar

_BR = timezone(timedelta(hours=-3))
_ZERO = Decimal("0.00")
_CENTAVO = Decimal("0.01")

MAX_DOCS_PRODUTOS = 3000   # XML lidos no relatório de produtos
MAX_FALTANTES = 60         # números faltantes mostrados por série
MAX_MESES = 120            # linhas do relatório mensal
MAX_PARCEIROS_TELA = 200
MAX_PARCEIROS_EXCEL = 5000
MAX_NAO_AUTORIZADAS_TELA = 500

NAO_AUTORIZADAS = ("cancelada", "denegada", "inutilizada")
TIPOS_NUMERADOS = ("nfe", "nfce", "cte", "cteos", "mdfe")   # numeração sequencial do próprio emitente
TIPOS_COM_ITENS = ("nfe", "nfce", "cfe")
IMPOSTOS = (("icms", "ICMS"), ("st", "ICMS-ST"), ("ipi", "IPI"), ("pis", "PIS"), ("cofins", "COFINS"),
            ("iss", "ISS"))
ROTULO_TIPO = {"nfe": "NF-e", "nfce": "NFC-e", "cte": "CT-e", "cteos": "CT-e OS", "mdfe": "MDF-e",
               "nfse": "NFS-e", "cfe": "CF-e"}
ROTULO_SITUACAO = {"fechado": "Fechado", "pronto": "Pronto para fechar", "pendencias": "Com pendências",
                   "sem_movimento": "Sem movimento"}

_CAMPOS = ("qtd", "valor", "icms", "st", "ipi", "pis", "cofins", "iss")
_AGREGADOS = (func.count(Documento.id), func.sum(Documento.valor), func.sum(Documento.valor_icms),
              func.sum(Documento.valor_st), func.sum(Documento.valor_ipi), func.sum(Documento.valor_pis),
              func.sum(Documento.valor_cofins), func.sum(Documento.valor_iss))


# ---------------- datas ----------------

def hoje() -> date:
    return datetime.now(_BR).date()


def primeiro_dia(ano: int, mes: int) -> date:
    return date(ano, mes, 1)


def mes_seguinte(ano: int, mes: int) -> tuple[int, int]:
    return (ano + 1, 1) if mes == 12 else (ano, mes + 1)


def mes_anterior(ano: int, mes: int) -> tuple[int, int]:
    return (ano - 1, 12) if mes == 1 else (ano, mes - 1)


def ultimo_dia(ano: int, mes: int) -> date:
    return date(*mes_seguinte(ano, mes), 1) - timedelta(days=1)


def ler_mes(texto: str | None) -> tuple[int, int] | None:
    """"AAAA-MM" → (ano, mês); None quando inválido."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", (texto or "").strip())
    if not m:
        return None
    ano, mes = int(m.group(1)), int(m.group(2))
    return (ano, mes) if 2000 <= ano <= 2100 and 1 <= mes <= 12 else None


def competencia(ano: int, mes: int) -> str:
    return f"{ano:04d}{mes:02d}"


def filtros_do_mes(ano: int, mes: int, empresa_id: int | None = None) -> Filtros:
    return Filtros(empresa_id=empresa_id, de=primeiro_dia(ano, mes), ate=ultimo_dia(ano, mes))


def filtros_de(p: Mapping[str, str], hoje_: date | None = None) -> Filtros:
    """Filtros dos relatórios (empresa, período e operação). Sem período, vale o mês atual."""
    bruto = consultas.de_parametros(p)
    de, ate = bruto.de, bruto.ate
    if de and not 2000 <= de.year <= 2100:
        de = None
    if ate and not 2000 <= ate.year <= 2100:
        ate = None
    ref = de or ate or hoje_ or hoje()
    de = de or primeiro_dia(ref.year, ref.month)
    ate = ate or ultimo_dia(ref.year, ref.month)
    if de > ate:
        de, ate = ate, de
    return Filtros(empresa_id=bruto.empresa_id, operacao=bruto.operacao, de=de, ate=ate)


def meses_entre(de: date, ate: date) -> list[tuple[int, int]]:
    meses, atual = [], (de.year, de.month)
    while atual <= (ate.year, ate.month):
        meses.append(atual)
        atual = mes_seguinte(*atual)
    return meses[-MAX_MESES:]


# ---------------- base das consultas ----------------

def _dec(valor) -> Decimal:
    if valor is None:
        return _ZERO
    return (valor if isinstance(valor, Decimal) else Decimal(str(valor))).quantize(_CENTAVO)


def _vazio() -> dict:
    d: dict = {c: _ZERO for c in _CAMPOS}
    d["qtd"] = 0
    d["impostos"] = _ZERO
    return d


def _grupo(numeros) -> dict:
    """Linha agregada (na ordem de _AGREGADOS) → dicionário com o total de impostos."""
    d: dict = {"qtd": int(numeros[0] or 0)}
    for campo, v in zip(_CAMPOS[1:], numeros[1:]):
        d[campo] = _dec(v)
    d["impostos"] = sum((d[c] for c, _ in IMPOSTOS), _ZERO)
    return d


def _somar(destino: dict, g: dict) -> None:
    for campo in (*_CAMPOS, "impostos"):
        destino[campo] += g[campo]


def _base(f: Filtros, tenant_id: int, ids: list[int] | None) -> Select:
    return consultas.aplicar(f, tenant_id, ids)


def _autorizadas(f: Filtros, tenant_id: int, ids: list[int] | None) -> Select:
    return _base(f, tenant_id, ids).where(Documento.situacao == "autorizada")


# A outra ponta da nota: quem emitiu, ou o destinatário quando a própria empresa é a emitente.
def _parceiro(coluna_emit, coluna_dest):
    return case((Documento.papel == "emitente", coluna_dest), else_=coluna_emit)


# ---------------- resumo ----------------

def resumo(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict:
    q = (_base(f, tenant_id, ids)
         .with_only_columns(Documento.tipo, Documento.operacao, Documento.situacao, *_AGREGADOS)
         .group_by(Documento.tipo, Documento.operacao, Documento.situacao))
    lados = {"entrada": _vazio(), "saida": _vazio()}
    canceladas = {"qtd": 0, "valor": _ZERO}
    tipos: dict[str, dict] = {}
    for tipo, operacao, situacao, *numeros in db.execute(q):
        g = _grupo(numeros)
        if situacao == "autorizada" and operacao in lados:
            _somar(lados[operacao], g)
            t = tipos.setdefault(tipo, {"tipo": tipo, "entrada": _vazio(), "saida": _vazio()})
            _somar(t[operacao], g)
        elif situacao in ("cancelada", "denegada"):
            canceladas["qtd"] += g["qtd"]
            canceladas["valor"] += g["valor"]
    ordem = {t: i for i, t in enumerate(TIPOS_DOC)}
    return {"entrada": lados["entrada"], "saida": lados["saida"], "canceladas": canceladas,
            "por_tipo": sorted(tipos.values(), key=lambda t: ordem.get(t["tipo"], 99))}


# ---------------- por mês ----------------

def _coluna_mes(meses: list[tuple[int, int]]):
    """Índice do mês (posição em ``meses``) de cada nota, pelo horário de Brasília."""
    ramos = []
    for i, (ano, mes) in enumerate(meses):
        fim = datetime(*mes_seguinte(ano, mes), 1, tzinfo=_BR)
        ramos.append((Documento.emitido_em < fim, literal_column(str(i))))
    return case(*ramos).label("mes")


def por_mes(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros,
            meses: list[tuple[int, int]]) -> list[dict]:
    """Uma linha por mês de ``meses`` (contíguos), com entradas e saídas autorizadas."""
    linhas = [{"ano": a, "mes": m, "rotulo": f"{m:02d}/{a}", "entrada": _vazio(), "saida": _vazio()}
              for a, m in meses]
    if not meses:
        return linhas
    inicio = datetime(meses[0][0], meses[0][1], 1, tzinfo=_BR)
    q = (_autorizadas(f, tenant_id, ids).where(Documento.emitido_em >= inicio)
         .with_only_columns(_coluna_mes(meses), Documento.operacao, *_AGREGADOS)
         .group_by("mes", Documento.operacao))
    for indice, operacao, *numeros in db.execute(q):
        if indice is None or operacao not in ("entrada", "saida"):
            continue
        _somar(linhas[int(indice)][operacao], _grupo(numeros))
    return linhas


def impostos_por_mes(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict:
    linhas = por_mes(db, tenant_id, ids, f, meses_entre(f.de, f.ate))
    total = {"entrada": _vazio(), "saida": _vazio()}
    for linha in linhas:
        for lado in total:
            _somar(total[lado], linha[lado])
    lados = [lado for lado in ("entrada", "saida") if not f.operacao or f.operacao == lado]
    return {"linhas": linhas, "total": total, "lados": lados}


def doze_meses(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> list[dict]:
    """Últimos 12 meses terminando no mês final do período, com a altura das barras do gráfico."""
    meses = [(f.ate.year, f.ate.month)]
    while len(meses) < 12:
        meses.insert(0, mes_anterior(*meses[0]))
    periodo = replace(f, de=primeiro_dia(*meses[0]), ate=ultimo_dia(*meses[-1]))
    linhas = por_mes(db, tenant_id, ids, periodo, meses)
    maximo = max([max(m["entrada"]["valor"], m["saida"]["valor"]) for m in linhas] + [_CENTAVO])
    for m in linhas:
        m["curto"] = f"{m['mes']:02d}/{m['ano'] % 100:02d}"
        m["h_e"] = round(float(m["entrada"]["valor"] / maximo) * 96)
        m["h_s"] = round(float(m["saida"]["valor"] / maximo) * 96)
    return linhas


# ---------------- por CFOP, UF e parceiro ----------------

def por_cfop(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict:
    """CFOP predominante de cada nota (NFS-e fica de fora: não tem CFOP)."""
    q = (_autorizadas(f, tenant_id, ids).where(Documento.tipo != "nfse")
         .with_only_columns(Documento.cfop, *_AGREGADOS).group_by(Documento.cfop))
    linhas, total = [], _vazio()
    for cfop, *numeros in db.execute(q):
        g = _grupo(numeros)
        g["cfop"] = cfop or ""
        linhas.append(g)
        _somar(total, g)
    linhas.sort(key=lambda l: (not l["cfop"], l["cfop"]))
    return {"linhas": linhas, "total": total}


def por_uf(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict:
    """UF de quem vendeu (entradas) e de quem comprou (saídas)."""
    uf = _parceiro(Documento.emit_uf, Documento.dest_uf).label("uf")
    q = (_autorizadas(f, tenant_id, ids).with_only_columns(uf, Documento.operacao, *_AGREGADOS)
         .group_by("uf", Documento.operacao))
    ufs: dict[str, dict] = {}
    total = {"entrada": _vazio(), "saida": _vazio(), "valor": _ZERO}
    for sigla, operacao, *numeros in db.execute(q):
        if operacao not in ("entrada", "saida"):
            continue
        g = _grupo(numeros)
        linha = ufs.setdefault(sigla or "", {"uf": sigla or "", "entrada": _vazio(), "saida": _vazio(),
                                             "valor": _ZERO})
        _somar(linha[operacao], g)
        linha["valor"] += g["valor"]
        _somar(total[operacao], g)
        total["valor"] += g["valor"]
    linhas = sorted(ufs.values(), key=lambda l: (-l["valor"], l["uf"]))
    return {"linhas": linhas, "total": total}


def por_parceiro(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros,
                 limite: int = MAX_PARCEIROS_TELA) -> dict:
    """Ranking por valor: fornecedores (entradas) e clientes (saídas)."""
    doc = _parceiro(Documento.emit_doc, Documento.dest_doc).label("doc")
    nome = func.max(_parceiro(Documento.emit_nome, Documento.dest_nome))
    valor = func.sum(Documento.valor)
    lados = {}
    for operacao in ("entrada", "saida"):
        if f.operacao and f.operacao != operacao:
            continue
        base = _autorizadas(replace(f, operacao=operacao), tenant_id, ids)
        qtd_total, valor_total = db.execute(base.with_only_columns(func.count(Documento.id), valor)).one()
        valor_total = _dec(valor_total)
        q = (base.with_only_columns(doc, nome, func.count(Documento.id), valor).group_by("doc")
             .order_by(func.coalesce(valor, 0).desc(), "doc").limit(limite + 1))
        linhas = []
        for documento, razao, qtd, soma in db.execute(q):
            soma = _dec(soma)
            linhas.append({"doc": documento or "", "nome": razao or "", "qtd": int(qtd or 0), "valor": soma,
                           "pct": float(soma / valor_total * 100) if valor_total else 0.0})
        lados[operacao] = {"linhas": linhas[:limite], "cortado": len(linhas) > limite, "limite": limite,
                           "qtd": int(qtd_total or 0), "valor": valor_total}
    return lados


# ---------------- canceladas e denegadas ----------------

def nao_autorizadas(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros,
                    limite: int = MAX_NAO_AUTORIZADAS_TELA) -> dict:
    q = _base(f, tenant_id, ids).where(Documento.situacao.in_(NAO_AUTORIZADAS))
    total, valor = db.execute(q.with_only_columns(func.count(Documento.id), func.sum(Documento.valor))).one()
    q = q.order_by(Documento.emitido_em.desc(), Documento.id.desc())
    return {"docs": list(db.scalars(q.limit(limite))) if limite else [], "total": int(total or 0),
            "valor": _dec(valor), "consulta": q, "limite": limite}


# ---------------- numeração ----------------

def lacunas(numeros: Iterable[int], maximo: int = MAX_FALTANTES) -> tuple[list[int], int]:
    """Números que faltam entre o menor e o maior: (os primeiros ``maximo``, quantidade total)."""
    ordenados = sorted(set(numeros))
    if not ordenados:
        return [], 0
    total = ordenados[-1] - ordenados[0] + 1 - len(ordenados)
    faltam: list[int] = []
    for a, b in zip(ordenados, ordenados[1:]):
        if len(faltam) >= maximo:
            break
        if b - a > 1:
            faltam.extend(range(a + 1, min(b, a + 1 + maximo - len(faltam))))
    return faltam, total


def _serie(texto: str | None) -> str:
    texto = (texto or "").strip()
    return str(int(texto)) if texto.isdigit() else texto


def _series_emitidas(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict[tuple, set[int]]:
    """(empresa, tipo, série) → números das notas emitidas pela empresa no período."""
    q = (_base(replace(f, operacao=""), tenant_id, ids)
         .where(Documento.papel == "emitente", Documento.numero.is_not(None),
                Documento.tipo.in_(TIPOS_NUMERADOS))
         .with_only_columns(Documento.empresa_id, Documento.tipo, Documento.serie, Documento.numero))
    series: dict[tuple, set[int]] = defaultdict(set)
    for empresa_id, tipo, serie, numero in db.execute(q):
        if numero and numero > 0:
            series[(empresa_id, tipo, _serie(serie))].add(int(numero))
    return series


def numeracao(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros) -> dict:
    """Sequência das notas emitidas, por empresa e série (todas as situações contam como usadas)."""
    series = _series_emitidas(db, tenant_id, ids, f)
    empresas = {}
    if series:
        empresas = {i: (nome, doc) for i, nome, doc in db.execute(
            select(Empresa.id, Empresa.razao_social, Empresa.documento)
            .where(Empresa.tenant_id == tenant_id, Empresa.id.in_({k[0] for k in series})))}
    ordem = {t: i for i, t in enumerate(TIPOS_DOC)}
    linhas = []
    for (empresa_id, tipo, serie), numeros in series.items():
        faltam, total = lacunas(numeros)
        nome, doc = empresas.get(empresa_id, ("", ""))
        linhas.append({"empresa_id": empresa_id, "empresa": nome, "documento": doc, "tipo": tipo, "serie": serie,
                       "primeiro": min(numeros), "ultimo": max(numeros), "qtd": len(numeros),
                       "faltantes": faltam, "total_faltantes": total})
    linhas.sort(key=lambda l: (l["empresa"], ordem.get(l["tipo"], 99), l["serie"].zfill(6)))
    return {"linhas": linhas, "faltantes": sum(l["total_faltantes"] for l in linhas)}


# ---------------- produtos (NCM) ----------------

def produtos(db: Session, tenant_id: int, ids: list[int] | None, f: Filtros,
             limite: int = MAX_DOCS_PRODUTOS) -> dict:
    """Soma por NCM e por produto, lendo os itens dos XML completos (as notas mais recentes primeiro)."""
    base = (_autorizadas(f, tenant_id, ids)
            .where(Documento.completo.is_(True), Documento.tipo.in_(TIPOS_COM_ITENS))
            .join_from(Documento, DocumentoXML, DocumentoXML.documento_id == Documento.id))
    total = db.scalar(base.with_only_columns(func.count(Documento.id))) or 0
    q = (base.with_only_columns(DocumentoXML.conteudo)
         .order_by(Documento.emitido_em.desc(), Documento.id.desc()).limit(limite))
    ncms: dict[str, dict] = {}
    itens: dict[tuple, dict] = {}
    lidos = 0
    for (conteudo,) in db.execute(q.execution_options(yield_per=100)):
        lidos += 1
        try:
            lista = parser.itens_nfe(descompactar(conteudo))
        except (parser.XMLInvalido, ValueError, OSError):
            continue
        for it in lista:
            valor, quantidade = it.valor_total or Decimal(0), it.quantidade or Decimal(0)
            n = ncms.setdefault(it.ncm, {"ncm": it.ncm, "itens": 0, "quantidade": Decimal(0), "valor": Decimal(0)})
            n["itens"] += 1
            n["quantidade"] += quantidade
            n["valor"] += valor
            descricao = " ".join(it.descricao.split())
            p = itens.setdefault((descricao.upper(), it.ncm, it.cfop), {
                "descricao": descricao, "ncm": it.ncm, "cfop": it.cfop, "unidade": it.unidade, "itens": 0,
                "quantidade": Decimal(0), "valor": Decimal(0)})
            p["itens"] += 1
            p["quantidade"] += quantidade
            p["valor"] += valor
    por_ncm = sorted(ncms.values(), key=lambda n: (-n["valor"], n["ncm"]))
    por_produto = sorted(itens.values(), key=lambda p: (-p["valor"], p["descricao"]))
    return {"por_ncm": por_ncm, "por_produto": por_produto, "lidos": lidos, "notas": total,
            "cortado": total > limite, "limite": limite,
            "valor": sum((n["valor"] for n in por_ncm), Decimal(0))}


# ---------------- visões e planilhas ----------------

def calcular(visao: str, db: Session, tenant_id: int, ids: list[int] | None, f: Filtros,
             completo: bool = False) -> dict:
    """Dados de uma visão. ``completo`` (planilha) dispensa os cortes feitos para a tela."""
    if visao == "cfop":
        return por_cfop(db, tenant_id, ids, f)
    if visao == "uf":
        return por_uf(db, tenant_id, ids, f)
    if visao == "parceiros":
        return por_parceiro(db, tenant_id, ids, f, MAX_PARCEIROS_EXCEL if completo else MAX_PARCEIROS_TELA)
    if visao == "impostos":
        return impostos_por_mes(db, tenant_id, ids, f)
    if visao == "canceladas":
        return nao_autorizadas(db, tenant_id, ids, f, 0 if completo else MAX_NAO_AUTORIZADAS_TELA)
    if visao == "numeracao":
        return numeracao(db, tenant_id, ids, f)
    if visao == "produtos":
        return produtos(db, tenant_id, ids, f)
    dados = resumo(db, tenant_id, ids, f)
    dados["meses"] = doze_meses(db, tenant_id, ids, f)
    return dados


def _n(valor) -> float:
    return float(valor or 0)


def _livro(folhas: list[tuple[str, list[str], Iterable[list]]]) -> bytes:
    """Planilha com uma ou mais folhas (cabeçalho em negrito, sem fórmula injetada)."""
    wb = None
    for titulo, cabecalho, linhas in folhas:
        if wb is None:
            wb, ws = _planilha(titulo, cabecalho)
        else:
            ws = wb.create_sheet(titulo)
            ws.freeze_panes = "A2"
            celulas = []
            for texto in cabecalho:
                c = WriteOnlyCell(ws, value=texto)
                c.font = Font(bold=True)
                celulas.append(c)
            ws.append(celulas)
        for linha in linhas:
            _anexar(ws, linha)
    return _salvar(wb)


def _impostos(g: dict) -> list[float]:
    return [_n(g[c]) for c, _ in IMPOSTOS]


def excel(db: Session, visao: str, dados: dict) -> bytes:
    """A mesma tabela da tela, em planilha."""
    rotulos = [r for _, r in IMPOSTOS]
    if visao == "cfop":
        linhas = [[l["cfop"] or "Sem CFOP", l["qtd"], _n(l["valor"]), _n(l["icms"]), _n(l["st"]), _n(l["ipi"])]
                  for l in dados["linhas"]]
        t = dados["total"]
        linhas.append(["Total", t["qtd"], _n(t["valor"]), _n(t["icms"]), _n(t["st"]), _n(t["ipi"])])
        return _livro([("Por CFOP", ["CFOP", "Notas", "Valor", "ICMS", "ICMS-ST", "IPI"], linhas)])
    if visao == "uf":
        def linha_uf(rotulo, l):
            return [rotulo, l["entrada"]["qtd"], _n(l["entrada"]["valor"]), l["saida"]["qtd"],
                    _n(l["saida"]["valor"]), _n(l["valor"])]
        linhas = [linha_uf(l["uf"] or "Não informada", l) for l in dados["linhas"]]
        linhas.append(linha_uf("Total", dados["total"]))
        return _livro([("Por UF", ["UF", "Entradas", "Valor das entradas", "Saídas", "Valor das saídas",
                                   "Valor total"], linhas)])
    if visao == "parceiros":
        linhas = []
        for operacao, lado in dados.items():
            for l in lado["linhas"]:
                linhas.append(["Fornecedor" if operacao == "entrada" else "Cliente", l["doc"],
                               l["nome"] or "Não identificado", l["qtd"], _n(l["valor"]), round(l["pct"], 2)])
        return _livro([("Fornecedores e clientes", ["Tipo", "CNPJ/CPF", "Nome", "Notas", "Valor",
                                                    "Participação (%)"], linhas)])
    if visao == "impostos":
        linhas = []
        for l in dados["linhas"]:
            for lado in dados["lados"]:
                g = l[lado]
                linhas.append([l["rotulo"], "Entradas" if lado == "entrada" else "Saídas", g["qtd"],
                               _n(g["valor"]), *_impostos(g)])
        for lado in dados["lados"]:
            g = dados["total"][lado]
            linhas.append(["Total", "Entradas" if lado == "entrada" else "Saídas", g["qtd"], _n(g["valor"]),
                           *_impostos(g)])
        return _livro([("Impostos por mês", ["Mês", "Operação", "Notas", "Valor", *rotulos], linhas)])
    if visao == "canceladas":
        return excel_documentos(db, db.scalars(dados["consulta"].execution_options(yield_per=500)))
    if visao == "numeracao":
        linhas = []
        for l in dados["linhas"]:
            faltam = ", ".join(str(n) for n in l["faltantes"])
            if l["total_faltantes"] > len(l["faltantes"]):
                faltam += " …"
            linhas.append([l["empresa"], l["documento"], ROTULO_TIPO.get(l["tipo"], l["tipo"]), l["serie"],
                           l["primeiro"], l["ultimo"], l["qtd"], l["total_faltantes"], faltam])
        return _livro([("Numeração", ["Empresa", "CNPJ", "Documento", "Série", "Primeiro número",
                                      "Último número", "Notas", "Faltantes", "Números faltantes"], linhas)])
    if visao == "produtos":
        return _livro([
            ("Por NCM", ["NCM", "Itens", "Quantidade", "Valor"],
             [[n["ncm"], n["itens"], _n(n["quantidade"]), _n(n["valor"])] for n in dados["por_ncm"]]),
            ("Por produto", ["Descrição", "NCM", "CFOP", "Unidade", "Itens", "Quantidade", "Valor"],
             [[p["descricao"], p["ncm"], p["cfop"], p["unidade"], p["itens"], _n(p["quantidade"]), _n(p["valor"])]
              for p in dados["por_produto"]]),
        ])
    e, s = dados["entrada"], dados["saida"]
    indicadores = [["Notas autorizadas", e["qtd"], s["qtd"]], ["Valor total", _n(e["valor"]), _n(s["valor"])]]
    indicadores += [[rotulo, _n(e[campo]), _n(s[campo])] for campo, rotulo in IMPOSTOS]
    indicadores.append(["Total de impostos destacados", _n(e["impostos"]), _n(s["impostos"])])
    indicadores.append(["Canceladas e denegadas (notas)", dados["canceladas"]["qtd"], None])
    indicadores.append(["Canceladas e denegadas (valor)", _n(dados["canceladas"]["valor"]), None])
    return _livro([
        ("Resumo", ["Indicador", "Entradas", "Saídas"], indicadores),
        ("Por tipo", ["Documento", "Entradas", "Valor das entradas", "Saídas", "Valor das saídas"],
         [[ROTULO_TIPO.get(t["tipo"], t["tipo"]), t["entrada"]["qtd"], _n(t["entrada"]["valor"]),
           t["saida"]["qtd"], _n(t["saida"]["valor"])] for t in dados["por_tipo"]]),
        ("12 meses", ["Mês", "Entradas", "Valor das entradas", "Saídas", "Valor das saídas"],
         [[m["rotulo"], m["entrada"]["qtd"], _n(m["entrada"]["valor"]), m["saida"]["qtd"], _n(m["saida"]["valor"])]
          for m in dados["meses"]]),
    ])


# ---------------- fechamento mensal ----------------

def situacao_do_mes(db: Session, tenant_id: int, ids: list[int] | None, empresas: list[Empresa],
                    ano: int, mes: int) -> list[dict]:
    """Movimento, pendências e situação do mês de cada empresa, em três consultas no total."""
    f = filtros_do_mes(ano, mes)
    autorizada = Documento.situacao == "autorizada"

    def conta(*cond):
        return func.count(case((and_(autorizada, *cond), Documento.id)))

    def soma(*cond):
        return func.sum(case((and_(autorizada, *cond), Documento.valor)))

    entrada, saida = Documento.operacao == "entrada", Documento.operacao == "saida"
    q = (_base(f, tenant_id, ids).with_only_columns(
        Documento.empresa_id, func.count(Documento.id),
        conta(entrada), soma(entrada), conta(saida), soma(saida),
        conta(Documento.completo.is_(False)),
        conta(Documento.tipo == "nfe", Documento.papel == "destinatario",
              Documento.manifestacao.in_(("", "ciencia"))),
        func.count(case((Documento.situacao.in_(("cancelada", "denegada")), Documento.id))),
    ).group_by(Documento.empresa_id))
    numeros = {linha[0]: linha[1:] for linha in db.execute(q)}

    series: dict[int, list[dict]] = defaultdict(list)
    for (empresa_id, tipo, serie), usados in _series_emitidas(db, tenant_id, ids, f).items():
        faltam, total = lacunas(usados)
        if total:
            series[empresa_id].append({"tipo": tipo, "serie": serie, "faltantes": faltam, "total": total})

    q_fech = select(Fechamento).where(Fechamento.tenant_id == tenant_id,
                                      Fechamento.competencia == competencia(ano, mes))
    if ids is not None:
        q_fech = q_fech.where(Fechamento.empresa_id.in_(ids or [-1]))
    fechamentos = {fe.empresa_id: fe for fe in db.scalars(q_fech)}

    linhas = []
    for emp in empresas:
        total, qtd_e, valor_e, qtd_s, valor_s, sem_xml, a_manifestar, canceladas = \
            numeros.get(emp.id, (0, 0, None, 0, None, 0, 0, 0))
        faltantes = sum(s["total"] for s in series.get(emp.id, []))
        linha = {
            "empresa": emp, "total": int(total or 0),
            "entrada": {"qtd": int(qtd_e or 0), "valor": _dec(valor_e)},
            "saida": {"qtd": int(qtd_s or 0), "valor": _dec(valor_s)},
            "canceladas": int(canceladas or 0), "sem_xml": int(sem_xml or 0),
            "a_manifestar": int(a_manifestar or 0), "faltantes": faltantes,
            "series": sorted(series.get(emp.id, []), key=lambda s: (s["tipo"], s["serie"].zfill(6))),
            "fechamento": fechamentos.get(emp.id),
        }
        linha["pendencias"] = linha["sem_xml"] + linha["a_manifestar"] + linha["faltantes"]
        if linha["fechamento"] is not None:
            linha["situacao"] = "fechado"
        elif linha["total"] == 0:
            linha["situacao"] = "sem_movimento"
        else:
            linha["situacao"] = "pendencias" if linha["pendencias"] else "pronto"
        # notas que chegaram (ou saíram) depois de o mês ter sido fechado
        guardado = (linha["fechamento"].resumo or {}) if linha["fechamento"] is not None else {}
        linha["mudou"] = bool(guardado) and (
            guardado.get("entradas", {}).get("qtd") != linha["entrada"]["qtd"]
            or guardado.get("saidas", {}).get("qtd") != linha["saida"]["qtd"])
        linhas.append(linha)
    return linhas


def situacao_da_empresa(db: Session, empresa: Empresa, ano: int, mes: int) -> dict:
    return situacao_do_mes(db, empresa.tenant_id, [empresa.id], [empresa], ano, mes)[0]


def resumo_do_fechamento(linha: dict) -> dict:
    """Números do momento do fechamento (vai para ``Fechamento.resumo``)."""
    return {
        "entradas": {"qtd": linha["entrada"]["qtd"], "valor": float(linha["entrada"]["valor"])},
        "saidas": {"qtd": linha["saida"]["qtd"], "valor": float(linha["saida"]["valor"])},
        "canceladas": linha["canceladas"], "sem_xml": linha["sem_xml"], "a_manifestar": linha["a_manifestar"],
        "faltantes": linha["faltantes"], "pendencias": linha["pendencias"],
    }


def fechar(db: Session, empresa: Empresa, ano: int, mes: int, usuario: Usuario, observacao: str = "") -> Fechamento:
    """Fecha (ou atualiza o fechamento de) um mês da empresa. Não faz commit."""
    linha = situacao_da_empresa(db, empresa, ano, mes)
    fe = linha["fechamento"]
    if fe is None:
        fe = Fechamento(tenant_id=empresa.tenant_id, empresa_id=empresa.id, competencia=competencia(ano, mes))
        db.add(fe)
    fe.usuario_id, fe.usuario_nome = usuario.id, usuario.nome
    fe.observacao = " ".join((observacao or "").split())[:500] or None
    fe.resumo = resumo_do_fechamento(linha)
    fe.fechado_em = agora()
    return fe


def reabrir(db: Session, empresa: Empresa, ano: int, mes: int) -> bool:
    fe = db.scalar(select(Fechamento).where(Fechamento.empresa_id == empresa.id,
                                            Fechamento.competencia == competencia(ano, mes)))
    if fe is None:
        return False
    db.delete(fe)
    return True


def _moeda(valor) -> str:
    return f"{float(valor or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def texto_do_resumo(linha: dict, ano: int, mes: int, xml_no_pacote: int) -> str:
    emp, fe = linha["empresa"], linha["fechamento"]
    partes = [
        "Synote - Fechamento mensal",
        f"Empresa: {emp.razao_social}",
        f"CNPJ/CPF: {formatar_documento(emp.documento)}",
        f"Competência: {mes:02d}/{ano}",
        f"Gerado em: {agora().astimezone(_BR):%d/%m/%Y %H:%M}",
        "",
        "TOTAIS (notas autorizadas)",
        f"Entradas: {linha['entrada']['qtd']} nota(s) - R$ {_moeda(linha['entrada']['valor'])}",
        f"Saídas: {linha['saida']['qtd']} nota(s) - R$ {_moeda(linha['saida']['valor'])}",
        f"Canceladas e denegadas: {linha['canceladas']}",
        f"XML neste pacote: {xml_no_pacote}",
        "",
        "PENDÊNCIAS",
        f"Notas sem XML: {linha['sem_xml']}",
        f"NF-e recebidas sem manifestação conclusiva: {linha['a_manifestar']}",
        f"Números faltantes nas séries emitidas: {linha['faltantes']}",
    ]
    for s in linha["series"]:
        numeros = ", ".join(str(n) for n in s["faltantes"])
        if s["total"] > len(s["faltantes"]):
            numeros += " ..."
        partes.append(f"  {ROTULO_TIPO.get(s['tipo'], s['tipo'])} série {s['serie']}: {numeros}")
    partes.append("")
    if fe is not None:
        partes.append(f"Situação: fechado por {fe.usuario_nome or 'usuário removido'} em "
                      f"{aware(fe.fechado_em).astimezone(_BR):%d/%m/%Y %H:%M}")
        if fe.observacao:
            partes.append(f"Observação: {fe.observacao}")
    else:
        partes.append(f"Situação: {ROTULO_SITUACAO[linha['situacao']].lower()}")
    return "\r\n".join(partes) + "\r\n"


def pacote_do_mes(db: Session, empresa: Empresa, ano: int, mes: int) -> tuple[tempfile.SpooledTemporaryFile, int, dict]:
    """ZIP do mês: Entradas/<tipo>/ e Saidas/<tipo>/ com os XML, relatorio.xlsx e resumo.txt.

    Devolve (arquivo, quantidade de XML, situação do mês).
    """
    linha = situacao_da_empresa(db, empresa, ano, mes)
    q = (_base(filtros_do_mes(ano, mes, empresa.id), empresa.tenant_id, [empresa.id])
         .order_by(Documento.emitido_em, Documento.id))
    arq = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    n = 0
    with zipfile.ZipFile(arq, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        usados: set[str] = set()
        for doc in db.scalars(q.execution_options(yield_per=500)):
            if not doc.completo or n >= MAX_XML_ZIP:
                continue
            reg = db.get(DocumentoXML, doc.id)
            if reg is None:
                continue
            lado = "Saidas" if doc.operacao == "saida" else "Entradas"
            nome = f"{lado}/{_ROTULO_TIPO.get(doc.tipo, doc.tipo)}/{_limpo(doc.chave)}.xml"
            if nome not in usados:
                usados.add(nome)
                z.writestr(nome, descompactar(reg.conteudo))
                n += 1
            db.expunge(reg)
        z.writestr("relatorio.xlsx", excel_documentos(db, db.scalars(q.execution_options(yield_per=500))))
        z.writestr("resumo.txt", texto_do_resumo(linha, ano, mes, n).encode("utf-8-sig"))
    arq.seek(0)
    return arq, n, linha
