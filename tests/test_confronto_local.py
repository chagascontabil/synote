"""Compara SPED fora do servidor: motor sem banco e leitura de XML locais."""

import datetime as dt
import io
import json
import subprocess
import sys
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from synote.fiscal import chave as ch
from synote.fiscal import confronto, parser
from synote.fiscal import leitura_local as local
from synote.fiscal.confronto import NotaFiscal
from synote.fiscal.simulador import _nfe_xml, _res_nfe
from synote.fiscal.sped import SpedInvalido, ler_sped

_BR = dt.timezone(dt.timedelta(hours=-3))
_RAIZ = Path(__file__).resolve().parents[1]
EMPRESA = ("11222333000181", "EMPRESA TESTE LTDA", "SE")
FILIAL = ("11222333000262", "EMPRESA TESTE LTDA FILIAL", "SE")
FORNECEDOR = ("45997418000153", "FORNECEDOR LTDA", "BA")
CLIENTE = ("60746948000112", "CLIENTE SA", "SE")
TRANSPORTADORA = ("07526557000100", "TRANSPORTES LTDA", "SE")
_NFE = "http://www.portalfiscal.inf.br/nfe"


# ---------------- montagem do SPED ----------------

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


# ---------------- montagem dos XML ----------------

def _chave(numero: int, emit: tuple = EMPRESA, modelo: str = "55", mes: int = 11) -> str:
    return ch.montar(emit[2], f"26{mes:02d}", emit[0], modelo, 1, numero, "1", numero)


def _nfe(numero: int, valor: float = 100.0, emit: tuple = EMPRESA, dest: tuple = CLIENTE, tp_nf: str = "1",
         mes: int = 11, modelo: str = "55", cstat: str | None = "100") -> tuple[str, bytes]:
    """NF-e de teste: (chave, XML). ``cstat=None`` devolve só a ``NFe``, sem protocolo."""
    chave = _chave(numero, emit, modelo, mes)
    xml = _nfe_xml(chave, emit, dest[0], dest[1], dest[2], valor, dt.datetime(2026, mes, 10, 10, 0, tzinfo=_BR),
                   tp_nf=tp_nf)
    if cstat is None:
        texto = xml.decode()
        inicio, fim = texto.index("<NFe>"), texto.index("</NFe>") + len("</NFe>")
        xml = ('<?xml version="1.0" encoding="UTF-8"?>' + texto[inicio:fim].replace("<NFe>", f'<NFe xmlns="{_NFE}">')
               ).encode()
    elif cstat != "100":
        xml = xml.replace(b"<cStat>100</cStat>", f"<cStat>{cstat}</cStat>".encode())
    return chave, xml


def _evento(chave: str, tipo: str = "110111", autor: str = EMPRESA[0]) -> bytes:
    return (
        f'<procEventoNFe xmlns="{_NFE}" versao="1.00"><evento versao="1.00"><infEvento Id="ID{tipo}{chave}01">'
        f"<cOrgao>28</cOrgao><tpAmb>2</tpAmb><CNPJ>{autor}</CNPJ><chNFe>{chave}</chNFe>"
        f"<dhEvento>2026-11-11T09:00:00-03:00</dhEvento><tpEvento>{tipo}</tpEvento><nSeqEvento>1</nSeqEvento>"
        '<detEvento versao="1.00"><descEvento>Evento de teste</descEvento></detEvento></infEvento></evento>'
        "<retEvento><infEvento><cStat>135</cStat><nProt>128260000000009</nProt></infEvento></retEvento>"
        "</procEventoNFe>").encode()


def _cte(numero: int, valor: str = "350.00", icms: str = "42.00") -> tuple[str, bytes]:
    """CT-e da transportadora com a empresa como destinatária e tomadora."""
    chave = _chave(numero, TRANSPORTADORA, "57")
    return chave, (
        f'<cteProc xmlns="http://www.portalfiscal.inf.br/cte" versao="4.00"><CTe><infCte Id="CTe{chave}">'
        f"<ide><cUF>28</cUF><CFOP>5353</CFOP><natOp>PRESTACAO DE SERVICO</natOp><mod>57</mod><serie>1</serie>"
        f"<nCT>{numero}</nCT><dhEmi>2026-11-12T10:00:00-03:00</dhEmi><toma3><toma>3</toma></toma3></ide>"
        f"<emit><CNPJ>{TRANSPORTADORA[0]}</CNPJ><xNome>{TRANSPORTADORA[1]}</xNome></emit>"
        f"<rem><CNPJ>{FORNECEDOR[0]}</CNPJ><xNome>{FORNECEDOR[1]}</xNome></rem>"
        f"<dest><CNPJ>{EMPRESA[0]}</CNPJ><xNome>{EMPRESA[1]}</xNome></dest>"
        f"<vPrest><vTPrest>{valor}</vTPrest></vPrest><imp><ICMS><ICMS00><CST>00</CST><vICMS>{icms}</vICMS></ICMS00>"
        f"</ICMS></imp></infCte></CTe><protCTe><infProt><chCTe>{chave}</chCTe><nProt>128260000000077</nProt>"
        "<cStat>100</cStat></infProt></protCTe></cteProc>").encode()


