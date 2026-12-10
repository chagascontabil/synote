"""Interface web: entrada, CSRF, permissões, isolamento entre escritórios e fluxo de notas."""

import datetime as dt
import io
import re
import zipfile

import pyotp
import pytest
from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal.simulador import _nfe_xml
from synote.models import ApiKey, Documento, Empresa, Usuario
from synote.security.crypto import hash_token

SENHA = "Senha-forte-2026x"


@pytest.fixture()
def web(db, monkeypatch):
    from fastapi.testclient import TestClient

    from synote.web import deps
    from synote.web.app import app

    monkeypatch.setenv("SYNOTE_WORKER_EMBUTIDO", "false")
    from synote.config import get_settings

    get_settings.cache_clear()
    for limite in (deps.limite_login, deps.limite_senha, deps.limite_api):
        limite._dados.clear()
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _csrf(resposta) -> str:
    return re.search(r'name="_csrf" value="([^"]+)"', resposta.text).group(1)


def _entrar(c, email, senha=SENHA):
    tok = _csrf(c.get("/entrar"))
    return c.post("/entrar", data={"_csrf": tok, "email": email, "senha": senha})


def _token(c) -> str:
    return _csrf(c.get("/conta"))


def _escritorio(db, nome, email, cnpj, superadmin=False):
    from synote.services import usuarios as svc

    t, dono = svc.criar_escritorio(db, nome, "Responsável " + nome, email, SENHA, superadmin=superadmin)
    e = Empresa(tenant_id=t.id, documento=cnpj, razao_social=f"EMPRESA {nome.upper()} LTDA", uf="SE")
    db.add(e)
    db.commit()
    return t, dono, e


def _nota(db, t, e, numero=500, valor=321.5):
    from synote.services import ingestao

    k = ch.montar("SE", "2612", "45997418000153", "55", 1, numero, "1", 12345678)
    xml = _nfe_xml(k, ("45997418000153", "FORNECEDOR SA", "SE"), e.documento, e.razao_social, "SE", valor,
                   dt.datetime.now(dt.timezone.utc))
    r = ingestao.registrar_arquivo(db, t.id, "nota.xml", xml)
    db.commit()
    assert r.novos == 1
    return db.scalar(select(Documento).where(Documento.empresa_id == e.id, Documento.chave == k)), xml


def _usuario(db, t, email, papel, empresas=()):
    from synote.services import usuarios as svc
    from synote.web.deps import restringir_usuario_empresas

    u = svc.criar_usuario(db, t.id, "Pessoa " + papel, email, papel)
    svc.definir_senha(db, u, SENHA)
    if empresas or papel == "cliente":
        u.restringe_empresas = True
        restringir_usuario_empresas(db, u, list(empresas))
    db.commit()
    return u


# ---------------- entrada ----------------

def test_primeiro_acesso_e_cabecalhos(web, db):
    r = web.get("/")
    assert r.status_code == 303 and r.headers["location"].startswith("/entrar")
    assert web.get("/entrar").headers["location"] == "/primeiro-acesso"
    pagina = web.get("/primeiro-acesso")
    assert "script-src 'self'" in pagina.headers["content-security-policy"]
    assert pagina.headers["x-frame-options"] == "DENY" and pagina.headers["x-content-type-options"] == "nosniff"
    assert 'content="Hesley"' in pagina.text
    r = web.post("/primeiro-acesso", data={"_csrf": _csrf(pagina), "escritorio": "Escritório Um", "nome": "Ana",
                                           "email": "ana@um.com.br", "senha": SENHA, "confirmar": SENHA})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert web.get("/").status_code == 200
    # depois de criado, o primeiro acesso fecha
    assert web.get("/primeiro-acesso").status_code == 303
    dono = db.scalar(select(Usuario).where(Usuario.email == "ana@um.com.br"))
    assert dono.papel == "dono" and dono.superadmin and not dono.senha_hash.startswith(SENHA)


