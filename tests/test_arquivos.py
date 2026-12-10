"""Área Arquivos (downloads e importações), downloads em segundo plano, conferência de notas
e a varredura do que o cofre já fazia (listar, filtrar, baixar, enviar)."""

import base64
import datetime as dt
import io
import zipfile

from openpyxl import load_workbook
from sqlalchemy import select

from synote.config import get_settings
from synote.db import agora
from synote.fiscal import chave as ch
from synote.fiscal import distribuicao, simulador
from synote.fiscal.simulador import _nfe_xml
from synote.models import ApiKey, Auditoria, Documento, Empresa, Evento, Exportacao, Importacao
from synote.security.crypto import hash_token
from synote.services import exportacoes, ingestao
from synote.web.deps import restringir_usuario_empresas
from tests.test_web import _entrar, _escritorio, _nota, _token, _usuario, web  # noqa: F401

FORNECEDOR = "45997418000153"
AVISO_PREPARO = "O arquivo está sendo preparado. Ele aparece aqui quando ficar pronto."


def _trocar(web, email):
    """Sai da conta atual e entra com outra; devolve o token CSRF da nova sessão."""
    web.post("/sair", data={"_csrf": _token(web)})
    assert _entrar(web, email).status_code == 303
    return _token(web)


def _pedidos(db):
    db.expire_all()
    return list(db.scalars(select(Exportacao).order_by(Exportacao.id)))


def _pedir(web, tok, acao="zip", **dados):
    dados.setdefault("todos", "1")
    dados.setdefault("consulta", "de=2020-01-01")
    return web.post("/notas/acao", data={"_csrf": tok, "acao": acao, **dados})


def _zip(conteudo: bytes) -> zipfile.ZipFile:
    z = zipfile.ZipFile(io.BytesIO(conteudo))
    assert z.testzip() is None
    return z


def _linhas(conteudo: bytes, aba: str) -> list[tuple]:
    return list(load_workbook(io.BytesIO(conteudo), read_only=True)[aba].iter_rows(values_only=True))


def _evento_cancelamento(chave, cnpj=FORNECEDOR):
    return (
        '<procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.00"><evento versao="1.00">'
        f'<infEvento Id="ID110111{chave}01"><cOrgao>28</cOrgao><tpAmb>2</tpAmb><CNPJ>{cnpj}</CNPJ>'
        f"<chNFe>{chave}</chNFe><dhEvento>2026-12-01T10:00:00-03:00</dhEvento><tpEvento>110111</tpEvento>"
        '<nSeqEvento>1</nSeqEvento><detEvento versao="1.00"><descEvento>Cancelamento</descEvento>'
        "<nProt>128260000000001</nProt><xJust>ERRO NA EMISSAO DA NOTA</xJust></detEvento></infEvento></evento>"
        '<retEvento versao="1.00"><infEvento><tpAmb>2</tpAmb><cStat>135</cStat>'
        f"<chNFe>{chave}</chNFe><tpEvento>110111</tpEvento><nProt>128260000000002</nProt></infEvento></retEvento>"
        "</procEventoNFe>"
    ).encode()


# ---------------- varredura: consulta de notas, cofre, downloads e envios ----------------

