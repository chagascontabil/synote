"""Canais oficiais de XML completo: SEF/SC, NFC-e da SEFAZ/SP e descoberta por eventos."""

import base64
import datetime as dt
import gzip

from lxml import etree
from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal import estaduais, gateway
from synote.fiscal.distribuicao import DocDistribuido, RetornoDistribuicao
from synote.fiscal.simulador import GatewaySimulado, _nfe_xml
from synote.models import ChavePendente, ControleNSU, Documento, Empresa, Tenant
from synote.services import captura, ingestao
from synote.services import usuarios as svc

WSDL = b"""<?xml version="1.0" encoding="utf-8"?>
<wsdl:definitions xmlns:s="http://www.w3.org/2001/XMLSchema" xmlns:soap12="http://schemas.xmlsoap.org/wsdl/soap12/"
 xmlns:tns="http://exemplo.sef/ws/NfeDownload" targetNamespace="http://exemplo.sef/ws/NfeDownload"
 xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/">
 <wsdl:types><s:schema elementFormDefault="qualified" targetNamespace="http://exemplo.sef/ws/NfeDownload">
  <s:element name="nfeDownloadContab"><s:complexType><s:sequence>
   <s:element minOccurs="0" maxOccurs="1" name="nfeDadosMsg"><s:complexType mixed="true"/></s:element>
  </s:sequence></s:complexType></s:element>
 </s:schema></wsdl:types>
 <wsdl:message name="nfeDownloadContabSoapIn"><wsdl:part name="parameters" element="tns:nfeDownloadContab"/></wsdl:message>
 <wsdl:portType name="NfeDownloadSoap"><wsdl:operation name="nfeDownloadContab">
  <wsdl:input message="tns:nfeDownloadContabSoapIn"/></wsdl:operation></wsdl:portType>
 <wsdl:binding name="NfeDownloadSoap12" type="tns:NfeDownloadSoap"><wsdl:operation name="nfeDownloadContab">
  <soap12:operation soapAction="http://exemplo.sef/ws/NfeDownload/nfeDownloadContab" style="document"/>
 </wsdl:operation></wsdl:binding>
</wsdl:definitions>"""


def _empresa(db, uf, cnpj="11222333000181", escritorio=None):
    t, _ = svc.criar_escritorio(db, "Canais " + uf, "Dono", f"dono@{uf.lower()}.com.br", "Senha-forte-2026x")
    e = Empresa(tenant_id=t.id, documento=cnpj, razao_social="EMITENTE LTDA", uf=uf)
    db.add(e)
    if escritorio:
        db.add(Empresa(tenant_id=t.id, documento=escritorio, razao_social="ESCRITORIO CONTABIL", uf=uf))
        db.get(Tenant, t.id).documento = escritorio
    db.commit()
    return t, e


def _saida(e, numero, modelo="55"):
    k = ch.montar(e.uf, "2612", e.documento, modelo, 1, numero, "1", 10000000 + numero)
    return k, _nfe_xml(k, (e.documento, e.razao_social, e.uf), "45997418000153", "CLIENTE SA", e.uf, 80.0 + numero,
                       dt.datetime.now(dt.timezone.utc))


def test_contrato_soap_vem_do_wsdl():
    c = estaduais.interpretar_wsdl(WSDL, "nfeDownloadContab")
    assert c.namespace == "http://exemplo.sef/ws/NfeDownload" and c.acao.endswith("/nfeDownloadContab")
    assert c.raiz == "nfeDownloadContab" and c.parametro == "nfeDadosMsg"
    assert c.corpo("<x/>") == ('<nfeDownloadContab xmlns="http://exemplo.sef/ws/NfeDownload">'
                               "<nfeDadosMsg><x/></nfeDadosMsg></nfeDownloadContab>")
    assert estaduais.interpretar_wsdl(b"<html>negado</html>") is None