def test_login_csrf_e_bloqueio(web, db):
    _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    # sem token CSRF
    assert web.post("/entrar", data={"email": "dono@um.com.br", "senha": SENHA}).status_code == 403
    # senha errada não revela se o e-mail existe
    r1 = _entrar(web, "dono@um.com.br", "errada-123-ABC")
    r2 = _entrar(web, "ninguem@um.com.br", "errada-123-ABC")
    assert r1.status_code == r2.status_code == 401 and "E-mail ou senha incorretos" in r1.text
    assert "E-mail ou senha incorretos" in r2.text
    # bloqueio após 5 falhas, mesmo com a senha certa
    for _ in range(4):
        _entrar(web, "dono@um.com.br", "errada-123-ABC")
    r = _entrar(web, "dono@um.com.br")
    assert r.status_code == 401 and "bloqueado" in r.text


def test_sessao_sair_e_post_sem_csrf(web, db):
    _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    assert _entrar(web, "dono@um.com.br").status_code == 303
    cookie = web.cookies.get("synote_sessao")
    assert cookie and len(cookie) > 30
    assert web.post("/conta", data={"nome": "Outro"}).status_code == 403
    assert web.post("/conta", data={"nome": "Outro", "_csrf": "x" * 32}).status_code == 403
    assert web.post("/conta", data={"nome": "Nome Novo", "_csrf": _token(web)}).status_code == 303
    assert web.post("/conta", data={"nome": "X", "_csrf": _token(web)},
                    headers={"origin": "https://malicioso.example"}).status_code == 403
    assert web.post("/sair", data={"_csrf": _token(web)}).status_code == 303
    assert web.get("/conta").status_code == 303


def test_duas_etapas(web, db):
    from synote.security.crypto import decifrar_texto

    _, dono, _ = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _entrar(web, "dono@um.com.br")
    pagina = web.get("/conta/seguranca")
    assert "<svg" in pagina.text
    db.expire_all()
    dono = db.get(Usuario, dono.id)
    segredo = decifrar_texto(dono.totp_segredo, f"totp|{dono.id}")
    r = web.post("/conta/seguranca", data={"_csrf": _csrf(pagina), "acao": "ativar", "codigo": "000000"})
    assert r.status_code == 303
    r = web.post("/conta/seguranca", data={"_csrf": _token(web), "acao": "ativar",
                                           "codigo": pyotp.TOTP(segredo).now()})
    assert r.status_code == 200 and "códigos de recuperação" in r.text
    web.post("/sair", data={"_csrf": _token(web)})
    r = _entrar(web, "dono@um.com.br")
    assert r.headers["location"] == "/entrar/codigo"
    assert web.get("/").headers["location"] == "/entrar/codigo"  # senha sozinha não abre o sistema
    pagina = web.get("/entrar/codigo")
    assert web.post("/entrar/codigo", data={"_csrf": _csrf(pagina), "codigo": "123456"}).status_code == 401
    r = web.post("/entrar/codigo", data={"_csrf": _csrf(pagina), "codigo": pyotp.TOTP(segredo).now()})
    assert r.status_code == 303 and web.get("/").status_code == 200


# ---------------- isolamento e permissões ----------------