def test_varredura_do_cofre_de_ponta_a_ponta(web, db, monkeypatch):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    hoje = dt.datetime.now(dt.timezone.utc)

    # envio de um XML avulso (entrada)
    k1 = ch.montar("SE", "2612", FORNECEDOR, "55", 1, 901, "1", 11112222)
    xml1 = _nfe_xml(k1, (FORNECEDOR, "FORNECEDOR SA", "SE"), e.documento, e.razao_social, "SE", 100.10, hoje)
    r = web.post("/notas/enviar", data={"_csrf": tok}, files=[("arquivos", ("avulsa.xml", xml1, "text/xml"))])
    assert r.status_code == 200 and "1 nota nova" in r.text
    # envio de um ZIP: uma saída da empresa e o cancelamento da entrada
    k2 = ch.montar("SE", "2612", e.documento, "55", 2, 77, "1", 33334444)
    xml2 = _nfe_xml(k2, (e.documento, e.razao_social, "SE"), "06990590000123", "CLIENTE FINAL SA", "SP", 250.0, hoje)
    pacote = io.BytesIO()
    with zipfile.ZipFile(pacote, "w") as z:
        z.writestr("saidas/saida.xml", xml2)
        z.writestr("eventos/cancelamento.xml", _evento_cancelamento(k1))
    r = web.post("/notas/enviar", data={"_csrf": tok},
                 files=[("arquivos", ("lote.zip", pacote.getvalue(), "application/zip"))])
    assert r.status_code == 200 and "1 nota nova" in r.text and "1 evento" in r.text
    # reenviar o mesmo arquivo não duplica
    r = web.post("/notas/enviar", data={"_csrf": tok}, files=[("arquivos", ("avulsa.xml", xml1, "text/xml"))])
    assert "0 notas novas" in r.text and "já estava no cofre" in r.text
    d1 = db.scalar(select(Documento).where(Documento.chave == k1))
    d2 = db.scalar(select(Documento).where(Documento.chave == k2))
    assert d1.operacao == "entrada" and d1.situacao == "cancelada" and d1.completo
    assert d2.operacao == "saida" and d2.situacao == "autorizada" and d2.completo
    assert db.scalar(select(Documento.id).where(Documento.id.not_in([d1.id, d2.id]))) is None

    # listar e filtrar
    def lista(consulta):
        r = web.get("/notas" + consulta)
        assert r.status_code == 200, consulta
        return r.text

    um, dois = f'href="/notas/{d1.id}"', f'href="/notas/{d2.id}"'
    for consulta, tem1, tem2 in (
            ("", True, True), ("?de=2020-01-01", True, True), ("?de=2030-01-01", False, False),
            ("?ate=2020-01-01", False, False), ("?de=2020-01-01&operacao=entrada", True, False),
            ("?de=2020-01-01&operacao=saida", False, True), ("?de=2020-01-01&situacao=cancelada", True, False),
            ("?de=2020-01-01&situacao=autorizada", False, True), ("?de=2020-01-01&xml=completo", True, True),
            ("?de=2020-01-01&xml=resumo", False, False), ("?de=2020-01-01&tipo=nfe", True, True),
            ("?de=2020-01-01&tipo=cte", False, False), (f"?de=2020-01-01&empresa={e.id}", True, True),
            ("?de=2020-01-01&empresa=999999", False, False), ("?busca=901", True, False),
            (f"?busca={k2}", False, True), ("?busca=cliente+final", False, True),
            (f"?busca={FORNECEDOR}", True, False), ("?busca=45.997.418%2F0001-53", True, False),
            ("?de=2020-01-01&manifestacao=pendente", True, False), ("?de=data-ruim&tipo=xyz", True, True)):
        texto = lista(consulta)
        assert (um in texto) is tem1 and (dois in texto) is tem2, consulta
    texto = lista("?de=2020-01-01")
    assert "2</b> notas" in texto and "350,10" in texto and "Cancelada" in texto and "FORNECEDOR SA" in texto
    assert "Nenhuma nota com esses filtros" in lista("?de=2020-01-01&tipo=cte")
    assert web.get("/notas?de=2020-01-01&pagina=99").status_code == 200

    # nota: detalhe, XML, PDF e XML do evento
    detalhe = web.get(f"/notas/{d1.id}")
    assert detalhe.status_code == 200 and "Baixar XML" in detalhe.text and "Cancelamento" in detalhe.text
    r = web.get(f"/notas/{d1.id}/xml")
    assert r.content == xml1 and f'filename="{k1}.xml"' in r.headers["content-disposition"]
    assert web.get(f"/notas/{d2.id}/xml").content == xml2
    for d in (d1, d2):
        pdf = web.get(f"/notas/{d.id}/pdf")
        assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
        assert pdf.headers["content-type"] == "application/pdf"
    ev = db.scalar(select(Evento).where(Evento.chave == k1))
    assert web.get(f"/eventos/{ev.id}/xml").content == _evento_cancelamento(k1)
    assert web.get("/notas/999999").status_code == 404 and web.get("/notas/999999/xml").status_code == 404
    assert web.get("/eventos/999999/xml").status_code == 404

    # ZIP de XML: com eventos, sem eventos e nomeado pelo número
    ids = [str(d1.id), str(d2.id)]
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": ids})
    assert r.status_code == 200 and 'filename="synote-xml-2.zip"' in r.headers["content-disposition"]
    z = _zip(r.content)
    nomes = z.namelist()
    assert len(nomes) == 3
    entrada = next(n for n in nomes if n.endswith(f"/NFe/Entradas/{k1}.xml"))
    saida = next(n for n in nomes if n.endswith(f"/NFe/Saidas/{k2}.xml"))
    assert entrada.startswith(e.documento + "/") and z.read(entrada) == xml1 and z.read(saida) == xml2
    assert z.read(next(n for n in nomes if n.endswith(f"/{k1}-evento-110111-1.xml"))) == _evento_cancelamento(k1)
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": ids, "eventos": "0"})
    assert sorted(n.rsplit("/", 1)[1] for n in _zip(r.content).namelist()) == sorted([f"{k1}.xml", f"{k2}.xml"])
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip_numero", "ids": ids, "eventos": "0"})
    assert sorted(n.rsplit("/", 1)[1] for n in _zip(r.content).namelist()) == sorted(
        [f"NFe_1_901_{k1[-8:]}.xml", f"NFe_2_77_{k2[-8:]}.xml"])
    # "todas as do filtro" respeita o filtro
    r = _pedir(web, tok, "zip", consulta="de=2020-01-01&operacao=saida", eventos="0")
    assert [n.rsplit("/", 1)[1] for n in _zip(r.content).namelist()] == [f"{k2}.xml"]

    # ZIP de PDF
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "pdf", "ids": ids})
    assert r.status_code == 200 and 'filename="synote-pdf-2.zip"' in r.headers["content-disposition"]
    z = _zip(r.content)
    assert sorted(z.namelist()) == sorted([f"NFe_1_901_{k1[-8:]}.pdf", f"NFe_2_77_{k2[-8:]}.pdf"])
    assert all(z.read(n)[:4] == b"%PDF" for n in z.namelist())

    # Excel de notas e de itens
    r = _pedir(web, tok, "excel")
    assert r.status_code == 200 and 'filename="synote-notas.xlsx"' in r.headers["content-disposition"]
    linhas = _linhas(r.content, "Notas")
    assert len(linhas) == 3 and linhas[0][0] == "Empresa" and linhas[0][23] == "Chave de acesso"
    por_chave = {linha[23]: linha for linha in linhas[1:]}
    assert por_chave[k1][3] == "Entrada" and por_chave[k1][7] == "Cancelada" and por_chave[k1][14] == 100.10
    assert por_chave[k2][3] == "Saída" and por_chave[k2][11] == "CLIENTE FINAL SA" and por_chave[k2][4] == 77
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "itens", "ids": ids})
    assert r.status_code == 200 and 'filename="synote-itens.xlsx"' in r.headers["content-disposition"]
    itens = _linhas(r.content, "Itens")
    assert len(itens) == 3 and {i[10] for i in itens[1:]} == {"PRODUTO DE DEMONSTRACAO"}
    assert {i[21] for i in itens[1:]} == {k1, k2}

    # ações em lote com entradas inválidas
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip"}).status_code == 303
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": ["abc"]}).status_code == 303
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": ["999999"]}).status_code == 303
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "inventada", "ids": ids}).status_code == 400
    assert web.post("/notas/acao", data={"acao": "zip", "ids": ids}).status_code == 403  # sem CSRF

    # baixar pela chave (SEFAZ simulada): chave inválida, recusa da SEFAZ e sucesso
    r = web.post("/notas/chave", data={"_csrf": tok, "empresa_id": str(e.id), "chave": "123"})
    assert r.status_code == 303 and r.headers["location"] == "/notas/enviar"
    assert "Chave de acesso inválida" in web.get("/notas/enviar").text
    k3 = ch.montar("SP", "2612", FORNECEDOR, "55", 1, 902, "1", 55556666)
    r = web.post("/notas/chave", data={"_csrf": tok, "empresa_id": str(e.id), "chave": k3})
    assert r.status_code == 303 and r.headers["location"] == "/notas/enviar"
    assert "não entrega a nota ao próprio emitente" in web.get("/notas/enviar").text
    assert web.post("/notas/chave", data={"_csrf": tok, "empresa_id": "999999", "chave": k3}).status_code == 404
    xml3 = _nfe_xml(k3, (FORNECEDOR, "FORNECEDOR SA", "SP"), e.documento, e.razao_social, "SE", 55.0, hoje)
    monkeypatch.setattr(simulador.GatewaySimulado, "dist_chave", lambda self, documento, uf, chave: (
        distribuicao.RetornoDistribuicao("138", "Documento localizado", "1", "1",
                                         [distribuicao.DocDistribuido("1", "procNFe_v4.00.xsd", xml3)])))
    chave_formatada = " ".join(k3[i:i + 4] for i in range(0, 44, 4))  # como vem impressa no DANFE
    r = web.post("/notas/chave", data={"_csrf": tok, "empresa_id": str(e.id), "chave": chave_formatada})
    assert r.status_code == 303 and r.headers["location"] == f"/notas?busca={k3}"
    d3 = db.scalar(select(Documento).where(Documento.chave == k3))
    assert d3 is not None and d3.completo and d3.origem == "chave"
    assert "XML baixado." in web.get(f"/notas?busca={k3}").text
    assert web.get(f"/notas/{d3.id}/xml").content == xml3