def test_sc_pedido_e_retorno():
    pedido = estaduais.sc_pedido("11.222.333/0001-81", 1, ult_nsu="15")
    raiz = etree.fromstring(pedido)
    assert raiz.tag == f"{{{estaduais.NS_SC}}}distNFeSC" and raiz.get("versao") == "2.00"
    assert [etree.QName(x).localname for x in raiz] == ["tpAmb", "verAplic", "cUF", "CNPJ", "solRel"]
    assert raiz.findtext(f".//{{{estaduais.NS_SC}}}ultNuNSU") == "15"
    assert "<solDFe><chAcesso>" in estaduais.sc_pedido("11222333000181", 1, chave="4" * 44)

    lote = (b'<loteDistNFeSC versao="2.00"><distNFeSC NSU="16" chAcesso="1"><nfeProc><NFe/></nfeProc></distNFeSC>'
            b'<distNFeSC NSU="17"><procEventoNFe><evento/></procEventoNFe></distNFeSC></loteDistNFeSC>')
    resposta = etree.fromstring(
        f'<r><retDistNFeSC xmlns="{estaduais.NS_SC}" versao="2.00"><cStat>118</cStat><xMotivo>DF-e localizados'
        f"</xMotivo><ultNuNSURet>17</ultNuNSURet><qtDfeRet>2</qtDfeRet><loteDistComp>"
        f"{base64.b64encode(gzip.compress(lote)).decode()}</loteDistComp></retDistNFeSC></r>")
    ret = estaduais.sc_interpretar(resposta)
    assert ret.cstat == "118" and ret.ult_nsu == "17"
    assert [(d.nsu, d.schema) for d in ret.docs] == [("16", "nfeProc"), ("17", "procEventoNFe")]


class _GatewayEstadual(GatewaySimulado):
    lotes: list = []
    chaves_sp: list = []
    xml_sp: dict = {}
    pedidos: list = []

    def sc_distribuicao(self, documento, ult_nsu):
        type(self).pedidos.append((documento, ult_nsu))
        novos = [d for d in type(self).lotes if int(d.nsu) > int(ult_nsu or 0)]
        if not novos:
            return RetornoDistribuicao("117", "Nenhum DF-e localizado para distribuição", ult_nsu, ult_nsu)
        return RetornoDistribuicao("118", "DF-e localizados", novos[-1].nsu, novos[-1].nsu, novos)

    def sp_nfce_chaves(self, inicio, fim=None):
        type(self).pedidos.append(("sp", inicio))
        return estaduais.ListaChavesSP("100", "Consulta realizada com sucesso", list(type(self).chaves_sp))

    def sp_nfce_xml(self, chave):
        return estaduais.XmlNFCeSP("200", "Consulta realizada com sucesso", type(self).xml_sp.get(chave))


def test_sc_baixa_emitidas_com_certificado_do_escritorio(db):
    t, e = _empresa(db, "SC", escritorio="45997418000153")
    k1, x1 = _saida(e, 10)
    k2, x2 = _saida(e, 11)
    _GatewayEstadual.lotes = [DocDistribuido("1", "nfeProc", x1), DocDistribuido("2", "nfeProc", x2)]
    _GatewayEstadual.pedidos = []
    gateway.definir_fabrica(lambda cert: _GatewayEstadual(cert))
    try:
        assert captura.agendar_estaduais(db) == 2  # a empresa e o próprio escritório
        db.commit()
        r = captura.capturar(db, e, "sc")
    finally:
        gateway.definir_fabrica(None)
    assert r["ok"] and r["novos"] == 2
    docs = list(db.scalars(select(Documento).where(Documento.empresa_id == e.id)))
    assert {d.chave for d in docs} == {k1, k2} and all(d.completo and d.operacao == "saida" for d in docs)
    c = db.scalar(select(ControleNSU).where(ControleNSU.empresa_id == e.id, ControleNSU.servico == "sc"))
    assert c.ult_nsu == "2" and c.proxima_consulta_em is not None
    # a SEF/SC exige 12 horas entre consultas depois de ficar em dia
    from synote.db import agora, aware

    assert aware(c.proxima_consulta_em) > agora() + dt.timedelta(hours=11)
    assert _GatewayEstadual.pedidos[0][0] == e.documento


def test_sc_sem_escritorio_marcado_nao_consulta(db):
    t, e = _empresa(db, "SC")
    r = captura.capturar(db, e, "sc")
    assert not r["ok"] and "escritório" in r["mensagem"]