def test_isolamento_entre_escritorios(web, db):
    ta, _, ea = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "45997418000153")
    nota_a, _ = _nota(db, ta, ea, 501)
    from synote.services import ingestao

    kb = ch.montar("SE", "2612", "11222333000181", "55", 1, 777, "1", 87654321)
    xml_b = _nfe_xml(kb, ("11222333000181", "ALFA", "SE"), eb.documento, eb.razao_social, "SE", 99.0,
                     dt.datetime.now(dt.timezone.utc))
    # a mesma nota existe nos dois escritórios (Alfa emitiu, Beta recebeu): cada um vê a sua cópia
    assert ingestao.registrar_arquivo(db, tb.id, "b.xml", xml_b).novos == 1
    db.commit()
    nota_b = db.scalar(select(Documento).where(Documento.empresa_id == eb.id, Documento.chave == kb))

    _entrar(web, "dono@alfa.com.br")
    assert web.get(f"/empresas/{ea.id}").status_code == 200
    assert web.get(f"/notas/{nota_a.id}").status_code == 200
    for url in (f"/empresas/{eb.id}", f"/empresas/{eb.id}/editar", f"/notas/{nota_b.id}",
                f"/notas/{nota_b.id}/xml", f"/notas/{nota_b.id}/pdf", f"/notas?empresa={eb.id}"):
        r = web.get(url)
        assert r.status_code in (404, 200), url
        if r.status_code == 200:  # listagem: não pode trazer nada do outro escritório
            assert "EMPRESA BETA" not in r.text and str(kb) not in r.text
    tok = _token(web)
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": [str(nota_b.id)]})
    assert r.status_code == 303  # nada para baixar
    assert web.post(f"/empresas/{eb.id}/excluir", data={"_csrf": tok, "confirmar": eb.documento}).status_code == 404
    assert web.post(f"/empresas/{eb.id}/buscar", data={"_csrf": tok}).status_code == 404
    assert db.get(Empresa, eb.id) is not None
    lista = web.get("/notas?de=2020-01-01").text
    assert "FORNECEDOR SA" in lista and "EMPRESA BETA" not in lista

    # API: a chave de Alfa não alcança as notas de Beta
    db.add(ApiKey(tenant_id=ta.id, nome="t", prefixo="syn_teste", chave_hash=hash_token("syn_teste_alfa"),
                  somente_leitura=True))
    db.commit()
    h = {"X-API-Key": "syn_teste_alfa"}
    assert web.get(f"/api/v1/documentos/{nota_a.chave}", headers=h).status_code == 200
    assert web.get(f"/api/v1/documentos/{kb}", headers=h).status_code == 404
    assert web.get("/api/v1/documentos").status_code == 401
    assert [e["documento"] for e in web.get("/api/v1/empresas", headers=h).json()["empresas"]] == [ea.documento]
    # chave somente leitura não envia XML
    assert web.post("/api/v1/xml", headers=h, json={"arquivos": []}).status_code == 403


def test_perfis_e_empresas_permitidas(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="SEGUNDA EMPRESA LTDA", uf="SE")
    db.add(e2)
    db.commit()
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "cliente@um.com.br", "cliente", [e2.id])
    n1, _ = _nota(db, t, e1, 601)

    _entrar(web, "leitor@um.com.br")
    assert web.get("/notas").status_code == 200
    for url in ("/usuarios", "/integracoes", "/atividade", "/certificados", "/empresas/nova", "/notas/enviar"):
        assert web.get(url).status_code == 403, url
    assert web.get("/admin").status_code == 404
    tok = _token(web)
    assert web.post("/empresas/nova", data={"_csrf": tok, "documento": "06990590000123", "razao_social": "X SA",
                                            "uf": "SE"}).status_code == 403
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "manifestar:ciencia",
                                         "ids": [str(n1.id)]}).status_code == 403
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "excel", "ids": [str(n1.id)]}).status_code == 200
    web.post("/sair", data={"_csrf": tok})

    _entrar(web, "cliente@um.com.br")
    assert web.get(f"/empresas/{e2.id}").status_code == 200
    assert web.get(f"/empresas/{e1.id}").status_code == 404
    assert web.get(f"/notas/{n1.id}").status_code == 404
    assert "SEGUNDA EMPRESA" in web.get("/empresas").text and "EMPRESA UM" not in web.get("/empresas").text