def _cfe(numero: int, valor: str = "50.00") -> tuple[str, bytes]:
    chave = _chave(numero, EMPRESA, "59")
    return chave, (
        f'<CFe><infCFe Id="CFe{chave}" versao="0.08"><ide><cUF>28</cUF><mod>59</mod><nserieSAT>900001234</nserieSAT>'
        f"<nCFe>{numero:06d}</nCFe><dEmi>20261115</dEmi><hEmi>101500</hEmi></ide><emit><CNPJ>{EMPRESA[0]}</CNPJ>"
        f"<xNome>{EMPRESA[1]}</xNome></emit><dest/><total><ICMSTot><vICMS>9.00</vICMS></ICMSTot>"
        f"<vCFe>{valor}</vCFe></total></infCFe></CFe>").encode()


def _gravar(pasta: Path, **arquivos: bytes) -> Path:
    pasta.mkdir(parents=True, exist_ok=True)
    for nome, conteudo in arquivos.items():
        (pasta / f"{nome}.xml").write_bytes(conteudo)
    return pasta


def _zip(arquivos: dict[str, bytes]) -> bytes:
    saida = io.BytesIO()
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_DEFLATED) as z:
        for nome, conteudo in arquivos.items():
            z.writestr(nome, conteudo)
    return saida.getvalue()


def _comparar(tmp_path: Path, conteudo_sped: bytes, *fontes, **opcoes) -> local.ComparacaoLocal:
    arquivo = tmp_path / "sped.txt"
    arquivo.write_bytes(conteudo_sped)
    return local.comparar_local(arquivo, list(fontes), **opcoes)


def _por_categoria(itens: list[dict]) -> dict[str, set[str]]:
    grupos: dict[str, set[str]] = {}
    for item in itens:
        grupos.setdefault(item["categoria"], set()).add(item["chave"])
    return grupos


# ---------------- motor sem banco ----------------

def test_motor_sem_banco_e_excel():
    from openpyxl import load_workbook

    ok, valor, falta, so_sped = _chave(1), _chave(2), _chave(3), _chave(99, FORNECEDOR)
    arq = ler_sped(_sped(_c100(ok), _c100(valor, valor="260,00", icms="45,00"),
                         _c100(so_sped, oper="0", emit="1", valor="80,00", icms="0,00")))

    def nota(chave: str, v: str, **campos) -> NotaFiscal:
        dados = dict(chave=chave, tipo="nfe", modelo="55", serie="1", numero=ch.decompor(chave).numero,
                     emissao=dt.date(2026, 11, 10), papel="emitente", operacao="saida", emit_doc=EMPRESA[0],
                     emit_nome=EMPRESA[1], dest_doc=CLIENTE[0], dest_nome=CLIENTE[1], valor=Decimal(v),
                     valor_icms=Decimal(v) * Decimal("0.18"))
        return NotaFiscal(**{**dados, **campos})

    notas = [nota(ok, "100"), nota(valor, "250"), nota(falta, "100"),
             nota(_chave(4, mes=10), "100", emissao=dt.date(2026, 10, 10))]  # fora do período: não é faltante
    r = confronto.confrontar(arq, notas)
    assert _por_categoria(r.itens) == {"valor_divergente": {valor}, "falta_no_sped": {falta},
                                       "falta_no_cofre": {so_sped}}
    assert (r.resumo["total_sped"], r.resumo["total_cofre"], r.resumo["conferidos"]) == (3, 3, 2)
    assert (r.resumo["total_divergencias"], r.resumo["falta_no_cofre_entradas"]) == (3, 1)
    assert set(r.itens[0]) == {"categoria", "chave", "numero", "serie", "modelo", "data", "operacao", "participante",
                               "valor_xml", "valor_sped", "detalhe"}
    item = next(i for i in r.itens if i["categoria"] == "valor_divergente")
    assert (item["valor_xml"], item["valor_sped"], item["data"]) == (250.0, 260.0, "2026-11-10")
    assert "CLIENTE SA" in item["participante"] and "no cofre" in r.itens[-1]["detalhe"] + r.itens[1]["detalhe"]

    # o contexto muda só os textos
    r_local = confronto.confrontar(arq, notas, contexto="local")
    assert [(i["categoria"], i["chave"]) for i in r_local.itens] == [(i["categoria"], i["chave"]) for i in r.itens]
    assert not any("cofre" in i["detalhe"] for i in r_local.itens)
    assert confronto.nomes_categoria("local")["falta_no_cofre"] == "Falta nos XML"
    assert confronto.nomes_categoria()["falta_no_cofre"] == "Falta no cofre"

    # CNPJ da empresa: outro contribuinte é recusado; preparar() diz o que buscar
    with pytest.raises(SpedInvalido, match="não pertence"):
        confronto.confrontar(arq, notas, cnpj_empresa=CLIENTE[0], nome_empresa="CLIENTE SA")
    plano = confronto.preparar(arq, EMPRESA[0], EMPRESA[1])
    assert plano.chaves == {ok, valor, so_sped} and plano.tipos == set(confronto.TIPOS_ESCRITURAVEIS)

    planilha = confronto.gerar_excel([("Empresa", "EMPRESA TESTE LTDA")], r_local.resumo, r_local.itens, "local")
    wb = load_workbook(io.BytesIO(planilha))
    assert wb.sheetnames == ["Resumo", "Faltam no SPED", "Faltam nos XML", "Divergências"]
    resumo = {linha[0]: linha[1] for linha in wb["Resumo"].iter_rows(values_only=True) if linha[0]}
    assert resumo["Empresa"] == "EMPRESA TESTE LTDA" and resumo["XML no período"] == 3 and resumo["Falta nos XML"] == 1
    assert [linha[7] for linha in wb["Faltam nos XML"].iter_rows(min_row=2, values_only=True)] == [so_sped]