# ---------------- central de downloads ----------------

def test_download_imediato_fica_no_historico(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    n1, _ = _nota(db, t, e, 701)
    n2, _ = _nota(db, t, e, 702)
    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    vazia = web.get("/downloads")
    assert vazia.status_code == 200 and "Nenhum download ainda" in vazia.text and "refresh" not in vazia.headers
    assert 'href="/importacoes"' in vazia.text and 'href="/links"' in vazia.text

    ids = [str(n1.id), str(n2.id)]
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip_numero", "ids": ids,
                                         "eventos": "0"}).status_code == 200
    assert _pedir(web, tok, "excel", consulta=f"de=2020-01-01&operacao=entrada&empresa={e.id}").status_code == 200
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "pdf", "ids": ids[:1]}).status_code == 200
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "itens", "ids": ids}).status_code == 200
    # o que não gerou arquivo não entra no histórico
    assert _pedir(web, tok, "zip", consulta="de=2030-01-01").status_code == 303
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip"}).status_code == 303

    pedidos = _pedidos(db)
    assert [(p.tipo, p.status, p.total) for p in pedidos] == [
        ("zip_xml", "baixado", 2), ("excel", "baixado", 2), ("zip_pdf", "baixado", 1), ("excel_itens", "baixado", 2)]
    assert all(p.arquivo is None and p.tamanho > 0 and p.expira_em is None and p.tenant_id == t.id for p in pedidos)
    assert pedidos[0].filtros == {"escopo": None, "ids": [n1.id, n2.id], "eventos": False, "por_numero": True}
    assert pedidos[1].filtros == {"escopo": None, "consulta": {"operacao": "entrada", "empresa": str(e.id),
                                                               "de": "2020-01-01"}}
    pagina = web.get("/downloads").text
    for trecho in ("XML em ZIP, nomeado pelo número, sem eventos", "Notas marcadas na lista · 2 notas",
                   "Relatório em Excel", "EMPRESA UM LTDA · desde 01/01/2020 · Entradas · 2 notas", "PDF em ZIP",
                   "1 nota", "Relatório de itens em Excel", "Baixado na hora", "Pedido por", "Você"):
        assert trecho in pagina, trecho
    assert "/arquivo" not in pagina  # download imediato não guarda arquivo
    assert web.get(f"/downloads/{pedidos[0].id}/arquivo").status_code == 404
    # excluir: exige CSRF, remove só o registro pedido
    assert web.post(f"/downloads/{pedidos[0].id}/excluir").status_code == 403
    r = web.post(f"/downloads/{pedidos[0].id}/excluir", data={"_csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == "/downloads"
    assert [p.id for p in _pedidos(db)] == [p.id for p in pedidos[1:]]
    assert web.post("/downloads/999999/excluir", data={"_csrf": tok}).status_code == 404
    assert web.get("/downloads/999999/arquivo").status_code == 404


def test_pedido_grande_vai_para_segundo_plano(web, db, monkeypatch):
    t, dono, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    notas = [_nota(db, t, e, 710 + i) for i in range(3)]
    db.add(Evento(tenant_id=t.id, empresa_id=e.id, chave=notas[0][0].chave, tp_evento="110110", n_seq=1,
                  conteudo=ingestao.compactar(b"<evento/>")))
    db.commit()
    monkeypatch.setitem(exportacoes.LIMIAR, "zip_xml", 2)
    _entrar(web, "dono@um.com.br")
    tok = _token(web)

    # no limiar ainda sai na hora; acima dele vira pedido
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": [str(n.id) for n, _ in notas[:2]]})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    r = _pedir(web, tok, "zip", consulta="de=2020-01-01&operacao=entrada")
    assert r.status_code == 303 and r.headers["location"] == "/downloads"
    pagina = web.get("/downloads")
    assert AVISO_PREPARO in pagina.text and "Na fila" in pagina.text and pagina.headers["refresh"] == "10"
    assert "Todas as empresas · desde 01/01/2020 · Entradas · 3 notas" in pagina.text
    baixado, exp = _pedidos(db)
    assert (exp.status, exp.tipo, exp.total, exp.arquivo, exp.usuario_id) == ("pendente", "zip_xml", 3, None, dono.id)
    assert exp.filtros == {"escopo": None, "consulta": {"operacao": "entrada", "de": "2020-01-01"},
                           "eventos": True, "por_numero": False}
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 404  # ainda não está pronto
    # clique repetido não cria outro pedido igual; e há um teto de pedidos em preparo por usuário
    assert _pedir(web, tok, "zip", consulta="de=2020-01-01&operacao=entrada").headers["location"] == "/downloads"
    assert "já está sendo preparado" in web.get("/downloads").text and len(_pedidos(db)) == 2
    monkeypatch.setattr(exportacoes, "MAX_NA_FILA", 1)
    assert _pedir(web, tok, "zip_numero", consulta="de=2020-01-01&operacao=entrada").status_code == 303
    assert "Aguarde um deles ficar pronto" in web.get("/downloads").text and len(_pedidos(db)) == 2
    assert f"/downloads/{exp.id}/arquivo" not in pagina.text
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "notas.download_pedido")).detalhes == {
        "tipo": "zip_xml", "quantidade": 3}

    assert exportacoes.processar_pendentes() == 1
    exp = _pedidos(db)[1]
    assert exp.status == "pronto" and exp.total == 3 and exp.erro is None
    validade = exp.expira_em - agora()
    assert dt.timedelta(days=6, hours=23) < validade <= dt.timedelta(days=7)
    caminho = exportacoes.caminho_do_arquivo(exp)
    pasta = get_settings().arquivos_dir / "exportacoes" / str(t.id)
    assert caminho.is_file() and caminho.parent == pasta.resolve() and caminho.stat().st_size == exp.tamanho
    assert caminho.name.startswith(f"{exp.id}-") and caminho.suffix == ".zip"
    assert exp.arquivo == f"exportacoes/{t.id}/{caminho.name}"
    assert not list(pasta.glob("*.parcial"))
    assert exportacoes.processar_pendentes() == 0  # nada mais na fila

    pagina = web.get("/downloads")
    assert "Pronto" in pagina.text and "disponível até" in pagina.text and "refresh" not in pagina.headers
    assert f'href="/downloads/{exp.id}/arquivo"' in pagina.text
    r = web.get(f"/downloads/{exp.id}/arquivo")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert 'filename="synote-xml-3.zip"' in r.headers["content-disposition"]
    z = _zip(r.content)
    xmls = [n for n in z.namelist() if "-evento-" not in n]
    assert sorted(z.read(n) for n in xmls) == sorted(xml for _, xml in notas)
    assert {n.rsplit("/", 1)[1] for n in xmls} == {f"{d.chave}.xml" for d, _ in notas}
    assert [n.rsplit("/", 1)[1] for n in z.namelist() if "-evento-" in n] == [
        f"{notas[0][0].chave}-evento-110110-1.xml"]
    assert db.scalar(select(Auditoria.alvo).where(Auditoria.acao == "downloads.baixar")) == str(exp.id)

    # excluir apaga o registro e o arquivo
    assert web.post(f"/downloads/{exp.id}/excluir", data={"_csrf": tok}).status_code == 303
    assert not caminho.exists() and [p.id for p in _pedidos(db)] == [baixado.id]


