"""Relatórios fiscais e fechamento mensal: somas, numeração, produtos, planilhas, pacote e permissões."""

import datetime as dt
import io
import re
import zipfile
from decimal import Decimal

from openpyxl import load_workbook
from sqlalchemy import event, func, select

from synote.fiscal import chave as ch
from synote.fiscal.simulador import _nfe_xml
from synote.models import Auditoria, Documento, Empresa, Fechamento
from synote.services import ingestao
from synote.services import relatorios as rel
from synote.services.consultas import Filtros
from tests.test_web import SENHA, _entrar, _escritorio, _token, _usuario, web  # noqa: F401

BR = dt.timezone(dt.timedelta(hours=-3))
# Mês de referência dos testes: o anterior ao atual (o padrão da tela de fechamento).
_HOJE = dt.datetime.now(BR).date()
ANO, MES = rel.mes_anterior(_HOJE.year, _HOJE.month)
ANO_ANTES, MES_ANTES = rel.mes_anterior(ANO, MES)
QUANDO = dt.datetime(ANO, MES, 10, 12, 0, tzinfo=BR)
ANTES = dt.datetime(ANO_ANTES, MES_ANTES, 20, 9, 0, tzinfo=BR)
MES_TXT = f"{ANO:04d}-{MES:02d}"
FORN_A = ("45997418000153", "FORNECEDOR ALFA SA")
FORN_B = ("06990590000123", "FORNECEDOR BETA LTDA")
CLIENTE = ("11444777000161", "CLIENTE GAMA LTDA")


def _periodo(**extra) -> Filtros:
    return Filtros(de=rel.primeiro_dia(ANO, MES), ate=rel.ultimo_dia(ANO, MES), **extra)


def _doc(db, t, e, numero, *, operacao="entrada", valor="100.00", icms="0", st="0", ipi="0", pis="0",
         cofins="0", iss="0", cfop="1102", uf="SE", parceiro=FORN_A, situacao="autorizada", quando=QUANDO,
         tipo="nfe", serie="1", completo=True, manifestacao="confirmada") -> Documento:
    """Grava uma nota direto no banco (sem XML), com controle de cada campo."""
    saida = operacao == "saida"
    emitente = e.documento if saida else parceiro[0]
    modelo = {"nfe": "55", "nfce": "65", "cte": "57"}.get(tipo, "55")
    d = Documento(
        tenant_id=t.id, empresa_id=e.id, tipo=tipo, modelo=modelo, serie=serie, numero=numero,
        chave=ch.montar("SE", quando.strftime("%y%m"), emitente, modelo, int(serie), numero, "1", 10000000 + numero),
        emitido_em=quando, papel="emitente" if saida else "destinatario", operacao=operacao,
        cfop=cfop, valor=Decimal(valor), valor_icms=Decimal(icms), valor_st=Decimal(st), valor_ipi=Decimal(ipi),
        valor_pis=Decimal(pis), valor_cofins=Decimal(cofins), valor_iss=Decimal(iss), situacao=situacao,
        completo=completo, manifestacao=manifestacao,
        emit_doc=emitente, emit_nome=e.razao_social if saida else parceiro[1], emit_uf=e.uf if saida else uf,
        dest_doc=parceiro[0] if saida else e.documento, dest_nome=parceiro[1] if saida else e.razao_social,
        dest_uf=uf if saida else e.uf,
    )
    db.add(d)
    return d


def _nfe_com_itens(chave: str, emit: tuple, dest: tuple, itens: list[tuple], emitido: dt.datetime) -> bytes:
    """NF-e de teste com vários itens: (descrição, NCM, CFOP, quantidade, valor)."""
    total = sum(i[4] for i in itens)
    xml = _nfe_xml(chave, emit, dest[0], dest[1], dest[2], total, emitido).decode()
    dets = "".join(
        f'<det nItem="{n}"><prod><cProd>{n:03d}</cProd><cEAN>SEM GTIN</cEAN><xProd>{desc}</xProd><NCM>{ncm}</NCM>'
        f"<CFOP>{cfop}</CFOP><uCom>UN</uCom><qCom>{qtd:.4f}</qCom><vUnCom>{valor / qtd:.4f}</vUnCom>"
        f"<vProd>{valor:.2f}</vProd></prod><imposto><ICMS><ICMS00><orig>0</orig><CST>00</CST>"
        f"<vICMS>{valor * 0.18:.2f}</vICMS></ICMS00></ICMS></imposto></det>"
        for n, (desc, ncm, cfop, qtd, valor) in enumerate(itens, start=1))
    return re.sub(r"<det .*</det>", dets, xml, flags=re.S).encode()


def _entrada_xml(db, t, e, numero, valor=200.0, emit=FORN_A, quando=QUANDO, itens=None) -> Documento:
    k = ch.montar("SE", quando.strftime("%y%m"), emit[0], "55", 1, numero, "1", 20000000 + numero)
    dest = (e.documento, e.razao_social, "SE")
    xml = _nfe_com_itens(k, (*emit, "SE"), dest, itens, quando) if itens else \
        _nfe_xml(k, (*emit, "SE"), *dest, valor, quando)
    assert ingestao.registrar_arquivo(db, t.id, "entrada.xml", xml).novos == 1
    return db.scalar(select(Documento).where(Documento.empresa_id == e.id, Documento.chave == k))


