"""PDF auxiliar, integração com o Domínio (API e pasta) e agente local — tudo sem rede."""

import base64
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import time
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

from synote.fiscal import chave as ch

BR = dt.timezone(dt.timedelta(hours=-3))
CNPJ = "11222333000181"
CLIENTE = "45997418000153"
FORNECEDOR = "60746948000112"
# 30/11 às 23h30 em Brasília já é 01/12 em UTC: a pasta tem de ser a de novembro
EMISSAO = dt.datetime(2026, 11, 30, 23, 30, tzinfo=BR)


# ---------------- XML de apoio ----------------

def _nfe_saida(numero=555, modelo="55"):
    from synote.fiscal.simulador import _nfe_xml

    k = ch.montar("SE", "2611", CNPJ, modelo, 1, numero, "1", 22222222)
    return k, _nfe_xml(k, (CNPJ, "EMPRESA TESTE LTDA", "SE"), CLIENTE, "CLIENTE", "BA", 250.0, EMISSAO)


def _nfe_entrada(numero=77):
    from synote.fiscal.simulador import _nfe_xml

    k = ch.montar("SP", "2611", FORNECEDOR, "55", 1, numero, "1", 33333333)
    return k, _nfe_xml(k, (FORNECEDOR, "FORNECEDOR SA", "SP"), CNPJ, "EMPRESA TESTE LTDA", "SE", 90.0, EMISSAO)


def _evento_cancelamento(chave, cnpj=CNPJ):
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


_END = ("<xLgr>RUA A</xLgr><nro>10</nro><xBairro>CENTRO</xBairro><cMun>2802908</cMun><xMun>ITABAIANA</xMun>"
        "<UF>SE</UF><CEP>49500000</CEP><cPais>1058</cPais><xPais>BRASIL</xPais>")


def _nfe_completa():
    """NF-e com os grupos que um XML autorizado de verdade traz (endereços, transp, cobr, pag...)."""
    k = ch.montar("SE", "2612", CNPJ, "55", 1, 900, "1", 44444444)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">'
        f'<NFe><infNFe Id="NFe{k}" versao="4.00">'
        "<ide><cUF>28</cUF><cNF>44444444</cNF><natOp>VENDA DE MERCADORIA</natOp><mod>55</mod><serie>1</serie>"
        "<nNF>900</nNF><dhEmi>2026-12-09T10:00:00-03:00</dhEmi><dhSaiEnt>2026-12-09T11:00:00-03:00</dhSaiEnt>"
        "<tpNF>1</tpNF><idDest>2</idDest><cMunFG>2802908</cMunFG><tpImp>1</tpImp><tpEmis>1</tpEmis>"
        f"<cDV>{k[-1]}</cDV><tpAmb>1</tpAmb><finNFe>1</finNFe><indFinal>0</indFinal><indPres>1</indPres>"
        "<procEmi>0</procEmi><verProc>1.0</verProc></ide>"
        f"<emit><CNPJ>{CNPJ}</CNPJ><xNome>EMPRESA TESTE LTDA</xNome><xFant>TESTE</xFant>"
        f"<enderEmit>{_END}<fone>7934310000</fone></enderEmit><IE>271234563</IE><CRT>3</CRT></emit>"
        f"<dest><CNPJ>{CLIENTE}</CNPJ><xNome>CLIENTE COMERCIO LTDA</xNome><enderDest><xLgr>AV B</xLgr>"
        "<nro>200</nro><xBairro>COMERCIO</xBairro><cMun>2927408</cMun><xMun>SALVADOR</xMun><UF>BA</UF>"
        "<CEP>40000000</CEP><cPais>1058</cPais><xPais>BRASIL</xPais></enderDest><indIEDest>1</indIEDest>"
        "<IE>123456789</IE></dest>"
        '<det nItem="1"><prod><cProd>001</cProd><cEAN>SEM GTIN</cEAN><xProd>PRODUTO DE TESTE</xProd>'
        "<NCM>21069090</NCM><CFOP>6102</CFOP><uCom>UN</uCom><qCom>10.0000</qCom><vUnCom>25.0000</vUnCom>"
        "<vProd>250.00</vProd><cEANTrib>SEM GTIN</cEANTrib><uTrib>UN</uTrib><qTrib>10.0000</qTrib>"
        "<vUnTrib>25.0000</vUnTrib><indTot>1</indTot></prod>"
        "<imposto><ICMS><ICMS00><orig>0</orig><CST>00</CST><modBC>3</modBC><vBC>250.00</vBC><pICMS>12.00</pICMS>"
        "<vICMS>30.00</vICMS></ICMS00></ICMS><PIS><PISAliq><CST>01</CST><vBC>250.00</vBC><pPIS>1.65</pPIS>"
        "<vPIS>4.13</vPIS></PISAliq></PIS><COFINS><COFINSAliq><CST>01</CST><vBC>250.00</vBC>"
        "<pCOFINS>7.60</pCOFINS><vCOFINS>19.00</vCOFINS></COFINSAliq></COFINS></imposto></det>"
        "<total><ICMSTot><vBC>250.00</vBC><vICMS>30.00</vICMS><vICMSDeson>0.00</vICMSDeson><vFCP>0.00</vFCP>"
        "<vBCST>0.00</vBCST><vST>0.00</vST><vFCPST>0.00</vFCPST><vFCPSTRet>0.00</vFCPSTRet><vProd>250.00</vProd>"
        "<vFrete>0.00</vFrete><vSeg>0.00</vSeg><vDesc>0.00</vDesc><vII>0.00</vII><vIPI>0.00</vIPI>"
        "<vIPIDevol>0.00</vIPIDevol><vPIS>4.13</vPIS><vCOFINS>19.00</vCOFINS><vOutro>0.00</vOutro>"
        "<vNF>250.00</vNF></ICMSTot></total>"
        f"<transp><modFrete>0</modFrete><transporta><CNPJ>{FORNECEDOR}</CNPJ><xNome>TRANSPORTES RAPIDO</xNome>"
        "<IE>111222333</IE><xEnder>ROD BR 235 KM 10</xEnder><xMun>ITABAIANA</xMun><UF>SE</UF></transporta>"
        "<vol><qVol>2</qVol><esp>CAIXA</esp><pesoL>10.000</pesoL><pesoB>11.000</pesoB></vol></transp>"
        "<cobr><fat><nFat>900</nFat><vOrig>250.00</vOrig><vDesc>0.00</vDesc><vLiq>250.00</vLiq></fat>"
        "<dup><nDup>001</nDup><dVenc>2027-01-08</dVenc><vDup>250.00</vDup></dup></cobr>"
        "<pag><detPag><indPag>1</indPag><tPag>15</tPag><vPag>250.00</vPag></detPag></pag>"
        "<infAdic><infCpl>PEDIDO 123; ENTREGA NO HORARIO COMERCIAL</infCpl></infAdic>"
        "</infNFe></NFe>"
        f'<protNFe versao="4.00"><infProt><tpAmb>1</tpAmb><verAplic>SVRS</verAplic><chNFe>{k}</chNFe>'
        "<dhRecbto>2026-12-09T10:01:00-03:00</dhRecbto><nProt>128260000000009</nProt>"
        "<digVal>AAAA</digVal><cStat>100</cStat><xMotivo>Autorizado o uso da NF-e</xMotivo></infProt></protNFe>"
        "</nfeProc>"
    ).encode()


