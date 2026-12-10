"""Captura (situação e histórico das consultas), avisos e rotinas periódicas."""

from datetime import timedelta

from sqlalchemy import func, select

from synote.db import agora
from synote.models import (Alerta, Auditoria, Certificado, ChavePendente, ConsultaLog, ControleNSU, Empresa,
                           Importacao, SerieSaida, Tenant)
from synote.services import rotinas
from synote.services import usuarios as svc
from synote.web.rotas import monitor
from tests.test_web import SENHA, _entrar, _escritorio, _token, _usuario, web  # noqa: F401


def _empresa(db, t, cnpj, nome, **campos):
    e = Empresa(tenant_id=t.id, documento=cnpj, razao_social=nome, uf="SE", **campos)
    db.add(e)
    db.flush()
    return e


def _controle(db, e, servico="nfe", cstat="137", minutos=5, erros=0, total=0, motivo=None):
    """Cursor de um serviço; ``minutos=None`` = nunca consultou."""
    c = ControleNSU(tenant_id=e.tenant_id, empresa_id=e.id, servico=servico, ultimo_cstat=cstat,
                    ultimo_motivo=motivo, erros_seguidos=erros, total_docs=total,
                    ultima_consulta_em=agora() - timedelta(minutes=minutos) if minutos is not None else None,
                    proxima_consulta_em=agora() + timedelta(minutes=60))
    db.add(c)
    return c


def _em_dia(db, e):
    for servico in ("nfe", "cte", "nfse"):
        _controle(db, e, servico, "ok" if servico == "nfse" else "137", total=10)


def _consulta(db, e, servico="nfe", ok=True, cstat="137", mensagem="Captura em dia.", novos=0, dias=0, **campos):
    c = ConsultaLog(tenant_id=e.tenant_id, empresa_id=e.id, servico=servico, ok=ok, cstat=cstat,
                    mensagem=mensagem, novos=novos, iniciado_em=agora() - timedelta(days=dias), **campos)
    db.add(c)
    return c


def _aviso(db, t, chave, mensagem, empresa=None, severidade="aviso", resolvido=False):
    a = Alerta(tenant_id=t.id, empresa_id=empresa.id if empresa else None, tipo="captura", severidade=severidade,
               mensagem=mensagem, chave_unica=chave, resolvido=resolvido)
    db.add(a)
    return a


def _certificado(db, t, documento, dias=200):
    c = Certificado(tenant_id=t.id, titular="TITULAR", documento=documento, serial="1", fingerprint=f"fp{documento}{dias}",
                    valido_de=agora() - timedelta(days=30), valido_ate=agora() + timedelta(days=dias),
                    pfx_cifrado=b"x", senha_cifrada=b"x")
    db.add(c)
    return c


# ---------------- regras de situação ----------------