def _saida_xml(db, t, e, numero, valor=300.0, quando=QUANDO, itens=None) -> Documento:
    k = ch.montar("SE", quando.strftime("%y%m"), e.documento, "55", 1, numero, "1", 30000000 + numero)
    emit, dest = (e.documento, e.razao_social, "SE"), (CLIENTE[0], CLIENTE[1], "BA")
    xml = _nfe_com_itens(k, emit, dest, itens, quando) if itens else \
        _nfe_xml(k, emit, *dest, valor, quando, cfop="6102")
    assert ingestao.registrar_arquivo(db, t.id, "saida.xml", xml).novos == 1
    return db.scalar(select(Documento).where(Documento.empresa_id == e.id, Documento.chave == k))


def _trocar(c, email):
    c.cookies.clear()
    assert _entrar(c, email).status_code == 303


def _folha(conteudo: bytes, titulo: str | None = None) -> list[tuple]:
    wb = load_workbook(io.BytesIO(conteudo))
    ws = wb[titulo] if titulo else wb.worksheets[0]
    return list(ws.iter_rows(values_only=True))


def _massa(db, t, e):
    """Notas do mês de referência e do mês anterior, com uma cancelada de valor alto."""
    _doc(db, t, e, 1, valor="100.00", icms="18.00", st="5.00", ipi="2.00", pis="1.65", cofins="7.60", cfop="1102")
    _doc(db, t, e, 2, valor="50.00", icms="9.00", cfop="1102")
    _doc(db, t, e, 3, valor="400.00", icms="28.00", cfop="2102", uf="BA", parceiro=FORN_B)
    _doc(db, t, e, 4, valor="9999.00", icms="999.00", cfop="1102", situacao="cancelada")
    _doc(db, t, e, 5, valor="777.00", icms="77.00", cfop="1102", situacao="denegada", parceiro=FORN_B)
    _doc(db, t, e, 10, operacao="saida", valor="1000.00", icms="180.00", cfop="5102", uf="SE", parceiro=CLIENTE)
    _doc(db, t, e, 11, operacao="saida", valor="250.00", icms="30.00", iss="12.50", cfop="6102", uf="BA",
         parceiro=CLIENTE)
    _doc(db, t, e, 12, operacao="saida", valor="5000.00", icms="900.00", cfop="5102", situacao="cancelada",
         parceiro=CLIENTE)
    # mês anterior
    _doc(db, t, e, 20, valor="70.00", icms="7.00", cfop="1102", quando=ANTES)
    _doc(db, t, e, 21, operacao="saida", valor="30.00", icms="3.00", cfop="5102", parceiro=CLIENTE, quando=ANTES)
    db.commit()


# ---------------- agregações (sem HTTP) ----------------

def test_resumo_cfop_uf_e_parceiros_sem_as_canceladas(db, escritorio):
    t, e = escritorio
    _massa(db, t, e)
    f = _periodo()

    r = rel.resumo(db, t.id, None, f)
    assert r["entrada"]["qtd"] == 3 and r["entrada"]["valor"] == Decimal("550.00")
    assert r["saida"]["qtd"] == 2 and r["saida"]["valor"] == Decimal("1250.00")
    assert r["entrada"]["icms"] == Decimal("55.00") and r["entrada"]["st"] == Decimal("5.00")
    assert r["entrada"]["impostos"] == Decimal("71.25")  # 55 + 5 + 2 + 1,65 + 7,60
    assert r["saida"]["icms"] == Decimal("210.00") and r["saida"]["iss"] == Decimal("12.50")
    assert r["canceladas"] == {"qtd": 3, "valor": Decimal("15776.00")}
    assert [(x["tipo"], x["entrada"]["qtd"], x["saida"]["qtd"]) for x in r["por_tipo"]] == [("nfe", 3, 2)]

    cfop = rel.por_cfop(db, t.id, None, f)
    assert [(l["cfop"], l["qtd"], l["valor"], l["icms"]) for l in cfop["linhas"]] == [
        ("1102", 2, Decimal("150.00"), Decimal("27.00")), ("2102", 1, Decimal("400.00"), Decimal("28.00")),
        ("5102", 1, Decimal("1000.00"), Decimal("180.00")), ("6102", 1, Decimal("250.00"), Decimal("30.00"))]
    assert cfop["total"]["valor"] == Decimal("1800.00") and cfop["total"]["st"] == Decimal("5.00")
    so_entradas = rel.por_cfop(db, t.id, None, _periodo(operacao="entrada"))
    assert [l["cfop"] for l in so_entradas["linhas"]] == ["1102", "2102"]

    uf = rel.por_uf(db, t.id, None, f)
    por_sigla = {l["uf"]: l for l in uf["linhas"]}
    # entradas pela UF do emitente; saídas pela UF do destinatário
    assert por_sigla["SE"]["entrada"]["valor"] == Decimal("150.00")
    assert por_sigla["SE"]["saida"]["valor"] == Decimal("1000.00")
    assert por_sigla["BA"]["entrada"]["valor"] == Decimal("400.00")
    assert por_sigla["BA"]["saida"]["valor"] == Decimal("250.00")
    assert uf["linhas"][0]["uf"] == "SE" and uf["total"]["valor"] == Decimal("1800.00")

    parc = rel.por_parceiro(db, t.id, None, f)
    forn = parc["entrada"]["linhas"]
    assert [(l["doc"], l["nome"], l["qtd"], l["valor"]) for l in forn] == [
        (FORN_B[0], FORN_B[1], 1, Decimal("400.00")), (FORN_A[0], FORN_A[1], 2, Decimal("150.00"))]
    assert round(forn[0]["pct"], 2) == 72.73 and parc["entrada"]["valor"] == Decimal("550.00")
    assert [(l["doc"], l["qtd"], l["valor"]) for l in parc["saida"]["linhas"]] == [
        (CLIENTE[0], 2, Decimal("1250.00"))]
    assert parc["saida"]["linhas"][0]["pct"] == 100.0
    cortado = rel.por_parceiro(db, t.id, None, f, limite=1)
    assert cortado["entrada"]["cortado"] and len(cortado["entrada"]["linhas"]) == 1
    assert list(rel.por_parceiro(db, t.id, None, _periodo(operacao="saida"))) == ["saida"]

    fora = rel.nao_autorizadas(db, t.id, None, f)
    assert fora["total"] == 3 and {d.numero for d in fora["docs"]} == {4, 5, 12}