def _cte():
    k = ch.montar("SE", "2612", CNPJ, "57", 1, 555, "1", 22222222)
    return (
        f'<cteProc xmlns="http://www.portalfiscal.inf.br/cte" versao="4.00"><CTe><infCte Id="CTe{k}" versao="4.00">'
        "<ide><cUF>28</cUF><cCT>22222222</cCT><CFOP>6353</CFOP><natOp>PRESTACAO DE SERVICO DE TRANSPORTE</natOp>"
        "<mod>57</mod><serie>1</serie><nCT>555</nCT><dhEmi>2026-12-09T10:00:00-03:00</dhEmi><tpImp>1</tpImp>"
        "<tpEmis>1</tpEmis><cDV>0</cDV><tpAmb>2</tpAmb><tpCTe>0</tpCTe><procEmi>0</procEmi><verProc>1</verProc>"
        "<cMunEnv>2802908</cMunEnv><xMunEnv>ITABAIANA</xMunEnv><UFEnv>SE</UFEnv><modal>01</modal><tpServ>0</tpServ>"
        "<cMunIni>2802908</cMunIni><xMunIni>ITABAIANA</xMunIni><UFIni>SE</UFIni><cMunFim>2927408</cMunFim>"
        "<xMunFim>SALVADOR</xMunFim><UFFim>BA</UFFim><retira>1</retira><indIEToma>1</indIEToma>"
        "<toma3><toma>3</toma></toma3></ide>"
        f"<emit><CNPJ>{CNPJ}</CNPJ><IE>123456789</IE><xNome>TRANSPORTADORA TESTE</xNome>"
        f"<enderEmit>{_END}</enderEmit></emit>"
        f"<rem><CNPJ>{CNPJ}</CNPJ><IE>123</IE><xNome>REMETENTE</xNome><enderReme>{_END}</enderReme></rem>"
        f"<dest><CNPJ>{CLIENTE}</CNPJ><IE>123</IE><xNome>DESTINATARIO</xNome><enderDest>{_END}</enderDest></dest>"
        "<vPrest><vTPrest>100.00</vTPrest><vRec>100.00</vRec><Comp><xNome>FRETE</xNome><vComp>100.00</vComp></Comp>"
        "</vPrest><imp><ICMS><ICMS00><CST>00</CST><vBC>100.00</vBC><pICMS>12.00</pICMS><vICMS>12.00</vICMS>"
        "</ICMS00></ICMS></imp>"
        "<infCTeNorm><infCarga><vCarga>1000.00</vCarga><proPred>DIVERSOS</proPred><infQ><cUnid>01</cUnid>"
        "<tpMed>PESO BRUTO</tpMed><qCarga>10.0000</qCarga></infQ></infCarga><infDoc><infNFe>"
        "<chave>28261211222333000181550010000005551222222223</chave></infNFe></infDoc>"
        '<infModal versaoModal="4.00"><rodo><RNTRC>12345678</RNTRC></rodo></infModal></infCTeNorm>'
        f'</infCte></CTe><protCTe versao="4.00"><infProt><tpAmb>2</tpAmb><chCTe>{k}</chCTe>'
        "<dhRecbto>2026-12-09T10:01:00-03:00</dhRecbto><nProt>128260000000001</nProt><cStat>100</cStat>"
        "<xMotivo>Autorizado</xMotivo></infProt></protCTe></cteProc>"
    ).encode()


def _mdfe():
    k = ch.montar("SE", "2612", CNPJ, "58", 1, 555, "1", 22222222)
    return (
        f'<mdfeProc xmlns="http://www.portalfiscal.inf.br/mdfe" versao="3.00"><MDFe><infMDFe Id="MDFe{k}" '
        'versao="3.00"><ide><cUF>28</cUF><tpAmb>2</tpAmb><tpEmit>1</tpEmit><mod>58</mod><serie>1</serie>'
        "<nMDF>555</nMDF><cMDF>22222222</cMDF><cDV>5</cDV><modal>1</modal><dhEmi>2026-12-09T10:00:00-03:00</dhEmi>"
        "<tpEmis>1</tpEmis><procEmi>0</procEmi><verProc>1</verProc><UFIni>SE</UFIni><UFFim>BA</UFFim>"
        "<infMunCarrega><cMunCarrega>2802908</cMunCarrega><xMunCarrega>ITABAIANA</xMunCarrega></infMunCarrega></ide>"
        f"<emit><CNPJ>{CNPJ}</CNPJ><IE>123456789</IE><xNome>TRANSPORTADORA TESTE</xNome>"
        f"<enderEmit>{_END}</enderEmit></emit>"
        '<infModal versaoModal="3.00"><rodo><infANTT><RNTRC>12345678</RNTRC></infANTT><veicTracao>'
        "<placa>ABC1D23</placa><tara>5000</tara><condutor><xNome>JOAO</xNome><CPF>52998224725</CPF></condutor>"
        "<tpRod>01</tpRod><tpCar>02</tpCar><UF>SE</UF></veicTracao></rodo></infModal>"
        "<infDoc><infMunDescarga><cMunDescarga>2927408</cMunDescarga><xMunDescarga>SALVADOR</xMunDescarga>"
        "<infNFe><chNFe>28261211222333000181550010000005551222222223</chNFe></infNFe></infMunDescarga></infDoc>"
        "<tot><qNFe>1</qNFe><vCarga>1000.00</vCarga><cUnid>01</cUnid><qCarga>10.0000</qCarga></tot>"
        f'</infMDFe></MDFe><protMDFe versao="3.00"><infProt><tpAmb>2</tpAmb><chMDFe>{k}</chMDFe>'
        "<dhRecbto>2026-12-09T10:01:00-03:00</dhRecbto><nProt>928260000000001</nProt><cStat>100</cStat>"
        "<xMotivo>Autorizado</xMotivo></infProt></protMDFe></mdfeProc>"
    ).encode()