def test_sp_nfce_lista_e_baixa_o_que_falta(db):
    t, e = _empresa(db, "SP")
    k1, x1 = _saida(e, 20, "65")
    k2, x2 = _saida(e, 21, "65")
    assert ingestao.registrar_arquivo(db, t.id, "ja.xml", x1).novos == 1  # esta já está no cofre
    db.commit()
    _GatewayEstadual.chaves_sp, _GatewayEstadual.xml_sp, _GatewayEstadual.pedidos = [k1, k2], {k1: x1, k2: x2}, []
    gateway.definir_fabrica(lambda cert: _GatewayEstadual(cert))
    try:
        r = captura.capturar(db, e, "spnfce")
    finally:
        gateway.definir_fabrica(None)
    assert r["ok"] and r["novos"] == 1
    doc = db.scalar(select(Documento).where(Documento.empresa_id == e.id, Documento.chave == k2))
    assert doc.completo and doc.tipo == "nfce" and doc.operacao == "saida"
    inicio = _GatewayEstadual.pedidos[0][1]
    assert 98 <= (dt.datetime.now() - inicio).days <= 100  # primeira busca: últimos 99 dias
    c = db.scalar(select(ControleNSU).where(ControleNSU.empresa_id == e.id, ControleNSU.servico == "spnfce"))
    assert c.ult_nsu not in ("0", None) and c.ultimo_cstat == "100"


def test_evento_recebido_revela_nota_de_saida(db):
    t, e = _empresa(db, "SE")
    k = ch.montar("SE", "2612", e.documento, "55", 1, 77, "1", 55667788)
    evento = (f'<procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.00"><evento versao="1.00">'
              f'<infEvento Id="ID210200{k}01"><cOrgao>91</cOrgao><tpAmb>1</tpAmb><CNPJ>45997418000153</CNPJ>'
              f"<chNFe>{k}</chNFe><dhEvento>2026-12-05T10:00:00-03:00</dhEvento><tpEvento>210200</tpEvento>"
              f"<nSeqEvento>1</nSeqEvento><verEvento>1.00</verEvento><detEvento versao=\"1.00\">"
              f"<descEvento>Confirmacao da Operacao</descEvento></detEvento></infEvento></evento>"
              f'<retEvento versao="1.00"><infEvento><tpAmb>1</tpAmb><cStat>135</cStat><chNFe>{k}</chNFe>'
              f"<tpEvento>210200</tpEvento><nSeqEvento>1</nSeqEvento><dhRegEvento>2026-12-05T10:00:01-03:00"
              f"</dhRegEvento><nProt>891260000000001</nProt></infEvento></retEvento></procEventoNFe>").encode()
    r = ingestao.registrar_xml(db, t.id, evento, "distdfe", e, "5")
    db.commit()
    assert r.eventos == 1 and not r.erros
    doc = db.scalar(select(Documento).where(Documento.empresa_id == e.id, Documento.chave == k))
    assert doc is not None and not doc.completo and doc.operacao == "saida" and doc.numero == 77
    assert doc.manifestacao == ""  # a manifestação é do destinatário, não da empresa
    pend = db.scalar(select(ChavePendente).where(ChavePendente.empresa_id == e.id, ChavePendente.chave == k))
    assert pend is not None and not pend.resolvida
    # evento de nota de terceiros não cria nada
    outra = ch.montar("SE", "2612", "45997418000153", "55", 1, 78, "1", 55667789)
    ingestao.registrar_xml(db, t.id, evento.replace(k.encode(), outra.encode()), "distdfe", e, "6")
    db.commit()
    assert db.scalar(select(Documento).where(Documento.chave == outra)) is None


def test_atualizacao_acrescenta_colunas_novas(tmp_path):
    """Banco de uma versão anterior ganha as colunas novas sem perder dados."""
    from sqlalchemy import Boolean, Column, Integer, String, create_engine, inspect, text

    from synote import db as banco

    motor = create_engine(f"sqlite:///{(tmp_path / 'velho.sqlite3').as_posix()}")
    with motor.begin() as con:
        con.execute(text("CREATE TABLE tenants (id INTEGER PRIMARY KEY, nome VARCHAR(200))"))
        con.execute(text("INSERT INTO tenants (id, nome) VALUES (1, 'Antigo')"))
    feitas = banco._acrescentar_colunas(motor)
    assert "tenants.documento" in feitas and "tenants.ativo" in feitas
    with motor.connect() as con:
        linha = con.execute(text("SELECT nome, ativo, max_empresas, documento FROM tenants")).one()
    assert linha[0] == "Antigo" and linha[1] in (1, True) and linha[2] == 0 and linha[3] is None
    assert banco._acrescentar_colunas(motor) == []
    motor.dispose()