def test_papel_do_contribuinte():
    papel = confronto.definir_papel
    assert papel("nfe", EMPRESA[0], CLIENTE[0], None, {EMPRESA[0]}) == ("emitente", True)
    assert papel("nfe", FORNECEDOR[0], EMPRESA[0], None, {EMPRESA[0]}) == ("destinatario", True)
    assert papel("cte", TRANSPORTADORA[0], EMPRESA[0], {"remetente": FORNECEDOR[0]}, {EMPRESA[0]}) == ("tomador", True)
    assert papel("cte", TRANSPORTADORA[0], CLIENTE[0], {"remetente": EMPRESA[0]}, {EMPRESA[0]}) == ("remetente", True)
    assert papel("nfe", FORNECEDOR[0], CLIENTE[0], {"transportador": TRANSPORTADORA[0]}, {EMPRESA[0]}) == (None, False)
    # transferência da matriz para a filial: o CNPJ exato decide, não a raiz
    assert papel("nfe", EMPRESA[0], FILIAL[0], None, {FILIAL[0]}, aceitar_raiz=True) == ("destinatario", True)
    assert papel("nfe", FILIAL[0], CLIENTE[0], None, {EMPRESA[0]}, aceitar_raiz=True) == ("emitente", False)
    assert papel("nfe", FILIAL[0], CLIENTE[0], None, {EMPRESA[0]}) == (None, False)
    assert confronto.operacao_do_papel("emitente", "1") == "saida"
    assert confronto.operacao_do_papel("emitente", "0") == "entrada"
    assert confronto.operacao_do_papel("destinatario", "1") == "entrada"


# ---------------- extração ----------------

def test_extrator_direto_equivale_ao_leitor_completo():
    amostras = [
        _nfe(1)[1],                                        # saída autorizada
        _nfe(2, emit=FORNECEDOR, dest=EMPRESA)[1],         # entrada
        _nfe(3, tp_nf="0", valor=1234.56)[1],              # entrada de emissão própria
        _nfe(4, cstat="101")[1], _nfe(5, cstat="302")[1],  # cancelada e denegada no protocolo
        _nfe(6, modelo="65")[1],                           # NFC-e
        _nfe(7, cstat=None)[1],                            # sem protocolo
        _nfe(8)[1].replace(b"</total>", b"</total><transp><transporta><CNPJ>07526557000100</CNPJ></transporta>"
                                        b"</transp><autXML><CPF>12345678909</CPF></autXML>"),
        _nfe(9)[1].replace(b"<dest><CNPJ>60746948000112</CNPJ>", b"<dest><CPF>12345678909</CPF>"),
        b"\xef\xbb\xbf\r\n" + _nfe(10)[1],                 # BOM e linha em branco antes do XML
    ]
    for xml in amostras:
        direto = local._nfe_direto(parser.carregar(xml.lstrip(b"\xef\xbb\xbf\r\n")))
        assert direto is not None and direto == local._do_parser(parser.analisar(xml.lstrip(b"\xef\xbb\xbf\r\n")))
        assert local.extrair(xml) == direto
    cancelada, sem_protocolo, com_terceiros = local.extrair(amostras[3]), local.extrair(amostras[6]), \
        local.extrair(amostras[7])
    assert (cancelada.situacao, cancelada.protocolo) == ("cancelada", True)
    assert (sem_protocolo.situacao, sem_protocolo.protocolo, sem_protocolo.valor) == ("autorizada", False, "100.00")
    assert com_terceiros.participantes == (("transportador", "07526557000100"), ("terceiro", "12345678909"))
    assert local.extrair(amostras[4]).situacao == "denegada" and local.extrair(amostras[5]).tipo == "nfce"

    # fora do leiaute padrão (sem namespace) quem lê é o leitor completo, com o mesmo resultado
    sem_ns = _nfe(11)[1].replace(f' xmlns="{_NFE}"'.encode(), b"")
    assert local._nfe_direto(parser.carregar(sem_ns)) is None
    assert local.extrair(sem_ns) == local.extrair(_nfe(11)[1])

    # demais tipos
    chave_cte, cte = _cte(77)
    nota_cte = local.extrair(cte)
    assert (nota_cte.tipo, nota_cte.chave, nota_cte.numero, nota_cte.valor, nota_cte.valor_icms) == (
        "cte", chave_cte, 77, "350.00", "42.00")
    assert (nota_cte.dest_doc, dict(nota_cte.participantes)["tomador"]) == (EMPRESA[0], EMPRESA[0])
    assert local.extrair(_cfe(123)[1]).tipo == "cfe"
    resumo = local.extrair(_res_nfe(_chave(30, FORNECEDOR), FORNECEDOR, 80.0, dt.datetime(2026, 11, 10, tzinfo=_BR)))
    assert (resumo.completo, resumo.emissao, resumo.valor) == (False, dt.date(2026, 11, 10), "80.00")
    evento = local.extrair(_evento(_chave(1)))
    assert isinstance(evento, local.XmlEvento) and (evento.chave, evento.tp_evento) == (_chave(1), "110111")
    for ruim in (b"", b"<nfeProc><NFe>cortado", b"<html><body/></html>", _nfe(12)[1].replace(b'Id="NFe', b'X="')):
        with pytest.raises(parser.XMLInvalido):
            local.extrair(ruim)


