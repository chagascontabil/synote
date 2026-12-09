"""XML completo das notas de saída já localizadas (consulta por chave)."""

import datetime as dt

from sqlalchemy import select

from synote.fiscal import chave as ch
from synote.fiscal import distribuicao, gateway
from synote.fiscal.simulador import GatewaySimulado, _nfe_xml
from synote.models import ChavePendente, Documento


class _GatewayEntrega(GatewaySimulado):
    """Simulador que entrega o procNFe ao emitente na consulta por chave."""

    consultas = 0

    def dist_chave(self, documento, uf, chave):
        type(self).consultas += 1
        k = ch.decompor(chave)
        xml = _nfe_xml(chave, (documento, "EMPRESA TESTE LTDA", uf), "45997418000153", "CLIENTE", "BA",
                       100.0 + k.numero, dt.datetime.now(dt.timezone.utc))
        return distribuicao.RetornoDistribuicao("138", "Documento localizado", "0", "0",
                                                [distribuicao.DocDistribuido("0", "procNFe_v4.00.xsd", xml)])


def _preparar(db, e):
    from synote.services import saida

    base = ch.montar("SE", "2612", e.documento, "55", 1, 100, "1", 11111111)
    saida.configurar_serie(db, e, chave=base)
    db.commit()
    saida.varrer_empresa(db, e)
    return saida


def _pendentes(db, e):
    db.expire_all()
    return list(db.scalars(select(ChavePendente).where(ChavePendente.empresa_id == e.id)))


def test_baixa_xml_quando_a_sefaz_entrega(db, escritorio):
    t, e = escritorio
    saida = _preparar(db, e)
    gateway.definir_fabrica(lambda cert: _GatewayEntrega(cert))
    try:
        _GatewayEntrega.consultas = 0
        r = saida.baixar_pendentes(db, e, maximo=5)
        assert r["tentadas"] == 5 and r["baixadas"] == 5 and _GatewayEntrega.consultas == 5
        pend = _pendentes(db, e)
        assert sum(1 for p in pend if p.resolvida) == 5
        # as demais ficam para a próxima rodada (limite de consultas por hora)
        assert all(p.proxima_tentativa_em is not None for p in pend if not p.resolvida)
        assert saida.baixar_pendentes(db, e)["tentadas"] == 0
        completos = db.scalars(select(Documento).where(Documento.empresa_id == e.id,
                                                       Documento.completo.is_(True))).all()
        assert len(completos) == 5 and all(d.operacao == "saida" and d.valor for d in completos)
    finally:
        gateway.definir_fabrica(None)


def test_para_de_insistir_quando_a_sefaz_recusa_o_emitente(db, escritorio):
    t, e = escritorio
    saida = _preparar(db, e)
    r = saida.baixar_pendentes(db, e)  # o simulador padrão responde 641
    assert r["tentadas"] == 1 and r["baixadas"] == 0
    pend = _pendentes(db, e)
    assert len(pend) == 11 and not any(p.resolvida for p in pend)
    assert all("emitente" in (p.ultimo_status or "") for p in pend)
    assert saida.baixar_pendentes(db, e)["tentadas"] == 0  # só volta a tentar dias depois