def test_situacao_de_cada_servico():
    emp = Empresa(documento="11222333000181", razao_social="X", uf="SE", ativo=True, capt_saida=True)
    parada = Empresa(documento="11222333000181", razao_social="X", uf="SE", ativo=False, capt_saida=True)
    ok = ControleNSU(servico="nfe", ultimo_cstat="137", ultima_consulta_em=agora(), erros_seguidos=0)
    sit = monitor.situacao_servico
    assert sit(emp, False, ok, True) == "desligada"
    assert sit(parada, False, ok, True) == "desligada"  # desligada vem antes de inativa
    assert sit(parada, True, ok, True) == "inativa"
    assert sit(emp, True, ControleNSU(ultimo_cstat="cert", erros_seguidos=0), True) == "sem_certificado"
    assert sit(emp, True, ok, False) == "sem_certificado"
    assert sit(emp, True, None, False) == "sem_certificado"
    assert sit(emp, True, ControleNSU(ultimo_cstat="rede", erros_seguidos=1, ultima_consulta_em=agora()), True) == "erro"
    assert sit(emp, True, ControleNSU(ultimo_cstat="589", erros_seguidos=2, ultima_consulta_em=agora()), True) == "erro"
    assert sit(emp, True, None, True) == "aguardando"
    assert sit(emp, True, ControleNSU(ultimo_cstat=None, erros_seguidos=0), True) == "aguardando"
    assert sit(emp, True, ok, True) == "em_dia"
    assert sit(emp, True, ControleNSU(ultimo_cstat="656", ultima_consulta_em=agora(), erros_seguidos=0), True) == "em_dia"

    saidas = monitor.situacao_saidas
    serie = SerieSaida(modelo="55", serie=1, ativo=True, ultima_varredura_em=agora())
    nova = SerieSaida(modelo="55", serie=2, ativo=True)
    sem_saida = Empresa(documento="1", razao_social="X", uf="SE", ativo=True, capt_saida=False)
    assert saidas(sem_saida, [], [serie], 0, True)[0] == "desligada"
    assert saidas(parada, [], [serie], 0, True)[0] == "inativa"
    assert saidas(emp, [], [], 0, True)[0] == "sem_serie"
    assert saidas(emp, [], [SerieSaida(modelo="55", serie=3, ativo=False)], 0, True)[0] == "sem_serie"
    assert saidas(emp, [], [serie], 0, False)[0] == "sem_certificado"
    assert saidas(emp, [ControleNSU(servico="sc", ultimo_cstat="cert", erros_seguidos=0)], [], 0, True)[0] == "sem_certificado"
    assert saidas(emp, [ControleNSU(servico="sc", ultimo_cstat="rede", erros_seguidos=3)], [serie], 0, True)[0] == "erro"
    assert saidas(emp, [], [nova], 0, True)[0] == "aguardando"
    assert saidas(emp, [ControleNSU(servico="spnfce", erros_seguidos=0)], [], 0, True)[0] == "aguardando"
    codigo, detalhe = saidas(emp, [ControleNSU(servico="sc", ultimo_cstat="117", ultima_consulta_em=agora(),
                                               erros_seguidos=0)], [serie, nova], 4, True)
    assert codigo == "em_dia" and "2 séries" in detalhe and "SEF/SC" in detalhe and "4 aguardando XML" in detalhe

    # a situação da empresa é a pior entre os serviços ligados
    assert monitor.situacao_geral(emp, ["em_dia", "aguardando", "desligada"]) == "aguardando"
    assert monitor.situacao_geral(emp, ["em_dia", "erro", "sem_certificado"]) == "sem_certificado"
    assert monitor.situacao_geral(emp, ["desligada", "sem_serie"]) == "desligada"
    assert monitor.situacao_geral(parada, ["inativa", "desligada"]) == "inativa"


def test_resposta_da_sefaz_em_texto_amigavel():
    r = monitor.resposta_amigavel
    assert r("137", "Nenhum documento localizado") == "Nenhum documento novo."
    assert r("138", "Documento localizado") == "Documentos localizados."
    assert "aguardar 1 hora" in r("656", "Rejeicao: Consumo Indevido")
    assert r("cert", "EMPRESA X: sem certificado digital válido.") == "Sem certificado digital válido."
    assert r("cert", "Certificado: senha incorreta") == "Certificado: senha incorreta"
    assert r("rede", "HTTPSConnectionPool(host=...)").startswith("Falha de comunicação com a SEFAZ")
    assert r("ok", "Nenhum documento novo.") == "Nenhum documento novo."
    assert r("117", "x", "sc") == "Nenhum documento novo." and r("117", "Outro motivo") == "117 — Outro motivo"
    assert r("593", "") != "" and r("999", "Rejeição qualquer") == "999 — Rejeição qualquer"
    assert r("999", None) == "Código 999." and r(None, None) == "Ainda não consultada."


def _cenario(db):
    """Um escritório com uma empresa em cada situação."""
    t, dono, em_dia = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    em_dia.razao_social = "ALFA EM DIA LTDA"
    _em_dia(db, em_dia)
    com_erro = _empresa(db, t, "45997418000153", "BETA COM ERRO LTDA")
    _controle(db, com_erro, "nfe", "rede", erros=2, motivo="timeout")
    _controle(db, com_erro, "cte", "137", minutos=30)
    _controle(db, com_erro, "nfse", "ok", minutos=30)
    sem_cert = _empresa(db, t, "11444777000161", "GAMA SEM CERTIFICADO LTDA")
    _controle(db, sem_cert, "nfe", "cert", minutos=None, motivo="GAMA: sem certificado digital válido.")
    aguardando = _empresa(db, t, "06990590000123", "DELTA AGUARDANDO LTDA")
    inativa = _empresa(db, t, "33000167000101", "EPSILON INATIVA LTDA", ativo=False)
    _em_dia(db, inativa)
    desligada = _empresa(db, t, "60746948000112", "ZETA DESLIGADA LTDA", capt_nfe=False, capt_cte=False,
                         capt_nfse=False, capt_saida=False)
    db.commit()
    return t, dono, {"em_dia": em_dia, "erro": com_erro, "sem_certificado": sem_cert, "aguardando": aguardando,
                     "inativa": inativa, "desligada": desligada}