def test_impostos_por_mes_e_virada_do_mes_no_horario_de_brasilia(db, escritorio):
    t, e = escritorio
    _massa(db, t, e)
    # 01h UTC do dia 1º ainda é o último dia do mês anterior em Brasília
    virada = dt.datetime(ANO, MES, 1, 1, 0, tzinfo=dt.timezone.utc)
    _doc(db, t, e, 30, valor="11.00", icms="1.00", quando=virada)
    db.commit()
    f = Filtros(de=rel.primeiro_dia(ANO_ANTES, MES_ANTES), ate=rel.ultimo_dia(ANO, MES))
    dados = rel.impostos_por_mes(db, t.id, None, f)
    assert [l["rotulo"] for l in dados["linhas"]] == [f"{MES_ANTES:02d}/{ANO_ANTES}", f"{MES:02d}/{ANO}"]
    antes, atual = dados["linhas"]
    assert antes["entrada"]["qtd"] == 2 and antes["entrada"]["valor"] == Decimal("81.00")
    assert antes["entrada"]["icms"] == Decimal("8.00") and antes["saida"]["icms"] == Decimal("3.00")
    assert atual["entrada"]["qtd"] == 3 and atual["entrada"]["icms"] == Decimal("55.00")
    assert atual["saida"]["valor"] == Decimal("1250.00") and atual["saida"]["iss"] == Decimal("12.50")
    assert dados["total"]["entrada"]["icms"] == Decimal("63.00") and dados["lados"] == ["entrada", "saida"]
    assert rel.impostos_por_mes(db, t.id, None, _periodo(operacao="saida"))["lados"] == ["saida"]

    meses = rel.doze_meses(db, t.id, None, _periodo())
    assert len(meses) == 12 and meses[-1]["rotulo"] == f"{MES:02d}/{ANO}"
    assert meses[-1]["saida"]["valor"] == Decimal("1250.00") and meses[-1]["h_s"] == 96
    assert meses[-2]["entrada"]["valor"] == Decimal("81.00") and 0 < meses[-1]["h_e"] < 96
    assert all(m["entrada"]["qtd"] == 0 for m in meses[:-2])


def test_filtros_padrao_e_entradas_invalidas():
    hoje = dt.date(2026, 2, 14)
    f = rel.filtros_de({}, hoje)
    assert (f.de, f.ate) == (dt.date(2026, 2, 1), dt.date(2026, 2, 28)) and f.operacao == "" and f.empresa_id is None
    f = rel.filtros_de({"de": "2026-03-31", "ate": "2026-03-01", "operacao": "tudo", "empresa": "abc",
                        "situacao": "cancelada", "busca": "x"}, hoje)
    assert (f.de, f.ate) == (dt.date(2026, 3, 1), dt.date(2026, 3, 31))  # invertidas: troca
    assert f.operacao == "" and f.empresa_id is None and f.situacao == "" and f.busca == ""
    f = rel.filtros_de({"de": "9999-12-31", "ate": "lixo"}, hoje)  # ano absurdo não derruba a consulta
    assert (f.de, f.ate) == (dt.date(2026, 2, 1), dt.date(2026, 2, 28))
    assert rel.filtros_de({"de": "2025-12-10"}, hoje).ate == dt.date(2025, 12, 31)
    assert rel.ler_mes("2026-11") == (2026, 11)
    for ruim in ("", "2026-13", "2026-00", "11/2026", "1999-01", "2026-1", None):
        assert rel.ler_mes(ruim) is None
    assert rel.meses_entre(dt.date(2025, 11, 30), dt.date(2026, 2, 1)) == [(2025, 11), (2025, 12), (2026, 1), (2026, 2)]
    assert len(rel.meses_entre(dt.date(2000, 1, 1), dt.date(2100, 1, 1))) == rel.MAX_MESES


def test_lacunas_de_numeracao(db, escritorio):
    t, e = escritorio
    assert rel.lacunas([]) == ([], 0)
    assert rel.lacunas([5]) == ([], 0)
    assert rel.lacunas([10, 11, 13, 17, 13]) == ([12, 14, 15, 16], 4)
    faltam, total = rel.lacunas([1, 1000, 1002])
    assert len(faltam) == rel.MAX_FALTANTES and faltam[:3] == [2, 3, 4] and total == 999

    for n in (10, 11, 13, 17):
        _doc(db, t, e, n, operacao="saida", parceiro=CLIENTE)
    _doc(db, t, e, 14, operacao="saida", parceiro=CLIENTE, situacao="cancelada")  # cancelada ocupa o número
    _doc(db, t, e, 1, operacao="saida", parceiro=CLIENTE, serie="2")
    _doc(db, t, e, 400, operacao="saida", parceiro=CLIENTE, serie="2")
    _doc(db, t, e, 12, operacao="saida", parceiro=CLIENTE, quando=ANTES)   # fora do período
    _doc(db, t, e, 15, operacao="entrada")                                 # recebida: não é numeração da empresa
    db.commit()
    dados = rel.numeracao(db, t.id, None, _periodo(operacao="entrada"))    # a operação não filtra esta visão
    s1, s2 = dados["linhas"]
    assert (s1["serie"], s1["primeiro"], s1["ultimo"], s1["qtd"]) == ("1", 10, 17, 5)
    assert s1["faltantes"] == [12, 15, 16] and s1["total_faltantes"] == 3
    assert (s2["serie"], s2["primeiro"], s2["ultimo"], s2["qtd"]) == ("2", 1, 400, 2)
    assert len(s2["faltantes"]) == 60 and s2["total_faltantes"] == 398
    assert dados["faltantes"] == 401 and s1["empresa"] == e.razao_social


