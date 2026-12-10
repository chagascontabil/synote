"""Endereços dos webservices por UF/autorizador (produção e homologação)."""

from __future__ import annotations

# --- Ambiente Nacional ---
AN = {
    1: {
        "nfe_dist": "https://www1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx",
        "nfe_evento": "https://www.nfe.fazenda.gov.br/NFeRecepcaoEvento4/NFeRecepcaoEvento4.asmx",
        "cte_dist": "https://www1.cte.fazenda.gov.br/CTeDistribuicaoDFe/CTeDistribuicaoDFe.asmx",
        "nfse_adn": "https://adn.nfse.gov.br",
    },
    2: {
        "nfe_dist": "https://hom1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx",
        "nfe_evento": "https://hom1.nfe.fazenda.gov.br/NFeRecepcaoEvento4/NFeRecepcaoEvento4.asmx",
        "cte_dist": "https://hom1.cte.fazenda.gov.br/CTeDistribuicaoDFe/CTeDistribuicaoDFe.asmx",
        "nfse_adn": "https://adn.producaorestrita.nfse.gov.br",
    },
}

# --- NFeConsultaProtocolo4 (modelo 55) por autorizador ---
_CONSULTA_NFE = {
    "SVRS": ("https://nfe.svrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx",
             "https://nfe-homologacao.svrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx"),
    "SVAN": ("https://www.sefazvirtual.fazenda.gov.br/NFeConsultaProtocolo4/NFeConsultaProtocolo4.asmx",
             "https://hom.sefazvirtual.fazenda.gov.br/NFeConsultaProtocolo4/NFeConsultaProtocolo4.asmx"),
    "AM": ("https://nfe.sefaz.am.gov.br/services2/services/NfeConsulta4",
           "https://homnfe.sefaz.am.gov.br/services2/services/NfeConsulta4"),
    "BA": ("https://nfe.sefaz.ba.gov.br/webservices/NFeConsultaProtocolo4/NFeConsultaProtocolo4.asmx",
           "https://hnfe.sefaz.ba.gov.br/webservices/NFeConsultaProtocolo4/NFeConsultaProtocolo4.asmx"),
    "GO": ("https://nfe.sefaz.go.gov.br/nfe/services/NFeConsultaProtocolo4",
           "https://homolog.sefaz.go.gov.br/nfe/services/NFeConsultaProtocolo4"),
    "MG": ("https://nfe.fazenda.mg.gov.br/nfe2/services/NFeConsultaProtocolo4",
           "https://hnfe.fazenda.mg.gov.br/nfe2/services/NFeConsultaProtocolo4"),
    "MS": ("https://nfe.sefaz.ms.gov.br/ws/NFeConsultaProtocolo4",
           "https://hom.nfe.sefaz.ms.gov.br/ws/NFeConsultaProtocolo4"),
    "MT": ("https://nfe.sefaz.mt.gov.br/nfews/v2/services/NfeConsulta4",
           "https://homologacao.sefaz.mt.gov.br/nfews/v2/services/NfeConsulta4"),
    "PE": ("https://nfe.sefaz.pe.gov.br/nfe-service/services/NFeConsultaProtocolo4",
           "https://nfehomolog.sefaz.pe.gov.br/nfe-service/services/NFeConsultaProtocolo4"),
    "PR": ("https://nfe.sefa.pr.gov.br/nfe/NFeConsultaProtocolo4",
           "https://homologacao.nfe.sefa.pr.gov.br/nfe/NFeConsultaProtocolo4"),
    "RS": ("https://nfe.sefazrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx",
           "https://nfe-homologacao.sefazrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx"),
    "SP": ("https://nfe.fazenda.sp.gov.br/ws/nfeconsultaprotocolo4.asmx",
           "https://homologacao.nfe.fazenda.sp.gov.br/ws/nfeconsultaprotocolo4.asmx"),
}