def test_painel_mostra_a_situacao_de_cada_empresa(web, db):
    t, dono, emp = _cenario(db)
    db.add(SerieSaida(tenant_id=t.id, empresa_id=emp["em_dia"].id, modelo="55", serie=1, encontradas=7,
                      ultima_varredura_em=agora()))
    db.add(ChavePendente(tenant_id=t.id, empresa_id=emp["em_dia"].id, chave="3" * 44))
    _consulta(db, emp["em_dia"], novos=12)
    _consulta(db, emp["em_dia"], "pendentes", novos=5)   # XML baixado depois: não conta como nota nova
    _consulta(db, emp["em_dia"], novos=40, dias=3)        # fora das últimas 24 horas
    db.commit()

    linhas = {l["e"].id: l for l in monitor._linhas(db, dono)}
    for situacao, e in emp.items():
        assert linhas[e.id]["geral"] == situacao, situacao
    alfa = linhas[emp["em_dia"].id]
    assert [s["codigo"] for s in alfa["selos"]] == ["em_dia"] * 4
    assert alfa["total"] == 37 and alfa["selos"][3]["nota"] == "1 aguardando XML"
    assert alfa["ultima"] is not None and alfa["proxima"] is not None and not alfa["proxima_ja"]
    assert linhas[emp["erro"].id]["resposta"].startswith("NF-e: Falha de comunicação com a SEFAZ")
    assert [s["codigo"] for s in linhas[emp["erro"].id]["selos"]] == ["erro", "em_dia", "em_dia", "sem_serie"]
    assert linhas[emp["sem_certificado"].id]["resposta"] == "NF-e: Sem certificado digital válido."
    assert linhas[emp["aguardando"].id]["ultima"] is None
    assert not linhas[emp["inativa"].id]["pode_buscar"] and not linhas[emp["desligada"].id]["pode_buscar"]

    _entrar(web, "dono@um.com.br")
    pagina = web.get("/capturas")
    assert pagina.status_code == 200 and 'content="Hesley"' in pagina.text
    for nome in ("ALFA EM DIA", "BETA COM ERRO", "GAMA SEM CERTIFICADO", "DELTA AGUARDANDO", "EPSILON INATIVA",
                 "ZETA DESLIGADA", "Em dia", "Com erro", "Sem certificado", "Aguardando", "Inativa", "Desligada",
                 "Buscar todas", "Nenhum documento novo.", "1 aguardando XML", 'href="/capturas/historico"'):
        assert nome in pagina.text, nome
    # indicador: só as 12 notas trazidas pela consulta das últimas 24 horas
    assert "<span>Notas em 24 horas</span><b>12</b>" in pagina.text
    for situacao, e in emp.items():
        if situacao in ("inativa", "desligada"):
            continue
        filtrada = web.get(f"/capturas?situacao={situacao}").text
        for outra, o in emp.items():
            assert (o.razao_social in filtrada) == (outra == situacao), (situacao, outra)
    assert "BETA COM ERRO" in web.get("/capturas?busca=45.997.418").text
    busca = web.get("/capturas?busca=gama").text
    assert "GAMA SEM CERTIFICADO" in busca and "ALFA EM DIA" not in busca
    assert "Nenhuma empresa com esses filtros" in web.get("/capturas?busca=inexistente").text
    assert "ALFA EM DIA" in web.get("/capturas?situacao=invalida").text  # filtro desconhecido é ignorado