def test_demais_tipos_em_segundo_plano_e_falhas(web, db, monkeypatch):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    notas = [_nota(db, t, e, 720 + i) for i in range(3)]
    resumo = Documento(tenant_id=t.id, empresa_id=e.id, tipo="nfe", chave="2" * 44, numero=1, completo=False,
                       emitido_em=agora(), emit_nome="SO RESUMO SA")
    db.add(resumo)
    db.commit()
    for tipo in ("zip_xml", "zip_pdf", "excel", "excel_itens"):
        monkeypatch.setitem(exportacoes.LIMIAR, tipo, 0)
    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    ids = [str(n.id) for n, _ in notas]

    for acao in ("zip_numero", "pdf", "excel", "itens"):
        r = web.post("/notas/acao", data={"_csrf": tok, "acao": acao, "ids": ids + [str(resumo.id)],
                                          "eventos": "0"})
        assert r.status_code == 303 and r.headers["location"] == "/downloads", acao
    # só resumos: não há o que gerar
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": [str(resumo.id)]}).status_code == 303
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "pdf", "ids": [str(resumo.id)]}).status_code == 303
    # pedido adulterado no banco: sem escopo gravado, nada é gerado
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": ids}).status_code == 303
    pedidos = _pedidos(db)
    assert [p.status for p in pedidos] == ["pendente"] * 7
    pedidos[6].filtros = {"ids": [n.id for n, _ in notas]}
    db.commit()

    assert exportacoes.processar_pendentes() == 4
    por_numero, pdf, excel, itens, so_resumo, pdf_resumo, adulterado = _pedidos(db)
    assert [p.status for p in (por_numero, pdf, excel, itens)] == ["pronto"] * 4
    assert (por_numero.total, pdf.total, excel.total, itens.total) == (3, 3, 4, 4)
    assert "1 nota(s) sem PDF" in pdf.erro and por_numero.erro is None
    assert (so_resumo.status, so_resumo.erro) == ("erro", "Nenhuma das notas escolhidas tem XML completo.")
    assert (pdf_resumo.status, pdf_resumo.erro) == ("erro", "Não foi possível gerar PDF das notas escolhidas.")
    assert adulterado.status == "erro" and "Não foi possível gerar o arquivo" in adulterado.erro
    assert all(p.arquivo is None and p.expira_em is None for p in (so_resumo, pdf_resumo, adulterado))
    pasta = get_settings().arquivos_dir / "exportacoes" / str(t.id)
    assert not list(pasta.glob("*.parcial")) and not list(pasta.glob(f"{so_resumo.id}-*"))

    z = _zip(web.get(f"/downloads/{por_numero.id}/arquivo").content)
    assert sorted(n.rsplit("/", 1)[1] for n in z.namelist()) == sorted(
        f"NFe_1_{d.numero}_{d.chave[-8:]}.xml" for d, _ in notas)
    r = web.get(f"/downloads/{pdf.id}/arquivo")
    assert 'filename="synote-pdf-3.zip"' in r.headers["content-disposition"]
    z = _zip(r.content)
    assert len(z.namelist()) == 3 and all(z.read(n)[:4] == b"%PDF" for n in z.namelist())
    r = web.get(f"/downloads/{excel.id}/arquivo")
    assert 'filename="synote-notas.xlsx"' in r.headers["content-disposition"]
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    linhas = _linhas(r.content, "Notas")
    assert len(linhas) == 5 and {linha[23] for linha in linhas[1:]} == {d.chave for d, _ in notas} | {"2" * 44}
    r = web.get(f"/downloads/{itens.id}/arquivo")
    assert 'filename="synote-itens.xlsx"' in r.headers["content-disposition"]
    assert len(_linhas(r.content, "Itens")) == 4

    pagina = web.get("/downloads").text
    assert "Erro" in pagina and "Nenhuma das notas escolhidas tem XML completo." in pagina
    assert "1 nota(s) sem PDF" in pagina and f"/downloads/{so_resumo.id}/arquivo" not in pagina


