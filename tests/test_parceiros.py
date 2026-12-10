"""Fornecedores e clientes, consulta de CNPJ e links de compartilhamento."""

import datetime as dt
import io
import re
import zipfile

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal.simulador import _nfe_xml
from synote.models import Auditoria, CadastroCNPJ, Compartilhamento, Documento, Empresa, Tenant
from synote.security.crypto import hash_token
from synote.services import cnpj as svc_cnpj
from synote.web.deps import LimiteTaxa
from tests.test_web import _csrf, _entrar, _escritorio, _token, _usuario, web  # noqa: F401

CNPJ_A, CNPJ_B, CNPJ_C = "22333444000181", "33444555000181", "44555666000181"
CPF = "52998224725"
BB = "00000000000191"

# Respostas no formato real das duas fontes (campos conferidos na documentação e nas próprias APIs)
BRASILAPI = {
    "uf": "DF", "cep": "70040912", "cnpj": BB, "porte": "DEMAIS", "bairro": "ASA NORTE", "numero": "SN",
    "municipio": "BRASILIA", "logradouro": "SAUN QUADRA 5 BLOCO B", "cnae_fiscal": 6422100, "codigo_porte": 5,
    "razao_social": "BANCO DO BRASIL SA", "nome_fantasia": "DIRECAO GERAL", "opcao_pelo_mei": False,
    "natureza_juridica": "Sociedade de Economia Mista", "opcao_pelo_simples": None, "situacao_cadastral": 2,
    "cnae_fiscal_descricao": "Bancos múltiplos, com carteira comercial", "data_inicio_atividade": "1966-08-01",
    "descricao_situacao_cadastral": "ATIVA", "descricao_tipo_de_logradouro": "QUADRA",
    "data_situacao_cadastral": "2005-11-03", "descricao_identificador_matriz_filial": "MATRIZ",
    "qsa": [{"nome_socio": "FULANO DE TAL", "cnpj_cpf_do_socio": "***550179**"}],
}
CNPJWS = {
    "cnpj_raiz": CNPJ_A[:8], "razao_social": "FORNECEDOR ALFA LTDA", "capital_social": "1000.00",
    "porte": {"id": "01", "descricao": "Micro Empresa"},
    "natureza_juridica": {"id": "2062", "descricao": "Sociedade Empresária Limitada"},
    "socios": [{"nome": "FULANO DE TAL", "cpf_cnpj_socio": "***550179**"}],
    "simples": {"mei": "Não", "simples": "Sim", "data_opcao_simples": "2020-01-01"},
    "estabelecimento": {
        "cnpj": CNPJ_A, "tipo": "Matriz", "nome_fantasia": "ALFA", "situacao_cadastral": "Baixada",
        "data_situacao_cadastral": "2024-03-15", "data_inicio_atividade": "2019-05-20",
        "tipo_logradouro": "RUA", "logradouro": "DAS FLORES", "numero": "10", "bairro": "CENTRO", "cep": "49500000",
        "atividade_principal": {"id": "4712100", "subclasse": "4712-1/00",
                                "descricao": "Comércio varejista de mercadorias em geral"},
        "estado": {"id": 26, "nome": "Sergipe", "sigla": "SE", "ibge_id": 28},
        "cidade": {"id": 3200, "nome": "Itabaiana", "ibge_id": 2802908},
        "motivo_situacao_cadastral": {"id": 1, "descricao": "Extinção por encerramento"},
    },
}


@pytest.fixture(autouse=True)
def _limites_zerados():
    from synote.web.rotas import compartilhar, parceiros

    parceiros.limite_consulta._dados.clear()
    compartilhar.limite_link._dados.clear()


_seq = iter(range(1, 10**6))


def _doc(db, t, e, operacao, outro, nome, valor, *, dias=0, situacao="autorizada", uf="SE"):
    """Documento gravado direto no banco (rápido para testar a agregação)."""
    n = next(_seq)
    lado = {"emit_doc": outro, "emit_nome": nome, "emit_uf": uf, "dest_doc": e.documento,
            "dest_nome": e.razao_social, "dest_uf": e.uf}
    if operacao == "saida":
        lado = {"emit_doc": e.documento, "emit_nome": e.razao_social, "emit_uf": e.uf, "dest_doc": outro,
                "dest_nome": nome, "dest_uf": uf}
    d = Documento(tenant_id=t.id, empresa_id=e.id, tipo="nfe", chave=f"{n:044d}", numero=n, operacao=operacao,
                  papel="emitente" if operacao == "saida" else "destinatario", valor=valor, situacao=situacao,
                  emitido_em=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=dias), **lado)
    db.add(d)
    db.commit()
    return d


def _nota_xml(db, t, e, numero, *, saida=False, outro=CNPJ_A, nome="FORNECEDOR ALFA LTDA", valor=100.0, dias=0):
    """Nota completa (com XML no cofre), de entrada ou de saída."""
    from synote.services import ingestao

    quando = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=dias)
    aamm = quando.astimezone(dt.timezone(dt.timedelta(hours=-3))).strftime("%y%m")
    if saida:
        k = ch.montar("SE", aamm, e.documento, "55", 1, numero, "1", 30000000 + numero)
        xml = _nfe_xml(k, (e.documento, e.razao_social, "SE"), outro, nome, "SE", valor, quando)
    else:
        k = ch.montar("SE", aamm, outro, "55", 1, numero, "1", 30000000 + numero)
        xml = _nfe_xml(k, (outro, nome, "SE"), e.documento, e.razao_social, "SE", valor, quando)
    assert ingestao.registrar_arquivo(db, t.id, "nota.xml", xml).novos == 1
    db.commit()
    return k, xml