def test_email_unico_entre_escritorios(web, db):
    from synote.services import usuarios as svc

    ta, _, _ = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    tb, _, _ = _escritorio(db, "Beta", "dono@beta.com.br", "45997418000153")
    u = _usuario(db, ta, "pessoa@gmail.com", "operador")
    with pytest.raises(svc.ErroUsuario):
        svc.criar_usuario(db, tb.id, "Pessoa", "Pessoa@Gmail.com", "operador")
    db.rollback()
    # pela tela: o escritório Beta não consegue cadastrar o e-mail que é de Alfa
    _entrar(web, "dono@beta.com.br")
    r = web.post("/usuarios", data={"_csrf": _token(web), "nome": "Pessoa", "email": "pessoa@gmail.com",
                                    "papel": "operador"})
    assert r.status_code == 303
    assert "já" in web.get("/usuarios").text
    # depois de excluído em Alfa, fica livre para Beta
    svc.excluir_usuario(db, db.get(Usuario, u.id))
    db.commit()
    r = web.post("/usuarios", data={"_csrf": _token(web), "nome": "Pessoa", "email": "pessoa@gmail.com",
                                    "papel": "operador"})
    assert r.status_code == 200 and "/senha/" in r.text
    db.expire_all()
    assert db.scalar(select(Usuario).where(Usuario.email == "pessoa@gmail.com")).tenant_id == tb.id


# ---------------- fluxo de notas ----------------

def test_envio_listagem_e_downloads(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _entrar(web, "dono@um.com.br")
    k = ch.montar("SE", "2612", "45997418000153", "55", 1, 900, "1", 13572468)
    xml = _nfe_xml(k, ("45997418000153", "FORNECEDOR SA", "SE"), e.documento, e.razao_social, "SE", 1234.56,
                   dt.datetime.now(dt.timezone.utc))
    pacote = io.BytesIO()
    with zipfile.ZipFile(pacote, "w") as z:
        z.writestr("pasta/nota.xml", xml)
        z.writestr("lixo.txt", "nada")
    r = web.post("/notas/enviar", data={"_csrf": _token(web)},
                 files=[("arquivos", ("notas.zip", pacote.getvalue(), "application/zip")),
                        ("arquivos", ("virus.exe", b"MZ", "application/octet-stream"))])
    assert r.status_code == 200 and "1 nota nova" in r.text and "virus.exe" in r.text
    doc = db.scalar(select(Documento).where(Documento.chave == k))
    assert doc.completo and doc.operacao == "entrada" and doc.empresa_id == e.id

    lista = web.get("/notas?de=2020-01-01")
    assert "FORNECEDOR SA" in lista.text and "1.234,56" in lista.text
    assert web.get(f"/notas?busca={k}").text.count(f'/notas/{doc.id}"') >= 1
    detalhe = web.get(f"/notas/{doc.id}")
    assert detalhe.status_code == 200 and "Baixar XML" in detalhe.text
    assert web.get(f"/notas/{doc.id}/xml").content == xml
    pdf = web.get(f"/notas/{doc.id}/pdf")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"

    tok = _token(web)
    z = web.post("/notas/acao", data={"_csrf": tok, "acao": "zip", "ids": [str(doc.id)]})
    assert z.status_code == 200 and zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    todos = web.post("/notas/acao", data={"_csrf": tok, "acao": "excel", "todos": "1", "consulta": "de=2020-01-01"})
    assert todos.status_code == 200 and todos.content[:2] == b"PK"
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "itens", "ids": [str(doc.id)]}).status_code == 200
    r = web.post("/notas/acao", data={"_csrf": tok, "acao": "manifestar:ciencia", "ids": [str(doc.id)],
                                      "voltar": f"/notas/{doc.id}"})
    assert r.status_code == 303 and r.headers["location"] == f"/notas/{doc.id}"
    # sem seleção, volta com aviso
    assert web.post("/notas/acao", data={"_csrf": tok, "acao": "zip"}).status_code == 303


