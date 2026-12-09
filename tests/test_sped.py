import datetime as dt
import io
from decimal import Decimal

import pytest
from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal.simulador import _nfe_xml, _res_nfe
from synote.fiscal.sped import SpedInvalido, ler_sped
from synote.models import Documento
from synote.services import ingestao, sped

_BR = dt.timezone(dt.timedelta(hours=-3))
EMPRESA = ("11222333000181", "EMPRESA TESTE LTDA", "SE")
FILIAL = "11222333000262"
FORNECEDOR = ("45997418000153", "FORNECEDOR LTDA", "BA")
CLIENTE = ("60746948000112", "CLIENTE SA", "SE")


def _linha(*campos) -> str:
    return "|" + "|".join(str(c) for c in campos) + "|"


def _abertura_icms(cnpj: str = EMPRESA[0]) -> str:
    return _linha("0000", "020", "0", "01112026", "30112026", "EMPRESA TESTE LTDA", cnpj, "", "SE",
                  "271234567", "2802908", "", "", "A", "1")


def _abertura_contrib(cnpj: str = EMPRESA[0]) -> str:
    return _linha("0000", "006", "0", "", "", "01112026", "30112026", "EMPRESA TESTE LTDA", cnpj, "SE",
                  "2802908", "", "00", "2")


def _c100(chave: str, oper: str = "1", emit: str = "0", sit: str = "00", valor: str = "100,00",
          icms: str = "18,00", data: str = "10112026", numero: int | None = None) -> str:
    k = ch.decompor(chave)
    return _linha("C100", oper, emit, "F01", k.modelo, sit, k.serie, numero or k.numero, chave, data, data, valor,
                  *[""] * 9, icms, "", "0,00", "0,00", "0,00", "0,00")


def _sped(*linhas: str, abertura: str | None = None) -> bytes:
    corpo = [abertura or _abertura_icms(), _linha("0001", "0"),
             _linha("0150", "F01", FORNECEDOR[1], "1058", FORNECEDOR[0], "", "123456"),
             _linha("C001", "0"), *linhas, _linha("9999", len(linhas) + 5)]
    return ("\r\n".join(corpo) + "\r\n").encode("latin-1")


def _chave(numero: int, emit: tuple = EMPRESA, modelo: str = "55", mes: int = 11) -> str:
    return ch.montar(emit[2], f"26{mes:02d}", emit[0], modelo, 1, numero, "1", numero)


def _nota(db, t, numero: int, valor: float = 100.0, emit: tuple = EMPRESA, dest: tuple = CLIENTE,
          tp_nf: str = "1", mes: int = 11, situacao: str | None = None, manifestacao: str | None = None) -> str:
    """Grava uma NF-e completa no cofre e devolve a chave."""
    chave = _chave(numero, emit, mes=mes)
    emitido = dt.datetime(2026, mes, 10, 10, 0, tzinfo=_BR)
    xml = _nfe_xml(chave, emit, dest[0], dest[1], dest[2], valor, emitido, tp_nf=tp_nf)
    assert ingestao.registrar_arquivo(db, t.id, f"{numero}.xml", xml).novos == 1
    doc = db.scalar(select(Documento).where(Documento.tenant_id == t.id, Documento.chave == chave))
    if situacao:
        doc.situacao = situacao
    if manifestacao:
        doc.manifestacao = manifestacao
    return chave


def _por_categoria(comparacao) -> dict[str, set[str]]:
    grupos: dict[str, set[str]] = {}
    for item in sped.carregar_divergencias(comparacao):
        grupos.setdefault(item["categoria"], set()).add(item["chave"])
    return grupos