def _anonimo():
    from fastapi.testclient import TestClient

    from synote.web.app import app

    return TestClient(app, follow_redirects=False)


# ---------------- consulta de CNPJ ----------------

def test_consulta_cnpj_mapeia_as_duas_fontes(db):
    c = svc_cnpj.consultar(db, "00.000.000/0001-91", buscar=lambda cnpj: BRASILAPI)
    db.commit()
    assert (c.cnpj, c.razao_social, c.fantasia) == (BB, "BANCO DO BRASIL SA", "DIRECAO GERAL")
    assert (c.situacao, c.situacao_desde, c.uf, c.municipio) == ("ATIVA", "2005-11-03", "DF", "BRASILIA")
    assert (c.cnae, c.cnae_descricao) == ("6422100", "Bancos múltiplos, com carteira comercial")
    assert (c.natureza, c.porte, c.abertura) == ("Sociedade de Economia Mista", "DEMAIS", "1966-08-01")
    assert c.simples is None and c.mei is False  # a fonte manda nulo quando não há informação
    assert c.dados["fonte"] == "brasilapi" and "qsa" not in c.dados and "FULANO" not in str(c.dados)

    c = svc_cnpj.consultar(db, CNPJ_A, buscar=lambda cnpj: CNPJWS)
    db.commit()
    assert (c.razao_social, c.fantasia, c.situacao, c.situacao_desde) == (
        "FORNECEDOR ALFA LTDA", "ALFA", "BAIXADA", "2024-03-15")
    assert (c.uf, c.municipio, c.cnae, c.abertura) == ("SE", "Itabaiana", "4712100", "2019-05-20")
    assert c.cnae_descricao == "Comércio varejista de mercadorias em geral"
    assert (c.natureza, c.porte) == ("Sociedade Empresária Limitada", "Micro Empresa")
    assert c.simples is True and c.mei is False
    assert c.dados["fonte"] == "cnpjws" and c.dados["motivo_situacao"] == "Extinção por encerramento"
    # situação só pelo código, quando a descrição não vem
    so_codigo = {k: v for k, v in BRASILAPI.items() if k != "descricao_situacao_cadastral"} | {"situacao_cadastral": 8}
    assert svc_cnpj.mapear(so_codigo)["situacao"] == "BAIXADA"
    assert svc_cnpj.mapear({"message": "CNPJ não encontrado"}) is None and svc_cnpj.mapear([1]) is None


def test_consulta_cnpj_cache_falhas_e_o_que_nunca_sai(db, monkeypatch):
    chamadas = []

    def buscar(cnpj):
        chamadas.append(cnpj)
        return BRASILAPI

    def falha(cnpj):
        chamadas.append(cnpj)
        raise TimeoutError("sem rede")

    # sem nada guardado e com falha: None, sem derrubar
    assert svc_cnpj.consultar(db, BB, buscar=falha) is None
    assert svc_cnpj.consultar(db, BB, buscar=lambda c: "lixo") is None
    # resposta de outro CNPJ é descartada
    assert svc_cnpj.consultar(db, CNPJ_B, buscar=buscar) is None and db.get(CadastroCNPJ, CNPJ_B) is None
    chamadas.clear()

    primeiro = svc_cnpj.consultar(db, BB, buscar=buscar)
    db.commit()
    assert chamadas == [BB] and primeiro.razao_social == "BANCO DO BRASIL SA"
    # guardado e recente: não consulta de novo
    assert svc_cnpj.consultar(db, BB, buscar=buscar).cnpj == BB and chamadas == [BB]
    # forçado: consulta; se falhar, devolve o guardado
    assert svc_cnpj.consultar(db, BB, forcar=True, buscar=buscar) is not None and len(chamadas) == 2
    assert svc_cnpj.consultar(db, BB, forcar=True, buscar=falha).razao_social == "BANCO DO BRASIL SA"
    assert len(chamadas) == 3
    # guardado antigo: consulta de novo
    db.get(CadastroCNPJ, BB).consultado_em = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40)
    db.commit()
    svc_cnpj.consultar(db, BB, buscar=buscar)
    db.commit()
    assert len(chamadas) == 4
    assert dt.datetime.now(dt.timezone.utc) - db.get(CadastroCNPJ, BB).consultado_em < dt.timedelta(minutes=1)

    # CPF e CNPJ inválido nunca saem do sistema
    chamadas.clear()
    assert svc_cnpj.consultar(db, CPF, forcar=True, buscar=buscar) is None
    assert svc_cnpj.consultar(db, "11222333000182", forcar=True, buscar=buscar) is None
    assert svc_cnpj.consultar(db, "", buscar=buscar) is None
    assert chamadas == []

    # sem "buscar" no ambiente de teste a rede não é tocada
    import requests

    def rede(*a, **k):
        raise AssertionError("os testes não podem acessar a rede")

    monkeypatch.setattr(requests, "get", rede)
    assert svc_cnpj.consultar(db, CNPJ_C) is None
    assert svc_cnpj.consultar(db, BB, forcar=True).cnpj == BB

    # opção desligada: só o que está guardado
    from synote.config import get_settings

    monkeypatch.setenv("SYNOTE_CONSULTA_CNPJ", "false")
    get_settings.cache_clear()
    assert get_settings().consulta_cnpj is False
    assert svc_cnpj.consultar(db, BB, forcar=True, buscar=buscar).cnpj == BB
    assert svc_cnpj.consultar(db, CNPJ_C, buscar=buscar) is None and chamadas == []
    monkeypatch.delenv("SYNOTE_CONSULTA_CNPJ")
    get_settings.cache_clear()