def test_sem_certificado_valido_fora_do_modo_simulado(db, monkeypatch):
    t, dono, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _em_dia(db, e)
    filial = _empresa(db, t, "11222333000262", "FILIAL LTDA")
    _em_dia(db, filial)
    outra = _empresa(db, t, "45997418000153", "OUTRA LTDA")
    _em_dia(db, outra)
    db.commit()
    monkeypatch.setattr(monitor, "_sem_exigir_certificado", lambda: False)
    assert {l["geral"] for l in monitor._linhas(db, dono)} == {"sem_certificado"}
    _certificado(db, t, "11222333000181")                 # vale para a matriz e para a filial (mesma raiz)
    _certificado(db, t, "45997418000153", dias=-2)        # vencido
    db.commit()
    situacoes = {l["e"].id: l for l in monitor._linhas(db, dono)}
    assert situacoes[e.id]["geral"] == "em_dia" and situacoes[filial.id]["geral"] == "em_dia"
    assert situacoes[outra.id]["geral"] == "sem_certificado" and not situacoes[outra.id]["pode_buscar"]


# ---------------- buscar agora ----------------

def test_buscar_agora_respeita_o_intervalo_e_audita(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _controle(db, e, "nfe", "137", minutos=5)              # consultada há 5 minutos: precisa aguardar
    _controle(db, e, "nfse", "rede", minutos=5, erros=1)   # com erro: pode tentar já
    serie = SerieSaida(tenant_id=t.id, empresa_id=e.id, modelo="55", serie=1,
                       proxima_varredura_em=agora() + timedelta(hours=5))
    db.add(serie)
    e2 = _empresa(db, t, "45997418000153", "SEGUNDA LTDA", capt_cte=False, capt_nfse=False)
    parada = _empresa(db, t, "11444777000161", "PARADA LTDA", ativo=False)
    db.commit()
    _usuario(db, t, "equipe@um.com.br", "operador")
    _entrar(web, "equipe@um.com.br")
    tok = _token(web)

    r = web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(e.id)})
    assert r.status_code == 303 and r.headers["location"] == "/capturas"
    aviso = web.get("/capturas").text
    assert "3 buscas iniciadas." in aviso and "1 busca aguarda o intervalo de 1 hora da SEFAZ." in aviso
    db.expire_all()
    controles = {c.servico: c for c in db.scalars(select(ControleNSU).where(ControleNSU.empresa_id == e.id))}
    assert controles["nfe"].proxima_consulta_em > agora() + timedelta(minutes=30)   # não antecipou
    assert controles["cte"].proxima_consulta_em <= agora() and controles["nfse"].proxima_consulta_em <= agora()
    assert db.get(SerieSaida, serie.id).proxima_varredura_em <= agora()
    registro = db.scalar(select(Auditoria).where(Auditoria.acao == "captura.buscar"))
    assert registro.alvo == f"empresa:{e.id}" and registro.detalhes == {"iniciadas": 3, "aguardando": 1,
                                                                        "sem_certificado": 0}
    assert db.scalar(select(func.count(ControleNSU.id)).where(ControleNSU.empresa_id == e2.id)) == 0

    # todas: a segunda empresa entra; a inativa fica de fora
    assert web.post("/capturas/buscar", data={"_csrf": tok}).status_code == 303
    aviso = web.get("/capturas").text
    assert "4 buscas iniciadas." in aviso and "1 busca aguarda o intervalo de 1 hora da SEFAZ." in aviso
    db.expire_all()
    assert db.scalar(select(ControleNSU.servico).where(ControleNSU.empresa_id == e2.id)) == "nfe"
    assert db.scalar(select(func.count(ControleNSU.id)).where(ControleNSU.empresa_id == parada.id)) == 0
    assert db.scalar(select(Auditoria.alvo).where(Auditoria.acao == "captura.buscar")
                     .order_by(Auditoria.id.desc())) == "todas"
    r = web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(parada.id)})
    assert r.status_code == 303 and "Esta empresa está inativa" in web.get("/capturas").text
    # entradas inválidas e formulário sem token
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": "abc"}).status_code == 404
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": "999999"}).status_code == 404
    assert web.post("/capturas/buscar", data={"empresa_id": str(e.id)}).status_code == 403


# ---------------- histórico ----------------