def test_arquivo_respeita_o_escopo_do_pedido_e_o_dono(web, db, monkeypatch):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    n1, _ = _nota(db, t, e1, 731)
    n2, _ = _nota(db, t, e2, 732)
    restrito = _usuario(db, t, "restrito@um.com.br", "operador", [e1.id])
    _usuario(db, t, "colega@um.com.br", "operador", [e1.id])
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "gerente@um.com.br", "gerente")
    _usuario(db, t, "gerente.restrito@um.com.br", "gerente", [e1.id])
    _usuario(db, t, "cliente@um.com.br", "cliente", [e2.id])
    _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    monkeypatch.setitem(exportacoes.LIMIAR, "zip_xml", 0)

    _entrar(web, "restrito@um.com.br")
    tok = _token(web)
    # tenta pedir também a nota da empresa que não é dele
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": [str(n1.id), str(n2.id)]})
    assert r.status_code == 303 and r.headers["location"] == "/downloads"
    assert _pedir(web, tok, "zip").status_code == 303
    marcadas, do_filtro = _pedidos(db)
    assert marcadas.filtros["escopo"] == [e1.id] and do_filtro.filtros["escopo"] == [e1.id]
    assert (marcadas.total, do_filtro.total) == (1, 1)
    # o acesso aumenta depois do pedido: o arquivo sai com o escopo do momento do pedido
    restringir_usuario_empresas(db, restrito, [e1.id, e2.id])
    db.commit()
    assert exportacoes.processar_pendentes() == 2
    for exp in (marcadas, do_filtro):
        z = _zip(web.get(f"/downloads/{exp.id}/arquivo").content)
        assert [n.rsplit("/", 1)[1] for n in z.namelist()] == [f"{n1.chave}.xml"]
    pagina = web.get("/downloads").text
    assert "Pedido por" not in pagina and pagina.count("/arquivo") == 2
    assert 'href="/importacoes"' in pagina and 'href="/links"' not in pagina
    alvo, excluir = f"/downloads/{marcadas.id}/arquivo", f"/downloads/{marcadas.id}/excluir"

    # ninguém além do dono do pedido (ou de um gerente sem restrição) alcança o arquivo
    for email in ("colega@um.com.br", "leitor@um.com.br", "gerente.restrito@um.com.br", "cliente@um.com.br",
                  "dono@beta.com.br"):
        tok = _trocar(web, email)
        pagina = web.get("/downloads")
        assert pagina.status_code == 200 and "Nenhum download ainda" in pagina.text, email
        assert web.get(alvo).status_code == 404, email
        assert web.post(excluir, data={"_csrf": tok}).status_code == 404, email
    tok = _trocar(web, "cliente@um.com.br")
    pagina = web.get("/downloads").text
    assert 'href="/importacoes"' not in pagina and 'href="/links"' not in pagina
    # o cliente baixa as notas da própria empresa e vê o próprio histórico
    monkeypatch.setitem(exportacoes.LIMIAR, "zip_xml", 2000)
    r = _pedir(web, tok, "zip")
    assert r.status_code == 200 and [n.rsplit("/", 1)[1] for n in _zip(r.content).namelist()] == [f"{n2.chave}.xml"]
    assert "Baixado na hora" in web.get("/downloads").text
    assert len(_pedidos(db)) == 3 and exportacoes.caminho_do_arquivo(_pedidos(db)[0]).is_file()

    for email in ("gerente@um.com.br", "dono@um.com.br"):
        _trocar(web, email)
        pagina = web.get("/downloads").text
        assert "Pedido por" in pagina and "Pessoa operador" in pagina and "Pessoa cliente" in pagina, email
        assert web.get(alvo).status_code == 200, email

    # o acesso do dono do pedido encolhe: o arquivo antigo deixa de sair para ele
    restringir_usuario_empresas(db, restrito, [e2.id])
    db.commit()
    tok = _trocar(web, "restrito@um.com.br")
    assert web.get(alvo).status_code == 404
    assert web.post(excluir, data={"_csrf": tok}).status_code == 303  # mas ele ainda pode limpar o histórico
    assert [p.id for p in _pedidos(db)][0] == do_filtro.id