def test_fontes_da_consulta_sem_rede(db, monkeypatch):
    """Ordem das fontes, tempo limite e o que é enviado — com ``requests.get`` trocado por um dublê."""
    import requests

    pedidos = []

    class Resposta:
        def __init__(self, status, corpo):
            self.status_code, self._corpo, self.content = status, corpo, b"{}"

        def json(self):
            if self._corpo is None:
                raise ValueError("não é JSON")
            return self._corpo

    respostas = {"brasilapi.com.br": Resposta(500, None), "publica.cnpj.ws": Resposta(200, CNPJWS)}

    def get(url, **kw):
        pedidos.append((url, kw))
        return respostas[url.split("/")[2]]

    class Ajustes:
        env, consulta_cnpj = "dev", True

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(svc_cnpj, "get_settings", lambda: Ajustes)
    c = svc_cnpj.consultar(db, CNPJ_A)
    assert c is not None and c.razao_social == "FORNECEDOR ALFA LTDA" and c.dados["fonte"] == "cnpjws"
    assert [u for u, _ in pedidos] == [f"https://brasilapi.com.br/api/cnpj/v1/{CNPJ_A}",
                                       f"https://publica.cnpj.ws/cnpj/{CNPJ_A}"]
    for _url, kw in pedidos:  # só o CNPJ vai na consulta: sem corpo, sem parâmetros, sem cookies
        assert kw["timeout"] == 8 and kw["allow_redirects"] is False
        assert not ({"params", "data", "json", "cookies", "auth"} & set(kw))
    # CNPJ que não existe na base principal: não insiste na outra
    pedidos.clear()
    respostas["brasilapi.com.br"] = Resposta(404, {"message": "CNPJ não encontrado"})
    assert svc_cnpj.consultar(db, CNPJ_B) is None and len(pedidos) == 1
    # as duas fora do ar: uma tentativa em cada e nada mais
    pedidos.clear()

    def fora(url, **kw):
        pedidos.append((url, kw))
        raise requests.ConnectionError("fora do ar")

    monkeypatch.setattr(requests, "get", fora)
    assert svc_cnpj.consultar(db, CNPJ_C) is None and len(pedidos) == 2


# ---------------- fornecedores e clientes ----------------