def test_historico_filtrado_e_paginado(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = _empresa(db, t, "45997418000153", "SEGUNDA LTDA")
    _consulta(db, e1, "nfe", novos=3, mensagem="marca-nfe-novas", duracao_ms=1500, atualizados=1, eventos=2)
    _consulta(db, e1, "cte", mensagem="marca-cte-vazia")
    _consulta(db, e2, "nfe", ok=False, cstat="rede", mensagem="marca-falha-rede")
    _consulta(db, e2, "serie", cstat=None, novos=2, mensagem="marca-serie", dias=10)
    _consulta(db, e2, "nfse", ok=False, cstat="cert", mensagem=None, dias=40)
    db.commit()
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _entrar(web, "leitor@um.com.br")

    def marcas(consulta=""):
        texto = web.get("/capturas/historico" + consulta)
        assert texto.status_code == 200, consulta
        return {m for m in ("marca-nfe-novas", "marca-cte-vazia", "marca-falha-rede", "marca-serie",
                            "Sem certificado digital válido.") if m in texto.text}

    assert len(marcas()) == 5
    pagina = web.get("/capturas/historico").text
    for trecho in ("NF-e recebidas", "Conferência de numeração", "Notas novas", "Falha de comunicação",
                   "Sem novidades", "1,5 s", "SEGUNDA LTDA"):
        assert trecho in pagina, trecho
    assert marcas(f"?empresa={e1.id}") == {"marca-nfe-novas", "marca-cte-vazia"}
    assert marcas("?servico=nfe") == {"marca-nfe-novas", "marca-falha-rede"}
    assert marcas("?servico=serie") == {"marca-serie"}
    assert marcas("?resultado=erro") == {"marca-falha-rede", "Sem certificado digital válido."}
    assert marcas("?resultado=novas") == {"marca-nfe-novas", "marca-serie"}
    assert marcas(f"?empresa={e2.id}&resultado=novas") == {"marca-serie"}
    hoje = agora().astimezone(monitor._BR).date()
    assert marcas(f"?de={hoje - timedelta(days=1)}") == {"marca-nfe-novas", "marca-cte-vazia", "marca-falha-rede"}
    assert marcas(f"?de={hoje - timedelta(days=15)}&ate={hoje - timedelta(days=5)}") == {"marca-serie"}
    assert marcas(f"?ate={hoje - timedelta(days=30)}") == {"Sem certificado digital válido."}
    # entradas inválidas são ignoradas; empresa inexistente não existe para o usuário
    assert len(marcas("?servico=xyz&resultado=zzz&de=ontem&ate=32/13/2026&pagina=abc&empresa=")) == 5
    assert web.get("/capturas/historico?empresa=abc").status_code == 404
    assert web.get("/capturas/historico?empresa=999999").status_code == 404

    for i in range(60):
        _consulta(db, e1, "cte", mensagem=f"lote-{i:02d}", dias=1)
    db.commit()
    primeira = web.get("/capturas/historico?servico=cte")
    assert primeira.text.count("lote-") == 49 and "1–50 de 61" in primeira.text
    assert "servico=cte&amp;pagina=2" in primeira.text
    assert web.get("/capturas/historico?servico=cte&pagina=2").text.count("lote-") == 11
    assert web.get("/capturas/historico?servico=cte&pagina=99").text.count("lote-") == 11  # limita à última página


# ---------------- permissões e isolamento ----------------

def test_permissoes_de_cliente_e_leitor(web, db):
    t, _, e1 = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    e2 = _empresa(db, t, "45997418000153", "SEGUNDA LTDA")
    do_escritorio = _aviso(db, t, "geral", "aviso-do-escritorio")
    da_primeira = _aviso(db, t, "a1", "aviso-da-primeira", e1)
    da_segunda = _aviso(db, t, "a2", "aviso-da-segunda", e2, "erro")
    db.commit()
    _usuario(db, t, "leitor@um.com.br", "leitor")
    _usuario(db, t, "cliente@um.com.br", "cliente", [e2.id])

    _entrar(web, "cliente@um.com.br")
    assert web.get("/capturas").status_code == 403
    assert web.get("/capturas/historico").status_code == 403
    tok = _token(web)
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(e2.id)}).status_code == 403
    avisos = web.get("/avisos")
    assert avisos.status_code == 200 and "aviso-da-segunda" in avisos.text
    assert "aviso-da-primeira" not in avisos.text and "aviso-do-escritorio" not in avisos.text
    assert "/resolver" not in avisos.text
    assert web.post(f"/avisos/{da_segunda.id}/resolver", data={"_csrf": tok}).status_code == 403
    assert web.post("/avisos/resolver-todos", data={"_csrf": tok}).status_code == 403
    web.post("/sair", data={"_csrf": tok})

    _entrar(web, "leitor@um.com.br")
    painel = web.get("/capturas")
    assert painel.status_code == 200 and "SEGUNDA LTDA" in painel.text
    assert 'action="/capturas/buscar"' not in painel.text and "Buscar todas" not in painel.text
    assert web.get("/capturas/historico").status_code == 200
    tok = _token(web)
    assert web.post("/capturas/buscar", data={"_csrf": tok}).status_code == 403
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(e1.id)}).status_code == 403
    avisos = web.get("/avisos").text
    assert all(m in avisos for m in ("aviso-do-escritorio", "aviso-da-primeira", "aviso-da-segunda"))
    assert "/resolver" not in avisos
    assert web.post(f"/avisos/{da_primeira.id}/resolver", data={"_csrf": tok}).status_code == 403
    assert web.post("/avisos/resolver-todos", data={"_csrf": tok}).status_code == 403
    db.expire_all()
    assert db.scalar(select(func.count(ControleNSU.id))) == 0
    assert not any(a.resolvido for a in (db.get(Alerta, do_escritorio.id), db.get(Alerta, da_primeira.id)))