def test_expiracao_e_pedidos_presos(web, db, monkeypatch):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _nota(db, t, e, 741)
    monkeypatch.setitem(exportacoes.LIMIAR, "zip_xml", 0)
    _entrar(web, "dono@um.com.br")
    tok = _token(web)

    def pedir():
        assert _pedir(web, tok, "zip").status_code == 303
        return _pedidos(db)[-1]

    # arquivo vencido: não baixa mais, mesmo antes de a limpeza passar
    exp = pedir()
    assert exportacoes.processar_pendentes() == 1
    exp = db.get(Exportacao, exp.id, populate_existing=True)
    caminho = exportacoes.caminho_do_arquivo(exp)
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 200
    exp.expira_em = agora() - dt.timedelta(minutes=1)
    db.commit()
    pagina = web.get("/downloads").text
    assert "Expirado" in pagina and "/arquivo" not in pagina
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 404 and caminho.is_file()
    assert exportacoes.processar_pendentes() == 0
    exp = db.get(Exportacao, exp.id, populate_existing=True)
    assert (exp.status, exp.arquivo) == ("expirado", None) and not caminho.exists()
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 404

    # preso em "gerando" além do prazo: volta para a fila e é gerado
    preso = pedir()
    preso.status, preso.expira_em = "gerando", agora() - dt.timedelta(minutes=1)
    db.commit()
    assert "Gerando" in web.get("/downloads").text
    assert exportacoes.processar_pendentes() == 1
    preso = db.get(Exportacao, preso.id, populate_existing=True)
    assert preso.status == "pronto" and preso.filtros["tentativas"] == 1
    assert exportacoes.caminho_do_arquivo(preso).is_file()

    # em geração dentro do prazo (outro processo trabalhando): ninguém mexe
    vivo = pedir()
    vivo.status, vivo.expira_em = "gerando", agora() + dt.timedelta(minutes=20)
    db.commit()
    assert exportacoes.processar_pendentes() == 0
    vivo = db.get(Exportacao, vivo.id, populate_existing=True)
    assert vivo.status == "gerando" and web.get(f"/downloads/{vivo.id}/arquivo").status_code == 404

    # falhou vezes demais: vira erro em vez de voltar à fila para sempre
    vivo.filtros = {**vivo.filtros, "tentativas": exportacoes.MAX_TENTATIVAS}
    vivo.expira_em = agora() - dt.timedelta(minutes=1)
    db.commit()
    assert exportacoes.processar_pendentes() == 0
    vivo = db.get(Exportacao, vivo.id, populate_existing=True)
    assert vivo.status == "erro" and vivo.erro and vivo.expira_em is None

    # pedido excluído enquanto era gerado: o arquivo não fica para trás
    sumido = pedir().id
    reservado = exportacoes._reservar(db)
    assert reservado.id == sumido and db.get(Exportacao, sumido, populate_existing=True).status == "gerando"
    assert exportacoes._reservar(db) is None  # um pedido tem um só dono
    assert web.post(f"/downloads/{sumido}/excluir", data={"_csrf": tok}).status_code == 303
    assert exportacoes._gerar(db, reservado) is False
    pasta = get_settings().arquivos_dir / "exportacoes" / str(t.id)
    assert not list(pasta.glob(f"{sumido}-*"))


def test_protecao_de_caminho(web, db, monkeypatch):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    tb, _, _ = _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    _nota(db, t, e, 751)
    monkeypatch.setitem(exportacoes.LIMIAR, "zip_xml", 0)
    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    assert _pedir(web, tok, "zip").status_code == 303
    assert exportacoes.processar_pendentes() == 1
    exp = _pedidos(db)[0]
    verdadeiro = exp.arquivo
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 200

    raiz = get_settings().arquivos_dir
    segredo = get_settings().data_dir / "segredo.txt"
    segredo.write_text("nao pode sair", encoding="utf-8")
    alheio = raiz / "exportacoes" / str(tb.id) / f"{exp.id}-alheio.zip"
    alheio.parent.mkdir(parents=True, exist_ok=True)
    alheio.write_bytes(b"PK de outro escritorio")
    vizinho = raiz / "exportacoes" / str(t.id) / "999-vizinho.zip"
    vizinho.write_bytes(b"PK de outro pedido")
    sub = raiz / "exportacoes" / str(t.id) / "sub"
    sub.mkdir(exist_ok=True)
    (sub / f"{exp.id}-fundo.zip").write_bytes(b"PK")
    for ruim in ("../segredo.txt", str(segredo), f"exportacoes/{t.id}/../../../segredo.txt",
                 f"exportacoes/{t.id}/../{tb.id}/{exp.id}-alheio.zip", f"exportacoes/{tb.id}/{exp.id}-alheio.zip",
                 f"exportacoes/{t.id}/999-vizinho.zip", f"exportacoes/{t.id}/sub/{exp.id}-fundo.zip",
                 "/etc/passwd", "exportacoes", "", f"exportacoes/{t.id}/{exp.id}-x\x00.zip"):
        exp = db.get(Exportacao, exp.id, populate_existing=True)
        exp.arquivo = ruim
        db.commit()
        assert exportacoes.caminho_do_arquivo(exp) is None, ruim
        assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 404, ruim
    # com o nome verdadeiro volta a funcionar
    exp.arquivo = verdadeiro
    db.commit()
    assert web.get(f"/downloads/{exp.id}/arquivo").status_code == 200

    # excluir (e a limpeza de vencidos) com caminho adulterado não apaga nada fora da pasta do pedido
    exp.arquivo, exp.expira_em = f"exportacoes/{tb.id}/{exp.id}-alheio.zip", agora() - dt.timedelta(days=1)
    db.commit()
    assert exportacoes.processar_pendentes() == 0
    assert db.get(Exportacao, exp.id, populate_existing=True).status == "expirado" and alheio.is_file()
    exp.arquivo = "../segredo.txt"
    db.commit()
    assert web.post(f"/downloads/{exp.id}/excluir", data={"_csrf": tok}).status_code == 303
    assert segredo.read_text(encoding="utf-8") == "nao pode sair" and alheio.is_file() and vizinho.is_file()
    for sobra in (segredo, alheio, vizinho, sub / f"{exp.id}-fundo.zip"):
        sobra.unlink()
    sub.rmdir()


# ---------------- histórico de importações ----------------