def _nfse():
    k = "28029082211222333000181000000000000126120000000015"
    return (
        f'<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse" versao="1.00"><infNFSe Id="NFS{k}">'
        "<xLocEmi>Itabaiana</xLocEmi><xLocPrestacao>Itabaiana</xLocPrestacao><nNFSe>1</nNFSe>"
        "<cLocIncid>2802908</cLocIncid><xLocIncid>Itabaiana</xLocIncid><xTribNac>Contabilidade</xTribNac>"
        "<verAplic>1</verAplic><ambGer>2</ambGer><tpEmis>1</tpEmis><procEmi>1</procEmi><cStat>100</cStat>"
        "<dhProc>2026-12-09T10:00:00-03:00</dhProc><nDFSe>1</nDFSe>"
        f"<emit><CNPJ>{CNPJ}</CNPJ><xNome>EMPRESA TESTE LTDA</xNome><enderNac><xLgr>RUA A</xLgr><nro>10</nro>"
        "<xBairro>CENTRO</xBairro><cMun>2802908</cMun><UF>SE</UF><CEP>49500000</CEP></enderNac></emit>"
        "<valores><vBC>100.00</vBC><pAliqAplic>5.00</pAliqAplic><vISSQN>5.00</vISSQN><vLiq>100.00</vLiq></valores>"
        '<DPS versao="1.00"><infDPS Id="DPS280290821122233300018100001000000000000001"><tpAmb>2</tpAmb>'
        "<dhEmi>2026-12-09T10:00:00-03:00</dhEmi><verAplic>1</verAplic><serie>1</serie><nDPS>1</nDPS>"
        "<dCompet>2026-12-09</dCompet><tpEmit>1</tpEmit><cLocEmi>2802908</cLocEmi>"
        f"<prest><CNPJ>{CNPJ}</CNPJ><regTrib><opSimpNac>1</opSimpNac><regEspTrib>0</regEspTrib></regTrib></prest>"
        f"<toma><CNPJ>{CLIENTE}</CNPJ><xNome>CLIENTE</xNome><end><endNac><cMun>2927408</cMun><CEP>40000000</CEP>"
        "</endNac><xLgr>RUA B</xLgr><nro>1</nro><xBairro>CENTRO</xBairro></end></toma>"
        "<serv><locPrest><cLocPrestacao>2802908</cLocPrestacao></locPrest><cServ><cTribNac>171901</cTribNac>"
        "<xDescServ>Servicos contabeis</xDescServ></cServ></serv>"
        "<valores><vServPrest><vServ>100.00</vServ></vServPrest><trib><tribMun><tribISSQN>1</tribISSQN>"
        "<tpRetISSQN>1</tpRetISSQN></tribMun><totTrib><indTotTrib>0</indTotTrib></totTrib></trib></valores>"
        "</infDPS></DPS></infNFSe></NFSe>"
    ).encode()


# ---------------- PDF ----------------

def test_pdf_nfe_e_nfce():
    from synote.services.pdf import gerar_pdf

    _, xml = _nfe_saida()
    pdf = gerar_pdf("nfe", xml)  # XML enxuto do simulador (sem <transp>): o serviço completa para imprimir
    assert isinstance(pdf, bytes) and pdf.startswith(b"%PDF") and len(pdf) > 1000
    assert gerar_pdf("NFe", xml, cancelado=True).startswith(b"%PDF")
    assert gerar_pdf("nfe", _nfe_completa()).startswith(b"%PDF")
    # só o <NFe>, sem protocolo
    ini, fim = xml.index(b"<NFe>"), xml.index(b"</NFe>") + 6
    solta = b'<NFe xmlns="http://www.portalfiscal.inf.br/nfe">' + xml[ini + 5:fim]
    assert gerar_pdf("nfe", solta).startswith(b"%PDF")
    _, nfce = _nfe_saida(modelo="65")
    assert gerar_pdf("nfce", nfce).startswith(b"%PDF")


def test_pdf_cte_mdfe_nfse():
    from synote.services.pdf import gerar_pdf, tipos_suportados

    assert set(tipos_suportados()) == {"nfe", "nfce", "cte", "mdfe", "nfse"}
    for tipo, xml in (("cte", _cte()), ("mdfe", _mdfe()), ("nfse", _nfse())):
        assert gerar_pdf(tipo, xml).startswith(b"%PDF"), tipo


def test_pdf_indisponivel():
    from synote.fiscal.simulador import _res_nfe
    from synote.services.pdf import PdfIndisponivel, gerar_pdf

    k, xml = _nfe_saida()
    with pytest.raises(PdfIndisponivel, match="resumo"):
        gerar_pdf("nfe", _res_nfe(k, (CNPJ, "EMPRESA TESTE LTDA", "SE"), 10.0, EMISSAO))
    with pytest.raises(PdfIndisponivel, match="CF-e"):
        gerar_pdf("cfe", xml)
    with pytest.raises(PdfIndisponivel):
        gerar_pdf("boleto", xml)
    with pytest.raises(PdfIndisponivel, match="corrompido"):
        gerar_pdf("nfe", b"<nfeProc><NFe>")
    with pytest.raises(PdfIndisponivel, match="evento"):
        gerar_pdf("nfe", _evento_cancelamento(k))
    with pytest.raises(PdfIndisponivel):
        gerar_pdf("cte", xml)  # tipo não bate com o XML
    with pytest.raises(PdfIndisponivel):
        gerar_pdf("nfe", b"")


# ---------------- Domínio: pasta e ZIP ----------------

def _popular(db, t):
    """Uma saída cancelada (com evento), uma entrada e um resumo."""
    from synote.fiscal.simulador import _res_nfe
    from synote.models import Documento
    from synote.services import ingestao

    ks, xml_s = _nfe_saida()
    ke, xml_e = _nfe_entrada()
    ev = _evento_cancelamento(ks)
    kr = ch.montar("SP", "2611", FORNECEDOR, "55", 1, 78, "1", 55555555)
    for nome, conteudo in (("s.xml", xml_s), ("e.xml", xml_e), ("ev.xml", ev)):
        r = ingestao.registrar_arquivo(db, t.id, nome, conteudo)
        assert not r.erros and r.sem_empresa == 0
    e = db.scalar(select(Documento).where(Documento.tenant_id == t.id, Documento.chave == ks)).empresa
    ingestao.registrar_xml(db, t.id, _res_nfe(kr, (FORNECEDOR, "FORNECEDOR SA", "SP"), 5.0, EMISSAO),
                           "distdfe", empresa=e)
    db.commit()
    docs = list(db.scalars(select(Documento).where(Documento.tenant_id == t.id,
                                                   Documento.chave.in_([ks, ke, kr])).order_by(Documento.id)))
    assert len(docs) == 3 and {d.chave: d.situacao for d in docs}[ks] == "cancelada"
    assert [d.completo for d in docs] == [True, True, False]
    return docs, {"saida": (ks, xml_s), "entrada": (ke, xml_e), "evento": ev, "resumo": kr}


def test_exportar_para_pasta(db, escritorio, tmp_path):
    from synote.services import dominio

    t, e = escritorio
    docs, x = _popular(db, t)
    destino = tmp_path / "dominio"
    r = dominio.exportar_para_pasta(db, t.id, docs, destino)
    assert r == {"gravados": 3, "inalterados": 0, "cancelamentos": 1, "ignorados": 1, "erros": 0}

    ks, ke = x["saida"][0], x["entrada"][0]
    saida = destino / CNPJ / "2026-11" / "NFe" / "Saidas" / f"{ks}.xml"
    canc = saida.with_name(f"{ks}-cancelamento.xml")
    entrada = destino / CNPJ / "2026-11" / "NFe" / "Entradas" / f"{ke}.xml"
    assert saida.read_bytes() == x["saida"][1] and entrada.read_bytes() == x["entrada"][1]
    assert canc.read_bytes() == x["evento"]
    arquivos = sorted(p for p in destino.rglob("*") if p.is_file())
    assert arquivos == sorted([saida, canc, entrada])  # o resumo não vai; sem temporários esquecidos

    # idempotente: nada é regravado
    antigo = time.time() - 3600
    for p in arquivos:
        os.utime(p, (antigo, antigo))
    r2 = dominio.exportar_para_pasta(db, t.id, docs, destino)
    assert (r2["gravados"], r2["inalterados"], r2["cancelamentos"]) == (0, 3, 1)
    assert all(abs(p.stat().st_mtime - antigo) < 2 for p in arquivos)
    # arquivo alterado no destino volta ao conteúdo do cofre
    entrada.write_bytes(b"<alterado/>")
    r3 = dominio.exportar_para_pasta(db, t.id, docs, destino)
    assert r3["gravados"] == 1 and entrada.read_bytes() == x["entrada"][1]
    # documento de outro escritório nunca é exportado
    assert dominio.exportar_para_pasta(db, t.id + 1, docs, tmp_path / "outro")["ignorados"] == 3
    assert not any(p.is_file() for p in (tmp_path / "outro").rglob("*"))