def test_isolamento_entre_escritorios_e_empresas_permitidas(web, db):
    ta, _, ea = _escritorio(db, "Alfa", "dono@alfa.com.br", "11222333000181")
    ea2 = _empresa(db, ta, "11444777000161", "RESERVADA ALFA LTDA")
    tb, _, eb = _escritorio(db, "Beta", "dono@beta.com.br", "45997418000153")
    _em_dia(db, eb)
    _consulta(db, eb, mensagem="consulta-de-beta", novos=9)
    _consulta(db, ea, mensagem="consulta-de-alfa")
    _consulta(db, ea2, mensagem="consulta-reservada")
    aviso_b = _aviso(db, tb, "b1", "aviso-de-beta", eb)
    geral_b = _aviso(db, tb, "b2", "aviso-geral-de-beta")
    aviso_a2 = _aviso(db, ta, "a2", "aviso-reservado", ea2)
    geral_a = _aviso(db, ta, "a0", "aviso-geral-de-alfa")
    _aviso(db, ta, "a1", "aviso-de-alfa", ea)
    db.commit()
    _usuario(db, ta, "restrito@alfa.com.br", "operador", [ea.id])

    _entrar(web, "dono@alfa.com.br")
    painel = web.get("/capturas").text
    assert "EMPRESA ALFA" in painel and "EMPRESA BETA" not in painel
    assert "<span>Notas em 24 horas</span><b>0</b>" in painel
    historico = web.get("/capturas/historico").text
    assert "consulta-de-alfa" in historico and "consulta-de-beta" not in historico
    assert web.get(f"/capturas/historico?empresa={eb.id}").status_code == 404
    avisos = web.get("/avisos").text
    assert "aviso-de-alfa" in avisos and "aviso-geral-de-alfa" in avisos and "beta" not in avisos
    tok = _token(web)
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(eb.id)}).status_code == 404
    assert web.post(f"/avisos/{aviso_b.id}/resolver", data={"_csrf": tok}).status_code == 404
    assert web.post("/avisos/999999/resolver", data={"_csrf": tok}).status_code == 404
    assert web.post("/capturas/buscar", data={"_csrf": tok}).status_code == 303
    assert web.post("/avisos/resolver-todos", data={"_csrf": tok}).status_code == 303
    db.expire_all()
    # nada do outro escritório foi tocado
    assert not db.get(Alerta, aviso_b.id).resolvido and not db.get(Alerta, geral_b.id).resolvido
    assert all(c.proxima_consulta_em > agora() + timedelta(minutes=30)
               for c in db.scalars(select(ControleNSU).where(ControleNSU.tenant_id == tb.id)))
    assert db.get(Alerta, aviso_a2.id).resolvido and db.get(Alerta, geral_a.id).resolvido
    for a in (aviso_a2, geral_a):
        db.get(Alerta, a.id).resolvido = False
    db.execute(ControleNSU.__table__.delete().where(ControleNSU.tenant_id == ta.id))
    db.commit()
    web.post("/sair", data={"_csrf": tok})

    # operador com acesso restrito: só a empresa permitida, nunca os avisos do escritório
    _entrar(web, "restrito@alfa.com.br")
    painel = web.get("/capturas").text
    assert "EMPRESA ALFA" in painel and "RESERVADA ALFA" not in painel
    historico = web.get("/capturas/historico").text
    assert "consulta-de-alfa" in historico and "consulta-reservada" not in historico
    assert web.get(f"/capturas/historico?empresa={ea2.id}").status_code == 404
    avisos = web.get("/avisos").text
    assert "aviso-reservado" not in avisos and "aviso-geral-de-alfa" not in avisos
    tok = _token(web)
    assert web.post("/capturas/buscar", data={"_csrf": tok, "empresa_id": str(ea2.id)}).status_code == 404
    assert web.post(f"/avisos/{aviso_a2.id}/resolver", data={"_csrf": tok}).status_code == 404
    assert web.post(f"/avisos/{geral_a.id}/resolver", data={"_csrf": tok}).status_code == 404
    assert web.post("/capturas/buscar", data={"_csrf": tok}).status_code == 303
    assert web.post("/avisos/resolver-todos", data={"_csrf": tok}).status_code == 303
    db.expire_all()
    assert not db.get(Alerta, aviso_a2.id).resolvido and not db.get(Alerta, geral_a.id).resolvido
    assert set(db.scalars(select(ControleNSU.empresa_id).where(ControleNSU.tenant_id == ta.id))) == {ea.id}