# ---------------- leitura das fontes ----------------

def test_pasta_zip_e_zip_dentro_de_zip(tmp_path):
    ok, valor, entrada, so_sped = _nfe(1), _nfe(2, valor=250.0), _nfe(10, emit=FORNECEDOR, dest=EMPRESA), \
        _chave(99, FORNECEDOR)
    sem_sped, no_fundo, cte, cfe = _nfe(3), _nfe(4), _cte(77), _cfe(123)
    pasta = _gravar(tmp_path / "notas", ok=ok[1])
    _gravar(pasta / "2026" / "novembro", valor=valor[1])
    (pasta / "leia-me.txt").write_text("não é XML")
    fundo = _zip({"fundo/nota.XML": no_fundo[1]})
    meio = _zip({"meio.zip": _zip({"fundo.zip": fundo}), "cfe.xml": cfe[1]})
    (pasta / "2026" / "arquivo.zip").write_bytes(_zip({"dentro/entrada.xml": entrada[1], "pacote.zip": meio,
                                                       "__MACOSX/._lixo.xml": b"lixo"}))
    solto = tmp_path / "solto.xml"
    solto.write_bytes(sem_sped[1])
    avulso = tmp_path / "avulso.zip"
    avulso.write_bytes(_zip({"cte.xml": cte[1]}))

    conteudo = _sped(
        _c100(ok[0]), _c100(valor[0], valor="260,00", icms="45,00"), _c100(entrada[0], oper="0", emit="1"),
        _c100(no_fundo[0]), _c100(so_sped, oper="0", emit="1", valor="80,00", icms="0,00"),
        _linha("C800", "59", "00", "123", "15112026", "50,00", "0,00", "0,00", "", "900001234", cfe[0], "0,00",
               "50,00", "0,00", "9,00"),
        _linha("D001", "0"),
        _linha("D100", "0", "1", "F01", "57", "00", "1", "", "77", cte[0], "12112026", "13112026", "0", "",
               "350,00", "", "1", "350,00", "350,00", "42,00", "", "", ""))
    etapas = []
    c = _comparar(tmp_path, conteudo, pasta, solto, str(avulso), progresso=lambda *a: etapas.append(a))

    assert _por_categoria(c.itens) == {"valor_divergente": {valor[0]}, "falta_no_sped": {sem_sped[0]},
                                       "falta_no_cofre": {so_sped}}
    r, lt = c.resumo, c.leitura
    assert (r["total_sped"], r["total_cofre"], r["conferidos"], r["total_divergencias"]) == (7, 7, 6, 3)
    assert (lt.arquivos, lt.notas, lt.duplicados, lt.invalidos, lt.eventos, lt.erros) == (7, 7, 0, 0, 0, [])
    assert (c.tipo_sped, c.cnpj, c.arquivo_nome) == ("efd_icms", EMPRESA[0], "sped.txt")
    assert (c.periodo_ini, c.periodo_fim) == (dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert r["avisos"] == [] and c.segundos > 0
    assert etapas[0][0] == "sped" and etapas[-1][0] == "confronto" and ("leitura", 7, 7) in etapas

    itens = {i["categoria"]: i for i in c.itens}
    assert itens["falta_no_sped"]["operacao"] == "saida" and "cofre" not in itens["falta_no_sped"]["detalhe"]
    assert itens["falta_no_cofre"]["detalhe"].endswith("sem XML nos arquivos informados.")
    assert (itens["valor_divergente"]["valor_xml"], itens["valor_divergente"]["valor_sped"]) == (250.0, 260.0)

    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(c.excel()))
    assert wb.sheetnames == ["Resumo", "Faltam no SPED", "Faltam nos XML", "Divergências"]
    resumo = {linha[0]: linha[1] for linha in wb["Resumo"].iter_rows(values_only=True) if linha[0]}
    assert resumo["CNPJ"] == "11.222.333/0001-81" and resumo["Período"] == "01/11/2026 a 30/11/2026"
    assert resumo["XML lidos"] == 7 and resumo["Falta no SPED"] == 1 and resumo["Tipo de SPED"] == "EFD ICMS/IPI"

    # fonte repetida não conta em dobro; fonte inexistente vira erro, sem interromper
    de_novo = local.ler_fontes([pasta, pasta, solto, solto, tmp_path / "nao-existe"])
    assert (de_novo.estatistica.arquivos, de_novo.estatistica.duplicados) == (6, 0)
    assert len(de_novo.estatistica.erros) == 1 and "não encontrado" in de_novo.estatistica.erros[0]


