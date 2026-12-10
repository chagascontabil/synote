"""Simulador dos webservices fiscais (desenvolvimento, demonstração e testes).

Gera documentos fictícios e coerentes — NUNCA usar em produção. O estado é
mantido em memória, por processo.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timedelta, timezone

from . import consulta, distribuicao, eventos, nfse
from .chave import CODIGO_UF, decompor, montar

_BR = timezone(timedelta(hours=-3))
_trava = threading.Lock()
_estado: dict = {"ciencia": set(), "fronteira": {}, "nsu_extra": {}}



def _cnpj(base12: str) -> str:
    """CNPJ fictício com dígitos verificadores válidos."""
    def dv(b: str) -> str:
        pesos = list(range(len(b) - 7, 1, -1)) + list(range(9, 1, -1))
        r = sum(int(c) * p for c, p in zip(b, pesos)) % 11
        return "0" if r < 2 else str(11 - r)
    d1 = dv(base12)
    return base12 + d1 + dv(base12 + d1)


_FORNECEDORES = [
    (_cnpj("900000010001"), "DISTRIBUIDORA NORDESTE LTDA (DEMO)", "SE"),
    (_cnpj("900000020001"), "ATACADO BOM PRECO SA (DEMO)", "BA"),
    (_cnpj("900000030001"), "INDUSTRIA DE EMBALAGENS (DEMO)", "SP"),
    (_cnpj("900000040001"), "TRANSPORTES RAPIDO (DEMO)", "SE"),
]


def _h(*partes) -> int:
    return int(hashlib.sha256("|".join(str(p) for p in partes).encode()).hexdigest()[:12], 16)


def _nfe_xml(chave: str, emit: tuple[str, str, str], dest_doc: str, dest_nome: str, dest_uf: str,
             valor: float, emitido: datetime, tp_nf: str = "1", cfop: str = "5102") -> bytes:
    k = decompor(chave)
    icms = round(valor * 0.18, 2)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">'
        f'<NFe><infNFe Id="NFe{chave}" versao="4.00">'
        f"<ide><cUF>{k.uf}</cUF><cNF>{k.cnf}</cNF><natOp>VENDA DE MERCADORIA</natOp><mod>{k.modelo}</mod>"
        f"<serie>{k.serie}</serie><nNF>{k.numero}</nNF><dhEmi>{emitido.isoformat()}</dhEmi>"
        f"<tpNF>{tp_nf}</tpNF><finNFe>1</finNFe></ide>"
        f"<emit><CNPJ>{emit[0]}</CNPJ><xNome>{emit[1]}</xNome><enderEmit><UF>{emit[2]}</UF></enderEmit></emit>"
        f"<dest><CNPJ>{dest_doc}</CNPJ><xNome>{dest_nome}</xNome><enderDest><UF>{dest_uf}</UF></enderDest></dest>"
        '<det nItem="1"><prod><cProd>001</cProd><cEAN>SEM GTIN</cEAN><xProd>PRODUTO DE DEMONSTRACAO</xProd>'
        f"<NCM>21069090</NCM><CFOP>{cfop}</CFOP><uCom>UN</uCom><qCom>10.0000</qCom>"
        f"<vUnCom>{valor / 10:.4f}</vUnCom><vProd>{valor:.2f}</vProd></prod>"
        f"<imposto><ICMS><ICMS00><orig>0</orig><CST>00</CST><vBC>{valor:.2f}</vBC><pICMS>18.00</pICMS>"
        f"<vICMS>{icms:.2f}</vICMS></ICMS00></ICMS></imposto></det>"
        f"<total><ICMSTot><vBC>{valor:.2f}</vBC><vICMS>{icms:.2f}</vICMS><vST>0.00</vST><vProd>{valor:.2f}</vProd>"
        f"<vIPI>0.00</vIPI><vPIS>0.00</vPIS><vCOFINS>0.00</vCOFINS><vNF>{valor:.2f}</vNF></ICMSTot></total>"
        "</infNFe></NFe>"
        f'<protNFe versao="4.00"><infProt><tpAmb>2</tpAmb><chNFe>{chave}</chNFe>'
        f"<dhRecbto>{emitido.isoformat()}</dhRecbto><nProt>1{_h(chave) % 10**14:014d}</nProt>"
        "<cStat>100</cStat><xMotivo>Autorizado o uso da NF-e</xMotivo></infProt></protNFe></nfeProc>"
    ).encode()


def _res_nfe(chave: str, emit: tuple[str, str, str], valor: float, emitido: datetime) -> bytes:
    return (
        '<resNFe xmlns="http://www.portalfiscal.inf.br/nfe" versao="1.01">'
        f"<chNFe>{chave}</chNFe><CNPJ>{emit[0]}</CNPJ><xNome>{emit[1]}</xNome><IE>123456789</IE>"
        f"<dhEmi>{emitido.isoformat()}</dhEmi><tpNF>1</tpNF><vNF>{valor:.2f}</vNF>"
        f"<dhRecbto>{emitido.isoformat()}</dhRecbto><nProt>1{_h(chave) % 10**14:014d}</nProt>"
        "<cSitNFe>1</cSitNFe></resNFe>"
    ).encode()


class GatewaySimulado:
    """Cada CNPJ recebe 6 notas de entrada (4 completas e 2 resumos que viram
    XML completo após a ciência) e tem saídas existentes até 12 números além
    do primeiro número consultado em cada série."""

    def __init__(self, cert=None):
        self.cert = cert

    # ----- entradas -----
    def _entradas(self, documento: str, uf: str) -> list[tuple[str, tuple, float, datetime]]:
        agora = datetime.now(_BR).replace(microsecond=0)
        notas = []
        for i in range(6):
            emit = _FORNECEDORES[_h(documento, i) % len(_FORNECEDORES)]
            emitido = agora - timedelta(days=i, hours=i)
            numero = 1000 + _h(documento, "n", i) % 9000
            chave = montar(emit[2], emitido.strftime("%y%m"), emit[0], "55", 1, numero, "1",
                           _h(documento, "c", i) % 10**8)
            valor = 100 + (_h(documento, "v", i) % 500000) / 100
            notas.append((chave, emit, valor, emitido))
        return notas

    def dist_nsu(self, familia, documento, uf, ult_nsu):
        if familia != "nfe":
            return distribuicao.RetornoDistribuicao("137", "Nenhum documento localizado", ult_nsu, ult_nsu)
        notas = self._entradas(documento, uf)
        docs: list[distribuicao.DocDistribuido] = []
        for i, (chave, emit, valor, emitido) in enumerate(notas, start=1):
            if i <= 4:
                docs.append(distribuicao.DocDistribuido(str(i), "procNFe_v4.00.xsd",
                            _nfe_xml(chave, emit, documento, "EMPRESA DEMONSTRACAO", uf, valor, emitido)))
            else:
                docs.append(distribuicao.DocDistribuido(str(i), "resNFe_v1.01.xsd",
                            _res_nfe(chave, emit, valor, emitido)))
        with _trava:
            extras = _estado["nsu_extra"].setdefault(documento, [])
            for i, (chave, emit, valor, emitido) in enumerate(notas, start=1):
                if i > 4 and chave in _estado["ciencia"] and chave not in [e[0] for e in extras]:
                    extras.append((chave, _nfe_xml(chave, emit, documento, "EMPRESA DEMONSTRACAO", uf, valor, emitido)))
            for j, (_, xml) in enumerate(extras, start=7):
                docs.append(distribuicao.DocDistribuido(str(j), "procNFe_v4.00.xsd", xml))
        maximo = str(len(docs))
        novos = [d for d in docs if int(d.nsu) > int(ult_nsu or 0)]
        if not novos:
            return distribuicao.RetornoDistribuicao("137", "Nenhum documento localizado", maximo, maximo)
        return distribuicao.RetornoDistribuicao("138", "Documento(s) localizado(s)", novos[-1].nsu, maximo, novos)

    def dist_chave(self, documento, uf, chave):
        return distribuicao.RetornoDistribuicao("641", "Rejeição: NF-e indisponível para o emitente")

    # ----- serviços estaduais (sem dados no simulador) -----
    def sc_distribuicao(self, documento, ult_nsu):
        return distribuicao.RetornoDistribuicao("117", "Nenhum DF-e localizado para distribuição", ult_nsu, ult_nsu)

    def sp_nfce_chaves(self, inicio, fim=None):
        from .estaduais import ListaChavesSP

        return ListaChavesSP("107", "Consulta realizada com sucesso, mas sem registros")

    def sp_nfce_xml(self, chave):
        from .estaduais import XmlNFCeSP

        return XmlNFCeSP("205", "Rejeição: Chave não encontrada")

    def svrs_xml(self, chave):
        """Download no portal da SVRS: devolve a nota autorizada da chave pedida."""
        k = decompor(chave)
        emitido = datetime(2000 + int(k.aamm[:2]), int(k.aamm[2:]), 1, 10, tzinfo=_BR)
        return _nfe_xml(chave, (k.cnpj, "EMPRESA DEMONSTRACAO", CODIGO_UF[k.uf]), _FORNECEDORES[0][0],
                        "CLIENTE DEMONSTRACAO", "SE", 50 + _h(chave) % 100000 / 100, emitido)

    # ----- manifestação -----
    def manifestar(self, documento, chaves, tipo, justificativa=""):
        with _trava:
            _estado["ciencia"].update(chaves)
        return [eventos.ResultadoEvento(ch, "135", "Evento registrado e vinculado a NF-e",
                                        protocolo=f"9{_h(ch, tipo) % 10**14:014d}") for ch in chaves]

    # ----- saídas -----
    def situacao(self, chave):
        k = decompor(chave)
        ident = (k.cnpj, k.modelo, k.serie)
        with _trava:
            fronteira = _estado["fronteira"].setdefault(ident, k.numero + 11)
        inexistente = k.numero > fronteira or k.numero % 10 == 7  # simula numeração inutilizada
        if inexistente:
            return consulta.Situacao(chave, "217", "Rejeição: NF-e não consta na base de dados da SEFAZ")
        agora = datetime.now(_BR)
        real = montar(CODIGO_UF[k.uf], agora.strftime("%y%m"), k.cnpj, k.modelo, k.serie, k.numero,
                      "1", _h(k.cnpj, k.serie, k.numero) % 10**8)
        if chave != real:
            cod, txt = ("561", "Mês de Emissão informado na Chave de Acesso difere do Mês de Emissão da NF-e") \
                if chave[2:6] != real[2:6] else \
                ("562", "Código Numérico informado na Chave de Acesso difere do Código Numérico da NF-e")
            sit = consulta.Situacao(chave, cod, f"Rejeição: {txt} [chNFe:{real}]")
            sit.chave_revelada = real
            return sit
        cancelada = k.numero % 10 == 3
        return consulta.Situacao(
            chave, "101" if cancelada else "100",
            "Cancelamento de NF-e homologado" if cancelada else "Autorizado o uso da NF-e",
            protocolo=f"1{_h(chave) % 10**14:014d}", recebido_em=agora.isoformat(),
        )

    # ----- NFS-e -----
    def nfse_nsu(self, nsu, cnpj_consulta=None):
        return nfse.RetornoNFSe("vazio", "Nenhum documento localizado.")

    def fechar(self):
        pass