def test_leitura_efd_icms():
    k1, k2 = _chave(1), _chave(77, FORNECEDOR, modelo="57")
    linhas = [
        _abertura_icms(), _linha("0001", "0"),
        _linha("0150", "F01", "FORNECEDOR AÇÃO LTDA", "1058", FORNECEDOR[0], "", "123456"),
        _linha("C001", "0"),
        _linha("C100", "1", "0", "F01", "55", "00", "1", "1", k1, "10112026", "11112026", "1234,56", "0", "", "",
               "1234,56", "9", "", "", "", "1234,56", "222,22", "", "5,00", "7,50", "8,05", "37,04"),
        _linha("C190", "000", "5102", "18,00", "1000,00", "1000,00", "180,00", "0,00", "0,00", "0,00", "0,00", ""),
        _linha("C190", "000", "5405", "0,00", "234,56", "0,00", "0,00", "0,00", "0,00", "0,00", "0,00", ""),
        "linha solta sem delimitador",
        "|C100|incompleta",
        _linha("D001", "0"),
        _linha("D100", "0", "1", "F01", "57", "00", "1", "", "77", k2, "12112026", "13112026", "0", "", "350,00",
               "", "1", "350,00", "350,00", "42,00", "", "", ""),
        _linha("D190", "000", "1353", "12,00", "350,00", "350,00", "42,00", "0,00", ""),
        _linha("9999", "13"),
    ]
    conteudo = "\r\n".join(linhas).encode("latin-1") + b"\r\nSBRCAAEPDR0\x00\x01\n|C100|1|0|||00|\n\x00"
    arq = ler_sped(conteudo)
    assert (arq.tipo, arq.cnpj, arq.uf, arq.ie) == ("efd_icms", EMPRESA[0], "SE", "271234567")
    assert (arq.dt_ini, arq.dt_fim) == (dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert arq.participantes["F01"] == {"nome": "FORNECEDOR AÇÃO LTDA", "doc": FORNECEDOR[0]}
    assert [r.reg for r in arq.documentos] == ["C100", "C100", "D100"]  # nada depois do 9999

    nota, incompleta, cte = arq.documentos
    assert (nota.ind_oper, nota.ind_emit, nota.cod_part, nota.cod_mod, nota.cod_sit) == ("1", "0", "F01", "55", "00")
    assert (nota.serie, nota.numero, nota.chave, nota.linha) == ("1", 1, k1, 5)
    assert (nota.dt_doc, nota.dt_e_s) == (dt.date(2026, 11, 10), dt.date(2026, 11, 11))
    assert (nota.vl_doc, nota.vl_icms, nota.vl_icms_st) == (Decimal("1234.56"), Decimal("222.22"), Decimal("5.00"))
    assert (nota.vl_ipi, nota.vl_pis, nota.vl_cofins) == (Decimal("7.50"), Decimal("8.05"), Decimal("37.04"))
    assert nota.cfops == {"5102", "5405"} and nota.cnpj_estab == EMPRESA[0]
    assert incompleta.chave == "" and incompleta.vl_doc is None and incompleta.numero is None
    assert (cte.ind_oper, cte.cod_mod, cte.numero, cte.chave) == ("0", "57", 77, k2)
    assert (cte.dt_doc, cte.dt_e_s, cte.vl_doc, cte.vl_icms) == (
        dt.date(2026, 11, 12), dt.date(2026, 11, 13), Decimal("350.00"), Decimal("42.00"))
    assert cte.cfops == {"1353"}

    # UTF-8 com BOM e bytes nulos espalhados
    utf8 = b"\xef\xbb\xbf" + "\n".join(linhas).encode("utf-8").replace(b"|C190|", b"|C1\x0090|")
    assert ler_sped(utf8).participantes["F01"]["nome"] == "FORNECEDOR AÇÃO LTDA"
    assert ler_sped(utf8).documentos[0].cfops == {"5102", "5405"}

    with pytest.raises(SpedInvalido):
        ler_sped(b"arquivo qualquer\r\n")
    with pytest.raises(SpedInvalido):  # ECD: o 0000 tem outro leiaute
        ler_sped(b"|0000|LECD|01012026|31122026|EMPRESA|11222333000181|SE|\r\n")


def test_leitura_efd_contribuicoes():
    k1 = _chave(1)
    conteudo = "\n".join([
        _abertura_contrib(), _linha("0001", "0"),
        _linha("0140", "1", "MATRIZ", EMPRESA[0], "SE", "", "2802908", "", ""),
        _linha("0150", "C01", "CLIENTE SA", "1058", CLIENTE[0], "", "", "2800308", "", "", "", "", ""),
        _linha("0140", "2", "FILIAL", FILIAL, "SE", "", "2802908", "", ""),
        _linha("A001", "0"), _linha("A010", EMPRESA[0]),
        _linha("A100", "1", "0", "C01", "00", "U", "", "123", "", "15112026", "16112026", "500,00", "0", "0,00",
               "500,00", "3,25", "500,00", "15,00", "0,00", "0,00", "10,00"),
        _linha("C001", "0"), _linha("C010", FILIAL, "2"),
        _c100(k1),
        _linha("C170", "1", "001", "", "10", "UN", "100,00", "0", "0", "000", "5102", "", "100,00", "18", "18,00"),
        _linha("9999", "12"),
    ]).encode("latin-1")
    arq = ler_sped(conteudo)
    assert (arq.tipo, arq.cnpj, arq.nome, arq.uf, arq.ie) == ("efd_contrib", EMPRESA[0], "EMPRESA TESTE LTDA", "SE", None)
    assert (arq.dt_ini, arq.dt_fim) == (dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert arq.estabelecimentos == {EMPRESA[0], FILIAL}
    servico, nota = arq.documentos
    assert (servico.reg, servico.cod_mod, servico.ind_oper, servico.numero, servico.chave) == ("A100", "NFSe", "1", 123, "")
    assert (servico.vl_doc, servico.vl_pis, servico.vl_cofins) == (Decimal("500.00"), Decimal("3.25"), Decimal("15.00"))
    assert servico.dt_doc == dt.date(2026, 11, 15) and servico.cnpj_estab == EMPRESA[0]
    assert (nota.reg, nota.cnpj_estab, nota.cfops) == ("C100", FILIAL, {"5102"})


def _cenario_principal(db, escritorio):
    t, e = escritorio
    k = {
        "ok": _nota(db, t, 1),
        "saida_sem_sped": _nota(db, t, 2),
        "entrada_sem_sped": _nota(db, t, 10, emit=FORNECEDOR, dest=EMPRESA),
        "cancelada": _nota(db, t, 3, situacao="cancelada"),
        "regular": _nota(db, t, 4),
        "valor": _nota(db, t, 5, valor=250.0),
        "imposto": _nota(db, t, 6),
        # entradas que não podem aparecer como faltantes
        "cancelada_fornecedor": _nota(db, t, 11, emit=FORNECEDOR, dest=EMPRESA, situacao="cancelada"),
        "cancelada_propria": _nota(db, t, 12, dest=FORNECEDOR, tp_nf="0", situacao="cancelada"),
        "desconhecida": _nota(db, t, 13, emit=FORNECEDOR, dest=EMPRESA, manifestacao="desconhecida"),
        "so_sped": _chave(99, FORNECEDOR),
        "inutilizada": _chave(98),
    }
    db.commit()
    conteudo = _sped(
        _c100(k["ok"]), _linha("C190", "000", "5102", "18,00", "100,00", "100,00", "18,00"), _c100(k["ok"]),
        _c100(k["cancelada"]),
        _c100(k["regular"], sit="02", valor="", icms="", data=""),
        _c100(k["valor"], valor="260,00", icms="45,00"),
        _c100(k["imposto"], icms="10,00"),
        _c100(k["so_sped"], oper="0", emit="1", valor="80,00", icms="0,00"),
        _c100(k["inutilizada"], sit="05", valor="", icms="", data=""),
    )
    comparacao = sped.comparar(db, e, "sped-novembro.txt", conteudo)
    db.commit()
    return k, comparacao


def test_comparacao_categorias_principais(db, escritorio):
    k, c = _cenario_principal(db, escritorio)
    assert c.id and c.tipo_sped == "efd_icms" and c.arquivo_nome == "sped-novembro.txt"
    assert c.periodo_ini.astimezone(_BR).date() == dt.date(2026, 11, 1)
    assert c.periodo_fim.astimezone(_BR).date() == dt.date(2026, 11, 30)

    cat = _por_categoria(c)
    assert cat == {
        "falta_no_sped": {k["saida_sem_sped"], k["entrada_sem_sped"]},
        "falta_no_cofre": {k["so_sped"]},
        "cancelada_escriturada": {k["cancelada"]},
        "regular_como_cancelada": {k["regular"]},
        "valor_divergente": {k["valor"]},
        "imposto_divergente": {k["imposto"]},
        "duplicada_no_sped": {k["ok"]},
        "cancelada_nao_escriturada": {k["cancelada_propria"]},
    }
    r = c.resumo
    assert all(r[nome] == len(chaves) for nome, chaves in cat.items())
    assert (r["falta_no_sped_entradas"], r["falta_no_sped_saidas"]) == (1, 1)
    assert (r["falta_no_cofre_entradas"], r["falta_no_cofre_saidas"]) == (1, 0)
    assert r["operacao_divergente"] == r["data_divergente"] == r["fora_do_periodo"] == 0
    assert (r["total_divergencias"], r["total_informativas"]) == (8, 1)
    assert (r["total_sped"], r["total_cofre"], r["conferidos"]) == (7, 10, 5)
    assert set(sped.NOMES_CATEGORIA) == set(sped.CATEGORIAS) and sped.NOMES_CATEGORIA["falta_no_sped"] == "Falta no SPED"

    itens = {(i["categoria"], i["chave"]): i for i in sped.carregar_divergencias(c)}
    valor = itens["valor_divergente", k["valor"]]
    assert (valor["valor_xml"], valor["valor_sped"], valor["numero"], valor["serie"], valor["modelo"]) == (
        250.0, 260.0, 5, "1", "55")
    assert valor["data"] == "2026-11-10" and "CLIENTE SA" in valor["participante"]
    imposto = itens["imposto_divergente", k["imposto"]]
    assert (imposto["valor_xml"], imposto["valor_sped"]) == (18.0, 10.0) and imposto["detalhe"].startswith("ICMS:")
    faltante = itens["falta_no_cofre", k["so_sped"]]
    assert (faltante["valor_sped"], faltante["operacao"], faltante["numero"]) == (80.0, "entrada", 99)
    assert "FORNECEDOR LTDA" in faltante["participante"]


def test_comparacao_demais_categorias(db, escritorio):
    t, e = escritorio
    operacao, data, numero, tolerada = _nota(db, t, 20), _nota(db, t, 21), _nota(db, t, 22), _nota(db, t, 24)
    outubro = _nota(db, t, 23, mes=10)
    resumo = _chave(30, FORNECEDOR)
    xml = _res_nfe(resumo, FORNECEDOR, 80.0, dt.datetime(2026, 11, 10, 9, 0, tzinfo=_BR))
    assert ingestao.registrar_xml(db, t.id, xml, "distdfe", empresa=e).novos == 1
    db.commit()
    c = sped.comparar(db, e, "sped.txt", _sped(
        _c100(operacao, oper="0"),
        _c100(data, data="12112026"),
        _c100(numero, numero=999),
        _c100(tolerada, valor="100,02", icms="18,01"),
        _c100(outubro, data="10102026"),
        _c100(resumo, oper="0", emit="1", valor="999,00", icms="1,00"),
    ))
    assert _por_categoria(c) == {
        "operacao_divergente": {operacao},
        "data_divergente": {data},
        "numero_divergente": {numero},
        "fora_do_periodo": {outubro},
        "resumo_sem_xml": {resumo},
    }
    assert c.resumo["total_divergencias"] == 4 and c.resumo["total_cofre"] == 5
    # tolerância configurável
    c = sped.comparar(db, e, "sped.txt", _sped(_c100(tolerada, valor="100,02")), tolerancia=Decimal("0.01"))
    assert _por_categoria(c)["valor_divergente"] == {tolerada}


def test_contribuicoes_filiais_e_nfse_sem_chave(db, escritorio):
    t, e = escritorio
    saida = _nota(db, t, 1)
    db.add(Documento(tenant_id=t.id, empresa_id=e.id, tipo="nfse", chave="NFSE" + "1" * 46, modelo="NFSe",
                     numero=123, emitido_em=dt.datetime(2026, 11, 15, 8, 0, tzinfo=_BR), papel="emitente",
                     operacao="saida", emit_doc=EMPRESA[0], valor=Decimal("500.00"), completo=True))
    db.commit()
    conteudo = "\n".join([
        _abertura_contrib(), _linha("0001", "0"),
        _linha("0140", "1", "MATRIZ", EMPRESA[0], "SE"), _linha("0140", "2", "FILIAL", FILIAL, "SE"),
        _linha("A001", "0"), _linha("A010", EMPRESA[0]),
        _linha("A100", "1", "0", "C01", "00", "U", "", "123", "", "15112026", "15112026", "520,00"),
        _linha("C001", "0"), _linha("C010", EMPRESA[0], "2"), _c100(saida),
        _linha("C010", FILIAL, "2"), _c100(_chave(500, (FILIAL, "FILIAL", "SE"))),
        _linha("9999", "12"),
    ]).encode("latin-1")
    c = sped.comparar(db, e, "contrib.txt", conteudo)
    assert c.tipo_sped == "efd_contrib"
    assert _por_categoria(c) == {"valor_divergente": {"NFSE" + "1" * 46}}
    assert c.resumo["conferidos"] == 2 and len(c.resumo["avisos"]) == 1


def test_sped_de_outra_empresa(db, escritorio):
    t, e = escritorio
    with pytest.raises(SpedInvalido, match="não pertence"):
        sped.comparar(db, e, "outro.txt", _sped(abertura=_abertura_icms(CLIENTE[0])))
    assert sped.SpedInvalido is SpedInvalido
    # mesma raiz (filial) é aceito, com aviso
    c = sped.comparar(db, e, "filial.txt", _sped(abertura=_abertura_icms(FILIAL)))
    assert c.resumo["total_divergencias"] == 0 and "mesma raiz" in c.resumo["avisos"][0]


def test_excel_da_comparacao(db, escritorio):
    from openpyxl import load_workbook

    k, c = _cenario_principal(db, escritorio)
    conteudo = sped.gerar_excel(db, c)
    assert conteudo[:2] == b"PK"
    wb = load_workbook(io.BytesIO(conteudo))
    assert wb.sheetnames == ["Resumo", "Faltam no SPED", "Faltam no cofre", "Divergências"]

    resumo = {linha[0]: linha[1] for linha in wb["Resumo"].iter_rows(min_row=2, values_only=True) if linha[0]}
    assert resumo["Empresa"] == "EMPRESA TESTE LTDA" and resumo["CNPJ"] == "11.222.333/0001-81"
    assert resumo["Período"] == "01/11/2026 a 30/11/2026" and resumo["Arquivo"] == "sped-novembro.txt"
    assert resumo["Falta no SPED"] == 2 and resumo["Falta no SPED - entradas"] == 1 and resumo["Falta no cofre"] == 1

    ws = wb["Faltam no SPED"]
    cabecalho = [cel.value for cel in ws[1]]
    assert all(cel.font.bold for cel in ws[1]) and ws.freeze_panes == "A2" and ws.max_row == 3
    assert ws.column_dimensions["H"].width >= 44
    linhas = [dict(zip(cabecalho, linha)) for linha in ws.iter_rows(min_row=2, values_only=True)]
    assert {l["Chave"] for l in linhas} == {k["saida_sem_sped"], k["entrada_sem_sped"]}
    assert all(isinstance(l["Valor XML"], (int, float)) and l["Valor XML"] == 100 for l in linhas)
    assert {l["Operação"] for l in linhas} == {"Entrada", "Saída"} and {l["Número"] for l in linhas} == {2, 10}
    assert all(isinstance(l["Data"], dt.datetime) for l in linhas)
    assert ws.cell(row=2, column=cabecalho.index("Chave") + 1).number_format == "@"

    cofre = wb["Faltam no cofre"]
    assert [cel.value for cel in cofre[1]][6:8] == ["Valor SPED", "Chave"]
    assert [l[6:8] for l in cofre.iter_rows(min_row=2, values_only=True)] == [(80, k["so_sped"])]
    tipos = [linha[0] for linha in wb["Divergências"].iter_rows(min_row=2, values_only=True)]
    assert "Valor divergente" in tipos and "Cancelada não escriturada" in tipos and len(tipos) == 6