def test_cancelamento_por_evento_e_por_protocolo(tmp_path):
    por_evento, por_protocolo, propria = _nfe(1), _nfe(2, cstat="101"), _nfe(3)
    do_fornecedor = _nfe(11, emit=FORNECEDOR, dest=EMPRESA)
    desconhecida, ciencia = _nfe(12, emit=FORNECEDOR, dest=EMPRESA), _nfe(13, emit=FORNECEDOR, dest=EMPRESA)
    denegada = _nfe(4, cstat="302")
    pasta = _gravar(
        tmp_path / "xml", a=por_evento[1], b=por_protocolo[1], c=propria[1], d=do_fornecedor[1], e=desconhecida[1],
        f=ciencia[1], g=denegada[1],
        # eventos em arquivos separados, em qualquer ordem
        a_canc=_evento(por_evento[0]), c_canc=_evento(propria[0], "110112"),
        d_canc=_evento(do_fornecedor[0], autor=FORNECEDOR[0]),
        e_manif=_evento(desconhecida[0], "210220"), f_manif=_evento(ciencia[0], "210210"),
        orfao=_evento(_chave(500)),                                  # evento de nota que não está nas fontes
        g_alheio=_evento(denegada[0], "210240", autor=CLIENTE[0]))   # manifestação de outro CNPJ não conta
    c = _comparar(tmp_path, _sped(_c100(por_evento[0]), _c100(por_protocolo[0], sit="02", valor="", icms="", data=""),
                                  _c100(denegada[0])), pasta)
    assert _por_categoria(c.itens) == {
        "cancelada_escriturada": {por_evento[0], denegada[0]},  # cancelada por evento e denegada no protocolo
        "cancelada_nao_escriturada": {propria[0]},              # informativa
        "falta_no_sped": {ciencia[0]},                          # a ciência não dispensa a escrituração
    }
    detalhes = {i["chave"]: i["detalhe"] for i in c.itens}
    assert "XML cancelada" in detalhes[por_evento[0]] and "XML denegada" in detalhes[denegada[0]]
    assert (c.leitura.eventos, c.leitura.notas, c.resumo["total_informativas"]) == (7, 7, 1)
    # cancelada do fornecedor e operação desconhecida pelo destinatário ficam de fora
    assert c.resumo["ignorados_cofre"] == 2 and c.resumo["conferidos"] == 3


def test_duplicados_preferem_xml_com_protocolo(tmp_path):
    chave, com_protocolo = _nfe(1, valor=100.0)
    _, sem_protocolo = _nfe(1, valor=999.0, cstat=None)
    em_dobro, autorizada = _nfe(2)
    _, outra_sem_protocolo = _nfe(2, cstat=None)
    resumida = _chave(30, FORNECEDOR)
    resumo = _res_nfe(resumida, FORNECEDOR, 80.0, dt.datetime(2026, 11, 10, 9, 0, tzinfo=_BR))
    completa = _nfe_xml(resumida, FORNECEDOR, EMPRESA[0], EMPRESA[1], EMPRESA[2], 80.0,
                        dt.datetime(2026, 11, 10, 9, 0, tzinfo=_BR))
    so_resumo = _chave(31, FORNECEDOR)

    def ler(*ordem: str) -> local.ComparacaoLocal:
        arquivos = {"1-sem": sem_protocolo, "2-com": com_protocolo, "3-copia": com_protocolo,
                    "4-aut": autorizada, "5-sem": outra_sem_protocolo,
                    "6-resumo": resumo, "7-completa": completa,
                    "8-so-resumo": _res_nfe(so_resumo, FORNECEDOR, 70.0, dt.datetime(2026, 11, 10, tzinfo=_BR))}
        pasta = tmp_path / "-".join(ordem)
        for n, nome in enumerate(ordem or sorted(arquivos)):
            _gravar(pasta, **{f"{n:02d}": arquivos[nome]})
        return _comparar(tmp_path, _sped(
            _c100(chave), _c100(em_dobro), _c100(resumida, oper="0", emit="1", valor="80,00", icms="14,40"),
            _c100(so_resumo, oper="0", emit="1", valor="70,00", icms="0,00")), pasta)

    for ordem in ((), ("3-copia", "2-com", "1-sem", "5-sem", "4-aut", "7-completa", "6-resumo", "8-so-resumo")):
        c = ler(*ordem)
        # vale o XML com protocolo (R$ 100,00) e o completo no lugar do resumo: nada diverge nesses
        assert _por_categoria(c.itens) == {"resumo_sem_xml": {so_resumo}}
        assert (c.leitura.arquivos, c.leitura.notas, c.leitura.duplicados) == (8, 4, 4)
        assert c.resumo["conferidos"] == 4 and c.resumo["total_divergencias"] == 0
        assert not any("sem protocolo" in a for a in c.resumo["avisos"])

    # só o XML sem protocolo: é considerado autorizado, com aviso
    pasta = _gravar(tmp_path / "sem", a=sem_protocolo)
    c = _comparar(tmp_path, _sped(_c100(chave, valor="999,00", icms="179,82")), pasta)
    assert c.itens == [] and c.resumo["avisos"] == ["XML sem protocolo de autorização, tratados como autorizados: 1."]

    # o cancelamento prevalece mesmo quando está no XML de menor preferência
    leitura = local.Leitura()
    lote = local._Lote(registros=[local.extrair(_nfe(5, cstat="101")[1].replace(b"<nProt>", b"<x>")
                                                .replace(b"</nProt>", b"</x>")), local.extrair(_nfe(5)[1])])
    local._juntar(leitura, lote)
    nota = leitura.notas[_chave(5)]
    assert (nota.protocolo, nota.situacao, leitura.estatistica.duplicados) == (True, "cancelada", 1)