def test_empresa_certificado_e_saidas(web, db):
    from tests.conftest import gerar_pfx

    _escritorio(db, "Um", "dono@um.com.br", "45997418000153")
    _entrar(web, "dono@um.com.br")
    tok = _token(web)
    r = web.post("/certificados", data={"_csrf": tok, "senha": "errada", "uf": "SE"},
                 files={"arquivo": ("c.pfx", gerar_pfx(), "application/x-pkcs12")})
    assert r.status_code == 303 and "Válido" not in web.get("/certificados").text
    r = web.post("/certificados", data={"_csrf": tok, "senha": "senha-teste", "uf": "SE"},
                 files={"arquivo": ("c.pfx", gerar_pfx(), "application/x-pkcs12")})
    assert r.status_code == 303
    pagina = web.get("/certificados").text
    assert "EMPRESA TESTE LTDA" in pagina and "Válido" in pagina
    emp = db.scalar(select(Empresa).where(Empresa.documento == "11222333000181"))
    assert emp is not None and emp.certificado_id
    # o arquivo e a senha do certificado ficam cifrados no banco
    assert b"senha-teste" not in emp.certificado.senha_cifrada and emp.certificado.pfx_cifrado[:3] == b"SY1"

    base = ch.montar("SE", "2612", emp.documento, "55", 3, 40, "1", 11111111)
    r = web.post(f"/empresas/{emp.id}/saidas", data={"_csrf": tok, "chave": base})
    assert r.status_code == 303
    detalhe = web.get(f"/empresas/{emp.id}")
    assert detalhe.status_code == 200 and "Série 3 configurada" in detalhe.text
    assert web.post(f"/empresas/{emp.id}/saidas", data={"_csrf": tok, "chave": "123"}).status_code == 303
    assert web.post(f"/empresas/{emp.id}/buscar", data={"_csrf": tok}).status_code == 303
    assert web.post(f"/empresas/{emp.id}/editar", data={"_csrf": tok, "razao_social": "NOVO NOME SA", "uf": "SE",
                                                        "capt_nfe": "1", "ativo": "1"}).status_code == 303
    assert "NOVO NOME SA" in web.get("/empresas").text
    # exclusão exige digitar o CNPJ
    assert web.post(f"/empresas/{emp.id}/excluir", data={"_csrf": tok, "confirmar": "errado"}).status_code == 303
    db.expire_all()
    assert db.get(Empresa, emp.id) is not None
    emp_id, documento = emp.id, emp.documento
    web.post(f"/empresas/{emp_id}/excluir", data={"_csrf": tok, "confirmar": documento})
    db.expire_all()
    assert db.get(Empresa, emp_id) is None