def test_lista_agrega_fornecedores_e_clientes(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    _doc(db, t, e1, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 100)
    _doc(db, t, e2, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 50.5, dias=40)
    _doc(db, t, e1, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 9999, situacao="cancelada")
    _doc(db, t, e1, "entrada", CNPJ_B, "BETA COMERCIO SA", 300, uf="BA")
    _doc(db, t, e1, "entrada", CPF, "PRODUTOR RURAL", 20, dias=500)  # fora dos últimos 12 meses
    _doc(db, t, e1, "saida", CNPJ_C, "CLIENTE GAMA ME", 80)
    db.add(CadastroCNPJ(cnpj=CNPJ_A, razao_social="FORNECEDOR ALFA LTDA", situacao="BAIXADA"))
    db.add(CadastroCNPJ(cnpj=CNPJ_B, razao_social="BETA COMERCIO SA", situacao="ATIVA"))
    db.commit()
    _entrar(web, "dono@um.com.br")

    r = web.get("/parceiros")
    assert r.status_code == 200 and 'content="Hesley"' in r.text
    assert "style=" not in r.text and "<style" not in r.text and "onclick" not in r.text
    pagina = r.text
    assert pagina.index("BETA COMERCIO SA") < pagina.index("FORNECEDOR ALFA LTDA")  # maior valor primeiro
    assert "150,50" in pagina and "300,00" in pagina and "9.999" not in pagina  # cancelada não soma valor
    assert "22.333.444/0001-81" in pagina and "CLIENTE GAMA" not in pagina and "PRODUTOR RURAL" not in pagina
    assert '<span class="selo erro">Baixada</span>' in pagina and '<span class="selo ok">Ativa</span>' in pagina
    assert ">2</b> fornecedores" in pagina and ">4</b> notas" in pagina

    clientes = web.get("/parceiros?tipo=cliente").text
    assert "CLIENTE GAMA ME" in clientes and "80,00" in clientes and "BETA COMERCIO" not in clientes
    assert 'class="selo' not in clientes  # não consultado: sem selo

    por_nome = web.get("/parceiros?ordem=nome").text
    assert por_nome.index("BETA COMERCIO SA") < por_nome.index("FORNECEDOR ALFA LTDA")
    por_notas = web.get("/parceiros?ordem=notas").text
    assert por_notas.index("FORNECEDOR ALFA LTDA") < por_notas.index("BETA COMERCIO SA")
    assert web.get("/parceiros?ordem=ultima").status_code == 200
    assert web.get("/parceiros?ordem=;drop").status_code == 200

    assert "BETA COMERCIO" not in web.get("/parceiros?busca=alfa").text
    busca_doc = web.get("/parceiros?busca=33.444.555/0001-81").text
    assert "BETA COMERCIO SA" in busca_doc and "FORNECEDOR ALFA" not in busca_doc
    assert "FORNECEDOR ALFA" not in web.get("/parceiros?busca=%25").text  # % digitado não é curinga
    so_e2 = web.get(f"/parceiros?empresa={e2.id}").text
    assert "FORNECEDOR ALFA LTDA" in so_e2 and "50,50" in so_e2 and "BETA COMERCIO" not in so_e2
    # período: sem data inicial aparece o que é antigo
    assert "PRODUTOR RURAL" in web.get("/parceiros?de=&ate=").text
    hoje = dt.date.today()
    recente = web.get(f"/parceiros?de={hoje - dt.timedelta(days=10)}&ate={hoje + dt.timedelta(days=1)}").text
    assert "100,00" in recente and "150,50" not in recente
    assert web.get("/parceiros?de=lixo&empresa=abc&pagina=999").status_code == 200

    planilha = web.get("/parceiros/excel")
    assert planilha.status_code == 200 and planilha.content[:2] == b"PK"
    linhas = list(load_workbook(io.BytesIO(planilha.content)).active.iter_rows(values_only=True))
    assert linhas[0][:5] == ("Nome", "CNPJ/CPF", "UF", "Notas", "Valor total")
    assert linhas[1][:5] == ("BETA COMERCIO SA", "33.444.555/0001-81", "BA", 1, 300)
    assert linhas[2][:5] == ("FORNECEDOR ALFA LTDA", "22.333.444/0001-81", "SE", 3, 150.5)
    assert linhas[2][6] == "BAIXADA" and len(linhas) == 3


def test_lista_pagina_de_50(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    for i in range(53):
        db.add(Documento(tenant_id=t.id, empresa_id=e.id, tipo="nfe", chave=f"9{i:043d}", operacao="entrada",
                         emit_doc=f"{i:011d}", emit_nome=f"PARCEIRO {i:03d}", valor=1000 - i,
                         emitido_em=dt.datetime.now(dt.timezone.utc)))
    db.commit()
    _entrar(web, "dono@um.com.br")
    p1, p2 = web.get("/parceiros").text, web.get("/parceiros?pagina=2").text
    assert p1.count("data-href=") == 50 and p2.count("data-href=") == 3
    assert "PARCEIRO 000" in p1 and "PARCEIRO 052" in p2 and "1–50 de 53" in p1


def test_detalhe_do_parceiro(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    _doc(db, t, e1, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 100)
    _doc(db, t, e2, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 50.5, dias=400)
    _doc(db, t, e1, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 7777, situacao="cancelada")
    _doc(db, t, e1, "saida", CNPJ_A, "FORNECEDOR ALFA LTDA", 30)
    _doc(db, t, e1, "saida", CNPJ_C, "CLIENTE GAMA ME", 80)
    _doc(db, t, e1, "entrada", CPF, "PRODUTOR RURAL", 20)
    _entrar(web, "dono@um.com.br")

    r = web.get(f"/parceiros/{CNPJ_A}?tipo=fornecedor")
    assert r.status_code == 200 and "style=" not in r.text
    pagina = r.text
    assert "<h1>FORNECEDOR ALFA LTDA</h1>" in pagina and "22.333.444/0001-81" in pagina
    assert "R$ 150,50" in pagina and "<b>3</b>" in pagina and "7.777" not in pagina
    assert f'href="/notas?busca={CNPJ_A}"' in pagina and "Ver como cliente" in pagina
    assert "EMPRESA UM LTDA" in pagina and "SEGUNDA EMPRESA LTDA" in pagina
    assert pagina.count('<rect class="g-e"') == 12 and "R$ 100,00</title>" in pagina
    assert "Consultar na Receita" in pagina and "Ainda não consultado" in pagina
    assert web.get(f"/notas?busca={CNPJ_A}").status_code == 200

    como_cliente = web.get(f"/parceiros/{CNPJ_A}?tipo=cliente").text
    assert "R$ 30,00" in como_cliente and 'class="g-s"' in como_cliente
    # só aparece como cliente: abre mesmo sem dizer o tipo (ou com o tipo trocado)
    assert "CLIENTE GAMA ME" in web.get(f"/parceiros/{CNPJ_C}").text
    assert "CLIENTE GAMA ME" in web.get(f"/parceiros/{CNPJ_C}?tipo=fornecedor").text
    assert web.get("/parceiros/22.333.444%2F0001-81").status_code in (200, 404)
    # CPF: sem consulta na Receita
    cpf = web.get(f"/parceiros/{CPF}").text
    assert "PRODUTOR RURAL" in cpf and "Consultar na Receita" not in cpf and "529.982.247-25" in cpf
    # não aparece em nota nenhuma
    for url in (f"/parceiros/{CNPJ_B}", "/parceiros/123", "/parceiros/abc", f"/parceiros/{BB}?tipo=cliente"):
        assert web.get(url).status_code == 404, url

    db.add(CadastroCNPJ(cnpj=CNPJ_A, **{k: v for k, v in svc_cnpj.mapear(CNPJWS).items() if k != "cnpj"}))
    db.commit()
    com_cadastro = web.get(f"/parceiros/{CNPJ_A}").text
    assert '<span class="selo erro">Baixada</span>' in com_cadastro and "desde 15/03/2024" in com_cadastro
    assert "4712-1/00" in com_cadastro and "Itabaiana" in com_cadastro and "Optante" in com_cadastro
    assert "Sociedade Empresária Limitada" in com_cadastro and "20/05/2019" in com_cadastro
    assert "Ainda não consultado" not in com_cadastro


def test_consultar_na_receita_pela_tela(web, db, monkeypatch):
    from synote.web.rotas import parceiros

    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "equipe@um.com.br", "operador")
    _doc(db, t, e, "entrada", CNPJ_A, "FORNECEDOR ALFA LTDA", 100)
    _doc(db, t, e, "entrada", CPF, "PRODUTOR RURAL", 20)
    pedidos = []

    def rede(cnpj):
        pedidos.append(cnpj)
        return CNPJWS

    def fora(cnpj):
        pedidos.append(cnpj)
        raise ConnectionError("fora do ar")

    monkeypatch.setattr(svc_cnpj, "_buscar_na_rede", rede)
    _entrar(web, "leitor@um.com.br")
    assert "Consultar na Receita" not in web.get(f"/parceiros/{CNPJ_A}").text
    assert web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": _token(web)}).status_code == 403
    web.post("/sair", data={"_csrf": _token(web)})

    _entrar(web, "equipe@um.com.br")
    tok = _token(web)
    assert web.post(f"/parceiros/{CNPJ_A}/consultar", data={"tipo": "fornecedor"}).status_code == 403  # sem CSRF
    r = web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": tok, "tipo": "fornecedor"})
    assert r.status_code == 303 and r.headers["location"] == f"/parceiros/{CNPJ_A}?tipo=fornecedor"
    pagina = web.get(r.headers["location"]).text
    assert "Cadastro atualizado." in pagina and "Baixada" in pagina and "Itabaiana" in pagina
    assert pedidos == [CNPJ_A]
    db.expire_all()
    assert db.get(CadastroCNPJ, CNPJ_A).situacao == "BAIXADA"
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "parceiro.consultar")).alvo == f"cnpj:{CNPJ_A}"

    # fonte fora do ar: avisa e mantém o que estava guardado
    monkeypatch.setattr(svc_cnpj, "_buscar_na_rede", fora)
    r = web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": tok})
    pagina = web.get(r.headers["location"]).text
    assert "Não foi possível consultar agora." in pagina and "Itabaiana" in pagina
    # CPF não é consultado; documento fora das notas é 404
    pedidos.clear()
    r = web.post(f"/parceiros/{CPF}/consultar", data={"_csrf": tok})
    assert r.status_code == 303 and "só para CNPJ" in web.get(r.headers["location"]).text
    assert web.post(f"/parceiros/{CNPJ_B}/consultar", data={"_csrf": tok}).status_code == 404
    assert pedidos == []

    # limite de consultas por usuário
    monkeypatch.setattr(parceiros, "limite_consulta", LimiteTaxa(2, 600))
    monkeypatch.setattr(svc_cnpj, "_buscar_na_rede", rede)
    for _ in range(2):
        web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": tok})
    web.get(f"/parceiros/{CNPJ_A}")  # consome o aviso anterior
    r = web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": tok})
    assert "Muitas consultas" in web.get(r.headers["location"]).text and len(pedidos) == 2


