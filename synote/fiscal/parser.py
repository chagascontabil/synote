"""Leitura de XML fiscais: extrai os metadados usados no cofre.

Reconhece: NF-e/NFC-e (nfeProc, NFe, resNFe), eventos de NF-e (procEventoNFe,
resEvento), CT-e/CT-e OS (cteProc, cteOSProc, CTe), eventos de CT-e, MDF-e,
NFS-e padrão nacional e CF-e SAT.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation

from lxml import etree

from .chave import CODIGO_UF, MODELO_TIPO

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False,
                          remove_blank_text=False, recover=False)

EVENTOS_DESCRICAO = {
    "110110": "Carta de Correção",
    "110111": "Cancelamento",
    "110112": "Cancelamento por substituição",
    "110140": "EPEC",
    "210200": "Confirmação da Operação",
    "210210": "Ciência da Operação",
    "210220": "Desconhecimento da Operação",
    "210240": "Operação não Realizada",
    "610110": "Prestação de serviço em desacordo",
    "110180": "Comprovante de Entrega",
    "110181": "Cancelamento do Comprovante de Entrega",
}
EVENTOS_CANCELAMENTO = {"110111", "110112", "101101", "e101101", "105102"}
MANIFESTACAO_EVENTO = {
    "210200": "confirmada", "210210": "ciencia",
    "210220": "desconhecida", "210240": "nao_realizada",
}


class XMLInvalido(Exception):
    pass


@dataclass
class DocInfo:
    tipo: str                      # nfe|nfce|cte|cteos|mdfe|nfse|cfe
    chave: str
    completo: bool
    modelo: str | None = None
    serie: str | None = None
    numero: int | None = None
    emitido_em: datetime | None = None
    tp_nf: str | None = None
    natureza: str | None = None
    cfop: str | None = None
    emit_doc: str | None = None
    emit_nome: str | None = None
    emit_uf: str | None = None
    dest_doc: str | None = None
    dest_nome: str | None = None
    dest_uf: str | None = None
    valor: Decimal | None = None
    valor_icms: Decimal | None = None
    valor_st: Decimal | None = None
    valor_ipi: Decimal | None = None
    valor_pis: Decimal | None = None
    valor_cofins: Decimal | None = None
    valor_iss: Decimal | None = None
    situacao: str = "autorizada"
    protocolo: str | None = None
    # outros participantes: {papel: documento} (transportador, tomador, remetente...)
    participantes: dict[str, str] = field(default_factory=dict)


@dataclass
class EventoInfo:
    familia: str                   # nfe | cte | mdfe | nfse
    chave: str
    tp_evento: str
    n_seq: int = 1
    descricao: str | None = None
    ocorrido_em: datetime | None = None
    protocolo: str | None = None
    autor_doc: str | None = None
    completo: bool = True


@dataclass
class ItemInfo:
    n_item: int
    codigo: str
    descricao: str
    ncm: str
    cfop: str
    unidade: str
    quantidade: Decimal | None
    valor_unitario: Decimal | None
    valor_total: Decimal | None
    cst: str
    valor_icms: Decimal | None
    valor_ipi: Decimal | None
    ean: str = ""


# ---------------- utilidades ----------------

def carregar(xml: bytes | str) -> etree._Element:
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    try:
        return etree.fromstring(xml, parser=_PARSER)
    except etree.XMLSyntaxError as e:
        raise XMLInvalido(f"XML malformado: {e}") from e


def _nome(el: etree._Element) -> str:
    return etree.QName(el).localname


def _f(el: etree._Element | None, caminho: str) -> etree._Element | None:
    """Busca ignorando namespace: 'ide/nNF'."""
    if el is None:
        return None
    atual = el
    for parte in caminho.split("/"):
        achado = None
        for filho in atual:
            if isinstance(filho.tag, str) and _nome(filho) == parte:
                achado = filho
                break
        if achado is None:
            return None
        atual = achado
    return atual


def _t(el: etree._Element | None, caminho: str) -> str | None:
    achado = _f(el, caminho)
    if achado is None or achado.text is None:
        return None
    return achado.text.strip() or None


def _dec(valor: str | None) -> Decimal | None:
    if valor is None:
        return None
    try:
        return Decimal(valor)
    except InvalidOperation:
        return None


def _data(valor: str | None) -> datetime | None:
    if not valor:
        return None
    valor = valor.strip()
    try:
        if len(valor) == 10:  # AAAA-MM-DD
            return datetime.fromisoformat(valor).replace(tzinfo=timezone(timedelta(hours=-3)))
        dt = datetime.fromisoformat(valor.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=-3)))
        return dt
    except ValueError:
        return None


def _doc(el: etree._Element | None) -> str | None:
    if el is None:
        return None
    return _t(el, "CNPJ") or _t(el, "CPF") or _t(el, "idEstrangeiro") or _t(el, "NIF")


def _busca(raiz: etree._Element, nome: str) -> etree._Element | None:
    if _nome(raiz) == nome:
        return raiz
    for el in raiz.iter():
        if isinstance(el.tag, str) and _nome(el) == nome:
            return el
    return None


def _primeiro(*els):
    """Primeiro elemento não nulo (elementos lxml sem filhos são 'falsy')."""
    for el in els:
        if el is not None:
            return el
    return None


def _so_numeros(texto: str | None) -> str:
    return "".join(c for c in (texto or "") if c.isalnum())


# ---------------- entrada principal ----------------

def analisar(xml: bytes | str) -> DocInfo | EventoInfo:
    raiz = carregar(xml)
    nome = _nome(raiz)

    if nome in ("nfeProc", "NFe", "enviNFe"):
        return _nfe(raiz)
    if nome == "resNFe":
        return _res_nfe(raiz)
    if nome in ("procEventoNFe", "evento", "resEvento", "retEvento"):
        return _evento_nfe(raiz)
    if nome in ("cteProc", "CTe", "cteOSProc", "CTeOS", "cteSimpProc", "CTeSimp", "GTVeProc", "GTVe"):
        return _cte(raiz)
    if nome in ("procEventoCTe", "eventoCTe"):
        return _evento_generico(raiz, "cte", "chCTe")
    if nome in ("mdfeProc", "MDFe"):
        return _mdfe(raiz)
    if nome in ("procEventoMDFe", "eventoMDFe"):
        return _evento_generico(raiz, "mdfe", "chMDFe")
    if nome in ("NFSe", "nfseProc"):
        return _nfse(raiz)
    if nome in ("pedRegEvento", "evento") and _busca(raiz, "chNFSe") is not None:
        return _evento_nfse(raiz)
    if nome == "CFe":
        return _cfe(raiz)
    if nome == "CFeCanc":
        return _cfe_canc(raiz)
    # Envelopes desconhecidos: tenta achar um documento conhecido dentro
    for interno in ("nfeProc", "NFe", "cteProc", "CTe", "NFSe", "CFe"):
        el = _busca(raiz, interno)
        if el is not None and el is not raiz:
            return analisar(etree.tostring(el))
    raise XMLInvalido(f"Tipo de XML não reconhecido: <{nome}>")


# ---------------- NF-e / NFC-e ----------------

def _situacao_cstat(cstat: str | None) -> str:
    if cstat in ("101", "135", "151", "155"):
        return "cancelada"
    if cstat in ("110", "301", "302", "303"):
        return "denegada"
    return "autorizada"


def _nfe(raiz: etree._Element) -> DocInfo:
    inf = _busca(raiz, "infNFe")
    if inf is None:
        raise XMLInvalido("NF-e sem infNFe.")
    chave = (inf.get("Id") or "").replace("NFe", "").strip()
    ide, emit, dest = _f(inf, "ide"), _f(inf, "emit"), _f(inf, "dest")
    tot = _f(inf, "total/ICMSTot")
    modelo = _t(ide, "mod") or chave[20:22]

    # CFOP predominante (maior soma de vProd)
    por_cfop: dict[str, Decimal] = defaultdict(Decimal)
    for det in inf:
        if isinstance(det.tag, str) and _nome(det) == "det":
            cf = _t(det, "prod/CFOP")
            if cf:
                por_cfop[cf] += _dec(_t(det, "prod/vProd")) or Decimal(0)
    cfop = max(por_cfop, key=lambda k: por_cfop[k]) if por_cfop else None

    prot = _busca(raiz, "infProt")
    cstat = _t(prot, "cStat")
    participantes = {}
    transp = _doc(_f(inf, "transp/transporta"))
    if transp:
        participantes["transportador"] = transp
    for aut in inf:
        if isinstance(aut.tag, str) and _nome(aut) == "autXML":
            d = _doc(aut)
            if d:
                participantes.setdefault("terceiro", d)

    return DocInfo(
        tipo=MODELO_TIPO.get(modelo, "nfe"),
        chave=chave,
        completo=True,
        modelo=modelo,
        serie=_t(ide, "serie"),
        numero=int(_t(ide, "nNF") or 0) or None,
        emitido_em=_data(_t(ide, "dhEmi") or _t(ide, "dEmi")),
        tp_nf=_t(ide, "tpNF"),
        natureza=(_t(ide, "natOp") or "")[:120] or None,
        cfop=cfop,
        emit_doc=_doc(emit),
        emit_nome=_t(emit, "xNome"),
        emit_uf=_t(emit, "enderEmit/UF"),
        dest_doc=_doc(dest),
        dest_nome=_t(dest, "xNome"),
        dest_uf=_t(dest, "enderDest/UF"),
        valor=_dec(_t(tot, "vNF")),
        valor_icms=_dec(_t(tot, "vICMS")),
        valor_st=_dec(_t(tot, "vST")),
        valor_ipi=_dec(_t(tot, "vIPI")),
        valor_pis=_dec(_t(tot, "vPIS")),
        valor_cofins=_dec(_t(tot, "vCOFINS")),
        valor_iss=_dec(_t(inf, "total/ISSQNtot/vISS")),
        situacao=_situacao_cstat(cstat) if prot is not None else "autorizada",
        protocolo=_t(prot, "nProt"),
        participantes=participantes,
    )


def _res_nfe(raiz: etree._Element) -> DocInfo:
    chave = _t(raiz, "chNFe") or ""
    sit = {"1": "autorizada", "2": "denegada", "3": "cancelada"}.get(_t(raiz, "cSitNFe") or "1", "autorizada")
    return DocInfo(
        tipo=MODELO_TIPO.get(chave[20:22], "nfe"),
        chave=chave,
        completo=False,
        modelo=chave[20:22],
        serie=str(int(chave[22:25])) if chave[22:25].isdigit() else None,
        numero=int(chave[25:34]) if chave[25:34].isdigit() else None,
        emitido_em=_data(_t(raiz, "dhEmi")),
        tp_nf=_t(raiz, "tpNF"),
        emit_doc=_t(raiz, "CNPJ") or _t(raiz, "CPF"),
        emit_nome=_t(raiz, "xNome"),
        emit_uf=CODIGO_UF.get(chave[:2]),
        valor=_dec(_t(raiz, "vNF")),
        situacao=sit,
        protocolo=_t(raiz, "nProt"),
    )


def _evento_nfe(raiz: etree._Element) -> EventoInfo:
    nome = _nome(raiz)
    if nome == "resEvento":
        tp = _t(raiz, "tpEvento") or ""
        return EventoInfo(
            familia="nfe", chave=_t(raiz, "chNFe") or "", tp_evento=tp,
            n_seq=int(_t(raiz, "nSeqEvento") or 1),
            descricao=_t(raiz, "xEvento") or EVENTOS_DESCRICAO.get(tp),
            ocorrido_em=_data(_t(raiz, "dhEvento") or _t(raiz, "dhRecbto")),
            protocolo=_t(raiz, "nProt"),
            autor_doc=_t(raiz, "CNPJ") or _t(raiz, "CPF"),
            completo=False,
        )
    return _evento_generico(raiz, "nfe", "chNFe")


def _evento_generico(raiz: etree._Element, familia: str, tag_chave: str) -> EventoInfo:
    inf = None
    for el in raiz.iter():
        if isinstance(el.tag, str) and _nome(el) == "infEvento" and _f(el, "tpEvento") is not None and (
            _f(el, "detEvento") is not None or inf is None
        ):
            inf = el
            if _f(el, "detEvento") is not None:
                break
    if inf is None:
        raise XMLInvalido("Evento sem infEvento.")
    tp = _t(inf, "tpEvento") or ""
    desc = _t(inf, "detEvento/descEvento")
    if desc is None:
        det = _f(inf, "detEvento")
        if det is not None:
            for sub in det.iter():
                if isinstance(sub.tag, str) and _nome(sub) == "descEvento" and sub.text:
                    desc = sub.text.strip()
                    break
    # protocolo fica no retorno (retEvento/infEvento/nProt)
    # (o nProt dentro de detEvento é o da nota cancelada, não o do evento)
    prot = None
    for ret in raiz.iter():
        if not isinstance(ret.tag, str) or not _nome(ret).startswith("retEvento"):
            continue
        for el in ret.iter():
            if isinstance(el.tag, str) and _nome(el) == "nProt" and el.text:
                prot = el.text.strip()
    return EventoInfo(
        familia=familia,
        chave=_t(inf, tag_chave) or "",
        tp_evento=tp,
        n_seq=int(_t(inf, "nSeqEvento") or 1),
        descricao=desc or EVENTOS_DESCRICAO.get(tp),
        ocorrido_em=_data(_t(inf, "dhEvento")),
        protocolo=prot,
        autor_doc=_t(inf, "CNPJ") or _t(inf, "CPF"),
    )


# ---------------- CT-e ----------------

def _cte(raiz: etree._Element) -> DocInfo:
    inf = _busca(raiz, "infCte")
    if inf is None:
        raise XMLInvalido("CT-e sem infCte.")
    chave = (inf.get("Id") or "").replace("CTe", "").strip()
    ide, emit = _f(inf, "ide"), _f(inf, "emit")
    modelo = _t(ide, "mod") or chave[20:22]
    rem, dest = _f(inf, "rem"), _f(inf, "dest")
    exped, receb = _f(inf, "exped"), _f(inf, "receb")
    toma_el = _primeiro(_f(inf, "toma"), _f(ide, "toma4"))

    participantes: dict[str, str] = {}
    for papel, el in (("remetente", rem), ("destinatario", dest), ("expedidor", exped), ("recebedor", receb)):
        d = _doc(el)
        if d:
            participantes[papel] = d
    tomador_doc, tomador_nome, tomador_uf = None, None, None
    cod_toma = _t(ide, "toma3/toma") or _t(ide, "toma4/toma")
    if modelo == "67":  # CT-e OS: tomador em <toma>
        tomador_doc, tomador_nome = _doc(toma_el), _t(toma_el, "xNome")
        tomador_uf = _t(toma_el, "enderToma/UF")
    elif cod_toma == "4":
        t4 = _f(ide, "toma4")
        tomador_doc, tomador_nome, tomador_uf = _doc(t4), _t(t4, "xNome"), _t(t4, "enderToma/UF")
    elif cod_toma in ("0", "1", "2", "3"):
        el = {"0": rem, "1": exped, "2": receb, "3": dest}[cod_toma]
        ender = {"0": "enderReme", "1": "enderExped", "2": "enderReceb", "3": "enderDest"}[cod_toma]
        tomador_doc, tomador_nome, tomador_uf = _doc(el), _t(el, "xNome"), _t(el, f"{ender}/UF")
    if tomador_doc:
        participantes["tomador"] = tomador_doc

    vicms = None
    icms = _f(inf, "imp/ICMS")
    if icms is not None:
        for grupo in icms:
            v = _t(grupo, "vICMS") or _t(grupo, "vICMSOutraUF")
            if v:
                vicms = _dec(v)
    prot = _busca(raiz, "infProt")
    cstat = _t(prot, "cStat")
    return DocInfo(
        tipo=MODELO_TIPO.get(modelo, "cte"),
        chave=chave,
        completo=True,
        modelo=modelo,
        serie=_t(ide, "serie"),
        numero=int(_t(ide, "nCT") or 0) or None,
        emitido_em=_data(_t(ide, "dhEmi")),
        natureza=(_t(ide, "natOp") or "")[:120] or None,
        cfop=_t(ide, "CFOP"),
        emit_doc=_doc(emit),
        emit_nome=_t(emit, "xNome"),
        emit_uf=_t(emit, "enderEmit/UF"),
        dest_doc=tomador_doc or _doc(dest),
        dest_nome=tomador_nome or _t(dest, "xNome"),
        dest_uf=tomador_uf or _t(dest, "enderDest/UF"),
        valor=_dec(_t(inf, "vPrest/vTPrest")),
        valor_icms=vicms,
        situacao=_situacao_cstat(cstat) if prot is not None else "autorizada",
        protocolo=_t(prot, "nProt"),
        participantes=participantes,
    )


def _mdfe(raiz: etree._Element) -> DocInfo:
    inf = _busca(raiz, "infMDFe")
    if inf is None:
        raise XMLInvalido("MDF-e sem infMDFe.")
    chave = (inf.get("Id") or "").replace("MDFe", "").strip()
    ide, emit = _f(inf, "ide"), _f(inf, "emit")
    prot = _busca(raiz, "infProt")
    return DocInfo(
        tipo="mdfe", chave=chave, completo=True, modelo="58",
        serie=_t(ide, "serie"), numero=int(_t(ide, "nMDF") or 0) or None,
        emitido_em=_data(_t(ide, "dhEmi")),
        emit_doc=_doc(emit), emit_nome=_t(emit, "xNome"), emit_uf=_t(emit, "enderEmit/UF"),
        valor=_dec(_t(inf, "tot/vCarga")),
        situacao=_situacao_cstat(_t(prot, "cStat")) if prot is not None else "autorizada",
        protocolo=_t(prot, "nProt"),
    )


# ---------------- NFS-e padrão nacional ----------------

def _nfse(raiz: etree._Element) -> DocInfo:
    inf = _busca(raiz, "infNFSe")
    if inf is None:
        raise XMLInvalido("NFS-e sem infNFSe.")
    chave = (inf.get("Id") or "").replace("NFS", "").strip()
    dps = _busca(inf, "infDPS")
    emit = _f(inf, "emit")
    prest = _f(dps, "prest")
    toma = _f(dps, "toma")
    interm = _f(dps, "interm")
    val = _f(inf, "valores")
    participantes = {}
    if _doc(toma):
        participantes["tomador"] = _doc(toma)  # type: ignore[assignment]
    if _doc(interm):
        participantes["intermediario"] = _doc(interm)  # type: ignore[assignment]
    cstat = _t(inf, "cStat")
    uf_emit = _t(emit, "enderNac/UF")
    return DocInfo(
        tipo="nfse",
        chave=chave,
        completo=True,
        modelo="NFSe",
        serie=_t(dps, "serie"),
        numero=int(_t(inf, "nNFSe") or 0) or None,
        emitido_em=_data(_t(dps, "dhEmi") or _t(inf, "dhProc")),
        natureza=(_t(dps, "serv/cServ/xDescServ") or "")[:120] or None,
        cfop=_t(dps, "serv/cServ/cTribNac"),
        emit_doc=_doc(emit) or _doc(prest),
        emit_nome=_t(emit, "xNome") or _t(prest, "xNome"),
        emit_uf=uf_emit,
        dest_doc=_doc(toma),
        dest_nome=_t(toma, "xNome"),
        dest_uf=_t(toma, "end/endNac/UF"),
        valor=_dec(_t(dps, "valores/vServPrest/vServ")) or _dec(_t(val, "vLiq")),
        valor_iss=_dec(_t(val, "vISSQN")),
        valor_pis=_dec(_t(dps, "valores/trib/tribFed/piscofins/vPis")),
        valor_cofins=_dec(_t(dps, "valores/trib/tribFed/piscofins/vCofins")),
        situacao="cancelada" if cstat in ("101", "102") else "autorizada",
        participantes=participantes,
    )


def _evento_nfse(raiz: etree._Element) -> EventoInfo:
    inf = _primeiro(_busca(raiz, "infPedReg"), _busca(raiz, "infEvento"), raiz)
    chave = ""
    el = _busca(raiz, "chNFSe")
    if el is not None and el.text:
        chave = el.text.strip()
    tp, desc = "", None
    for sub in inf.iter():
        if isinstance(sub.tag, str) and _nome(sub).startswith("e") and _nome(sub)[1:].isdigit():
            tp = _nome(sub)[1:]
            desc = _t(sub, "xDesc")
            break
    seq = _busca(raiz, "nPedRegEvento")
    data = _primeiro(_busca(raiz, "dhEvento"), _busca(raiz, "dhProc"))
    return EventoInfo(
        familia="nfse", chave=chave, tp_evento=tp or "evento",
        n_seq=int(seq.text) if seq is not None and (seq.text or "").strip().isdigit() else 1,
        descricao=desc, ocorrido_em=_data(data.text if data is not None else None),
        autor_doc=_t(inf, "CNPJAutor") or _t(inf, "CPFAutor"),
    )


# ---------------- CF-e SAT ----------------

def _cfe(raiz: etree._Element) -> DocInfo:
    inf = _busca(raiz, "infCFe")
    if inf is None:
        raise XMLInvalido("CF-e sem infCFe.")
    chave = (inf.get("Id") or "").replace("CFe", "").strip()
    ide, emit, dest = _f(inf, "ide"), _f(inf, "emit"), _f(inf, "dest")
    d, h = _t(ide, "dEmi"), _t(ide, "hEmi") or "000000"
    emitido = None
    if d and len(d) == 8:
        emitido = _data(f"{d[:4]}-{d[4:6]}-{d[6:]}T{h[:2]}:{h[2:4]}:{h[4:6]}")
    return DocInfo(
        tipo="cfe", chave=chave, completo=True, modelo="59",
        serie=_t(ide, "nserieSAT"), numero=int(_t(ide, "nCFe") or 0) or None,
        emitido_em=emitido, tp_nf="1",
        emit_doc=_doc(emit), emit_nome=_t(emit, "xNome"), emit_uf=CODIGO_UF.get(chave[:2]),
        dest_doc=_doc(dest), dest_nome=_t(dest, "xNome"),
        valor=_dec(_t(inf, "total/vCFe")),
        valor_icms=_dec(_t(inf, "total/ICMSTot/vICMS")),
        valor_pis=_dec(_t(inf, "total/ICMSTot/vPIS")),
        valor_cofins=_dec(_t(inf, "total/ICMSTot/vCOFINS")),
    )


def _cfe_canc(raiz: etree._Element) -> EventoInfo:
    inf = _busca(raiz, "infCFe")
    chave_canc = (inf.get("chCanc") or "").replace("CFe", "") if inf is not None else ""
    ide = _f(inf, "ide")
    d, h = _t(ide, "dEmi"), _t(ide, "hEmi") or "000000"
    quando = _data(f"{d[:4]}-{d[4:6]}-{d[6:]}T{h[:2]}:{h[2:4]}:{h[4:6]}") if d and len(d) == 8 else None
    return EventoInfo(familia="cfe", chave=chave_canc, tp_evento="110111",
                      descricao="Cancelamento CF-e", ocorrido_em=quando,
                      autor_doc=_doc(_f(inf, "emit")))


# ---------------- itens (para relatórios) ----------------

def itens_nfe(xml: bytes | str) -> list[ItemInfo]:
    raiz = carregar(xml)
    inf = _primeiro(_busca(raiz, "infNFe"), _busca(raiz, "infCFe"))
    if inf is None:
        return []
    itens: list[ItemInfo] = []
    for det in inf:
        if not isinstance(det.tag, str) or _nome(det) != "det":
            continue
        prod = _f(det, "prod")
        cst, vicms = "", None
        icms = _f(det, "imposto/ICMS")
        if icms is not None and len(icms):
            g = icms[0]
            cst = (_t(g, "orig") or "") + (_t(g, "CST") or _t(g, "CSOSN") or "")
            vicms = _dec(_t(g, "vICMS"))
        itens.append(ItemInfo(
            n_item=int(det.get("nItem") or len(itens) + 1),
            codigo=_t(prod, "cProd") or "",
            descricao=_t(prod, "xProd") or "",
            ncm=_t(prod, "NCM") or "",
            cfop=_t(prod, "CFOP") or "",
            unidade=_t(prod, "uCom") or "",
            quantidade=_dec(_t(prod, "qCom")),
            valor_unitario=_dec(_t(prod, "vUnCom")),
            valor_total=_dec(_t(prod, "vProd")),
            cst=cst,
            valor_icms=vicms,
            valor_ipi=_dec(_t(det, "imposto/IPI/IPITrib/vIPI")),
            ean=_t(prod, "cEAN") or "",
        ))
    return itens