def test_importacoes_pela_tela_e_pela_api(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.flush()
    db.add(ApiKey(tenant_id=t.id, nome="ERP Faturamento", prefixo="syn_erp", chave_hash=hash_token("syn_erp_1"),
                  somente_leitura=False))
    db.add(ApiKey(tenant_id=t.id, nome="Programa do balcão", prefixo="syn_bal", chave_hash=hash_token("syn_bal_1"),
                  somente_leitura=False, somente_envio=True))
    db.commit()
    _usuario(db, t, "restrito@um.com.br", "operador", [e2.id])
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "cliente@um.com.br", "cliente", [e2.id])
    _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    hoje = dt.datetime.now(dt.timezone.utc)

    def xml(numero, destino=e):
        k = ch.montar("SE", "2612", FORNECEDOR, "55", 1, numero, "1", 10000000 + numero)
        return _nfe_xml(k, (FORNECEDOR, "FORNECEDOR SA", "SE"), destino.documento, destino.razao_social, "SE",
                        10.0, hoje)

    def historico():
        db.expire_all()
        return list(db.scalars(select(Importacao).order_by(Importacao.id)))

    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    tela = web.get("/notas/enviar")
    assert 'href="/importacoes"' in tela.text and "Ver histórico de importações" in tela.text
    assert "Nenhuma importação ainda" in web.get("/importacoes").text

    # pela tela: um arquivo; depois vários, com um recusado e um de empresa não cadastrada
    web.post("/notas/enviar", data={"_csrf": tok}, files=[("arquivos", ("nota 801.xml", xml(801), "text/xml"))])
    desconhecida = Empresa(documento="06990590000123", razao_social="NAO CADASTRADA", uf="SE")
    web.post("/notas/enviar", data={"_csrf": tok}, files=[
        ("arquivos", ("a.xml", xml(801), "text/xml")), ("arquivos", ("b.xml", xml(802), "text/xml")),
        ("arquivos", ("c.xml", xml(803, desconhecida), "text/xml")), ("arquivos", ("planilha.xlsx", b"PK..", "x/y")),
        ("arquivos", ("quebrado.xml", b"<nfeProc>", "text/xml"))])
    web.post("/notas/enviar", data={"_csrf": tok})  # nada enviado: não entra no histórico
    primeira, segunda = historico()
    assert (primeira.origem, primeira.descricao, primeira.arquivos, primeira.novos, primeira.erros) == (
        "upload", "nota 801.xml", 1, 1, None)
    assert primeira.usuario_nome == "Responsável Um" and primeira.tenant_id == t.id
    assert (segunda.descricao, segunda.arquivos, segunda.novos, segunda.ignorados) == ("5 arquivos", 5, 1, 1)
    assert any(m.startswith("planilha.xlsx:") for m in segunda.erros)
    assert any(m.startswith("quebrado.xml:") for m in segunda.erros)
    assert "1 arquivo(s) de empresa não cadastrada." in segunda.erros

    # pela API: a mesma chave acumula na mesma linha dentro de uma hora
    def api(chave, *arquivos):
        r = web.post("/api/v1/xml", headers={"X-API-Key": chave}, json={"arquivos": [
            {"nome": nome, "xml_base64": base64.b64encode(conteudo).decode()} for nome, conteudo in arquivos]})
        assert r.status_code == 200
        return r.json()

    assert api("syn_erp_1", ("n811.xml", xml(811)))["novos"] == 1
    assert api("syn_erp_1", ("n812.xml", xml(812)), ("n811.xml", xml(811)), ("ruim.xml", b"nada"))["novos"] == 1
    assert api("syn_erp_1") == {"novos": 0, "atualizados": 0, "ignorados": 0, "eventos": 0, "sem_empresa": 0,
                                "erros": []}  # chamada vazia não conta
    assert api("syn_bal_1", ("n821.xml", xml(821)))["novos"] == 1
    assert api("syn_bal_1", ("n822.xml", xml(822)))["novos"] == 1
    _, _, da_api, do_programa = historico()
    assert (da_api.origem, da_api.descricao, da_api.usuario_id, da_api.usuario_nome) == (
        "api", "ERP Faturamento", None, "Chave syn_erp")
    assert (da_api.arquivos, da_api.novos, da_api.ignorados) == (4, 2, 1)
    assert len(da_api.erros) == 1 and da_api.erros[0].startswith("ruim.xml:")
    assert (do_programa.origem, do_programa.descricao, do_programa.arquivos, do_programa.novos) == (
        "agente", "Programa do balcão", 2, 2)
    # passada uma hora, abre linha nova
    da_api.criado_em = agora() - dt.timedelta(minutes=61)
    db.commit()
    assert api("syn_erp_1", ("n813.xml", xml(813)))["novos"] == 1
    linhas = historico()
    assert len(linhas) == 5 and (linhas[4].origem, linhas[4].arquivos, linhas[4].novos) == ("api", 1, 1)
    assert linhas[2].arquivos == 4

    pagina = web.get("/importacoes")
    assert pagina.status_code == 200
    for trecho in ("Tela", "API", "Programa de envio", "nota 801.xml", "5 arquivos", "ERP Faturamento",
                   "Programa do balcão", "Chave syn_erp", "Responsável Um", "<details", "ruim.xml:",
                   "3 mensagens", "1 mensagem"):
        assert trecho in pagina.text, trecho
    assert "style=" not in pagina.text and "onclick" not in pagina.text
    assert web.get("/importacoes?pagina=50").status_code == 200

    # quem tem acesso restrito vê só as próprias; o cliente não entra; outro escritório não vê nada
    tok = _trocar(web, "restrito@um.com.br")
    assert "Nenhuma importação ainda" in web.get("/importacoes").text
    web.post("/notas/enviar", data={"_csrf": tok}, files=[("arquivos", ("minha.xml", xml(831, e2), "text/xml")),
                                                          ("arquivos", ("alheia.xml", xml(832), "text/xml"))])
    pagina = web.get("/importacoes").text
    assert "2 arquivos" in pagina and "ERP Faturamento" not in pagina and "nota 801.xml" not in pagina
    assert historico()[-1].novos == 1  # a nota da empresa fora do escopo dele não entrou
    _trocar(web, "leitor@um.com.br")
    assert "ERP Faturamento" in web.get("/importacoes").text
    _trocar(web, "cliente@um.com.br")
    assert web.get("/importacoes").status_code == 403
    _trocar(web, "dono@beta.com.br")
    pagina = web.get("/importacoes").text
    assert "Nenhuma importação ainda" in pagina and "ERP Faturamento" not in pagina