def test_parceiros_isolamento_e_perfis(web, db):
    ta, _, ea = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "45997418000153")
    ea2 = Empresa(tenant_id=ta.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(ea2)
    db.commit()
    _doc(db, ta, ea, "entrada", CNPJ_A, "FORNECEDOR DE ALFA", 100)
    _doc(db, ta, ea2, "entrada", CNPJ_C, "FORNECEDOR DA SEGUNDA", 70)
    _doc(db, ta, ea2, "entrada", CNPJ_A, "FORNECEDOR DE ALFA", 900)
    _doc(db, tb, eb, "entrada", CNPJ_B, "FORNECEDOR DE BETA", 200)
    _doc(db, tb, eb, "saida", CNPJ_B, "FORNECEDOR DE BETA", 10)
    _usuario(db, ta, "restrito@alfa.com.br", "operador", [ea.id])
    _usuario(db, ta, "cliente@alfa.com.br", "cliente", [ea.id])

    _entrar(web, "dono@alfa.com.br")
    lista = web.get("/parceiros?de=").text
    assert "FORNECEDOR DE ALFA" in lista and "FORNECEDOR DE BETA" not in lista and "33.444.555" not in lista
    assert "FORNECEDOR DE BETA" not in web.get("/parceiros?tipo=cliente&de=").text
    assert "FORNECEDOR DE BETA" not in web.get(f"/parceiros?empresa={eb.id}").text
    tok = _token(web)
    for url in (f"/parceiros/{CNPJ_B}", f"/parceiros/{CNPJ_B}?tipo=cliente"):
        assert web.get(url).status_code == 404, url
    assert web.post(f"/parceiros/{CNPJ_B}/consultar", data={"_csrf": tok}).status_code == 404
    planilha = load_workbook(io.BytesIO(web.get("/parceiros/excel").content)).active
    assert "FORNECEDOR DE BETA" not in [l[0] for l in planilha.iter_rows(values_only=True)]
    web.post("/sair", data={"_csrf": tok})

    # acesso restrito: só os parceiros das empresas permitidas, e só o valor delas
    _entrar(web, "restrito@alfa.com.br")
    lista = web.get("/parceiros").text
    assert "FORNECEDOR DE ALFA" in lista and "FORNECEDOR DA SEGUNDA" not in lista
    assert "100,00" in lista and "1.000,00" not in lista
    assert "SEGUNDA EMPRESA" not in lista  # nem no filtro de empresas
    assert "FORNECEDOR DA SEGUNDA" not in web.get(f"/parceiros?empresa={ea2.id}").text
    detalhe = web.get(f"/parceiros/{CNPJ_A}").text
    assert "R$ 100,00" in detalhe and "SEGUNDA EMPRESA" not in detalhe
    assert web.get(f"/parceiros/{CNPJ_C}").status_code == 404
    tok = _token(web)
    assert web.post(f"/parceiros/{CNPJ_C}/consultar", data={"_csrf": tok}).status_code == 404
    web.post("/sair", data={"_csrf": tok})

    # o cliente do escritório não tem essa área
    _entrar(web, "cliente@alfa.com.br")
    for url in ("/parceiros", "/parceiros/excel", f"/parceiros/{CNPJ_A}", "/links"):
        assert web.get(url).status_code == 403, url
    assert web.post(f"/parceiros/{CNPJ_A}/consultar", data={"_csrf": _token(web)}).status_code == 403
    web.post("/sair", data={"_csrf": _token(web)})
    assert web.get("/parceiros").status_code == 303  # sem login


def test_cadastro_de_empresa_preenchido_pelo_cnpj(web, db, monkeypatch):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _usuario(db, t, "leitor@um.com.br", "leitor")
    pedidos = []

    def rede(cnpj):
        pedidos.append(cnpj)
        return BRASILAPI

    monkeypatch.setattr(svc_cnpj, "_buscar_na_rede", rede)
    _entrar(web, "dono@um.com.br")
    vazio = web.get("/empresas/nova").text
    assert "Buscar dados" in vazio and '<form method="get" action="/empresas/nova"' in vazio
    assert "Buscar dados" not in web.get(f"/empresas/{e.id}/editar").text

    r = web.get("/empresas/nova?cnpj=00.000.000%2F0001-91")
    assert r.status_code == 200 and pedidos == [BB]
    assert f'name="documento" value="{BB}"' in r.text
    assert 'name="razao_social" value="BANCO DO BRASIL SA"' in r.text
    assert 'name="fantasia" value="DIRECAO GERAL"' in r.text and '<option value="DF" selected>' in r.text
    assert db.get(CadastroCNPJ, BB) is not None
    web.get(f"/empresas/nova?cnpj={BB}")
    assert pedidos == [BB]  # segunda vez vem do que ficou guardado
    # o cadastro segue pelo formulário normal
    r = web.post("/empresas/nova", data={"_csrf": _csrf(r), "documento": BB, "razao_social": "BANCO DO BRASIL SA",
                                         "fantasia": "DIRECAO GERAL", "uf": "DF"})
    assert r.status_code == 303

    # CNPJ inválido e CPF: não consulta
    for valor in ("11222333000182", CPF, "abc"):
        r = web.get(f"/empresas/nova?cnpj={valor}")
        assert r.status_code == 200 and "CNPJ válido" in r.text, valor
    assert pedidos == [BB]

    # fonte fora do ar: o formulário abre para preencher à mão
    def fora(cnpj):
        raise ConnectionError("fora do ar")

    monkeypatch.setattr(svc_cnpj, "_buscar_na_rede", fora)
    r = web.get(f"/empresas/nova?cnpj={CNPJ_A}")
    assert r.status_code == 200 and "Não foi possível buscar" in r.text
    assert f'name="documento" value="{CNPJ_A}"' in r.text and 'name="razao_social" value=""' in r.text

    web.post("/sair", data={"_csrf": _token(web)})
    _entrar(web, "leitor@um.com.br")
    assert web.get(f"/empresas/nova?cnpj={BB}").status_code == 403


# ---------------- links de compartilhamento ----------------

def _criar_link(web, empresa, **campos):
    dados = {"_csrf": _token(web), "empresa_id": str(empresa.id), "mes": dt.date.today().strftime("%Y-%m"),
             "operacao": "", "validade": "15", "descricao": "Notas do mês"}
    dados.update(campos)
    return web.post("/links", data=dados)


def _token_do_link(resposta) -> str:
    endereco = re.search(r'id="novo-link">([^<]+)<', resposta.text).group(1)
    assert endereco.startswith("http://localhost:8000/c/")
    return endereco.rsplit("/", 1)[1]


def test_link_criar_baixar_e_revogar(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    k_ent, xml_ent = _nota_xml(db, t, e1, 101)
    k_sai, _ = _nota_xml(db, t, e1, 102, saida=True, outro=CNPJ_C, nome="CLIENTE GAMA ME")
    k_velha, _ = _nota_xml(db, t, e1, 103, dias=70)
    k_outra, _ = _nota_xml(db, t, e2, 104)
    _doc(db, t, e1, "entrada", CNPJ_B, "SEM XML SA", 10)  # só resumo: não entra no pacote
    _entrar(web, "dono@um.com.br")

    pagina = web.get("/links")
    assert pagina.status_code == 200 and "Nenhum link criado" in pagina.text and "style=" not in pagina.text
    for aba in ('href="/downloads"', 'href="/importacoes"', 'href="/links" class="ativo" aria-current="page"'):
        assert aba in pagina.text

    r = _criar_link(web, e1)
    assert r.status_code == 200 and "não será mostrado de novo" in r.text
    token = _token_do_link(r)
    assert len(token) >= 43
    comp = db.scalar(select(Compartilhamento))
    assert comp.token_hash == hash_token(token) and token not in comp.token_hash  # no banco fica só o hash
    assert comp.empresa_id == e1.id and comp.descricao == "Notas do mês" and comp.usuario_id is not None
    assert dt.timedelta(days=14) < comp.expira_em - dt.datetime.now(dt.timezone.utc) <= dt.timedelta(days=15)
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "link.criar")).alvo == f"link:{comp.id}"
    lista = web.get("/links").text
    assert token not in lista and "Notas do mês" in lista and '<span class="selo ok">Ativo</span>' in lista
    assert dt.date.today().strftime("%m/%Y") in lista and "Entradas e saídas" in lista

    # acesso público, sem login
    fora = _anonimo()
    publica = fora.get(f"/c/{token}")
    assert publica.status_code == 200 and publica.headers["cache-control"] == "no-store"
    assert publica.headers["referrer-policy"] == "same-origin" and "noindex" in publica.headers["x-robots-tag"]
    assert "Um" in publica.text and "EMPRESA UM LTDA" in publica.text and "Baixar notas (ZIP)" in publica.text
    assert ">2</span>" in publica.text and "SEGUNDA EMPRESA" not in publica.text and "dono@um.com.br" not in publica.text
    db.expire_all()
    assert db.get(Compartilhamento, comp.id).acessos == 0  # abrir a página não conta como download

    baixado = fora.get(f"/c/{token}/zip")
    assert baixado.status_code == 200 and baixado.headers["content-type"] == "application/zip"
    assert baixado.headers["cache-control"] == "no-store"
    pacote = zipfile.ZipFile(io.BytesIO(baixado.content))
    nomes = pacote.namelist()
    xmls = [n for n in nomes if n.endswith(".xml")]
    assert len(xmls) == 2 and "notas.xlsx" in nomes
    assert any("/Entradas/" in n and k_ent in n for n in xmls) and any("/Saidas/" in n and k_sai in n for n in xmls)
    assert not any(k in n for n in nomes for k in (k_velha, k_outra))
    assert pacote.read(next(n for n in xmls if k_ent in n)) == xml_ent
    planilha = list(load_workbook(io.BytesIO(pacote.read("notas.xlsx"))).active.iter_rows(values_only=True))
    assert len(planilha) == 3 and {l[0] for l in planilha[1:]} == {"EMPRESA UM LTDA"}
    assert {l[23] for l in planilha[1:]} == {k_ent, k_sai}
    db.expire_all()
    comp = db.get(Compartilhamento, comp.id)
    assert comp.acessos == 1 and comp.ultimo_acesso_em is not None
    acesso = db.scalar(select(Auditoria).where(Auditoria.acao == "link.acesso"))
    assert acesso.tenant_id == t.id and acesso.ip == "testclient" and acesso.detalhes["quantidade"] == 2
    assert acesso.usuario_id is None

    # nada na URL além do token muda o que é entregue
    mexido = fora.get(f"/c/{token}/zip?empresa={e2.id}&empresa_id={e2.id}&de=2000-01-01&ate=2099-12-31&xml=resumo")
    assert sorted(zipfile.ZipFile(io.BytesIO(mexido.content)).namelist()) == sorted(nomes)
    assert db.scalar(select(Compartilhamento.acessos)) == 2

    # só saídas
    so_saidas = _token_do_link(_criar_link(web, e1, operacao="saida", descricao=""))
    nomes_s = zipfile.ZipFile(io.BytesIO(fora.get(f"/c/{so_saidas}/zip").content)).namelist()
    assert [n for n in nomes_s if n.endswith(".xml")] == [n for n in xmls if k_sai in n]
    # período por datas, sem notas: a página avisa e o download volta para ela
    vazio = _token_do_link(_criar_link(web, e1, mes="", de="2020-01-05", ate="2020-01-20"))
    assert "Nenhuma nota disponível" in fora.get(f"/c/{vazio}").text
    r = fora.get(f"/c/{vazio}/zip")
    assert r.status_code == 303 and r.headers["location"] == f"/c/{vazio}"
    assert "05/01/2020 a 20/01/2020" in web.get("/links").text

    # revogar
    r = web.post(f"/links/{comp.id}/revogar", data={"_csrf": _token(web)})
    assert r.status_code == 303
    assert '<span class="selo erro">Revogado</span>' in web.get("/links").text
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "link.revogar")) is not None
    assert fora.get(f"/c/{token}").status_code == 404 and fora.get(f"/c/{token}/zip").status_code == 404
    assert fora.get(f"/c/{so_saidas}").status_code == 200  # os outros links continuam valendo


