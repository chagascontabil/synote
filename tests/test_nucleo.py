from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal import parser
from synote.models import ChavePendente, ControleNSU, Documento, Evento, SerieSaida
from tests.conftest import gerar_pfx


def test_chave_e_documentos():
    k = ch.montar("SE", "2612", "11222333000181", "55", 1, 1234, "1", 87654321)
    assert len(k) == 44 and ch.validar_chave(k)
    assert not ch.validar_chave(k[:-1] + str((int(k[-1]) + 1) % 10))
    d = ch.decompor(k)
    assert (d.sigla_uf, d.serie, d.numero, d.tipo) == ("SE", 1, 1234, "nfe")
    assert ch.validar_cnpj("11.222.333/0001-81") and not ch.validar_cnpj("11222333000180")
    assert ch.validar_cnpj("12ABC34501DE35")  # CNPJ alfanumérico (exemplo oficial da RFB)
    assert ch.validar_cpf("529.982.247-25") and not ch.validar_cpf("11111111111")


def test_cripto_envelope():
    from synote.security.crypto import ErroCripto, cifrar, decifrar
    import pytest

    blob = cifrar(b"segredo", "ctx|1")
    assert b"segredo" not in blob and decifrar(blob, "ctx|1") == b"segredo"
    with pytest.raises(ErroCripto):
        decifrar(blob, "ctx|2")
    with pytest.raises(ErroCripto):
        decifrar(blob[:-1] + bytes([blob[-1] ^ 1]), "ctx|1")


def test_certificado_e_assinatura(db, escritorio):
    from lxml import etree

    from synote.fiscal.eventos import montar_evento
    from synote.services import certificados

    t, e = escritorio
    cert = certificados.salvar(db, t.id, gerar_pfx(), "senha-teste")
    db.commit()
    assert cert.documento == "11222333000181" and e.certificado_id == cert.id
    assert b"senha-teste" not in cert.senha_cifrada
    a1 = certificados.abrir(cert)
    ctx = a1.contexto_ssl()
    assert ctx is not None
    k = ch.montar("SP", "2612", "90000003000146", "55", 1, 10, "1", 12345678)
    ev = montar_evento(a1, e.documento, k, "ciencia", 2)
    xml = etree.tostring(ev)
    assert b"SignatureValue" in xml and b"X509Certificate" in xml and b"210210" in xml

    # confere a assinatura com a chave pública
    import base64, hashlib
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    ns = {"d": "http://www.w3.org/2000/09/xmldsig#", "n": "http://www.portalfiscal.inf.br/nfe"}
    raiz = etree.fromstring(xml)
    inf = raiz.find("n:infEvento", ns)
    digest = base64.b64encode(hashlib.sha1(etree.tostring(inf, method="c14n")).digest()).decode()
    assert raiz.find(".//d:DigestValue", ns).text == digest
    si = raiz.find(".//d:SignedInfo", ns)
    a1.cert.public_key().verify(base64.b64decode(raiz.find(".//d:SignatureValue", ns).text),
                                etree.tostring(si, method="c14n"), padding.PKCS1v15(), hashes.SHA1())


def test_captura_entradas_com_ciencia(db, escritorio):
    from synote.services import captura, certificados

    t, e = escritorio
    certificados.salvar(db, t.id, gerar_pfx(), "senha-teste")
    db.commit()
    r = captura.capturar(db, e, "nfe")
    assert r["ok"] and r["novos"] == 6
    docs = list(db.scalars(select(Documento).where(Documento.empresa_id == e.id)))
    assert sum(d.completo for d in docs) == 4
    resumos = [d for d in docs if not d.completo]
    assert all(d.manifestacao == "ciencia" for d in resumos)
    assert all(d.operacao == "entrada" and d.papel == "destinatario" for d in docs)
    c = db.scalar(select(ControleNSU).where(ControleNSU.empresa_id == e.id, ControleNSU.servico == "nfe"))
    assert c.ult_nsu == "6" and c.proxima_consulta_em is not None
    # próxima rodada: os resumos viram XML completo
    r2 = captura.capturar(db, e, "nfe")
    assert r2["atualizados"] == 2
    db.expire_all()
    docs = list(db.scalars(select(Documento).where(Documento.empresa_id == e.id)))
    assert len(docs) == 6 and all(d.completo for d in docs)
    assert all(d.manifestacao == "ciencia" for d in docs if d.chave in {x.chave for x in resumos})


def test_varredura_de_saidas(db, escritorio):
    from synote.services import saida

    t, e = escritorio
    base = ch.montar("SE", "2612", e.documento, "55", 1, 100, "1", 11111111)
    serie = saida.configurar_serie(db, e, chave=base)
    db.commit()
    r = saida.varrer_empresa(db, e)
    db.expire_all()
    serie = db.get(SerieSaida, serie.id)
    docs = list(db.scalars(select(Documento).where(Documento.empresa_id == e.id).order_by(Documento.numero)))
    numeros = [d.numero for d in docs]
    # o simulador cria as notas 101..112, exceto a 107 (inutilizada); a 103 está cancelada
    assert numeros == [101, 102, 103, 104, 105, 106, 108, 109, 110, 111, 112]
    assert r["encontradas"] == 11 and serie.ultimo_numero == 112
    assert {d.numero: d.situacao for d in docs}[103] == "cancelada"
    assert all(d.operacao == "saida" and not d.completo and ch.validar_chave(d.chave) for d in docs)
    assert db.query(ChavePendente).count() == 11
    assert saida.numeros_faltantes(db, e, "55", 1) == [107]


def test_upload_roteia_e_completa_saida(db, escritorio):
    from synote.fiscal.simulador import _nfe_xml
    from synote.services import ingestao, saida
    import datetime as dt

    t, e = escritorio
    k = ch.montar("SE", "2612", e.documento, "55", 1, 555, "1", 22222222)
    xml = _nfe_xml(k, (e.documento, "EMPRESA TESTE LTDA", "SE"), "45997418000153", "CLIENTE", "BA", 250.0,
                   dt.datetime.now(dt.timezone.utc))
    r = ingestao.registrar_arquivo(db, t.id, "nota.xml", xml)
    db.commit()
    assert r.novos == 1
    d = db.scalar(select(Documento).where(Documento.chave == k))
    assert d.papel == "emitente" and d.operacao == "saida" and d.completo and float(d.valor) == 250.0
    assert d.cfop == "5102" and ingestao.xml_do_documento(db, d) == xml
    assert ingestao.registrar_arquivo(db, t.id, "nota.xml", xml).ignorados == 1
    # XML de CNPJ não cadastrado é recusado
    k2 = ch.montar("SP", "2612", "60746948000112", "55", 1, 9, "1", 33333333)
    xml2 = _nfe_xml(k2, ("60746948000112", "OUTRA", "SP"), "07526557000100", "X", "SE", 10.0,
                    dt.datetime.now(dt.timezone.utc))
    assert ingestao.registrar_arquivo(db, t.id, "x.xml", xml2).sem_empresa == 1
    assert parser.itens_nfe(xml)[0].cfop == "5102"