# ---------------- conferência de notas ----------------

def test_conferir_desconferir_e_filtro(web, db):
    t, dono, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    n1, _ = _nota(db, t, e1, 841)
    n2, _ = _nota(db, t, e1, 842)
    n3, _ = _nota(db, t, e2, 843)
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "06990590000123")
    nb, _ = _nota(db, tb, eb, 844)
    operador = _usuario(db, t, "operador@um.com.br", "operador", [e1.id])
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "cliente@um.com.br", "cliente", [e1.id])

    def conferidas():
        db.expire_all()
        return {d.id: d.conferido_por for d in db.scalars(select(Documento).where(Documento.conferido_em.is_not(None)))}

    # leitor não confere
    _entrar(web, "leitor@um.com.br")
    tok = _token(web)
    for acao in ("conferir", "desconferir"):
        assert web.post("/notas/acao", data={"_csrf": tok, "acao": acao, "ids": [str(n1.id)]}).status_code == 403
    lista = web.get("/notas?de=2020-01-01").text
    assert 'name="conferida"' in lista and 'value="conferir"' not in lista and 'value="desconferir"' not in lista
    assert conferidas() == {}

    # operador restrito: confere as da empresa dele; as de outra empresa e de outro escritório ficam como estão
    tok = _trocar(web, "operador@um.com.br")
    lista = web.get("/notas?de=2020-01-01").text
    assert "Marcar como conferida" in lista and "Desmarcar conferência" in lista and "Conferida</span>" not in lista
    atualizado_antes = db.get(Documento, n1.id).atualizado_em
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "conferir", "consulta": "de=2020-01-01",
                                      "ids": [str(n1.id), str(n3.id), str(nb.id)]})
    assert r.status_code == 303 and r.headers["location"] == "/notas?de=2020-01-01"
    assert "Nota marcada como conferida." in web.get("/notas?de=2020-01-01").text
    assert conferidas() == {n1.id: operador.id}
    assert db.get(Documento, n1.id).atualizado_em == atualizado_antes
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "notas.conferir")).detalhes == {"quantidade": 1}
    # repetir não troca quem conferiu nem a data
    quando = db.get(Documento, n1.id).conferido_em
    web.post("/notas/acao", data={"_csrf": tok, "acao": "conferir", "ids": [str(n1.id)]})
    assert "já estavam conferidas" in web.get("/notas?de=2020-01-01").text
    db.expire_all()
    assert db.get(Documento, n1.id).conferido_em == quando

    # filtro e selos
    um, dois = f'href="/notas/{n1.id}"', f'href="/notas/{n2.id}"'
    sim = web.get("/notas?de=2020-01-01&conferida=sim").text
    assert um in sim and dois not in sim and "Conferida</span>" in sim and "1</b> nota" in sim
    assert '<option value="sim" selected>' in sim
    nao = web.get("/notas?de=2020-01-01&conferida=nao").text
    assert um not in nao and dois in nao and "Conferida</span>" not in nao
    assert um in web.get("/notas?de=2020-01-01&conferida=talvez").text  # valor inválido é ignorado
    # o filtro acompanha a paginação e as ações em lote ("todas as do filtro")
    assert 'name="consulta" value="conferida=nao&amp;de=2020-01-01"' in nao
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "conferir", "todos": "1",
                                      "consulta": "conferida=nao&de=2020-01-01"})
    assert r.headers["location"] == "/notas?conferida=nao&de=2020-01-01"
    assert conferidas() == {n1.id: operador.id, n2.id: operador.id}  # n3 (outra empresa) segue sem conferir

    # detalhe: quem conferiu, quando, e o botão de desmarcar
    detalhe = web.get(f"/notas/{n1.id}").text
    assert "Conferida</span>" in detalhe and "por Pessoa operador" in detalhe and 'value="desconferir"' in detalhe
    assert 'value="conferir"' not in detalhe
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "desconferir", "ids": [str(n1.id)],
                                      "voltar": f"/notas/{n1.id}"})
    assert r.status_code == 303 and r.headers["location"] == f"/notas/{n1.id}"
    detalhe = web.get(f"/notas/{n1.id}").text
    assert "Conferência desmarcada." in detalhe and "Conferida</span>" not in detalhe
    assert 'value="conferir"' in detalhe and 'value="desconferir"' not in detalhe
    assert conferidas() == {n2.id: operador.id}
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "notas.desconferir")).detalhes == {"quantidade": 1}
    web.post("/notas/acao", data={"_csrf": tok, "acao": "desconferir", "ids": [str(n1.id)]})
    assert "Nenhuma das notas escolhidas estava conferida." in web.get("/notas?de=2020-01-01").text

    # outro escritório não desmarca nem enxerga
    tok = _trocar(web, "dono@beta.com.br")
    web.post("/notas/acao", data={"_csrf": tok, "acao": "desconferir", "ids": [str(n2.id)]})
    web.post("/notas/acao", data={"_csrf": tok, "acao": "conferir", "ids": [str(n3.id)]})
    assert conferidas() == {n2.id: operador.id}
    assert web.get(f"/notas/{n2.id}").status_code == 404
    # o cliente vê as notas, mas não o andamento interno da conferência
    _trocar(web, "cliente@um.com.br")
    lista = web.get("/notas?de=2020-01-01").text
    assert dois in lista and "Conferida</span>" not in lista and 'name="conferida"' not in lista
    assert "Conferida" not in web.get(f"/notas/{n2.id}").text
    # o dono vê a conferência feita pela equipe e o download filtrado por ela
    tok = _trocar(web, "dono@um.com.br")
    r = _pedir(web, tok, "zip", consulta="de=2020-01-01&conferida=sim")
    assert [n.rsplit("/", 1)[1] for n in _zip(r.content).namelist()] == [f"{n2.chave}.xml"]
    assert "Conferidas" in web.get("/downloads").text
    assert dono.id != operador.id