def test_link_invalido_expirado_e_inativo_respondem_igual(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _nota_xml(db, t, e, 201)
    _entrar(web, "dono@um.com.br")
    expirado = _token_do_link(_criar_link(web, e))
    revogado = _token_do_link(_criar_link(web, e))
    valido = _token_do_link(_criar_link(web, e, validade="60"))
    comps = {c.token_hash: c for c in db.scalars(select(Compartilhamento))}
    comps[hash_token(expirado)].expira_em = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
    db.commit()
    web.post(f"/links/{comps[hash_token(revogado)].id}/revogar", data={"_csrf": _token(web)})
    assert '<span class="selo alerta">Expirado</span>' in web.get("/links").text

    fora = _anonimo()
    inexistente = "x" * 43
    respostas = [fora.get(f"/c/{tok}") for tok in (inexistente, expirado, revogado, "curto", valido[:-1] + "_")]
    assert {r.status_code for r in respostas} == {404}
    assert len({r.text for r in respostas}) == 1  # o mesmo 404 genérico: não dá para distinguir os casos
    assert respostas[0].text == fora.get("/pagina-que-nao-existe").text
    for tok in (inexistente, expirado, revogado):
        assert fora.get(f"/c/{tok}/zip").status_code == 404
    assert db.scalar(select(Auditoria).where(Auditoria.acao == "link.acesso")) is None
    assert fora.get(f"/c/{valido}").status_code == 200

    # empresa inativa ou escritório inativo: o link deixa de funcionar
    db.get(Empresa, e.id).ativo = False
    db.commit()
    assert fora.get(f"/c/{valido}").status_code == 404 and fora.get(f"/c/{valido}/zip").status_code == 404
    db.get(Empresa, e.id).ativo = True
    db.commit()
    assert fora.get(f"/c/{valido}").status_code == 200
    db.get(Tenant, t.id).ativo = False
    db.commit()
    r = fora.get(f"/c/{valido}/zip")
    assert r.status_code == 404 and r.text == respostas[0].text


def test_link_limite_de_taxa_por_ip(web, db, monkeypatch):
    from synote.web.rotas import compartilhar

    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _nota_xml(db, t, e, 301)
    _entrar(web, "dono@um.com.br")
    token = _token_do_link(_criar_link(web, e))
    monkeypatch.setattr(compartilhar, "limite_link", LimiteTaxa(4, 600))
    fora = _anonimo()
    assert fora.get(f"/c/{token}").status_code == 200
    assert fora.get(f"/c/{token}/zip").status_code == 200
    assert fora.get("/c/" + "y" * 43).status_code == 404  # tentativa de adivinhar também conta
    assert fora.get(f"/c/{token}").status_code == 200
    for url in (f"/c/{token}", f"/c/{token}/zip", "/c/" + "z" * 43):
        r = fora.get(url)
        assert r.status_code == 429 and "Muitas tentativas" in r.text, url
    assert compartilhar.limite_link.maximo == 4 and compartilhar.limite_link.janela == 600
    monkeypatch.undo()
    assert (compartilhar.limite_link.maximo, compartilhar.limite_link.janela) == (30, 600)


def test_links_perfis_isolamento_e_entradas_invalidas(web, db):
    ta, _, ea = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "45997418000153")
    ea2 = Empresa(tenant_id=ta.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(ea2)
    db.commit()
    _usuario(db, ta, "equipe@alfa.com.br", "operador")
    _usuario(db, ta, "gerente@alfa.com.br", "gerente", [ea.id])

    # equipe não vê nem cria link
    _entrar(web, "equipe@alfa.com.br")
    assert web.get("/links").status_code == 403
    assert _criar_link(web, ea).status_code == 403
    web.post("/sair", data={"_csrf": _token(web)})

    _entrar(web, "dono@beta.com.br")
    token_b = _token_do_link(_criar_link(web, eb, descricao="Link de Beta"))
    link_b = db.scalar(select(Compartilhamento).where(Compartilhamento.tenant_id == tb.id))
    assert _criar_link(web, ea).status_code == 404  # empresa de outro escritório
    web.post("/sair", data={"_csrf": _token(web)})

    _entrar(web, "dono@alfa.com.br")
    assert "Link de Beta" not in web.get("/links").text
    assert web.post(f"/links/{link_b.id}/revogar", data={"_csrf": _token(web)}).status_code == 404
    assert web.post("/links/999999/revogar", data={"_csrf": _token(web)}).status_code == 404
    db.expire_all()
    assert db.get(Compartilhamento, link_b.id).revogado is False
    assert _anonimo().get(f"/c/{token_b}").status_code == 200
    assert web.post("/links", data={"empresa_id": str(ea.id), "mes": "2026-11", "validade": "7"}).status_code == 403
    # entradas inválidas voltam com aviso e não criam nada
    for campos in ({"mes": "", "de": "", "ate": ""}, {"mes": "2026-13"}, {"mes": "", "de": "2026-12-10"},
                   {"mes": "", "de": "2026-12-10", "ate": "2026-12-01"}, {"validade": "365"}, {"validade": "x"},
                   {"operacao": "tudo"}, {"empresa_id": "abc"}):
        r = _criar_link(web, ea, **campos)
        assert r.status_code == 303 and r.headers["location"] == "/links", campos
    assert "Escolha a empresa." in web.get("/links").text
    assert db.scalar(select(Compartilhamento).where(Compartilhamento.tenant_id == ta.id)) is None
    link_a2 = _criar_link(web, ea2, descricao="Link da segunda")
    assert link_a2.status_code == 200
    web.post("/sair", data={"_csrf": _token(web)})

    # gerente com acesso restrito: só as empresas dele
    _entrar(web, "gerente@alfa.com.br")
    pagina = web.get("/links").text
    assert "Link da segunda" not in pagina and "SEGUNDA EMPRESA" not in pagina
    assert _criar_link(web, ea2).status_code == 404
    id_a2 = db.scalar(select(Compartilhamento.id).where(Compartilhamento.empresa_id == ea2.id))
    assert web.post(f"/links/{id_a2}/revogar", data={"_csrf": _token(web)}).status_code == 404
    assert _criar_link(web, ea, descricao="Link do gerente").status_code == 200
    assert "Link do gerente" in web.get("/links").text
