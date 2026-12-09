"""Assinatura XMLDSig enveloped no padrão exigido pelos projetos NF-e/CT-e.

Algoritmos fixados pelo Manual de Orientação do Contribuinte:
C14N 1.0 (inclusive), digest SHA-1 e assinatura RSA-SHA1.
"""

from __future__ import annotations

import base64
import hashlib

from lxml import etree

from .certificado import CertificadoA1

NS_DS = "http://www.w3.org/2000/09/xmldsig#"
_C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"


def _c14n(el: etree._Element) -> bytes:
    return etree.tostring(el, method="c14n", exclusive=False, with_comments=False)


def assinar(raiz: etree._Element, tag_assinada: str, cert: CertificadoA1) -> etree._Element:
    """Assina o elemento ``tag_assinada`` (que possui atributo Id) e anexa a
    <Signature> como irmã imediatamente após ele. Devolve a raiz."""
    alvo = raiz if etree.QName(raiz).localname == tag_assinada else raiz.find(f".//{{*}}{tag_assinada}")
    if alvo is None:
        raise ValueError(f"Elemento {tag_assinada} não encontrado para assinar.")
    ref_id = alvo.get("Id")
    if not ref_id:
        raise ValueError("Elemento a assinar não possui atributo Id.")

    digest = base64.b64encode(hashlib.sha1(_c14n(alvo)).digest()).decode()  # noqa: S324

    sig = etree.Element(f"{{{NS_DS}}}Signature", nsmap={None: NS_DS})
    si = etree.SubElement(sig, f"{{{NS_DS}}}SignedInfo")
    etree.SubElement(si, f"{{{NS_DS}}}CanonicalizationMethod", Algorithm=_C14N)
    etree.SubElement(si, f"{{{NS_DS}}}SignatureMethod", Algorithm=f"{NS_DS}rsa-sha1")
    ref = etree.SubElement(si, f"{{{NS_DS}}}Reference", URI=f"#{ref_id}")
    trs = etree.SubElement(ref, f"{{{NS_DS}}}Transforms")
    etree.SubElement(trs, f"{{{NS_DS}}}Transform", Algorithm=f"{NS_DS}enveloped-signature")
    etree.SubElement(trs, f"{{{NS_DS}}}Transform", Algorithm=_C14N)
    etree.SubElement(ref, f"{{{NS_DS}}}DigestMethod", Algorithm=f"{NS_DS}sha1")
    etree.SubElement(ref, f"{{{NS_DS}}}DigestValue").text = digest

    # A Signature precisa estar na árvore antes de canonicalizar o SignedInfo
    # para herdar corretamente o contexto de namespaces.
    alvo.addnext(sig)
    assinatura = cert.assinar_sha1(_c14n(si))
    etree.SubElement(sig, f"{{{NS_DS}}}SignatureValue").text = base64.b64encode(assinatura).decode()
    ki = etree.SubElement(sig, f"{{{NS_DS}}}KeyInfo")
    x5 = etree.SubElement(ki, f"{{{NS_DS}}}X509Data")
    etree.SubElement(x5, f"{{{NS_DS}}}X509Certificate").text = cert.cert_der_b64()
    return raiz