def test_produtos_por_ncm_lendo_o_xml(db, escritorio):
    t, e = escritorio
    _entrada_xml(db, t, e, 100, itens=[("Arroz Tipo 1 5kg", "10063021", "1102", 10, 250.0),
                                       ("FEIJAO CARIOCA 1KG", "07133319", "1102", 20, 160.0)])
    # mesma mercadoria com espaços e caixa diferentes: soma no mesmo produto
    _entrada_xml(db, t, e, 101, itens=[("ARROZ  TIPO 1 5KG", "10063021", "1102", 4, 100.0),
                                       ("ARROZ TIPO 1 5KG", "10063021", "2102", 2, 50.0)])
    _entrada_xml(db, t, e, 102, valor=999.0, quando=ANTES)   # outro mês
    cancelada = _entrada_xml(db, t, e, 103, valor=5000.0)
    cancelada.situacao = "cancelada"
    _doc(db, t, e, 104, completo=False, valor="70.00")       # só resumo: não tem itens
    db.commit()

    dados = rel.produtos(db, t.id, None, _periodo())
    assert dados["lidos"] == 2 and dados["notas"] == 2 and not dados["cortado"]
    assert [(n["ncm"], n["itens"], n["quantidade"], n["valor"]) for n in dados["por_ncm"]] == [
        ("10063021", 3, Decimal("16"), Decimal("400.00")), ("07133319", 1, Decimal("20"), Decimal("160.00"))]
    assert [(p["descricao"], p["ncm"], p["cfop"], p["quantidade"], p["valor"]) for p in dados["por_produto"]] == [
        ("ARROZ TIPO 1 5KG", "10063021", "1102", Decimal("14"), Decimal("350.00")),
        ("FEIJAO CARIOCA 1KG", "07133319", "1102", Decimal("20"), Decimal("160.00")),
        ("ARROZ TIPO 1 5KG", "10063021", "2102", Decimal("2"), Decimal("50.00"))]
    assert dados["valor"] == Decimal("560.00")

    cortado = rel.produtos(db, t.id, None, _periodo(), limite=1)
    assert cortado["cortado"] and cortado["lidos"] == 1 and cortado["notas"] == 2

    linhas = _folha(rel.excel(db, "produtos", dados), "Por produto")
    assert linhas[0][:3] == ("Descrição", "NCM", "CFOP") and len(linhas) == 4
    assert linhas[1] == ("ARROZ TIPO 1 5KG", "10063021", "1102", "UN", 2, 14, 350)
    assert _folha(rel.excel(db, "produtos", dados), "Por NCM")[1] == ("10063021", 3, 16, 400)


def test_situacao_do_mes_usa_poucas_consultas(db, escritorio):
    t, e = escritorio
    outras = [Empresa(tenant_id=t.id, documento=f"{i:014d}", razao_social=f"EMPRESA {i}", uf="SE")
              for i in range(1, 9)]
    db.add_all(outras)
    db.flush()
    for i, emp in enumerate(outras):
        _doc(db, t, emp, 50 + i)
    db.commit()
    empresas = [e, *outras]
    consultas_feitas = []
    motor = db.get_bind()

    def contar(conn, cursor, comando, *resto):
        consultas_feitas.append(comando)

    event.listen(motor, "before_cursor_execute", contar)
    try:
        linhas = rel.situacao_do_mes(db, t.id, None, empresas, ANO, MES)
    finally:
        event.remove(motor, "before_cursor_execute", contar)
    assert len(consultas_feitas) == 3   # não cresce com a quantidade de empresas
    assert [l["situacao"] for l in linhas] == ["sem_movimento"] + ["pronto"] * 8


# ---------------- tela e planilhas ----------------

