"""Porta única de acesso aos webservices fiscais.

``abrir_gateway`` devolve o gateway real (TLS mútuo com o A1) ou, com
``SYNOTE_SEFAZ_SIMULADO=true``, um simulador em memória que permite
demonstrar e testar o sistema inteiro sem tocar na SEFAZ.
"""

from __future__ import annotations

from typing import Protocol

from ..config import get_settings
from . import consulta, distribuicao, estaduais, eventos, nfse, svrs_portal
from .certificado import CertificadoA1
from .soap import Transporte


class Gateway(Protocol):
    def dist_nsu(self, familia: str, documento: str, uf: str, ult_nsu: str) -> distribuicao.RetornoDistribuicao: ...
    def dist_chave(self, documento: str, uf: str, chave: str) -> distribuicao.RetornoDistribuicao: ...
    def situacao(self, chave: str) -> consulta.Situacao: ...
    def manifestar(self, documento: str, chaves: list[str], tipo: str,
                   justificativa: str = "") -> list[eventos.ResultadoEvento]: ...
    def nfse_nsu(self, nsu: str, cnpj_consulta: str | None = None) -> nfse.RetornoNFSe: ...
    def sc_distribuicao(self, documento: str, ult_nsu: str) -> distribuicao.RetornoDistribuicao: ...
    def sp_nfce_chaves(self, inicio, fim=None) -> estaduais.ListaChavesSP: ...
    def sp_nfce_xml(self, chave: str) -> estaduais.XmlNFCeSP: ...
    def svrs_xml(self, chave: str) -> bytes: ...
    def fechar(self) -> None: ...


class GatewayReal:
    def __init__(self, cert: CertificadoA1, ambiente: int):
        self.ambiente = ambiente
        self.tr = Transporte(cert)
        self._svrs: svrs_portal.ClientePortalSVRS | None = None

    def dist_nsu(self, familia, documento, uf, ult_nsu):
        return distribuicao.consultar_nsu(self.tr, familia, documento, uf, ult_nsu, self.ambiente)

    def dist_chave(self, documento, uf, chave):
        return distribuicao.consultar_chave(self.tr, documento, uf, chave, self.ambiente)

    def situacao(self, chave):
        return consulta.consultar_situacao(self.tr, chave, self.ambiente)

    def manifestar(self, documento, chaves, tipo, justificativa=""):
        return eventos.manifestar(self.tr, documento, chaves, tipo, self.ambiente, justificativa)

    def nfse_nsu(self, nsu, cnpj_consulta=None):
        return nfse.consultar_nsu(self.tr, nsu, self.ambiente, cnpj_consulta)

    def sc_distribuicao(self, documento, ult_nsu):
        return estaduais.sc_consultar(self.tr, documento, self.ambiente, ult_nsu=ult_nsu)

    def sp_nfce_chaves(self, inicio, fim=None):
        return estaduais.sp_listar_chaves(self.tr, inicio, fim, self.ambiente)

    def sp_nfce_xml(self, chave):
        return estaduais.sp_baixar_xml(self.tr, chave, self.ambiente)

    def svrs_xml(self, chave):
        if self._svrs is None:
            s = get_settings()
            self._svrs = svrs_portal.ClientePortalSVRS(self.tr, s.svrs_intervalo_segundos, s.svrs_timeout)
        return self._svrs.baixar(chave)

    def fechar(self):
        self.tr.fechar()


# Ponto de extensão para testes: função (cert) -> Gateway
_fabrica_teste = None


def definir_fabrica(fabrica) -> None:
    global _fabrica_teste
    _fabrica_teste = fabrica


def abrir_gateway(cert: CertificadoA1 | None) -> Gateway:
    s = get_settings()
    if _fabrica_teste is not None:
        return _fabrica_teste(cert)
    if s.sefaz_simulado:
        from .simulador import GatewaySimulado

        return GatewaySimulado(cert)
    if cert is None:
        raise ValueError("Certificado digital não disponível para esta empresa.")
    return GatewayReal(cert, s.sefaz_ambiente)