# --- NFC-e (modelo 65): autorizadores com endereço próprio de consulta ---
_CONSULTA_NFCE = {
    "SVRS": ("https://nfce.svrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx",
             "https://nfce-homologacao.svrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx"),
    "AM": ("https://nfce.sefaz.am.gov.br/nfce-services/services/NfeConsulta4",
           "https://homnfce.sefaz.am.gov.br/nfce-services/services/NfeConsulta4"),
    "GO": ("https://nfe.sefaz.go.gov.br/nfe/services/NFeConsultaProtocolo4",
           "https://homolog.sefaz.go.gov.br/nfe/services/NFeConsultaProtocolo4"),
    "MG": ("https://nfce.fazenda.mg.gov.br/nfce/services/NFeConsultaProtocolo4",
           "https://hnfce.fazenda.mg.gov.br/nfce/services/NFeConsultaProtocolo4"),
    "MS": ("https://nfce.sefaz.ms.gov.br/ws/NFeConsultaProtocolo4",
           "https://hom.nfce.sefaz.ms.gov.br/ws/NFeConsultaProtocolo4"),
    "MT": ("https://nfce.sefaz.mt.gov.br/nfcews/services/NfeConsulta4",
           "https://homologacao.sefaz.mt.gov.br/nfcews/services/NfeConsulta4"),
    "PR": ("https://nfce.sefa.pr.gov.br/nfce/NFeConsultaProtocolo4",
           "https://homologacao.nfce.sefa.pr.gov.br/nfce/NFeConsultaProtocolo4"),
    "RS": ("https://nfce.sefazrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx",
           "https://nfce-homologacao.sefazrs.rs.gov.br/ws/NfeConsulta/NfeConsulta4.asmx"),
    "SP": ("https://nfce.fazenda.sp.gov.br/ws/NFeConsultaProtocolo4.asmx",
           "https://homologacao.nfce.fazenda.sp.gov.br/ws/NFeConsultaProtocolo4.asmx"),
}

# UF -> autorizador da NF-e
_AUTORIZADOR = {
    "AM": "AM", "BA": "BA", "GO": "GO", "MG": "MG", "MS": "MS", "MT": "MT",
    "PE": "PE", "PR": "PR", "RS": "RS", "SP": "SP", "MA": "SVAN",
}
_UFS = ("AC AL AP AM BA CE DF ES GO MA MT MS MG PA PB PR PE PI RJ RN RS RO RR SC SP SE TO").split()
for _uf in _UFS:
    _AUTORIZADOR.setdefault(_uf, "SVRS")


def autorizador(uf: str) -> str:
    return _AUTORIZADOR[uf.upper()]


# UFs cujas notas são autorizadas pela SVRS, por modelo. Lista única, usada pela
# localização por série e pelo download do XML no portal da SVRS.
# NF-e: UFs sem autorizador próprio (exceto MA, atendido pela SVAN).
# NFC-e: além dessas, as UFs sem endereço próprio de NFC-e (ex.: BA, MA, PE).
UFS_SVRS = {
    "55": frozenset(uf for uf in _UFS if _AUTORIZADOR[uf] == "SVRS"),
    "65": frozenset(uf for uf in _UFS if _AUTORIZADOR[uf] == "SVRS" or _AUTORIZADOR[uf] not in _CONSULTA_NFCE),
}


def autorizada_pela_svrs(uf: str, modelo: str) -> bool:
    return (uf or "").upper() in UFS_SVRS.get(modelo, frozenset())


def url_consulta_protocolo(uf: str, modelo: str = "55", ambiente: int = 1) -> str:
    """Endereço do NFeConsultaProtocolo4 para a UF emitente."""
    aut = autorizador(uf)
    tabela = _CONSULTA_NFE
    if modelo == "65":
        tabela = _CONSULTA_NFCE
        if aut not in tabela:
            aut = "SVRS"
    prod, hom = tabela[aut]
    return prod if ambiente == 1 else hom


# UFs em que a consulta de situação reconhecidamente devolve a chave correta
# na rejeição (lista inicial; o sistema aprende e registra o comportamento real).
UFS_SAIDA_CONFIRMADAS = set(
    "AC AL AP CE DF ES MA MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO MG".split()
)