def test_exportar_nao_escapa_do_destino(db, escritorio, tmp_path):
    from synote.models import Documento, DocumentoXML, Empresa
    from synote.services import dominio, ingestao

    t, e = escritorio
    malvada = Empresa(tenant_id=t.id, documento="..\\..\\fora", razao_social="X", uf="SE")
    db.add(malvada)
    db.flush()
    xml = b"<nfeProc/>"
    docs = []
    for emp, chave in ((e, "../../../escapou"), (malvada, "..\\..\\escapou2"), (malvada, "/abs/C:/x")):
        d = Documento(tenant_id=t.id, empresa_id=emp.id, tipo="nfe", chave=chave, completo=True,
                      operacao="entrada", emitido_em=EMISSAO)
        db.add(d)
        db.flush()
        db.add(DocumentoXML(documento_id=d.id, conteudo=ingestao.compactar(xml), tamanho=len(xml),
                            sha256=hashlib.sha256(xml).hexdigest()))
        docs.append(d)
    db.commit()
    for d in docs:
        db.refresh(d)

    destino = tmp_path / "a" / "b" / "destino"
    r = dominio.exportar_para_pasta(db, t.id, docs, destino)
    assert r["gravados"] == 3 and r["erros"] == 0
    base = destino.resolve()
    gravados = [p.resolve() for p in tmp_path.rglob("*") if p.is_file()]
    assert len(gravados) == 3 and all(p.is_relative_to(base) for p in gravados)
    assert all(len(p.relative_to(base).parts) == 5 for p in gravados)  # sempre CNPJ/mês/tipo/operação/arquivo
    # o mesmo vale para o ZIP
    with zipfile.ZipFile(io.BytesIO(dominio.montar_zip(db, t.id, docs))) as z:
        assert len(z.namelist()) == 3
        assert all(".." not in n and "\\" not in n and not n.startswith("/") and ":" not in n
                   for n in z.namelist())
    # a trava final recusa qualquer parte que mude de pasta
    for partes in (("..", "x.xml"), ("a", "..", "..", "x.xml"), ("a/b.xml",), ("a\\b.xml",), ("C:x.xml",), ()):
        with pytest.raises(dominio.ErroDominio):
            dominio._caminho_seguro(base, partes)


def test_montar_zip(db, escritorio, tmp_path):
    from synote.services import dominio

    t, e = escritorio
    docs, x = _popular(db, t)
    blob = dominio.montar_zip(db, t.id, docs)
    dominio.exportar_para_pasta(db, t.id, docs, tmp_path / "d")
    na_pasta = {p.relative_to(tmp_path / "d").as_posix(): p.read_bytes()
                for p in (tmp_path / "d").rglob("*") if p.is_file()}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert z.testzip() is None
        no_zip = {n: z.read(n) for n in z.namelist()}
    assert no_zip == na_pasta and len(no_zip) == 3
    ks = x["saida"][0]
    assert f"{CNPJ}/2026-11/NFe/Saidas/{ks}-cancelamento.xml" in no_zip
    assert zipfile.ZipFile(io.BytesIO(dominio.montar_zip(db, t.id, []))).namelist() == []


# ---------------- Domínio: API (requests falsificado) ----------------

CHAVE_CONTADOR = "chave-do-contador-123"
CHAVE_INTEGRACAO = "integration-key-XYZ-987"
TOKEN = "token-de-acesso-abcdef"


class RespostaFalsa:
    def __init__(self, status, dados=None):
        self.status_code = status
        self._dados = dados
        self.text = "" if dados is None else json.dumps(dados)

    def json(self):
        if self._dados is None:
            raise ValueError("sem JSON")
        return self._dados