def test_relatorios_tela_planilhas_e_isolamento(web, db):
    ta, _, ea = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "33000167000101")
    e2 = Empresa(tenant_id=ta.id, documento="60701190000104", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.flush()
    _massa(db, ta, ea)
    _doc(db, ta, e2, 60, valor="42.00", icms="4.20", cfop="1403")
    _doc(db, tb, eb, 70, valor="31337.00", icms="313.00", cfop="1949", parceiro=("27865757000102", "SEGREDO DE BETA SA"))
    _entrada_xml(db, ta, ea, 100, itens=[("ARROZ TIPO 1 5KG", "10063021", "1102", 10, 250.0)])
    _usuario(db, ta, "cliente@alfa.com.br", "cliente", [e2.id])
    db.commit()
    de, ate = rel.primeiro_dia(ANO, MES).isoformat(), rel.ultimo_dia(ANO, MES).isoformat()
    periodo = f"de={de}&ate={ate}"

    assert web.get("/relatorios").status_code == 303  # exige entrar
    _trocar(web, "dono@alfa.com.br")
    padrao = web.get("/relatorios")
    assert padrao.status_code == 200 and 'content="Hesley"' in padrao.text
    for visao, _rotulo in (("resumo", ""), ("cfop", ""), ("uf", ""), ("parceiros", ""), ("impostos", ""),
                           ("canceladas", ""), ("numeracao", ""), ("produtos", "")):
        r = web.get(f"/relatorios?visao={visao}&{periodo}")
        assert r.status_code == 200, visao
        assert "SEGREDO DE BETA" not in r.text and "31.337,00" not in r.text, visao
        assert "style=" not in r.text and "onclick" not in r.text, visao
        x = web.get(f"/relatorios?visao={visao}&{periodo}&formato=xlsx")
        assert x.status_code == 200 and x.content[:2] == b"PK", visao
        assert "attachment" in x.headers["content-disposition"]
        assert load_workbook(io.BytesIO(x.content)).worksheets, visao

    resumo = web.get(f"/relatorios?visao=resumo&{periodo}").text
    assert "842,00" in resumo and "1.250,00" in resumo  # entradas e saídas autorizadas (ver planilha abaixo)
    assert f"/relatorios?visao=cfop&amp;de={de}&amp;ate={ate}" in resumo
    assert f"/notas?de={de}&amp;ate={ate}&amp;operacao=entrada&amp;situacao=autorizada" in resumo
    assert web.get("/relatorios?visao=naoexiste").status_code == 200

    # Resumo em planilha: entradas = 550 (massa) + 42 (segunda empresa) + 250 (XML); canceladas fora
    linhas = _folha(web.get(f"/relatorios?visao=resumo&{periodo}&formato=xlsx").content, "Resumo")
    assert linhas[0] == ("Indicador", "Entradas", "Saídas")
    assert linhas[1] == ("Notas autorizadas", 5, 2) and linhas[2] == ("Valor total", 842, 1250)
    assert linhas[-2] == ("Canceladas e denegadas (notas)", 3, None)

    cfop = _folha(web.get(f"/relatorios?visao=cfop&{periodo}&formato=xlsx").content)
    assert cfop[0] == ("CFOP", "Notas", "Valor", "ICMS", "ICMS-ST", "IPI")
    assert [l[0] for l in cfop[1:]] == ["1102", "1403", "2102", "5102", "6102", "Total"]
    assert cfop[1][:3] == ("1102", 3, 400) and cfop[-1][:3] == ("Total", 7, 2092)
    assert not any("1949" in str(l[0]) for l in cfop)  # CFOP do outro escritório

    uf = _folha(web.get(f"/relatorios?visao=uf&{periodo}&formato=xlsx").content)
    assert uf[1][0] == "SE" and uf[-1] == ("Total", 5, 842, 2, 1250, 2092)

    parc = _folha(web.get(f"/relatorios?visao=parceiros&{periodo}&operacao=entrada&formato=xlsx").content)
    assert [l[:5] for l in parc[1:]] == [("Fornecedor", FORN_A[0], FORN_A[1], 4, 442),
                                         ("Fornecedor", FORN_B[0], FORN_B[1], 1, 400)]
    tela = web.get(f"/relatorios?visao=parceiros&{periodo}").text
    assert f"&amp;operacao=entrada&amp;situacao=autorizada&amp;busca={FORN_B[0]}" in tela and "Clientes" in tela

    imp = _folha(web.get(f"/relatorios?visao=impostos&{periodo}&formato=xlsx").content)
    assert imp[0][:4] == ("Mês", "Operação", "Notas", "Valor") and len(imp) == 5  # 1 mês x 2 lados + 2 totais
    assert imp[1][:5] == (f"{MES:02d}/{ANO}", "Entradas", 5, 842, 104.2)

    canc = _folha(web.get(f"/relatorios?visao=canceladas&{periodo}&formato=xlsx").content)
    assert len(canc) == 4 and {l[4] for l in canc[1:]} == {4, 5, 12}
    assert "Denegada" in web.get(f"/relatorios?visao=canceladas&{periodo}").text

    num = _folha(web.get(f"/relatorios?visao=numeracao&{periodo}&formato=xlsx").content)
    assert num[1][2:8] == ("NF-e", "1", 10, 12, 3, 0)

    prod = web.get(f"/relatorios?visao=produtos&{periodo}")
    assert "10063021" in prod.text and "ARROZ TIPO 1 5KG" in prod.text and "Foram lidas" not in prod.text
    assert db.scalar(select(func.count(Auditoria.id)).where(Auditoria.acao == "relatorios.excel")) >= 8

    # filtro por empresa: só dela; empresa de outro escritório (ou inexistente) não existe
    so_e2 = _folha(web.get(f"/relatorios?visao=cfop&{periodo}&empresa={e2.id}&formato=xlsx").content)
    assert [l[0] for l in so_e2[1:]] == ["1403", "Total"]
    for url in (f"/relatorios?empresa={eb.id}", f"/relatorios?visao=cfop&empresa={eb.id}&formato=xlsx",
                f"/relatorios?visao=produtos&empresa={eb.id}", "/relatorios?empresa=999999"):
        assert web.get(url).status_code == 404, url

    # cliente: usa os relatórios, mas só com as empresas dele
    _trocar(web, "cliente@alfa.com.br")
    assert web.get(f"/relatorios?visao=resumo&{periodo}").status_code == 200
    do_cliente = _folha(web.get(f"/relatorios?visao=cfop&{periodo}&formato=xlsx").content)
    assert [l[0] for l in do_cliente[1:]] == ["1403", "Total"] and do_cliente[-1][:3] == ("Total", 1, 42)
    assert "FORNECEDOR BETA" not in web.get(f"/relatorios?visao=parceiros&{periodo}").text
    assert web.get(f"/relatorios?empresa={ea.id}").status_code == 404
    assert web.get(f"/relatorios?visao=numeracao&{periodo}").status_code == 200

    # o outro escritório só enxerga o que é dele
    _trocar(web, "dono@beta.com.br")
    de_beta = _folha(web.get(f"/relatorios?visao=cfop&{periodo}&formato=xlsx").content)
    assert [l[0] for l in de_beta[1:]] == ["1949", "Total"]
    assert web.get(f"/relatorios?empresa={ea.id}").status_code == 404


# ---------------- fechamento mensal ----------------

def _cenario_fechamento(db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="60701190000104", razao_social="EMPRESA PRONTA LTDA", uf="SE")
    e3 = Empresa(tenant_id=t.id, documento="33000167000101", razao_social="EMPRESA PARADA LTDA", uf="SE")
    e4 = Empresa(tenant_id=t.id, documento="27865757000102", razao_social="EMPRESA INATIVA LTDA", uf="SE", ativo=False)
    db.add_all([e2, e3, e4])
    db.flush()
    # e1: uma NF-e a manifestar, uma sem XML e dois números faltando na série emitida (3 e 4)
    _entrada_xml(db, t, e1, 100, valor=200.0)                              # completa, sem manifestação
    _doc(db, t, e1, 101, valor="80.00", completo=False)                    # só resumo
    _doc(db, t, e1, 102, valor="999.00", completo=False, situacao="cancelada", manifestacao="")  # não pesa
    for n in (1, 2, 5):
        _saida_xml(db, t, e1, n, valor=300.0)
    # e2: tudo certo
    _doc(db, t, e2, 200, valor="150.00")
    _doc(db, t, e2, 201, valor="60.00", quando=ANTES, completo=False)      # pendência de outro mês
    db.commit()
    return t, e1, e2, e3, e4


def test_fechamento_situacoes_fechar_reabrir_e_permissoes(web, db):
    t, e1, e2, e3, e4 = _cenario_fechamento(db)
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    _doc(db, tb, eb, 900, valor="5.00")
    _usuario(db, t, "gerente@um.com.br", "gerente")
    _usuario(db, t, "restrito@um.com.br", "gerente", [e2.id])
    _usuario(db, t, "equipe@um.com.br", "operador")
    _usuario(db, t, "consulta@um.com.br", "leitor")
    _usuario(db, t, "cliente@um.com.br", "cliente", [e2.id])
    db.commit()

    linhas = {l["empresa"].id: l for l in rel.situacao_do_mes(db, t.id, None, [e1, e2, e3], ANO, MES)}
    l1 = linhas[e1.id]
    assert l1["situacao"] == "pendencias" and l1["pendencias"] == 4
    assert (l1["sem_xml"], l1["a_manifestar"], l1["faltantes"], l1["canceladas"]) == (1, 1, 2, 1)
    assert l1["entrada"] == {"qtd": 2, "valor": Decimal("280.00")}
    assert l1["saida"] == {"qtd": 3, "valor": Decimal("900.00")}
    assert l1["series"] == [{"tipo": "nfe", "serie": "1", "faltantes": [3, 4], "total": 2}]
    assert linhas[e2.id]["situacao"] == "pronto" and linhas[e2.id]["pendencias"] == 0
    assert linhas[e3.id]["situacao"] == "sem_movimento" and linhas[e3.id]["total"] == 0

    assert web.get("/fechamento").status_code == 303
    _trocar(web, "consulta@um.com.br")
    tela = web.get("/fechamento")  # padrão: mês anterior ao atual
    assert tela.status_code == 200 and f'value="{MES_TXT}"' in tela.text and 'content="Hesley"' in tela.text
    for texto in ("EMPRESA UM LTDA", "EMPRESA PRONTA LTDA", "EMPRESA PARADA LTDA", "Com pendências", "Pronto",
                  "Sem movimento", "1 sem XML", "1 a manifestar", "2 números faltando"):
        assert texto in tela.text, texto
    assert "EMPRESA INATIVA" not in tela.text and "EMPRESA BETA" not in tela.text
    de, ate = rel.primeiro_dia(ANO, MES).isoformat(), rel.ultimo_dia(ANO, MES).isoformat()
    assert (f'href="/notas?empresa={e1.id}&amp;de={de}&amp;ate={ate}&amp;xml=resumo&amp;situacao=autorizada"'
            in tela.text)
    assert f"/notas?empresa={e1.id}&amp;de={de}&amp;ate={ate}&amp;manifestacao=pendente" in tela.text
    assert 'action="/fechamento/fechar"' not in tela.text  # consulta não fecha
    assert "style=" not in tela.text
    # os links de pendência levam exatamente às notas contadas
    notas = web.get(f"/notas?empresa={e1.id}&de={de}&ate={ate}&xml=resumo&situacao=autorizada").text
    assert "<b class=\"num\">1</b> nota" in notas
    so_pendentes = web.get(f"/fechamento?mes={MES_TXT}&situacao=pendencias").text
    assert "EMPRESA UM LTDA" in so_pendentes and "EMPRESA PRONTA" not in so_pendentes
    assert "EMPRESA PRONTA" in web.get(f"/fechamento?mes={MES_TXT}&busca=60.701.190").text
    assert web.get("/fechamento?mes=lixo&situacao=x").status_code == 200
    detalhe = web.get(f"/fechamento/empresa/{e1.id}?mes={MES_TXT}")
    assert detalhe.status_code == 200 and "3, 4" in detalhe.text and "gerentes e administradores" in detalhe.text
    assert web.get(f"/fechamento/empresa/{eb.id}?mes={MES_TXT}").status_code == 404
    dados = {"_csrf": _token(web), "empresa_id": str(e2.id), "mes": MES_TXT}
    assert web.post("/fechamento/fechar", data=dados).status_code == 403
    assert web.post("/fechamento/reabrir", data=dados).status_code == 403

    # equipe (operador) vê, mas não fecha
    _trocar(web, "equipe@um.com.br")
    assert web.get(f"/fechamento?mes={MES_TXT}").status_code == 200
    dados["_csrf"] = _token(web)
    assert web.post("/fechamento/fechar", data=dados).status_code == 403
    assert db.scalar(select(func.count(Fechamento.id))) == 0

    # cliente não entra em nenhuma rota do fechamento
    _trocar(web, "cliente@um.com.br")
    dados["_csrf"] = _token(web)
    for url in ("/fechamento", f"/fechamento?mes={MES_TXT}", f"/fechamento/empresa/{e2.id}",
                f"/fechamento/pacote?empresa_id={e2.id}&mes={MES_TXT}"):
        assert web.get(url).status_code == 403, url
    assert web.post("/fechamento/fechar", data=dados).status_code == 403

    # gerente fecha (com pendências pede confirmação na tela) e reabre
    _trocar(web, "gerente@um.com.br")
    tela = web.get(f"/fechamento?mes={MES_TXT}").text
    assert 'data-confirmar="Fechar com 4 pendências?"' in tela and 'action="/fechamento/fechar"' in tela
    tok = _token(web)
    assert web.post("/fechamento/fechar", data={"empresa_id": str(e1.id), "mes": MES_TXT}).status_code == 403  # CSRF
    r = web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e1.id), "mes": MES_TXT,
                                             "observacao": "  Cliente ciente das  pendências. "})
    assert r.status_code == 303 and r.headers["location"] == f"/fechamento?mes={MES_TXT}"
    db.expire_all()
    fe = db.scalar(select(Fechamento).where(Fechamento.empresa_id == e1.id))
    assert fe.competencia == f"{ANO:04d}{MES:02d}" and fe.tenant_id == t.id and fe.usuario_nome == "Pessoa gerente"
    assert fe.observacao == "Cliente ciente das pendências."
    assert fe.resumo["pendencias"] == 4 and fe.resumo["entradas"] == {"qtd": 2, "valor": 280.0}
    assert fe.resumo["saidas"]["qtd"] == 3 and fe.resumo["faltantes"] == 2
    tela = web.get(f"/fechamento?mes={MES_TXT}").text
    assert "Fechado" in tela and "Pessoa gerente" in tela and 'action="/fechamento/reabrir"' in tela
    assert "Fechadas" in tela
    # fechar de novo atualiza o mesmo registro
    r = web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e1.id), "mes": MES_TXT,
                                             "origem": "empresa"})
    assert r.headers["location"] == f"/fechamento/empresa/{e1.id}?mes={MES_TXT}"
    db.expire_all()
    assert db.scalar(select(func.count(Fechamento.id))) == 1
    assert db.scalar(select(Fechamento.observacao).where(Fechamento.empresa_id == e1.id)) is None
    # nota que chega depois do fechamento aparece como mudança
    _doc(db, t, e1, 150, valor="10.00")
    db.commit()
    assert "Mudou" in web.get(f"/fechamento?mes={MES_TXT}").text
    assert "mudou depois do fechamento" in web.get(f"/fechamento/empresa/{e1.id}?mes={MES_TXT}").text
    # entradas inválidas
    for ruim in ("2026-13", "", "abc"):
        r = web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e2.id), "mes": ruim})
        assert r.status_code == 303 and r.headers["location"] == "/fechamento"
    futuro = f"{_HOJE.year + 1:04d}-01"
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e2.id), "mes": futuro}).status_code == 303
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": "999999", "mes": MES_TXT}).status_code == 404
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(eb.id), "mes": MES_TXT}).status_code == 404
    assert web.post("/fechamento/reabrir", data={"_csrf": tok, "empresa_id": str(eb.id), "mes": MES_TXT}).status_code == 404
    db.expire_all()
    assert db.scalar(select(func.count(Fechamento.id))) == 1
    # empresa sem movimento também pode ser fechada
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e3.id), "mes": MES_TXT}).status_code == 303
    r = web.post("/fechamento/reabrir", data={"_csrf": tok, "empresa_id": str(e1.id), "mes": MES_TXT})
    assert r.status_code == 303
    db.expire_all()
    assert db.scalar(select(Fechamento).where(Fechamento.empresa_id == e1.id)) is None
    assert web.post("/fechamento/reabrir", data={"_csrf": tok, "empresa_id": str(e1.id), "mes": MES_TXT}).status_code == 303
    acoes = list(db.scalars(select(Auditoria.acao).where(Auditoria.acao.like("fechamento.%")).order_by(Auditoria.id)))
    assert acoes == ["fechamento.fechar", "fechamento.fechar", "fechamento.fechar", "fechamento.reabrir"]

    # gerente com acesso restrito: só as empresas dele
    _trocar(web, "restrito@um.com.br")
    tela = web.get(f"/fechamento?mes={MES_TXT}").text
    assert "EMPRESA PRONTA LTDA" in tela and "EMPRESA UM LTDA" not in tela and "EMPRESA PARADA" not in tela
    tok = _token(web)
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e1.id), "mes": MES_TXT}).status_code == 404
    assert web.get(f"/fechamento/pacote?empresa_id={e1.id}&mes={MES_TXT}").status_code == 404
    assert web.post("/fechamento/fechar", data={"_csrf": tok, "empresa_id": str(e2.id), "mes": MES_TXT}).status_code == 303

    # outro escritório não vê nem altera
    _trocar(web, "dono@beta.com.br")
    tela = web.get(f"/fechamento?mes={MES_TXT}").text
    assert "EMPRESA BETA LTDA" in tela and "EMPRESA PRONTA" not in tela and "Fechado" not in tela
    tok = _token(web)
    assert web.post("/fechamento/reabrir", data={"_csrf": tok, "empresa_id": str(e2.id), "mes": MES_TXT}).status_code == 404
    db.expire_all()
    assert db.scalar(select(func.count(Fechamento.id)).where(Fechamento.empresa_id == e2.id)) == 1


