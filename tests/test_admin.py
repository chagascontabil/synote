"""Administração do Synote (escritórios), configurações do escritório e perfis."""

from sqlalchemy import select

from synote.models import Empresa, Sessao, Tenant, Usuario
from tests.test_web import SENHA, _entrar, _escritorio, _token, web  # noqa: F401


def _usuario(db, t, email, papel):
    from synote.services import usuarios as svc

    u = svc.criar_usuario(db, t.id, "Pessoa " + papel, email, papel, SENHA)
    db.commit()
    return u


def test_admin_so_para_o_administrador_da_instalacao(web, db):
    _escritorio(db, "Um", "dono@um.com.br", "11222333000181", superadmin=True)
    _escritorio(db, "Dois", "dono@dois.com.br", "06990590000123")
    _entrar(web, "dono@dois.com.br")
    for url in ("/admin", "/admin/escritorios/novo", "/admin/escritorios/1", "/escritorios"):
        assert web.get(url).status_code == 404, url
    assert web.post("/admin/escritorios", data={"_csrf": _token(web), "nome": "X", "dono_nome": "Y",
                                                "dono_email": "y@x.com.br"}).status_code == 404
    web.cookies.clear()
    _entrar(web, "dono@um.com.br")
    pagina = web.get("/admin")
    assert pagina.status_code == 200 and "Dois" in pagina.text
    assert "EMPRESA DOIS LTDA" not in pagina.text  # só números de uso, nunca dados do outro escritório
    assert web.get("/escritorios").status_code == 303


def test_admin_cria_edita_e_suspende_escritorio(web, db):
    _escritorio(db, "Um", "dono@um.com.br", "11222333000181", superadmin=True)
    _entrar(web, "dono@um.com.br")
    r = web.post("/admin/escritorios", data={
        "_csrf": _token(web), "nome": "Contabilidade Nova", "documento": "06.990.590/0001-23",
        "dono_nome": "Maria Silva", "dono_email": "maria@nova.com.br", "plano": "inicial",
        "max_empresas": "5", "max_usuarios": "2"})
    assert r.status_code == 200 and "/senha/" in r.text  # sem servidor de e-mail: o link aparece na tela
    novo = db.scalar(select(Tenant).where(Tenant.nome == "Contabilidade Nova"))
    assert (novo.plano, novo.max_empresas, novo.max_usuarios) == ("inicial", 5, 2)
    dona = db.scalar(select(Usuario).where(Usuario.email == "maria@nova.com.br"))
    assert dona.tenant_id == novo.id and dona.papel == "dono" and not dona.superadmin

    # e-mail repetido é recusado (um e-mail pertence a um só escritório)
    r = web.post("/admin/escritorios", data={"_csrf": _token(web), "nome": "Outro", "dono_nome": "Maria",
                                             "dono_email": "maria@nova.com.br"})
    assert r.status_code == 400

    r = web.post(f"/admin/escritorios/{novo.id}", data={
        "_csrf": _token(web), "nome": "Contabilidade Nova", "plano": "completo", "max_empresas": "50",
        "max_usuarios": "0", "email_avisos": "avisos@nova.com.br", "observacoes": "Cliente desde dezembro."})
    assert r.status_code == 303
    db.expire_all()
    novo = db.get(Tenant, novo.id)
    assert (novo.plano, novo.max_empresas, novo.email_avisos) == ("completo", 50, "avisos@nova.com.br")

    db.add(Sessao(token_hash="s" * 64, usuario_id=dona.id, csrf="c" * 32, ip="127.0.0.1", user_agent="x",
                  expira_em=novo.criado_em.replace(year=2099)))
    db.commit()
    assert web.post(f"/admin/escritorios/{novo.id}/situacao", data={"_csrf": _token(web)}).status_code == 303
    db.expire_all()
    assert not db.get(Tenant, novo.id).ativo
    assert db.scalar(select(Sessao).where(Sessao.usuario_id == dona.id)) is None
    assert web.post(f"/admin/escritorios/{novo.id}/situacao",
                    data={"_csrf": _token(web), "ativo": "1"}).status_code == 303
    db.expire_all()
    assert db.get(Tenant, novo.id).ativo
    # o próprio escritório não pode ser suspenso por engano
    meu = db.scalar(select(Usuario).where(Usuario.email == "dono@um.com.br")).tenant_id
    web.post(f"/admin/escritorios/{meu}/situacao", data={"_csrf": _token(web)})
    db.expire_all()
    assert db.get(Tenant, meu).ativo


