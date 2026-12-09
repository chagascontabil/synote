"""Leitura e uso de certificados digitais A1 (PKCS#12 / .pfx).

A chave privada nunca é gravada em claro: para o TLS mútuo, o par é
exportado para um PEM temporário **cifrado com senha aleatória**, carregado
no contexto SSL e apagado em seguida.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import ssl
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12

# OIDs ICP-Brasil (otherName no subjectAltName)
_OID_CNPJ = "2.16.76.1.3.3"
_OID_CPF_DADOS = "2.16.76.1.3.1"


class ErroCertificado(Exception):
    pass


@dataclass
class CertInfo:
    titular: str
    documento: str  # CNPJ (14) ou CPF (11)
    emissor: str
    serial: str
    fingerprint: str
    valido_de: datetime
    valido_ate: datetime

    @property
    def vencido(self) -> bool:
        return self.valido_ate < datetime.now(timezone.utc)

    @property
    def dias_restantes(self) -> int:
        return (self.valido_ate - datetime.now(timezone.utc)).days


class CertificadoA1:
    def __init__(self, pfx: bytes, senha: str):
        try:
            chave, cert, cadeia = pkcs12.load_key_and_certificates(pfx, senha.encode("utf-8"))
        except ValueError as e:
            raise ErroCertificado("Não foi possível abrir o certificado: senha incorreta ou arquivo inválido.") from e
        if chave is None or cert is None:
            raise ErroCertificado("O arquivo não contém certificado com chave privada (precisa ser um A1 .pfx).")
        if not isinstance(chave, rsa.RSAPrivateKey):
            raise ErroCertificado("Somente certificados com chave RSA são suportados.")
        self._chave = chave
        self.cert = cert
        self.cadeia = list(cadeia or [])
        self.info = _extrair_info(cert)

    # ----- assinatura -----
    def assinar_sha1(self, dados: bytes) -> bytes:
        return self._chave.sign(dados, padding.PKCS1v15(), hashes.SHA1())  # noqa: S303 - exigido pela SEFAZ

    def assinar_sha256(self, dados: bytes) -> bytes:
        return self._chave.sign(dados, padding.PKCS1v15(), hashes.SHA256())

    def cert_der_b64(self) -> str:
        import base64

        return base64.b64encode(self.cert.public_bytes(serialization.Encoding.DER)).decode()

    # ----- TLS mútuo -----
    def contexto_ssl(self, cafile: str | None = None) -> ssl.SSLContext:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if cafile:
            ctx.load_verify_locations(cafile=cafile)
        senha_tmp = secrets.token_urlsafe(32).encode()
        pem_chave = self._chave.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(senha_tmp),
        )
        pem_cert = self.cert.public_bytes(serialization.Encoding.PEM)
        for extra in self.cadeia:
            pem_cert += extra.public_bytes(serialization.Encoding.PEM)
        fd, caminho = tempfile.mkstemp(prefix="syn_", suffix=".pem")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(pem_cert + pem_chave)
            ctx.load_cert_chain(caminho, password=senha_tmp)
        finally:
            try:
                Path(caminho).write_bytes(b"\0" * 64)
                os.remove(caminho)
            except OSError:
                pass
        return ctx


def _extrair_info(cert: x509.Certificate) -> CertInfo:
    cn = ""
    try:
        cn = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    except IndexError:
        pass
    emissor = ""
    try:
        emissor = cert.issuer.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value
    except IndexError:
        pass

    documento = ""
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        outros = {o.type_id.dotted_string: o.value for o in san.get_values_for_type(x509.OtherName)}
        if _OID_CNPJ in outros:
            documento = _texto_asn1(outros[_OID_CNPJ])[-14:]
        elif _OID_CPF_DADOS in outros:
            # ddmmaaaa + CPF(11) + ...
            documento = _texto_asn1(outros[_OID_CPF_DADOS])[8:19]
    except x509.ExtensionNotFound:
        pass
    if not documento:
        # Padrão ICP-Brasil: "RAZAO SOCIAL:CNPJ" no CN
        m = re.search(r":([0-9A-Z]{14}|\d{11})$", cn)
        if m:
            documento = m.group(1)
    titular = cn.split(":")[0].strip() if cn else "Titular não identificado"

    return CertInfo(
        titular=titular,
        documento=documento,
        emissor=emissor,
        serial=format(cert.serial_number, "X"),
        fingerprint=hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
        valido_de=cert.not_valid_before_utc,
        valido_ate=cert.not_valid_after_utc,
    )


def _texto_asn1(valor: bytes) -> str:
    """Extrai o texto de um otherName (OCTET STRING / PrintableString / UTF8String)."""
    if len(valor) >= 2 and valor[0] in (0x04, 0x0C, 0x13, 0x16):
        tam = valor[1]
        ini = 2
        if tam & 0x80:
            n = tam & 0x7F
            tam = int.from_bytes(valor[2:2 + n], "big")
            ini = 2 + n
        valor = valor[ini:ini + tam]
    return re.sub(r"[^0-9A-Za-z]", "", valor.decode("latin-1")).upper()
