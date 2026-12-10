"""Download do XML das notas emitidas no portal da SVRS (sem acesso à rede)."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from synote.config import get_settings
from synote.db import agora, aware
from synote.fiscal import chave as ch
from synote.fiscal import gateway, svrs_portal
from synote.fiscal.simulador import GatewaySimulado, _nfe_xml
from synote.models import Alerta, ChavePendente, ConsultaLog, Documento
from tests.conftest import gerar_pfx


class _Portal(GatewaySimulado):
    """Simulador com contadores; ``acao`` decide a resposta do portal."""

    acao = "ok"
    downloads = 0
    dist = 0

    def svrs_xml(self, chave):
        type(self).downloads += 1
        acao = type(self).acao
        if acao == "captcha":
            raise svrs_portal.DesafioHumano("O portal da SVRS pediu verificação humana (marcador: hcaptcha).")
        if acao == "429":
            raise svrs_portal.BloqueioPortal("O portal da SVRS recusou o acesso (HTTP 429).")
        k = ch.decompor(chave)
        if acao == "outra_chave":
            chave = ch.montar("SE", k.aamm, k.cnpj, k.modelo, k.serie, k.numero + 500, "1", 12345678)
        elif acao == "outro_cnpj":
            chave = ch.montar("SE", k.aamm, "45997418000153", k.modelo, k.serie, k.numero, "1", 12345678)
        return super().svrs_xml(chave)

    def dist_chave(self, documento, uf, chave):
        type(self).dist += 1
        return super().dist_chave(documento, uf, chave)


@pytest.fixture()
def portal(db, escritorio):
    from synote.services import certificados

    t, e = escritorio
    certificados.salvar(db, t.id, gerar_pfx(), "senha-teste")  # A1 da própria empresa
    db.commit()
    _Portal.acao, _Portal.downloads, _Portal.dist = "ok", 0, 0
    gateway.definir_fabrica(lambda cert: _Portal(cert))
    yield t, e
    gateway.definir_fabrica(None)


def _pendentes_de(db, e, modelo="55", uf="SE", quantos=6):
    for n in range(1, quantos + 1):
        db.add(ChavePendente(tenant_id=e.tenant_id, empresa_id=e.id, origem="saida",
                             chave=ch.montar(uf, "2612", e.documento, modelo, 1, 200 + n, "1", 10000000 + n)))
    db.commit()


def _pend(db, e):
    db.expire_all()
    return list(db.scalars(select(ChavePendente).where(ChavePendente.empresa_id == e.id)))


def test_download_grava_xml_e_tira_a_chave_da_fila(db, portal):
    from synote.services import saida

    t, e = portal
    base = ch.montar("SE", "2612", e.documento, "55", 1, 100, "1", 11111111)
    saida.configurar_serie(db, e, chave=base)
    db.commit()
    saida.varrer_empresa(db, e)  # localização por série: notas "Sem XML" e chaves pendentes
    r = saida.baixar_pendentes(db, e, maximo=4)
    assert r["portal"]["baixadas"] == 4 and _Portal.downloads == 4 and _Portal.dist == 0
    pend = _pend(db, e)
    assert sum(1 for p in pend if p.resolvida) == 4
    completos = db.scalars(select(Documento).where(Documento.empresa_id == e.id, Documento.completo.is_(True))).all()
    assert len(completos) == 4 and all(d.operacao == "saida" and d.papel == "emitente" for d in completos)


def test_modelo_65_nfce(db, portal):
    from synote.services import saida

    t, e = portal
    _pendentes_de(db, e, modelo="65", quantos=2)
    r = saida.baixar_pendentes(db, e)
    assert r["portal"]["baixadas"] == 2
    docs = db.scalars(select(Documento).where(Documento.empresa_id == e.id)).all()
    assert len(docs) == 2 and all(d.tipo == "nfce" and d.completo for d in docs)


@pytest.mark.parametrize("acao", ["outra_chave", "outro_cnpj"])
def test_xml_de_outra_nota_e_recusado(db, portal, acao):
    from synote.services import saida

    t, e = portal
    _pendentes_de(db, e, quantos=1)
    _Portal.acao = acao
    r = saida.baixar_pendentes(db, e)
    assert r["portal"]["tentadas"] == 1 and r["portal"]["baixadas"] == 0
    p = _pend(db, e)[0]
    assert not p.resolvida and "descartado" in p.ultimo_status
    assert db.scalar(select(Documento.id).where(Documento.empresa_id == e.id)) is None


def test_captcha_suspende_avisa_e_nao_insiste(db, portal):
    from synote.services import saida
    from synote.services.svrs import AVISO_DESAFIO

    t, e = portal
    _pendentes_de(db, e, quantos=5)
    _Portal.acao = "captcha"
    r = saida.baixar_pendentes(db, e)
    assert r["portal"]["tentadas"] == 1 and _Portal.downloads == 1
    alerta = db.scalar(select(Alerta).where(Alerta.tenant_id == t.id, Alerta.chave_unica == f"svrs:{e.id}"))
    assert alerta is not None and AVISO_DESAFIO in alerta.mensagem
    pend = _pend(db, e)
    assert all(aware(p.proxima_tentativa_em) > agora() + timedelta(hours=23) for p in pend)
    # mesmo forçando uma nova rodada, o canal continua suspenso e o portal não é chamado
    for p in pend:
        p.proxima_tentativa_em = None
    db.commit()
    saida.baixar_pendentes(db, e)
    assert _Portal.downloads == 1 and _Portal.dist == 0


def test_429_pausa_por_6_horas(db, portal):
    from synote.services import saida

    t, e = portal
    _pendentes_de(db, e, quantos=3)
    _Portal.acao = "429"
    r = saida.baixar_pendentes(db, e)
    assert r["portal"]["cstat"] == "bloqueio" and _Portal.downloads == 1
    prox = [aware(p.proxima_tentativa_em) for p in _pend(db, e)]
    assert all(agora() + timedelta(hours=5) < x <= agora() + timedelta(hours=6, minutes=1) for x in prox)


def test_limite_por_hora(db, portal, monkeypatch):
    from synote.services import saida

    t, e = portal
    monkeypatch.setattr(get_settings(), "svrs_downloads_por_hora", 3)
    _pendentes_de(db, e, quantos=6)
    assert saida.baixar_pendentes(db, e)["portal"]["baixadas"] == 3
    for p in _pend(db, e):
        p.proxima_tentativa_em = None
    db.commit()
    r = saida.baixar_pendentes(db, e)
    assert r["portal"]["tentadas"] == 0 and "Limite" in r["portal"]["motivo"] and _Portal.downloads == 3


def test_uf_fora_da_svrs_nao_usa_o_canal(db, portal):
    from synote.services import saida

    t, e = portal
    e.uf = "BA"
    _pendentes_de(db, e, uf="BA", modelo="55", quantos=2)  # NF-e da BA: autorizador próprio
    saida.baixar_pendentes(db, e)
    assert _Portal.downloads == 0 and _Portal.dist == 1


def test_opcao_desligada(db, portal, monkeypatch):
    from synote.services import saida

    t, e = portal
    monkeypatch.setattr(get_settings(), "svrs_download", False)
    _pendentes_de(db, e, quantos=1)
    saida.baixar_pendentes(db, e)
    assert _Portal.downloads == 0 and _Portal.dist == 1


def test_sem_certificado_proprio(db, escritorio):
    from synote.services import saida

    t, e = escritorio  # sem certificado: segue o caminho antigo
    _Portal.downloads = 0
    gateway.definir_fabrica(lambda cert: _Portal(cert))
    try:
        _pendentes_de(db, e, quantos=1)
        saida.baixar_pendentes(db, e)
        assert _Portal.downloads == 0
    finally:
        gateway.definir_fabrica(None)


def test_worker_registra_a_rodada(db, portal):
    from synote import worker

    t, e = portal
    _pendentes_de(db, e, quantos=2)
    worker._executar_pendentes(e.id)
    log = db.scalar(select(ConsultaLog).where(ConsultaLog.empresa_id == e.id, ConsultaLog.servico == "svrs"))
    assert log is not None and log.ok and log.novos == 2


# ---------------- cliente da página (transporte falso) ----------------

class _Resp:
    def __init__(self, status=200, corpo=b"", headers=None):
        self.status_code, self.content, self.headers = status, corpo, headers or {}

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")


class _Transporte:
    def __init__(self, respostas):
        self.respostas, self.chamadas = list(respostas), []

    def requisitar(self, metodo, url, timeout=None, **kw):
        self.chamadas.append((metodo, url, kw))
        return self.respostas.pop(0)


_FORM = (b'<html><body><form id="frmDownloadXmlDfe" method="post" action="/NFCESSL/DownloadXMLDFe">'
         b'<input type="hidden" name="__RequestVerificationToken" value="abc"/>'
         b'<input name="ChaveAcessoDfe"/><button type="submit">Consultar</button></form></body></html>')
_RESULTADO = (b'<html><body><form method="post" action="/NFCESSL/DownloadXMLDFe/Exportar">'
              b'<input type="hidden" name="Chave" value="x"/><button id="btnExportar">Exportar</button>'
              b'</form></body></html>')


def _cliente(respostas):
    tr = _Transporte(respostas)
    return svrs_portal.ClientePortalSVRS(tr, intervalo=0, dormir=lambda s: None), tr


def test_cliente_fluxo_completo():
    cnpj = "11222333000181"
    chave = ch.montar("SE", "2612", cnpj, "65", 1, 5, "1", 12345678)
    xml = _nfe_xml(chave, (cnpj, "EMPRESA", "SE"), "45997418000153", "CLIENTE", "SE", 10.0, agora())
    cli, tr = _cliente([_Resp(200, _FORM), _Resp(200, _RESULTADO), _Resp(200, xml)])
    assert cli.baixar(chave) == xml
    assert tr.chamadas[1][2]["data"]["ChaveAcessoDfe"] == chave
    assert tr.chamadas[1][2]["data"]["__RequestVerificationToken"] == "abc"
    assert tr.chamadas[2][1].endswith("/Exportar")
    svrs_portal.validar_xml(xml, chave, cnpj)
    with pytest.raises(svrs_portal.XMLRecusado):
        svrs_portal.validar_xml(xml, chave, "45997418000153")


@pytest.mark.parametrize("resposta", [
    _Resp(200, b'<html><div class="h-captcha" data-sitekey="x"></div></html>'),
    _Resp(200, b'<html><script src="https://www.google.com/recaptcha/api.js"></script></html>'),
    _Resp(302, b"", {"Location": "https://sso.acesso.gov.br/login?client_id=x"}),
])
def test_cliente_para_diante_de_captcha(resposta):
    chave = ch.montar("SE", "2612", "11222333000181", "55", 1, 5, "1", 12345678)
    cli, tr = _cliente([resposta])
    with pytest.raises(svrs_portal.DesafioHumano):
        cli.baixar(chave)
    assert len(tr.chamadas) == 1  # não segue adiante nem tenta de novo


@pytest.mark.parametrize("status", [403, 429])
def test_cliente_bloqueio_http(status):
    chave = ch.montar("SE", "2612", "11222333000181", "55", 1, 5, "1", 12345678)
    cli, tr = _cliente([_Resp(status)])
    with pytest.raises(svrs_portal.BloqueioPortal):
        cli.baixar(chave)
    assert len(tr.chamadas) == 1


def test_cliente_certificado_recusado():
    chave = ch.montar("SE", "2612", "11222333000181", "55", 1, 5, "1", 12345678)
    cli, _ = _cliente([_Resp(302, b"", {"Location": "/Erro/Forbidden"})])
    with pytest.raises(svrs_portal.CertificadoRecusado):
        cli.baixar(chave)


def test_lista_unica_de_ufs_svrs():
    from synote.fiscal.ufs import autorizada_pela_svrs

    assert autorizada_pela_svrs("SE", "55") and autorizada_pela_svrs("SE", "65")
    assert not autorizada_pela_svrs("BA", "55") and autorizada_pela_svrs("BA", "65")
    assert not autorizada_pela_svrs("SP", "55") and not autorizada_pela_svrs("RS", "65")