def test_xml_invalido_nao_interrompe(tmp_path):
    boa, outra = _nfe(1), _nfe(2)
    pasta = _gravar(tmp_path / "xml", boa=boa[1], cortado=boa[1][:300], vazio=b"", pagina=b"<html><body/></html>",
                    binario=bytes(range(256)) * 4, sem_chave=_nfe(3)[1].replace(b'Id="NFe', b'X="'),
                    inutilizacao=f'<procInutNFe xmlns="{_NFE}"><inutNFe/></procInutNFe>'.encode())
    (pasta / "quebrado.zip").write_bytes(b"PK\x03\x04 isto nao e um zip")
    bom = _zip({"outra.xml": outra[1], "ruim.xml": b"<NFe", "interno-ruim.zip": b"nao e zip"})
    (pasta / "misto.zip").write_bytes(bom)
    truncado = tmp_path / "truncado.zip"
    truncado.write_bytes(bom[:len(bom) // 2])

    c = _comparar(tmp_path, _sped(_c100(boa[0]), _c100(outra[0])), pasta, truncado)
    lt = c.leitura
    assert c.itens == [] and c.resumo["conferidos"] == 2
    # cortado, vazio, binário, sem chave e ruim.xml são ilegíveis; página e inutilização não são documento fiscal
    assert (lt.arquivos, lt.notas, lt.invalidos, lt.nao_reconhecidos) == (9, 2, 5, 2)
    erros = "\n".join(lt.erros)
    assert len(lt.erros) == 8 and "cortado.xml: XML malformado" in erros and "sem chave de acesso" in erros
    assert "quebrado.zip: ZIP inválido" in erros and "truncado.zip: ZIP inválido" in erros
    assert "interno-ruim.zip: ZIP interno inválido" in erros and "misto.zip/ruim.xml" in erros
    assert c.resumo["avisos"] == ["Arquivos XML ilegíveis: 5."]

    # SPED que não é EFD e arquivo inexistente são erros do chamador, antes de ler qualquer XML
    with pytest.raises(SpedInvalido):
        _comparar(tmp_path, b"qualquer coisa\r\n", pasta)
    with pytest.raises(OSError):
        local.comparar_local(tmp_path / "nao-existe.txt", [pasta])
    vazio = _comparar(tmp_path, _sped(_c100(boa[0])), tmp_path / "nada")
    assert vazio.resumo["falta_no_cofre"] == 1 and vazio.resumo["avisos"][0].startswith("Nenhum XML com emissão")


def test_limites_contra_zip_bomba(tmp_path, monkeypatch):
    nota = _nfe(1)
    niveis = _zip({"n.xml": nota[1]})
    for _ in range(local.PROFUNDIDADE_MAX_ZIP + 1):  # um nível além do permitido
        niveis = _zip({"dentro.zip": niveis})
    fundo = tmp_path / "fundo.zip"
    fundo.write_bytes(niveis)
    leitura = local.ler_fontes([fundo])
    assert leitura.notas == {} and "além do limite de níveis" in leitura.estatistica.erros[0]

    no_limite = tmp_path / "no-limite.zip"
    no_limite.write_bytes(_zip({"a.zip": _zip({"b.zip": _zip({"c.zip": _zip({"n.xml": nota[1]})})})}))
    assert set(local.ler_fontes([no_limite]).notas) == {nota[0]}

    pacote = tmp_path / "pacote.zip"
    pacote.write_bytes(_zip({"grande.xml": nota[1], "interno.zip": _zip({"n.xml": nota[1]})}))
    solto = tmp_path / "solto.xml"
    solto.write_bytes(nota[1])
    monkeypatch.setattr(local, "TAMANHO_MAX_XML", 500)
    leitura = local.ler_fontes([pacote, solto])
    assert leitura.notas == {} and leitura.estatistica.invalidos == 3
    assert sum("arquivo grande demais" in e for e in leitura.estatistica.erros) == 3
    monkeypatch.undo()

    monkeypatch.setattr(local, "TAMANHO_MAX_ZIP_INTERNO", 100)
    leitura = local.ler_fontes([pacote])
    assert set(leitura.notas) == {nota[0]} and "ZIP interno acima" in leitura.estatistica.erros[0]
    monkeypatch.undo()

    monkeypatch.setattr(local, "TAMANHO_MAX_ANINHADO", 1000)  # total descompactado dentro de um ZIP interno
    leitura = local.ler_fontes([pacote])
    assert leitura.estatistica.arquivos == 1 and "limite de dados descompactados" in leitura.estatistica.erros[0]
    monkeypatch.undo()

    monkeypatch.setattr(local, "MAX_MEMBROS_ZIP", 1)
    leitura = local.ler_fontes([pacote])
    assert leitura.notas == {} and "arquivos demais" in leitura.estatistica.erros[0]


def test_estabelecimentos_de_mesma_raiz(tmp_path):
    da_matriz, da_filial = _nfe(1), _nfe(2, emit=FILIAL)
    transferencia = _nfe(3, dest=FILIAL)                    # matriz -> filial
    de_terceiros = _nfe(4, emit=FORNECEDOR, dest=CLIENTE)   # o contribuinte não participa
    tudo = _gravar(tmp_path / "tudo", a=da_matriz[1], b=da_filial[1], c=transferencia[1], d=de_terceiros[1])

    # EFD ICMS/IPI da matriz: havendo XML do CNPJ exato, os da filial são desconsiderados
    c = _comparar(tmp_path, _sped(_c100(da_matriz[0])), tudo)
    assert _por_categoria(c.itens) == {"falta_no_sped": {transferencia[0]}}
    assert c.resumo["avisos"] == ["XML de outros estabelecimentos (mesma raiz de CNPJ), desconsiderados: 1.",
                                  "XML sem o CNPJ do SPED como emitente, destinatário ou tomador: 1."]

    # EFD ICMS/IPI da filial: a transferência é entrada da filial, pelo CNPJ exato
    c = _comparar(tmp_path, _sped(_c100(transferencia[0], oper="0", emit="1"), _c100(da_filial[0]),
                                  abertura=_abertura_icms(FILIAL[0])), tudo)
    assert c.itens == [] and c.resumo["conferidos"] == 2

    # nenhum XML do CNPJ exato: os de mesma raiz são considerados, com aviso
    so_filial = _gravar(tmp_path / "so-filial", b=da_filial[1])
    c = _comparar(tmp_path, _sped(), so_filial)
    assert _por_categoria(c.itens) == {"falta_no_sped": {da_filial[0]}}
    assert "mesma raiz" in c.resumo["avisos"][0]

    # EFD-Contribuições é centralizada: vale a raiz, e nota citada no SPED é sempre conferida pela chave
    contrib = "\n".join([
        _abertura_contrib(), _linha("0001", "0"), _linha("0140", "1", "MATRIZ", EMPRESA[0], "SE"),
        _linha("C001", "0"), _linha("C010", EMPRESA[0], "2"), _c100(da_matriz[0]), _c100(transferencia[0]),
        _c100(de_terceiros[0], oper="0", emit="1", valor="150,00"), _linha("9999", "9"),
    ]).encode("latin-1")
    c = _comparar(tmp_path, contrib, tudo)
    assert c.tipo_sped == "efd_contrib"
    assert _por_categoria(c.itens) == {"falta_no_sped": {da_filial[0]}, "valor_divergente": {de_terceiros[0]}}


def test_processos_paralelos_e_cancelamento(tmp_path):
    notas = [_nfe(n) for n in range(1, 41)]
    pasta = _gravar(tmp_path / "xml", **{f"n{n:02d}": xml for n, (_, xml) in enumerate(notas)})
    _gravar(pasta, repetida=notas[0][1], evento=_evento(notas[1][0]), ruim=b"<NFe")
    (tmp_path / "xml" / "mais.zip").write_bytes(_zip({f"z{n}.xml": _nfe(100 + n)[1] for n in range(30)}
                                                     | {"dentro.zip": _zip({"i.xml": _nfe(200)[1]})}))

    def retrato(leitura: local.Leitura):
        e = leitura.estatistica
        return (leitura.notas, leitura.cancelamentos, e.arquivos, e.notas, e.eventos, e.duplicados, e.invalidos,
                e.erros)

    progresso = []
    um = local.ler_fontes([pasta], processos=1)
    com_lotes_pequenos = pytest.MonkeyPatch()
    com_lotes_pequenos.setattr(local, "_LOTE", 7)  # várias tarefas por processo
    try:
        varios = local.ler_fontes([pasta], processos=3, progresso=lambda f, t: progresso.append((f, t)))
    finally:
        com_lotes_pequenos.undo()
    assert varios.estatistica.processos == 3 and um.estatistica.processos == 1
    assert retrato(varios) == retrato(um)
    assert (um.estatistica.arquivos, um.estatistica.notas, um.estatistica.duplicados) == (74, 71, 1)
    assert list(varios.notas) == list(um.notas)  # mesma ordem, qualquer que seja o processo que terminou antes
    assert progresso[0] == (0, 74) and progresso[-1] == (74, 74)
    assert [f for f, _ in progresso] == sorted(f for f, _ in progresso)

    # poucos arquivos não abrem processos; cancelar interrompe
    assert local.ler_fontes([pasta]).estatistica.processos == 1
    with pytest.raises(local.LeituraCancelada):
        local.ler_fontes([pasta], cancelar=lambda: True)
    import threading
    parar = threading.Event()
    with pytest.raises(local.LeituraCancelada):
        local.ler_fontes([pasta], processos=2, cancelar=parar, progresso=lambda f, t: parar.set())


# ---------------- igual ao servidor ----------------

def test_mesmo_resultado_do_servidor(db, escritorio, tmp_path):
    """Os mesmos XML, no cofre e numa pasta, dão o mesmo resumo e as mesmas divergências."""
    from sqlalchemy import select

    from synote.models import Documento
    from synote.services import ingestao, sped

    t, e = escritorio
    xmls = {
        "ok": _nfe(1), "sem_sped": _nfe(2), "entrada_sem_sped": _nfe(10, emit=FORNECEDOR, dest=EMPRESA),
        "cancelada": _nfe(3, cstat="101"), "regular": _nfe(4), "valor": _nfe(5, valor=250.0), "imposto": _nfe(6),
        "operacao": _nfe(20), "data": _nfe(21), "numero": _nfe(22), "outubro": _nfe(23, mes=10),
        "cancelada_propria": _nfe(12, dest=FORNECEDOR, tp_nf="0", cstat="101"),
        "cancelada_fornecedor": _nfe(11, emit=FORNECEDOR, dest=EMPRESA, cstat="101"),
    }
    resumida = _chave(30, FORNECEDOR)
    resumo_xml = _res_nfe(resumida, FORNECEDOR, 80.0, dt.datetime(2026, 11, 10, 9, 0, tzinfo=_BR))
    pasta = _gravar(tmp_path / "xml", resumo=resumo_xml, **{nome: xml for nome, (_, xml) in xmls.items()})
    for nome, (_, xml) in xmls.items():
        assert ingestao.registrar_arquivo(db, t.id, f"{nome}.xml", xml).novos == 1
    assert ingestao.registrar_xml(db, t.id, resumo_xml, "distdfe", empresa=e).novos == 1
    db.commit()
    assert len(list(db.scalars(select(Documento).where(Documento.tenant_id == t.id)))) == 14

    k = {nome: chave for nome, (chave, _) in xmls.items()}
    conteudo = _sped(
        _c100(k["ok"]), _c100(k["ok"]), _c100(k["cancelada"]),
        _c100(k["regular"], sit="02", valor="", icms="", data=""),
        _c100(k["valor"], valor="260,00", icms="45,00"), _c100(k["imposto"], icms="10,00"),
        _c100(k["operacao"], oper="0"), _c100(k["data"], data="12112026"), _c100(k["numero"], numero=999),
        _c100(k["outubro"], data="10102026"),
        _c100(resumida, oper="0", emit="1", valor="999,00", icms="1,00"),
        _c100(_chave(99, FORNECEDOR), oper="0", emit="1", valor="80,00", icms="0,00"),
        _c100(_chave(98), sit="05", valor="", icms="", data=""))
    servidor = sped.comparar(db, e, "sped.txt", conteudo)
    db.commit()
    programa = _comparar(tmp_path, conteudo, pasta)

    def sem_texto(itens: list[dict]) -> list[dict]:
        return sorted(({c: v for c, v in i.items() if c != "detalhe"} for i in itens),
                      key=lambda i: (i["categoria"], i["chave"], i["valor_xml"] or 0))

    itens_servidor = sped.carregar_divergencias(servidor)
    assert sem_texto(programa.itens) == sem_texto(itens_servidor) and len(itens_servidor) == 14
    assert {i["categoria"] for i in itens_servidor} == set(sped.CATEGORIAS)  # o cenário cobre todas as categorias
    assert programa.resumo == servidor.resumo
    # os textos só mudam onde o servidor fala em cofre
    textos_servidor = {(i["categoria"], i["chave"]): i["detalhe"] for i in itens_servidor}
    for item in programa.itens:
        original = textos_servidor[item["categoria"], item["chave"]]
        assert item["detalhe"] == original or "cofre" in original


# ---------------- programa de mesa ----------------

def test_linha_de_comando(tmp_path):
    from openpyxl import load_workbook

    ok, valor, sem_sped = _nfe(1), _nfe(2, valor=250.0), _nfe(3)
    pasta = _gravar(tmp_path / "xml", ok=ok[1], evento=_evento(sem_sped[0]))
    (tmp_path / "mais.zip").write_bytes(_zip({"v.xml": valor[1], "dentro.zip": _zip({"s.xml": sem_sped[1]})}))
    arquivo = tmp_path / "efd.txt"
    arquivo.write_bytes(_sped(_c100(ok[0]), _c100(valor[0], valor="260,00", icms="45,00")))
    programa = [sys.executable, str(_RAIZ / "desktop" / "compara_sped" / "compara_sped.py")]

    r = subprocess.run([*programa, "--sped", str(arquivo), "--xml", str(pasta), str(tmp_path / "mais.zip"),
                        "--saida", str(tmp_path / "relatorio.xlsx"), "--json", str(tmp_path / "relatorio.json")],
                       capture_output=True, timeout=120)
    saida = r.stdout.decode("utf-8", "replace") + r.stdout.decode("latin-1")
    assert r.returncode == 0, r.stderr.decode("latin-1")
    assert "Synote Compara SPED" in saida and "Valor divergente: 1" in saida and "Cancelada n" in saida

    dados = json.loads((tmp_path / "relatorio.json").read_text(encoding="utf-8"))
    assert dados["cnpj"] == EMPRESA[0] and dados["tipo_sped"] == "efd_icms" and dados["periodo_ini"] == "2026-11-01"
    assert _por_categoria(dados["divergencias"]) == {"valor_divergente": {valor[0]},
                                                     "cancelada_nao_escriturada": {sem_sped[0]}}
    assert dados["resumo"]["total_divergencias"] == 1 and dados["resumo"]["total_informativas"] == 1
    assert (dados["leitura"]["arquivos"], dados["leitura"]["notas"], dados["leitura"]["eventos"]) == (4, 3, 1)
    wb = load_workbook(tmp_path / "relatorio.xlsx")
    assert wb.sheetnames == ["Resumo", "Faltam no SPED", "Faltam nos XML", "Divergências"]
    assert wb["Divergências"].max_row == 3

    r = subprocess.run([*programa, "--sped", str(pasta / "ok.xml"), "--xml", str(pasta)], capture_output=True,
                       timeout=120)
    assert r.returncode == 1 and b"SPED inv" in r.stderr
    r = subprocess.run([*programa, "--xml", str(pasta)], capture_output=True, timeout=120)
    assert r.returncode == 2