class RequestsFalso:
    """Imita requests.request para os endpoints da Domínio e registra as chamadas."""

    def __init__(self):
        self.chamadas = []
        self.status_token = 200
        self.status_lote = 201
        self.expires_in = 86400
        self.cnpj_cliente = "11.222.333/0001-81"
        self.falha_rede = False

    def request(self, metodo, url, **kw):
        from synote.services import dominio

        self.chamadas.append((metodo, url, kw))
        assert kw.get("timeout") == 60
        if url == dominio.URL_TOKEN:
            assert metodo == "POST" and kw["auth"] == ("meu-client-id", "meu-client-secret")
            assert kw["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
            assert kw["data"] == {"grant_type": "client_credentials", "client_id": "meu-client-id",
                                  "client_secret": "meu-client-secret", "audience": dominio.AUDIENCE}
            if self.status_token != 200:
                return RespostaFalsa(self.status_token, {"error": "access_denied",
                                                         "error_description": "Unauthorized"})
            return RespostaFalsa(200, {"access_token": TOKEN, "expires_in": self.expires_in,
                                       "token_type": "Bearer"})
        if self.falha_rede:
            import requests

            raise requests.exceptions.ConnectionError("sem rede")
        assert kw["headers"]["Authorization"] == f"Bearer {TOKEN}"
        if url == dominio.URL_INFO:
            assert metodo == "GET" and kw["headers"]["x-integration-key"] == CHAVE_CONTADOR
            return RespostaFalsa(200, {"accountantOfficeNationalIdentity": "07526557000100",
                                       "accountantOfficeName": "ESCRITORIO CONTABIL", "clientName": "EMPRESA TESTE",
                                       "clientNationalIdentity": self.cnpj_cliente})
        if url == dominio.URL_ATIVAR:
            assert metodo == "POST" and kw["headers"]["x-integration-key"] == CHAVE_CONTADOR
            return RespostaFalsa(200, {"integrationKey": CHAVE_INTEGRACAO})
        if url == dominio.URL_LOTES:
            assert metodo == "POST" and kw["headers"]["x-integration-key"] == CHAVE_INTEGRACAO
            assert json.loads(kw["data"]["query"]) == {"boxeFile": False}
            assert kw["files"] and all(campo == "file[]" and tipo == "application/xml"
                                       for campo, (_, _, tipo) in kw["files"])
            if self.status_lote != 201:
                return RespostaFalsa(self.status_lote, {"message": "Arquivo invalido"})
            return RespostaFalsa(201, {"id": f"lote-{len(self.de(dominio.URL_LOTES))}", "status": {"code": "S1"}})
        if url.startswith(dominio.URL_LOTES + "/"):
            assert metodo == "GET" and kw["headers"]["x-integration-key"] == CHAVE_INTEGRACAO
            return RespostaFalsa(200, {"id": url.rsplit("/", 1)[1], "status": {"code": "S3"}})
        raise AssertionError(f"URL inesperada: {url}")

    def de(self, url):
        return [c for c in self.chamadas if c[1] == url]


@pytest.fixture()
def api(db, monkeypatch):
    """requests falso + cache de token zerado (memória e arquivo)."""
    from synote.config import get_settings
    from synote.services import dominio

    arq = get_settings().data_dir / "dominio-token.bin"
    dominio._tokens.clear()
    arq.unlink(missing_ok=True)
    falso = RequestsFalso()
    monkeypatch.setattr(dominio, "requests", falso)
    yield falso
    dominio._tokens.clear()
    arq.unlink(missing_ok=True)


def _configurar(db, t):
    from synote.services import dominio

    integ = dominio.salvar_credenciais(db, t.id, "meu-client-id", "meu-client-secret", modo="api",
                                       envio_automatico=True)
    db.commit()
    return integ


def test_api_credenciais_ativacao_e_token_em_cache(db, escritorio, api):
    from synote.config import get_settings
    from synote.models import DominioEmpresa
    from synote.security.crypto import ErroCripto, decifrar_texto
    from synote.services import dominio

    t, e = escritorio
    with pytest.raises(dominio.ErroDominio):  # sem credenciais não há o que ativar
        dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    with pytest.raises(dominio.ErroDominio):
        dominio.salvar_credenciais(db, t.id, "", "", modo="api")
    db.rollback()
    integ = _configurar(db, t)
    assert integ.modo == "api" and integ.ativo and integ.envio_automatico
    assert b"meu-client" not in integ.client_id and b"meu-client" not in integ.client_secret
    assert decifrar_texto(integ.client_secret, f"dominio|{t.id}|client_secret") == "meu-client-secret"
    with pytest.raises(ErroCripto):  # o contexto amarra o segredo ao escritório
        decifrar_texto(integ.client_secret, f"dominio|{t.id + 1}|client_secret")
    # campo em branco mantém o segredo já gravado
    dominio.salvar_credenciais(db, t.id, "", "", modo="pasta", pasta_destino="D:/Dominio/XML")
    db.commit()
    assert integ.modo == "pasta" and integ.pasta_destino == "D:/Dominio/XML" and not integ.envio_automatico
    assert decifrar_texto(integ.client_id, f"dominio|{t.id}|client_id") == "meu-client-id"

    # chave de outro cliente: recusa e nem chega a ativar
    api.cnpj_cliente = "45.997.418/0001-53"
    with pytest.raises(dominio.ErroDominio, match="outro cliente"):
        dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    assert not api.de(dominio.URL_ATIVAR) and db.get(DominioEmpresa, e.id) is None

    api.cnpj_cliente = "11.222.333/0001-81"
    dados = dominio.ativar_empresa(db, e, f"  {CHAVE_CONTADOR}  ")
    assert dados["cnpj"] == CNPJ and dados["escritorio"] == "ESCRITORIO CONTABIL"
    assert dados["cliente"] == "EMPRESA TESTE" and CHAVE_INTEGRACAO not in json.dumps(dados)
    db.expire_all()
    reg = db.get(DominioEmpresa, e.id)
    assert reg.ativo and reg.ativado_em is not None and reg.tenant_id == t.id
    assert CHAVE_INTEGRACAO.encode() not in reg.chave_integracao
    assert decifrar_texto(reg.chave_integracao, f"dominio|{t.id}|emp|{e.id}") == CHAVE_INTEGRACAO

    # um único pedido de token para tudo isso...
    assert len(api.de(dominio.URL_TOKEN)) == 1
    assert dominio.consultar_lote(db, t.id, e, "lote-1")["status"]["code"] == "S3"
    # ...inclusive depois de "reiniciar o processo": o token vem do arquivo cifrado
    dominio._tokens.clear()
    arq = get_settings().data_dir / "dominio-token.bin"
    assert arq.exists() and TOKEN.encode() not in arq.read_bytes()
    dominio.consultar_lote(db, t.id, e, "lote-2")
    assert len(api.de(dominio.URL_TOKEN)) == 1
    with pytest.raises(dominio.ErroDominio):
        dominio.consultar_lote(db, t.id, e, "../activation/info")
    # token perto de expirar (menos de 30 min) é renovado
    fp = dominio._digital("meu-client-id", "meu-client-secret")
    dominio._tokens[fp]["expira_em"] = time.time() + 20 * 60
    arq.unlink()
    dominio.consultar_lote(db, t.id, e, "lote-3")
    assert len(api.de(dominio.URL_TOKEN)) == 2


def test_api_envio_de_documentos(db, escritorio, api):
    from synote.db import agora
    from synote.models import Documento, DominioEnvio
    from synote.services import dominio, ingestao

    t, e = escritorio
    _configurar(db, t)
    assert dominio.pendentes_para_envio(db, t.id) == []
    # nota capturada antes da ativação: a API não é retroativa
    k_antiga, xml_antiga = _nfe_saida(numero=10)
    ingestao.registrar_arquivo(db, t.id, "antiga.xml", xml_antiga)
    db.commit()
    antiga = db.scalar(select(Documento).where(Documento.tenant_id == t.id, Documento.chave == k_antiga))
    antiga.capturado_em = agora() - dt.timedelta(hours=2)
    db.commit()
    assert dominio.enviar_documentos(db, t.id, [antiga]) == {"enviados": 0, "erros": 0, "ignorados": 1}
    assert not api.chamadas  # empresa ainda não ativada: nem token é pedido

    dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    docs, x = _popular(db, t)  # saída cancelada + entrada + resumo, capturados após a ativação
    pendentes = dominio.pendentes_para_envio(db, t.id)
    assert {d.chave for d in pendentes} == {x["saida"][0], x["entrada"][0]}

    r = dominio.enviar_documentos(db, t.id, docs + docs)  # repetidos não contam duas vezes
    assert r == {"enviados": 2, "erros": 0, "ignorados": 1}
    lotes = api.de(dominio.URL_LOTES)
    assert len(lotes) == 1  # um lote por empresa
    enviados = {nome: conteudo for _, (nome, conteudo, _) in lotes[0][2]["files"]}
    ks, ke = x["saida"][0], x["entrada"][0]
    assert enviados == {f"{ks}.xml": x["saida"][1], f"{ks}-cancelamento.xml": x["evento"],
                        f"{ke}.xml": x["entrada"][1]}
    db.expire_all()
    envios = {v.documento_id: v for v in db.scalars(select(DominioEnvio).where(DominioEnvio.tenant_id == t.id))}
    assert len(envios) == 2
    for d in pendentes:
        v = envios[d.id]
        assert (v.status, v.lote_id, v.tentativas, v.tenant_id) == ("enviado", "lote-1", 1, t.id)
        assert v.enviado_em is not None
    assert "cancelamento" in envios[[d for d in pendentes if d.chave == ks][0].id].mensagem

    # não reenvia o que já foi
    assert dominio.pendentes_para_envio(db, t.id) == []
    assert dominio.enviar_documentos(db, t.id, docs) == {"enviados": 0, "erros": 0, "ignorados": 3}
    assert len(api.de(dominio.URL_LOTES)) == 1 and len(api.de(dominio.URL_TOKEN)) == 1
    # segredos nunca vão na URL
    assert all(CHAVE_INTEGRACAO not in url and TOKEN not in url for _, url, _ in api.chamadas)


def test_api_lotes_de_ate_50_arquivos(db, escritorio, api):
    from synote.models import Documento, DominioEnvio
    from synote.services import dominio, ingestao

    t, e = escritorio
    _configurar(db, t)
    dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    for n in range(1, 53):
        ingestao.registrar_arquivo(db, t.id, f"{n}.xml", _nfe_saida(numero=1000 + n)[1])
    db.commit()
    docs = dominio.pendentes_para_envio(db, t.id)
    assert len(docs) == 52 and len(dominio.pendentes_para_envio(db, t.id, limite=7)) == 7
    assert dominio.enviar_documentos(db, t.id, docs) == {"enviados": 52, "erros": 0, "ignorados": 0}
    tamanhos = [len(c[2]["files"]) for c in api.de(dominio.URL_LOTES)]
    assert tamanhos == [50, 2]
    lotes = {d.id: None for d in docs}
    for v in db.scalars(select(DominioEnvio).where(DominioEnvio.tenant_id == t.id)):
        lotes[v.documento_id] = v.lote_id
    assert sorted(set(lotes.values())) == ["lote-1", "lote-2"]
    assert db.query(Documento).filter(Documento.tenant_id == t.id).count() == 52


def test_api_erros(db, escritorio, api):
    from synote.models import DominioEnvio
    from synote.services import dominio

    t, e = escritorio
    _configurar(db, t)
    dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    docs, x = _popular(db, t)
    pendentes = dominio.pendentes_para_envio(db, t.id)
    assert len(pendentes) == 2

    def envios():
        db.expire_all()
        return list(db.scalars(select(DominioEnvio).where(DominioEnvio.tenant_id == t.id)
                               .order_by(DominioEnvio.id)))

    # lote recusado: fica como erro, conta tentativa e continua pendente
    api.status_lote = 400
    assert dominio.enviar_documentos(db, t.id, docs) == {"enviados": 0, "erros": 2, "ignorados": 1}
    assert [(v.status, v.tentativas, v.lote_id) for v in envios()] == [("erro", 1, None)] * 2
    assert all("Arquivo invalido" in v.mensagem and "400" in v.mensagem for v in envios())
    assert len(dominio.pendentes_para_envio(db, t.id)) == 2

    # falha de rede: erro geral, não gasta tentativa do documento
    api.falha_rede = True
    assert dominio.enviar_documentos(db, t.id, docs)["erros"] == 2
    assert [(v.status, v.tentativas) for v in envios()] == [("erro", 1)] * 2
    assert all("internet" in v.mensagem for v in envios())
    with pytest.raises(dominio.ErroDominio, match="internet"):
        dominio.consultar_lote(db, t.id, e, "lote-1")
    api.falha_rede = False

    # 401 no envio: credencial recusada, interrompe a rodada sem gastar tentativa
    api.status_lote = 401
    assert dominio.enviar_documentos(db, t.id, docs)["erros"] == 2
    assert [(v.status, v.tentativas) for v in envios()] == [("erro", 1)] * 2
    assert all("client_id" in v.mensagem for v in envios())

    # depois de 5 tentativas o documento sai da fila automática
    api.status_lote = 400
    for _ in range(4):
        dominio.enviar_documentos(db, t.id, docs)
    assert [v.tentativas for v in envios()] == [5, 5]
    assert dominio.pendentes_para_envio(db, t.id) == []
    # ...mas o envio manual ainda funciona, e aí vira "enviado"
    api.status_lote = 201
    assert dominio.enviar_documentos(db, t.id, docs)["enviados"] == 2
    assert [(v.status, v.tentativas) for v in envios()] == [("enviado", 6)] * 2
    assert len(api.de(dominio.URL_TOKEN)) == 1  # tudo isso com um único token


def test_api_401_no_token_vira_erro_dominio(db, escritorio, api):
    from synote.models import DominioEmpresa, DominioEnvio
    from synote.security.crypto import cifrar_texto
    from synote.db import agora
    from synote.services import dominio

    t, e = escritorio
    _configurar(db, t)
    db.add(DominioEmpresa(empresa_id=e.id, tenant_id=t.id, ativo=True, ativado_em=agora(),
                          chave_integracao=cifrar_texto(CHAVE_INTEGRACAO, f"dominio|{t.id}|emp|{e.id}")))
    db.commit()
    docs, _ = _popular(db, t)
    api.status_token = 401
    with pytest.raises(dominio.ErroDominio, match="client_id e o client_secret") as exc:
        dominio.enviar_documentos(db, t.id, docs)
    assert exc.value.status == 401 and "meu-client-secret" not in str(exc.value)
    # nada foi marcado: o problema não é dos documentos
    assert db.scalars(select(DominioEnvio).where(DominioEnvio.tenant_id == t.id)).all() == []
    assert not api.de(dominio.URL_LOTES)
    # credencial recusada não é tentada de novo a cada rodada (preserva a cota de tokens)
    for _ in range(3):
        with pytest.raises(dominio.ErroDominio, match="recusadas"):
            dominio.enviar_documentos(db, t.id, docs)
    with pytest.raises(dominio.ErroDominio):
        dominio.ativar_empresa(db, e, CHAVE_CONTADOR)
    assert len(api.de(dominio.URL_TOKEN)) == 1


def test_api_trava_de_pedidos_de_token(db, escritorio, api):
    from synote.services import dominio

    t, e = escritorio
    _configurar(db, t)
    api.expires_in = 60  # token que já nasce quase vencido força um pedido por chamada
    for _ in range(dominio.MAX_PEDIDOS_TOKEN_DIA):
        dominio._obter_token("meu-client-id", "meu-client-secret")
    with pytest.raises(dominio.ErroDominio, match="Limite de segurança"):
        dominio._obter_token("meu-client-id", "meu-client-secret")
    assert len(api.de(dominio.URL_TOKEN)) == dominio.MAX_PEDIDOS_TOKEN_DIA


# ---------------- agente local ----------------

@pytest.fixture(scope="module")
def agente():
    caminho = Path(__file__).resolve().parent.parent / "agente" / "synote_agente.py"
    spec = importlib.util.spec_from_file_location("synote_agente", caminho)
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["synote_agente"] = mod  # dataclasses precisa achar o módulo
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("synote_agente", None)


def _xml_velho(caminho: Path, conteudo: bytes, idade: float = 60.0) -> Path:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_bytes(conteudo)
    quando = time.time() - idade
    os.utime(caminho, (quando, quando))
    return caminho


def test_agente_config_e_servidor(agente, tmp_path):
    assert agente.validar_servidor("https://synote.exemplo.com.br/") == "https://synote.exemplo.com.br"
    assert agente.validar_servidor("http://localhost:8000") == "http://localhost:8000"
    assert agente.validar_servidor("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    for ruim in ("http://synote.exemplo.com.br", "ftp://x", "synote.exemplo.com.br", "",
                 "https://usuario:senha@synote.exemplo.com.br", "http://localhost.evil.com"):
        with pytest.raises(agente.ErroConfig):
            agente.validar_servidor(ruim)

    arq = tmp_path / "synote-agente.json"
    with pytest.raises(agente.ErroConfig, match="--configurar"):
        agente.carregar_config(arq)
    arq.write_text(json.dumps({"servidor": "https://s.exemplo.com", "api_key": "k", "pastas": ["C:/ERP/XML"],
                               "intervalo_segundos": 1}), encoding="utf-8")
    cfg = agente.carregar_config(arq)
    assert cfg == {"servidor": "https://s.exemplo.com", "api_key": "k", "pastas": ["C:/ERP/XML"],
                   "intervalo_segundos": agente.INTERVALO_MINIMO, "incluir_subpastas": True}
    arq.write_text('{"servidor": "https://s.exemplo.com", "api_key": "k", "pastas": ["C:\\ERP"]}', encoding="utf-8")
    with pytest.raises(agente.ErroConfig, match="JSON"):
        agente.carregar_config(arq)
    arq.write_text(json.dumps({"servidor": "http://s.exemplo.com", "api_key": "k", "pastas": ["x"]}),
                   encoding="utf-8")
    with pytest.raises(agente.ErroConfig, match="https"):
        agente.carregar_config(arq)
    assert agente.caminho_estado(arq) == tmp_path / "synote-agente-estado.json"
    assert [agente.espera_apos_falha(n, 60) for n in (1, 2, 3, 4, 5, 6, 50)] == [60, 120, 240, 480, 900, 900, 900]
    assert agente.espera_apos_falha(1, 10) == 30


def test_agente_varredura(agente, tmp_path):
    pasta = tmp_path / "erp"
    a = _xml_velho(pasta / "a.xml", b"<a/>")
    b = _xml_velho(pasta / "sub" / "B.XML", b"<b/>")
    _xml_velho(pasta / "leia.txt", b"nao e xml")
    _xml_velho(pasta / "vazio.xml", b"")
    recente = _xml_velho(pasta / "gravando.xml", b"<pela-metade", idade=0)
    grande = pasta / "grande.xml"
    with open(grande, "wb") as f:
        f.truncate(agente.TAMANHO_MAX_XML + 1)
    velho = time.time() - 60
    os.utime(grande, (velho, velho))

    achados = agente.varrer([str(pasta), str(tmp_path / "nao-existe")], True)
    assert [c.caminho for c in achados] == sorted([a, b], key=str)
    assert achados[0].tamanho == 4 and achados[0].mtime_ns == a.stat().st_mtime_ns
    assert [c.caminho for c in agente.varrer([str(pasta)], False)] == [a]
    # o arquivo recém-gravado entra quando "envelhece" 5 s
    depois = agente.varrer([str(pasta)], True, agora=time.time() + 10)
    assert recente in [c.caminho for c in depois] and grande not in [c.caminho for c in depois]


def test_agente_estado_e_lotes(agente, tmp_path):
    pasta = tmp_path / "erp"
    a = _xml_velho(pasta / "a.xml", b"<a/>")
    _xml_velho(pasta / "copia-de-a.xml", b"<a/>")
    b = _xml_velho(pasta / "b.xml", b"<b/>")
    arq_estado = tmp_path / "cfg" / "synote-agente-estado.json"
    estado = agente.carregar_estado(arq_estado)
    assert estado == {"versao": 1, "enviados": {}, "arquivos": {}}

    novos = list(agente.ler_novos(agente.varrer([str(pasta)]), estado))
    assert [n.nome for n in novos] == ["a.xml", "b.xml"]  # conteúdo repetido vai uma vez só
    assert novos[0].sha256 == hashlib.sha256(b"<a/>").hexdigest() and novos[0].conteudo == b"<a/>"
    assert not agente.ja_enviado(estado, novos[0].sha256)

    agente.marcar_enviado(estado, novos[0], quando=1000)
    agente.salvar_estado(arq_estado, estado)
    assert not list(arq_estado.parent.glob("*.tmp"))  # gravação atômica não deixa resto
    estado = agente.carregar_estado(arq_estado)
    assert estado["enviados"] == {novos[0].sha256: 1000}
    assert agente.arquivo_conhecido(estado, a, a.stat().st_size, a.stat().st_mtime_ns)
    assert not agente.arquivo_conhecido(estado, a, a.stat().st_size, a.stat().st_mtime_ns + 1)
    assert not agente.arquivo_conhecido(estado, b, b.stat().st_size, b.stat().st_mtime_ns)
    assert [n.nome for n in agente.ler_novos(agente.varrer([str(pasta)]), estado)] == ["b.xml"]
    # arquivo regravado com outro conteúdo volta para a fila
    _xml_velho(a, b"<a versao='2'/>", idade=30)
    assert [n.nome for n in agente.ler_novos(agente.varrer([str(pasta)]), estado)] == ["a.xml", "b.xml"]
    # histórico corrompido não derruba o agente
    arq_estado.write_text("{isto nao e json", encoding="utf-8")
    assert agente.carregar_estado(arq_estado)["enviados"] == {}

    def arq(n, tamanho=10):
        conteudo = bytes([n % 251]) * tamanho
        return agente.Arquivo(Path(f"{n}.xml"), f"{n}.xml", hashlib.sha256(conteudo).hexdigest(), conteudo,
                              tamanho, 0)

    assert [len(lote) for lote in agente.montar_lotes([arq(n) for n in range(120)])] == [50, 50, 20]
    assert list(agente.montar_lotes([])) == []
    # 3 MB viram 4 MB em base64: dois não cabem em 8 MB junto com o resto do corpo
    grandes = [arq(n, 3 * 1024 * 1024) for n in range(3)]
    lotes = list(agente.montar_lotes(grandes))
    assert [len(lote) for lote in lotes] == [1, 1, 1]
    assert all(len(agente.corpo_do_lote(lote)) <= agente.MAX_BYTES_LOTE for lote in lotes)
    corpo = json.loads(agente.corpo_do_lote([arq(1), arq(2)]))
    assert [x["nome"] for x in corpo["arquivos"]] == ["1.xml", "2.xml"]
    assert base64.b64decode(corpo["arquivos"][0]["xml_base64"]) == bytes([1]) * 10


def test_agente_ciclo_e_envio_sem_rede(agente, tmp_path):
    pasta = tmp_path / "erp"
    originais = {}
    for n in range(60):
        p = _xml_velho(pasta / f"nota{n:02d}.xml", f"<nfe n='{n}'/>".encode())
        originais[p] = p.read_bytes()
    config = {"servidor": "https://synote.exemplo.com.br", "api_key": "segredo-da-api",
              "pastas": [str(pasta)], "intervalo_segundos": 60, "incluir_subpastas": True}
    arq_estado = tmp_path / "synote-agente-estado.json"
    estado = agente.estado_novo()
    recebidos = []

    def fora_do_ar(servidor, api_key, lote):
        raise agente.ErroEnvio("Sem comunicação com o Synote.")

    with pytest.raises(agente.ErroEnvio):
        agente.ciclo(config, arq_estado, estado, enviar=fora_do_ar)
    assert estado["enviados"] == {} and not arq_estado.exists()  # sem HTTP 200, nada é marcado

    def aceita(servidor, api_key, lote):
        assert (servidor, api_key) == ("https://synote.exemplo.com.br", "segredo-da-api")
        recebidos.append([a.nome for a in lote])
        return {"novos": len(lote) - 1, "atualizados": 0, "ignorados": 0, "sem_empresa": 1,
                "erros": ["nota00.xml: XML malformado"] if len(recebidos) == 1 else []}

    total = agente.ciclo(config, arq_estado, estado, enviar=aceita)
    assert [len(x) for x in recebidos] == [50, 10]
    assert (total["encontrados"], total["enviados"], total["novos"], total["sem_empresa"], total["erros"]) == \
        (60, 60, 58, 2, 1)
    assert len(agente.carregar_estado(arq_estado)["enviados"]) == 60
    # segunda rodada (inclusive após reiniciar): nada a enviar
    estado = agente.carregar_estado(arq_estado)
    assert agente.ciclo(config, arq_estado, estado, enviar=aceita)["enviados"] == 0 and len(recebidos) == 2
    # se o segundo lote falha, o primeiro continua marcado
    for n in range(60, 130):
        p = _xml_velho(pasta / f"nota{n:03d}.xml", f"<nfe n='{n}'/>".encode())
        originais[p] = p.read_bytes()
    chamadas = []

    def falha_no_segundo(servidor, api_key, lote):
        chamadas.append(len(lote))
        if len(chamadas) == 2:
            raise agente.ErroEnvio("O Synote está indisponível no momento (erro 503).", status=503)
        return {"novos": len(lote), "atualizados": 0, "ignorados": 0, "sem_empresa": 0, "erros": []}

    with pytest.raises(agente.ErroEnvio):
        agente.ciclo(config, arq_estado, estado, enviar=falha_no_segundo)
    assert chamadas == [50, 20] and len(agente.carregar_estado(arq_estado)["enviados"]) == 110
    # servidor que acha o lote grande demais (413): o agente reenvia um a um
    tamanhos = []

    def limite_baixo(servidor, api_key, lote):
        tamanhos.append(len(lote))
        if len(lote) > 1:
            raise agente.ErroEnvio("grande demais", status=413)
        return {"novos": 1, "atualizados": 0, "ignorados": 0, "sem_empresa": 0, "erros": []}

    assert agente.ciclo(config, arq_estado, estado, enviar=limite_baixo)["enviados"] == 20
    assert tamanhos == [20] + [1] * 20
    # os XML originais nunca são apagados, movidos ou alterados
    assert {p: p.read_bytes() for p in pasta.rglob("*.xml")} == originais

    # enviar_lote: requisição montada certo e resposta conferida, com um "abrir" falso (sem rede)
    vistos = []

    class Resposta:
        def __init__(self, status, corpo):
            self.status, self._corpo = status, corpo

        def read(self, n=-1):
            return self._corpo

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def abrir_ok(req, timeout=None):
        vistos.append((req, timeout))
        return Resposta(200, b'{"novos": 1, "atualizados": 0, "ignorados": 0, "sem_empresa": 0, "erros": []}')

    lote = [agente.Arquivo(Path("x.xml"), "x.xml", "0" * 64, b"<x/>", 4, 0)]
    assert agente.enviar_lote("https://synote.exemplo.com.br/", "segredo-da-api", lote, abrir=abrir_ok)["novos"] == 1
    req, timeout = vistos[0]
    cabecalhos = {k.lower(): v for k, v in req.header_items()}
    assert req.full_url == "https://synote.exemplo.com.br/api/v1/xml" and req.get_method() == "POST"
    assert cabecalhos["x-api-key"] == "segredo-da-api" and cabecalhos["content-type"] == "application/json"
    assert timeout == agente.TIMEOUT
    assert json.loads(req.data) == {"arquivos": [{"nome": "x.xml", "xml_base64": base64.b64encode(b"<x/>").decode()}]}
    # 200 que não é a resposta do Synote (portal de hotel, proxy...) não marca nada como enviado
    with pytest.raises(agente.ErroEnvio, match="inesperado"):
        agente.enviar_lote("https://synote.exemplo.com.br", "k", lote,
                           abrir=lambda req, timeout=None: Resposta(200, b"<html>login</html>"))
    with pytest.raises(agente.ErroEnvio):
        agente.enviar_lote("https://synote.exemplo.com.br", "k", lote,
                           abrir=lambda req, timeout=None: Resposta(202, b'{"novos": 1}'))

    def abrir_401(req, timeout=None):
        import urllib.error

        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    with pytest.raises(agente.ErroEnvio, match="chave de acesso") as exc:
        agente.enviar_lote("https://synote.exemplo.com.br", "k", lote, abrir=abrir_401)
    assert exc.value.status == 401

    def abrir_sem_rede(req, timeout=None):
        import urllib.error

        raise urllib.error.URLError("rede fora")

    with pytest.raises(agente.ErroEnvio, match="Sem comunicação"):
        agente.enviar_lote("https://synote.exemplo.com.br", "k", lote, abrir=abrir_sem_rede)
    # servidor sem https é recusado antes de qualquer tentativa de conexão
    with pytest.raises(agente.ErroConfig):
        agente.enviar_lote("http://synote.exemplo.com.br", "k", lote, abrir=abrir_ok)
    assert len(vistos) == 1


def test_envio_automatico_para_pasta(db, tmp_path):
    """Modo pasta: grava as notas novas uma vez e leva o cancelamento que chegar depois."""
    import datetime as dt

    from sqlalchemy import select

    from synote.fiscal import chave as ch
    from synote.fiscal.simulador import _nfe_xml
    from synote.models import Documento, DominioEnvio, Empresa, IntegracaoDominio
    from synote.services import dominio, ingestao
    from synote.services import usuarios as svc

    t, _ = svc.criar_escritorio(db, "Pasta", "Dono", "dono@pasta.com.br", "Senha-forte-2026x")
    e = Empresa(tenant_id=t.id, documento="11222333000181", razao_social="EMPRESA PASTA LTDA", uf="SE")
    db.add(e)
    db.commit()
    k = ch.montar("SE", "2612", "45997418000153", "55", 1, 321, "1", 11223344)
    xml = _nfe_xml(k, ("45997418000153", "FORNECEDOR SA", "SE"), e.documento, e.razao_social, "SE", 50.0,
                   dt.datetime.now(dt.timezone.utc))
    assert ingestao.registrar_arquivo(db, t.id, "n.xml", xml).novos == 1
    integ = IntegracaoDominio(tenant_id=t.id, modo="pasta", pasta_destino=str(tmp_path / "dominio"),
                              envio_automatico=True, ativo=True)
    db.add(integ)
    db.commit()

    res = dominio.exportar_pendentes_para_pasta(db, integ)
    db.commit()
    assert res["gravados"] == 1 and res["erros"] == 0
    arquivos = list((tmp_path / "dominio").rglob("*.xml"))
    assert len(arquivos) == 1 and arquivos[0].name == f"{k}.xml" and arquivos[0].read_bytes() == xml
    doc = db.scalar(select(Documento).where(Documento.chave == k))
    envio = db.scalar(select(DominioEnvio).where(DominioEnvio.documento_id == doc.id))
    assert envio.status == "enviado" and envio.lote_id == "pasta"
    # segunda rodada: nada a fazer
    assert dominio.exportar_pendentes_para_pasta(db, integ)["gravados"] == 0
    # a nota foi cancelada depois: entra de novo na fila uma única vez
    doc.situacao = "cancelada"
    db.commit()
    dominio.exportar_pendentes_para_pasta(db, integ)
    db.commit()
    db.refresh(envio)
    assert envio.mensagem == "cancelada"
    assert dominio.exportar_pendentes_para_pasta(db, integ) == {
        "gravados": 0, "inalterados": 0, "cancelamentos": 0, "ignorados": 0, "erros": 0}