def test_sped_integracoes_e_demais_telas(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181", superadmin=True)
    _nota(db, t, e, 801)
    _entrar(web, "dono@um.com.br")
    for url in ("/", "/notas", "/notas?manifestacao=pendente", "/notas/enviar", "/empresas", "/empresas/nova",
                f"/empresas/{e.id}", f"/empresas/{e.id}/editar", "/certificados", "/sped", "/integracoes",
                "/usuarios", "/atividade", "/admin", "/admin/escritorios/novo", "/escritorio", "/conta", "/conta/senha", "/conta/seguranca"):
        r = web.get(url)
        assert r.status_code == 200, url
        assert 'content="Hesley"' in r.text
    tok = _token(web)
    r = web.post("/sped", data={"_csrf": tok, "empresa_id": str(e.id)},
                 files={"arquivo": ("x.txt", b"isto nao e um sped", "text/plain")})
    assert r.status_code == 303 and r.headers["location"] == "/sped"
    r = web.post("/integracoes/chaves", data={"_csrf": tok, "nome": "Faturamento", "escrita": "1"})
    assert r.status_code == 200
    segredo = re.search(r'id="nova-chave">(syn_[^<]+)<', r.text).group(1)
    assert segredo not in web.get("/integracoes").text  # mostrada uma única vez
    k = ch.montar("SE", "2612", "45997418000153", "55", 1, 950, "1", 24681357)
    xml = _nfe_xml(k, ("45997418000153", "FORNECEDOR SA", "SE"), e.documento, e.razao_social, "SE", 10.0,
                   dt.datetime.now(dt.timezone.utc))
    import base64

    r = web.post("/api/v1/xml", headers={"X-API-Key": segredo},
                 json={"arquivos": [{"nome": "n.xml", "xml_base64": base64.b64encode(xml).decode()}]})
    assert r.status_code == 200 and r.json()["novos"] == 1
    r = web.post("/integracoes/dominio", data={"_csrf": tok, "modo": "pasta", "pasta_destino": ""})
    assert r.status_code == 303
    assert web.get("/integracoes/agente").status_code == 200
    assert web.get("/naoexiste").status_code == 404
    assert web.get("/static/css/synote.css").status_code == 200


def test_marcar_escritorio_e_dica_do_autxml(web, db):
    from synote.models import ChavePendente, Tenant

    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    esc = Empresa(tenant_id=t.id, documento="45997418000153", razao_social="ESCRITORIO UM LTDA", uf="SE")
    db.add(esc)
    db.add(ChavePendente(tenant_id=t.id, empresa_id=e.id, chave="2" * 44))
    db.commit()
    _entrar(web, "dono@um.com.br")
    assert "autXML" in web.get(f"/empresas/{esc.id}/editar").text
    dados = {"_csrf": _token(web), "razao_social": "ESCRITORIO UM LTDA", "uf": "SE", "ativo": "1", "escritorio": "1"}
    assert web.post(f"/empresas/{esc.id}/editar", data=dados).status_code == 303
    db.expire_all()
    assert db.get(Tenant, t.id).documento == "45997418000153"
    assert "45.997.418/0001-53</b> no autXML" in web.get(f"/empresas/{e.id}").text
    dados.pop("escritorio")
    web.post(f"/empresas/{esc.id}/editar", data=dados)
    db.expire_all()
    assert db.get(Tenant, t.id).documento is None


def test_limite_de_corpo_conta_bytes_recebidos(web, db):
    from synote.web import app as modulo

    # corpo enviado em blocos (sem Content-Length) também é contado
    def blocos():
        for _ in range(18):
            yield b"x" * (1024 * 1024)

    r = web.post("/api/v1/xml", content=blocos(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    r = web.post("/api/v1/xml", content=b"x" * (modulo.TETO_API + 1), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    # rota de arquivo sem sessão fica no teto de formulário
    assert modulo._teto_do_corpo("/notas/enviar", {}) == modulo.TETO_FORMULARIO
    assert modulo._teto_do_corpo("/notas/enviar", {b"cookie": b"synote_sessao=abc"}) == modulo.TAMANHO_MAX_REQUISICAO


def test_chave_de_envio_nao_le_e_fica_na_empresa(web, db):
    from synote.models import ApiKey
    from synote.security.crypto import hash_token

    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = Empresa(tenant_id=t.id, documento="11444777000161", razao_social="OUTRA LTDA", uf="SE")
    db.add(e2)
    db.flush()
    db.add(ApiKey(tenant_id=t.id, nome="agente", prefixo="syn_a", chave_hash=hash_token("syn_envio"),
                  somente_leitura=False, somente_envio=True, empresa_id=e1.id))
    db.add(ApiKey(tenant_id=t.id, nome="leitura e1", prefixo="syn_b", chave_hash=hash_token("syn_leitura"),
                  somente_leitura=True, empresa_id=e1.id))
    db.commit()
    _nota(db, t, e2)  # nota da outra empresa no cofre
    envio = {"X-API-Key": "syn_envio"}
    assert web.get("/api/v1/empresas", headers=envio).status_code == 403
    assert web.get("/api/v1/documentos", headers=envio).status_code == 403
    leitura = {"X-API-Key": "syn_leitura"}
    assert [x["id"] for x in web.get("/api/v1/empresas", headers=leitura).json()["empresas"]] == [e1.id]
    assert web.get("/api/v1/documentos", headers=leitura).json()["documentos"] == []
    # escritório desativado: a chave para de funcionar
    from synote.models import Tenant
    db.get(Tenant, t.id).ativo = False
    db.commit()
    assert web.get("/api/v1/empresas", headers=leitura).status_code == 401