# ---------------- avisos ----------------

def test_avisos_abertos_resolvidos_e_resolver(web, db):
    t, _, e = _escritorio(db, "Um", "dono@um.com.br", "11222333000181")
    _usuario(db, t, "equipe@um.com.br", "operador")
    _entrar(web, "equipe@um.com.br")
    vazio = web.get("/avisos")
    assert vazio.status_code == 200 and "Tudo em ordem." in vazio.text and "Resolver todos" not in vazio.text
    assert "Nenhum aviso resolvido." in web.get("/avisos?aba=resolvidos").text

    a1 = _aviso(db, t, "c1", "captura-parada", e, "erro")
    a2 = _aviso(db, t, "c2", "certificado-vencendo")
    _aviso(db, t, "c3", "aviso-antigo", e, resolvido=True)
    db.commit()
    pagina = web.get("/avisos").text
    assert "captura-parada" in pagina and "certificado-vencendo" in pagina and "aviso-antigo" not in pagina
    assert pagina.index("captura-parada") < pagina.index("certificado-vencendo")  # erros primeiro
    assert "EMPRESA UM LTDA" in pagina and "Erro" in pagina and "Atenção" in pagina and "Resolver todos" in pagina
    assert "aviso-antigo" in web.get("/avisos?aba=resolvidos").text
    tok = _token(web)
    assert web.post(f"/avisos/{a1.id}/resolver", data={"_csrf": tok}).status_code == 303
    assert web.post(f"/avisos/{a1.id}/resolver", data={}).status_code == 403  # sem token
    db.expire_all()
    assert db.get(Alerta, a1.id).resolvido and not db.get(Alerta, a2.id).resolvido
    assert db.scalar(select(Auditoria.alvo).where(Auditoria.acao == "aviso.resolver")) == f"aviso:{a1.id}"
    pagina = web.get("/avisos").text
    assert "captura-parada" not in pagina and "certificado-vencendo" in pagina
    assert "captura-parada" in web.get("/avisos?aba=resolvidos").text

    r = web.post("/avisos/resolver-todos", data={"_csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == "/avisos"
    db.expire_all()
    assert db.get(Alerta, a2.id).resolvido
    assert db.scalar(select(Auditoria.detalhes).where(Auditoria.acao == "aviso.resolver_todos")) == {"quantidade": 1}
    assert "Tudo em ordem." in web.get("/avisos").text
    assert web.post("/avisos/resolver-todos", data={"_csrf": tok}).status_code == 303  # nada a fazer
    assert db.scalar(select(func.count(Auditoria.id)).where(Auditoria.acao == "aviso.resolver_todos")) == 1


# ---------------- rotinas periódicas ----------------

def test_manutencao_apaga_historicos_antigos(db, escritorio):
    t, e = escritorio
    _consulta(db, e, mensagem="recente", dias=89)
    _consulta(db, e, mensagem="antiga", dias=91)
    db.add(Importacao(tenant_id=t.id, descricao="recente", criado_em=agora() - timedelta(days=399)))
    db.add(Importacao(tenant_id=t.id, descricao="antiga", criado_em=agora() - timedelta(days=401)))
    db.commit()
    rotinas.manutencao(db)
    db.commit()
    assert list(db.scalars(select(ConsultaLog.mensagem))) == ["recente"]
    assert list(db.scalars(select(Importacao.descricao))) == ["recente"]


def test_manutencao_envia_resumo_diario_dos_avisos(db, monkeypatch):
    com_avisos, _ = svc.criar_escritorio(db, "Com Avisos", "Ana", "ana@a.com.br", SENHA)
    sem_email, _ = svc.criar_escritorio(db, "Sem Email", "Bia", "bia@b.com.br", SENHA)
    em_ordem, _ = svc.criar_escritorio(db, "Em Ordem", "Caio", "caio@c.com.br", SENHA)
    desativado, _ = svc.criar_escritorio(db, "Desativado", "Davi", "davi@d.com.br", SENHA)
    com_avisos.email_avisos, em_ordem.email_avisos = "avisos@a.com.br", "avisos@c.com.br"
    desativado.email_avisos, desativado.ativo = "avisos@d.com.br", False
    _aviso(db, com_avisos, "x1", "certificado vence em 5 dias")
    _aviso(db, com_avisos, "x2", "captura parada da empresa X", severidade="erro")
    _aviso(db, com_avisos, "x3", "já resolvido", resolvido=True)
    _aviso(db, sem_email, "y1", "aviso sem destinatário")
    _aviso(db, em_ordem, "z1", "resolvido", resolvido=True)
    _aviso(db, desativado, "w1", "aviso de escritório desativado")
    db.commit()
    enviados = []

    def duble(para, assunto, corpo):
        enviados.append((para, assunto, corpo))
        return True

    monkeypatch.setattr(svc, "enviar_email", duble)
    monkeypatch.setattr(svc, "email_configurado", lambda: False)
    rotinas.manutencao(db)
    db.commit()
    assert enviados == []  # sem servidor de e-mail configurado, nada sai

    monkeypatch.setattr(svc, "email_configurado", lambda: True)
    rotinas.manutencao(db)
    db.commit()
    assert [x[0] for x in enviados] == ["avisos@a.com.br"]
    _, assunto, corpo = enviados[0]
    assert assunto == "Synote: 2 avisos em aberto"
    assert "Com Avisos tem 2 avisos em aberto" in corpo and "já resolvido" not in corpo
    assert corpo.index("captura parada") < corpo.index("certificado vence")  # erros primeiro
    assert "/avisos" in corpo and corpo.rstrip().endswith("Synote")
    registro = db.scalar(select(Auditoria).where(Auditoria.acao == "avisos.email"))
    assert registro.tenant_id == com_avisos.id and registro.detalhes == {"avisos": 2}

    rotinas.manutencao(db)   # uma hora depois: ainda dentro das 20 horas
    db.commit()
    assert len(enviados) == 1
    registro.em = agora() - timedelta(hours=21)
    db.commit()
    rotinas.manutencao(db)
    db.commit()
    assert len(enviados) == 2
    assert db.scalar(select(func.count(Auditoria.id)).where(Auditoria.acao == "avisos.email")) == 2

    # falha no envio não conta como enviado; endereço inválido é ignorado
    for r in db.scalars(select(Auditoria).where(Auditoria.acao == "avisos.email")):
        r.em = agora() - timedelta(hours=30)
    db.commit()
    monkeypatch.setattr(svc, "enviar_email", lambda *a: False)
    rotinas.manutencao(db)
    db.commit()
    assert db.scalar(select(func.count(Auditoria.id)).where(Auditoria.acao == "avisos.email")) == 2
    monkeypatch.setattr(svc, "enviar_email", duble)
    db.get(Tenant, com_avisos.id).email_avisos = "avisos@a.com.br\nBcc: outro@x.com"
    db.commit()
    rotinas.manutencao(db)
    db.commit()
    assert len(enviados) == 2