def test_pacote_do_mes(web, db):
    t, e1, e2, e3, e4 = _cenario_fechamento(db)
    _entrada_xml(db, t, e1, 190, valor=77.0, quando=ANTES)   # outro mês: fica fora do pacote
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    db.commit()
    entrada = db.scalar(select(Documento).where(Documento.empresa_id == e1.id, Documento.numero == 100))
    saidas = list(db.scalars(select(Documento).where(Documento.empresa_id == e1.id, Documento.operacao == "saida")))

    _trocar(web, "dono@um.com.br")
    r = web.get(f"/fechamento/pacote?empresa_id={e1.id}&mes={MES_TXT}")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert f'filename="fechamento-{e1.documento}-{MES_TXT}.zip"' in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    nomes = set(z.namelist())
    assert nomes == {f"Entradas/NFe/{entrada.chave}.xml", *(f"Saidas/NFe/{d.chave}.xml" for d in saidas),
                     "relatorio.xlsx", "resumo.txt"}
    assert z.read(f"Entradas/NFe/{entrada.chave}.xml") == ingestao.xml_do_documento(db, entrada)
    planilha = _folha(z.read("relatorio.xlsx"))
    assert planilha[0][0] == "Empresa" and len(planilha) == 1 + 6   # 3 entradas (1 cancelada) + 3 saídas
    assert {l[4] for l in planilha[1:]} == {100, 101, 102, 1, 2, 5}
    texto = z.read("resumo.txt").decode("utf-8-sig")
    for trecho in ("EMPRESA UM LTDA", "11.222.333/0001-81", f"Competência: {MES:02d}/{ANO}",
                   "Entradas: 2 nota(s) - R$ 280,00", "Saídas: 3 nota(s) - R$ 900,00",
                   "Canceladas e denegadas: 1", "XML neste pacote: 4", "Notas sem XML: 1",
                   "NF-e recebidas sem manifestação conclusiva: 1", "Números faltantes nas séries emitidas: 2",
                   "NF-e série 1: 3, 4", "Situação: com pendências"):
        assert trecho in texto, trecho
    aud = db.scalar(select(Auditoria).where(Auditoria.acao == "fechamento.pacote"))
    assert aud.alvo == f"empresa:{e1.id}" and aud.detalhes["xml"] == 4 and aud.detalhes["notas"] == 6

    # depois de fechado, o resumo do pacote diz quem fechou
    web.post("/fechamento/fechar", data={"_csrf": _token(web), "empresa_id": str(e1.id), "mes": MES_TXT,
                                         "observacao": "Conferido."})
    z = zipfile.ZipFile(io.BytesIO(web.get(f"/fechamento/pacote?empresa_id={e1.id}&mes={MES_TXT}").content))
    texto = z.read("resumo.txt").decode("utf-8-sig")
    assert "Situação: fechado por Responsável Um" in texto and "Observação: Conferido." in texto

    # mês sem notas: volta com aviso; empresa inexistente, sem id ou de outro escritório: 404
    r = web.get(f"/fechamento/pacote?empresa_id={e3.id}&mes={MES_TXT}")
    assert r.status_code == 303 and r.headers["location"] == f"/fechamento?mes={MES_TXT}"
    assert web.get(f"/fechamento/pacote?mes={MES_TXT}").status_code == 404
    assert web.get(f"/fechamento/pacote?empresa_id={eb.id}&mes={MES_TXT}").status_code == 404
    _trocar(web, "dono@beta.com.br")
    assert web.get(f"/fechamento/pacote?empresa_id={e1.id}&mes={MES_TXT}").status_code == 404