def test_configuracoes_do_escritorio(web, db):
    t, _, _ = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _usuario(db, t, "gerente@um.com.br", "gerente")
    _usuario(db, t, "adm@um.com.br", "admin")
    _entrar(web, "gerente@um.com.br")
    assert web.get("/escritorio").status_code == 403
    assert web.get("/usuarios").status_code == 200 and web.get("/atividade").status_code == 200
    assert web.get("/integracoes").status_code == 403
    web.cookies.clear()
    _entrar(web, "adm@um.com.br")
    assert web.get("/escritorio").status_code == 200
    r = web.post("/escritorio", data={"_csrf": _token(web), "nome": "Escritório Um", "email_avisos": "fiscal@um.com.br",
                                      "telefone": "(79) 3431-0000"})
    assert r.status_code == 303
    db.expire_all()
    t = db.get(Tenant, t.id)
    assert (t.nome, t.email_avisos, t.telefone) == ("Escritório Um", "fiscal@um.com.br", "(79) 3431-0000")
    assert web.post("/escritorio", data={"_csrf": _token(web), "nome": "X", "email_avisos": "errado"}).status_code == 303
    db.expire_all()
    assert db.get(Tenant, t.id).email_avisos == "fiscal@um.com.br"
    assert web.post("/escritorio/duas-etapas", data={"_csrf": _token(web), "exigir": "1"}).status_code == 403


def test_limite_de_usuarios_do_plano(web, db):
    t, _, _ = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    t.max_usuarios = 2
    db.commit()
    _entrar(web, "dono@um.com.br")
    dados = {"nome": "Pessoa Nova", "papel": "operador"}
    assert web.post("/usuarios", data={"_csrf": _token(web), "email": "a@um.com.br", **dados}).status_code in (200, 303)
    web.post("/usuarios", data={"_csrf": _token(web), "email": "b@um.com.br", **dados})
    db.expire_all()
    assert db.scalar(select(Usuario).where(Usuario.email == "a@um.com.br")) is not None
    assert db.scalar(select(Usuario).where(Usuario.email == "b@um.com.br")) is None


def test_gerente_e_equipe_tem_acessos_diferentes(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _usuario(db, t, "gerente@um.com.br", "gerente")
    _usuario(db, t, "equipe@um.com.br", "operador")
    _entrar(web, "equipe@um.com.br")
    assert web.get("/empresas/nova").status_code == 403
    assert web.get("/usuarios").status_code == 403
    assert web.get("/notas/enviar").status_code == 200
    web.cookies.clear()
    _entrar(web, "gerente@um.com.br")
    assert web.get("/empresas/nova").status_code == 200
    r = web.post("/empresas/nova", data={"_csrf": _token(web), "documento": "06990590000123",
                                         "razao_social": "NOVA SA", "uf": "SE"})
    assert r.status_code == 303
    assert db.scalar(select(Empresa).where(Empresa.documento == "06990590000123")) is not None
    # gerente cria equipe, mas não cria administrador nem exclui empresa
    assert web.post("/usuarios", data={"_csrf": _token(web), "nome": "Outro Adm", "email": "x@um.com.br",
                                       "papel": "admin"}).status_code == 403
    assert web.post(f"/empresas/{e.id}/excluir", data={"_csrf": _token(web)}).status_code == 403
