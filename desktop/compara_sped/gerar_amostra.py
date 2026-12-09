"""Gera dados fictícios para testar e medir o Compara SPED.

Cria um SPED (EFD ICMS/IPI) e os XML de NF-e correspondentes, com divergências
plantadas em posições conhecidas, e grava ``esperado.json`` com as contagens
que a comparação deve encontrar. NUNCA usar como documento fiscal.

    python gerar_amostra.py --destino PASTA --notas 100000 --formato pasta
    python gerar_amostra.py --destino PASTA --notas 100000 --formato zip
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from synote.fiscal.chave import montar  # noqa: E402

_BR = timezone(timedelta(hours=-3))
EMPRESA = ("11222333000181", "EMPRESA DEMONSTRACAO LTDA", "SE")
CLIENTE = ("60746948000112", "CLIENTE DEMONSTRACAO SA", "SE")
FORNECEDORES = [("45997418000153", "FORNECEDOR DEMONSTRACAO LTDA", "BA"),
                ("07526557000100", "ATACADO DEMONSTRACAO SA", "SP")]
_NS = "http://www.portalfiscal.inf.br/nfe"
_ENDERECO = ("<xLgr>RUA DE DEMONSTRACAO</xLgr><nro>100</nro><xBairro>CENTRO</xBairro><cMun>2802908</cMun>"
             "<xMun>ITABAIANA</xMun><UF>{uf}</UF><CEP>49500000</CEP><cPais>1058</cPais><xPais>BRASIL</xPais>")
_ASSINATURA = (
    '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"><SignedInfo>'
    '<CanonicalizationMethod Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"/>'
    '<SignatureMethod Algorithm="http://www.w3.org/2000/09/xmldsig#rsa-sha1"/><Reference URI="#NFe">'
    '<Transforms><Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/></Transforms>'
    '<DigestMethod Algorithm="http://www.w3.org/2000/09/xmldsig#sha1"/>'
    "<DigestValue>ZGVtb25zdHJhY2FvZGVtb25zdHJhY2Fv</DigestValue></Reference></SignedInfo>"
    f"<SignatureValue>{'ZGVtbw' * 57}==</SignatureValue><KeyInfo><X509Data>"
    f"<X509Certificate>{'REVNT05TVFJBQ0FP' * 125}</X509Certificate></X509Data></KeyInfo></Signature>")


def nfe_xml(chave: str, emit: tuple, dest: tuple, numero: int, emitido: datetime, itens: int = 4,
            tp_nf: str = "1", cstat: str | None = "100") -> bytes:
    """NF-e fictícia de tamanho realista; ``cstat=None`` gera o XML sem protocolo."""
    valor = 100 * itens
    dets = "".join(
        f'<det nItem="{i}"><prod><cProd>{i:05d}</cProd><cEAN>SEM GTIN</cEAN>'
        f"<xProd>PRODUTO DE DEMONSTRACAO NUMERO {i}</xProd><NCM>21069090</NCM><CFOP>5102</CFOP><uCom>UN</uCom>"
        "<qCom>10.0000</qCom><vUnCom>10.0000000000</vUnCom><vProd>100.00</vProd><cEANTrib>SEM GTIN</cEANTrib>"
        "<uTrib>UN</uTrib><qTrib>10.0000</qTrib><vUnTrib>10.0000000000</vUnTrib><indTot>1</indTot></prod>"
        "<imposto><ICMS><ICMS00><orig>0</orig><CST>00</CST><modBC>3</modBC><vBC>100.00</vBC><pICMS>18.00</pICMS>"
        "<vICMS>18.00</vICMS></ICMS00></ICMS><PIS><PISAliq><CST>01</CST><vBC>100.00</vBC><pPIS>1.65</pPIS>"
        "<vPIS>1.65</vPIS></PISAliq></PIS><COFINS><COFINSAliq><CST>01</CST><vBC>100.00</vBC><pCOFINS>7.60</pCOFINS>"
        "<vCOFINS>7.60</vCOFINS></COFINSAliq></COFINS></imposto></det>"
        for i in range(1, itens + 1))
    nota = (
        f'<NFe xmlns="{_NS}"><infNFe Id="NFe{chave}" versao="4.00"><ide><cUF>{chave[:2]}</cUF>'
        f"<cNF>{chave[35:43]}</cNF><natOp>VENDA DE MERCADORIA</natOp><mod>55</mod><serie>1</serie>"
        f"<nNF>{numero}</nNF><dhEmi>{emitido.isoformat()}</dhEmi><tpNF>{tp_nf}</tpNF><idDest>1</idDest>"
        "<cMunFG>2802908</cMunFG><tpImp>1</tpImp><tpEmis>1</tpEmis><cDV>0</cDV><tpAmb>2</tpAmb><finNFe>1</finNFe>"
        "<indFinal>0</indFinal><indPres>1</indPres><procEmi>0</procEmi><verProc>DEMO</verProc></ide>"
        f"<emit><CNPJ>{emit[0]}</CNPJ><xNome>{emit[1]}</xNome><enderEmit>{_ENDERECO.format(uf=emit[2])}</enderEmit>"
        "<IE>271234567</IE><CRT>3</CRT></emit>"
        f"<dest><CNPJ>{dest[0]}</CNPJ><xNome>{dest[1]}</xNome><enderDest>{_ENDERECO.format(uf=dest[2])}</enderDest>"
        f"<indIEDest>1</indIEDest><IE>123456789</IE></dest>{dets}"
        f"<total><ICMSTot><vBC>{valor}.00</vBC><vICMS>{18 * itens}.00</vICMS><vICMSDeson>0.00</vICMSDeson>"
        f"<vFCP>0.00</vFCP><vBCST>0.00</vBCST><vST>0.00</vST><vProd>{valor}.00</vProd><vFrete>0.00</vFrete>"
        "<vSeg>0.00</vSeg><vDesc>0.00</vDesc><vII>0.00</vII><vIPI>0.00</vIPI><vPIS>0.00</vPIS><vCOFINS>0.00</vCOFINS>"
        f"<vOutro>0.00</vOutro><vNF>{valor}.00</vNF></ICMSTot></total><transp><modFrete>9</modFrete></transp>"
        f"<pag><detPag><tPag>01</tPag><vPag>{valor}.00</vPag></detPag></pag></infNFe>{_ASSINATURA}</NFe>")
    if cstat is None:
        return ('<?xml version="1.0" encoding="UTF-8"?>' + nota).encode()
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><nfeProc xmlns="{_NS}" versao="4.00">{nota}'
        f'<protNFe versao="4.00"><infProt><tpAmb>2</tpAmb><verAplic>DEMO</verAplic><chNFe>{chave}</chNFe>'
        f"<dhRecbto>{emitido.isoformat()}</dhRecbto><nProt>128{numero:012d}</nProt>"
        f"<digVal>ZGVtb25zdHJhY2FvZGVtb25zdHJhY2Fv</digVal><cStat>{cstat}</cStat>"
        "<xMotivo>DEMONSTRACAO</xMotivo></infProt></protNFe></nfeProc>").encode()


def evento_cancelamento_xml(chave: str, autor: str, quando: datetime) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><procEventoNFe xmlns="{_NS}" versao="1.00"><evento versao="1.00">'
        f'<infEvento Id="ID110111{chave}01"><cOrgao>{chave[:2]}</cOrgao><tpAmb>2</tpAmb><CNPJ>{autor}</CNPJ>'
        f"<chNFe>{chave}</chNFe><dhEvento>{quando.isoformat()}</dhEvento><tpEvento>110111</tpEvento>"
        '<nSeqEvento>1</nSeqEvento><verEvento>1.00</verEvento><detEvento versao="1.00">'
        "<descEvento>Cancelamento</descEvento><nProt>128000000000001</nProt><xJust>DEMONSTRACAO DE CANCELAMENTO</xJust>"
        '</detEvento></infEvento></evento><retEvento versao="1.00"><infEvento><tpAmb>2</tpAmb><cStat>135</cStat>'
        f"<xMotivo>Evento registrado e vinculado a NF-e</xMotivo><chNFe>{chave}</chNFe><tpEvento>110111</tpEvento>"
        f"<nSeqEvento>1</nSeqEvento><dhRegEvento>{quando.isoformat()}</dhRegEvento><nProt>128000000000002</nProt>"
        "</infEvento></retEvento></procEventoNFe>").encode()


def _linha(*campos) -> str:
    return "|" + "|".join(str(c) for c in campos) + "|"


def _c100(chave: str, numero: int, oper: str, emit: str, part: str, data: str, valor: str, icms: str,
          sit: str = "00") -> str:
    return _linha("C100", oper, emit, part, "55", sit, "1", numero, chave, data, data, valor, *[""] * 9, icms, "",
                  "0,00", "0,00", "0,00", "0,00")


def gerar(destino: Path, notas: int, formato: str = "pasta", itens: int = 4, ano: int = 2026, mes: int = 11) -> dict:
    """Grava ``sped.txt``, os XML (pasta ``xml`` ou ``xml.zip``) e devolve o que a comparação deve achar."""
    destino.mkdir(parents=True, exist_ok=True)
    esperado = {c: 0 for c in ("falta_no_sped", "falta_no_cofre", "valor_divergente", "imposto_divergente",
                               "cancelada_escriturada", "duplicados", "invalidos", "eventos")}
    linhas: list[str] = []
    arquivos = 0

    pacote = interno = None
    buffer_interno = io.BytesIO()
    if formato != "pasta":
        pacote = zipfile.ZipFile(destino / "xml.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=1)
    if formato == "zip-aninhado":
        interno = zipfile.ZipFile(buffer_interno, "w", zipfile.ZIP_DEFLATED, compresslevel=1)

    def fechar_interno(indice: int) -> None:
        nonlocal interno, buffer_interno
        interno.close()
        pacote.writestr(f"lote-{indice:04d}.zip", buffer_interno.getvalue(), zipfile.ZIP_STORED)
        buffer_interno = io.BytesIO()
        interno = zipfile.ZipFile(buffer_interno, "w", zipfile.ZIP_DEFLATED, compresslevel=1)

    def gravar(nome: str, conteudo: bytes) -> None:
        nonlocal arquivos
        arquivos += 1
        if formato == "pasta":
            pasta = destino / "xml" / f"{(arquivos - 1) // 1000:04d}"
            if (arquivos - 1) % 1000 == 0:
                pasta.mkdir(parents=True, exist_ok=True)
            (pasta / nome).write_bytes(conteudo)
        elif formato == "zip":
            pacote.writestr(f"{(arquivos - 1) // 1000:04d}/{nome}", conteudo)
        else:
            interno.writestr(nome, conteudo)
            if arquivos % 5000 == 0:
                fechar_interno(arquivos // 5000)

    valor, icms = f"{100 * itens},00", f"{18 * itens},00"
    for n in range(1, notas + 1):
        entrada = n % 10 < 3
        emit = FORNECEDORES[n % 2] if entrada else EMPRESA
        dest = EMPRESA if entrada else CLIENTE
        emitido = datetime(ano, mes, 1 + n % 28, 8 + n % 10, n % 60, tzinfo=_BR)
        chave = montar(emit[2], f"{ano % 100:02d}{mes:02d}", emit[0], "55", 1, n, "1", n % 10 ** 8)
        data = emitido.strftime("%d%m%Y")
        registro = dict(chave=chave, numero=n, oper="0" if entrada else "1", emit="1" if entrada else "0",
                        part=f"F{n % 2}" if entrada else "C1", data=data, valor=valor, icms=icms)
        caso = n % 1000
        cstat: str | None = "100"
        if caso == 1:    # XML sem registro no SPED
            registro = None
            esperado["falta_no_sped"] += 1
        elif caso == 2:  # valor do documento diferente no SPED
            registro["valor"] = f"{100 * itens + 10},00"
            esperado["valor_divergente"] += 1
        elif caso == 3:  # ICMS diferente no SPED
            registro["icms"] = f"{18 * itens + 5},00"
            esperado["imposto_divergente"] += 1
        elif caso == 6:  # escriturada, sem XML
            esperado["falta_no_cofre"] += 1
        elif caso == 7:  # cancelada no protocolo e escriturada como cancelada: sem divergência
            cstat = "101"
            registro.update(sit="02", valor="", icms="", data="")
        if registro is not None:
            linhas.append(_c100(**registro))
        if caso != 6:
            gravar(f"{chave}-nfe.xml", nfe_xml(chave, emit, dest, n, emitido, itens, cstat=cstat))
        if caso == 4:    # cancelada por evento, mas escriturada como regular
            gravar(f"{chave}-can.xml", evento_cancelamento_xml(chave, emit[0], emitido + timedelta(hours=2)))
            esperado["cancelada_escriturada"] += 1
            esperado["eventos"] += 1
        elif caso == 5:  # o mesmo documento duas vezes, uma delas sem protocolo
            gravar(f"{chave}-copia.xml", nfe_xml(chave, emit, dest, n, emitido, itens, cstat=None))
            esperado["duplicados"] += 1
        elif caso == 8:  # arquivo estragado
            gravar(f"estragado-{n}.xml", b"<nfeProc><NFe>arquivo cortado")
            esperado["invalidos"] += 1

    if interno is not None:
        if arquivos % 5000:
            fechar_interno(arquivos // 5000 + 1)
        else:
            interno.close()
    if pacote is not None:
        pacote.close()

    ultimo = (datetime(ano + mes // 12, mes % 12 + 1, 1) - timedelta(days=1)).day
    corpo = [
        _linha("0000", "020", "0", f"01{mes:02d}{ano}", f"{ultimo:02d}{mes:02d}{ano}", EMPRESA[1], EMPRESA[0], "",
               "SE", "271234567", "2802908", "", "", "A", "1"),
        _linha("0001", "0"),
        _linha("0150", "C1", CLIENTE[1], "1058", CLIENTE[0], "", "123456789"),
        _linha("0150", "F0", FORNECEDORES[0][1], "1058", FORNECEDORES[0][0], "", "123456789"),
        _linha("0150", "F1", FORNECEDORES[1][1], "1058", FORNECEDORES[1][0], "", "123456789"),
        _linha("C001", "0"), *linhas, _linha("9999", len(linhas) + 7),
    ]
    (destino / "sped.txt").write_bytes(("\r\n".join(corpo) + "\r\n").encode("latin-1"))
    esperado.update(notas=notas, arquivos=arquivos, total_sped=len(linhas),
                    total_divergencias=sum(esperado[c] for c in ("falta_no_sped", "falta_no_cofre", "valor_divergente",
                                                                 "imposto_divergente", "cancelada_escriturada")))
    (destino / "esperado.json").write_text(json.dumps(esperado, indent=2), encoding="utf-8")
    return esperado


def main() -> int:
    p = argparse.ArgumentParser(description="Gera SPED e XML fictícios para testar o Compara SPED.")
    p.add_argument("--destino", required=True, type=Path)
    p.add_argument("--notas", type=int, default=1000)
    p.add_argument("--formato", choices=("pasta", "zip", "zip-aninhado"), default="pasta")
    p.add_argument("--itens", type=int, default=4, help="itens por nota (define o tamanho do XML)")
    args = p.parse_args()
    print(json.dumps(gerar(args.destino, args.notas, args.formato, args.itens)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