def test_busca_por_cfop_e_uf_na_lista_de_notas(db):
    from sqlalchemy import select as _select

    from synote.models import Documento, Empresa, Tenant
    from synote.services import consultas

    t = Tenant(nome="Busca")
    db.add(t)
    db.flush()
    e = Empresa(tenant_id=t.id, documento="11222333000181", razao_social="EMPRESA BUSCA LTDA", uf="SE")
    db.add(e)
    db.flush()
    comuns = dict(tenant_id=t.id, empresa_id=e.id, tipo="nfe", modelo="55", situacao="autorizada", completo=True)
    db.add_all([
        Documento(chave="1" * 44, numero=1, operacao="entrada", papel="destinatario", cfop="5102", emit_uf="BA",
                  dest_uf="SE", **comuns),
        Documento(chave="2" * 44, numero=2, operacao="saida", papel="emitente", cfop="6102", emit_uf="SE",
                  dest_uf="AL", **comuns),
    ])
    db.commit()

    def numeros(busca):
        f = consultas.de_parametros({"busca": busca})
        return sorted(d.numero for d in db.scalars(consultas.aplicar(f, t.id)))

    assert numeros("cfop 5102") == [1]
    assert numeros("CFOP:6102") == [2]
    assert numeros("uf BA") == [1]      # entrada: UF de quem emitiu
    assert numeros("uf al") == [2]      # saída: UF do destinatário
    assert numeros("uf SE") == []
    assert db.scalar(_select(Documento.id).where(Documento.tenant_id == t.id)) is not None
