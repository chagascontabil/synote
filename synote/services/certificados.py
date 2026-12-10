"""Cofre de certificados digitais A1."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db import agora, aware
from ..fiscal.certificado import CertificadoA1, ErroCertificado
from ..models import Certificado, ControleNSU, Empresa, Usuario
from ..security.crypto import cifrar, cifrar_texto, decifrar, decifrar_texto
from .registro import alertar, auditar, resolver_alerta

TAMANHO_MAX_PFX = 64 * 1024


def _ctx(tenant_id: int, fingerprint: str, parte: str) -> str:
    return f"cert|{tenant_id}|{fingerprint}|{parte}"


TEMPO_MAX_ABERTURA = 15  # segundos
_ABRIR_PFX = """
import base64, json, sys
from cryptography.hazmat.primitives.serialization import pkcs12
dados = json.loads(sys.stdin.read())
try:
    pkcs12.load_key_and_certificates(base64.b64decode(dados["p"]), dados["s"].encode("utf-8"))
except Exception:
    pass
"""


def _recusar_pfx_lento(pfx: bytes, senha: str) -> None:
    """Abre o arquivo em um processo à parte com tempo máximo: um PFX montado com
    número absurdo de iterações prenderia o servidor por minutos."""
    codigo = _ABRIR_PFX
    entrada = json.dumps({"p": base64.b64encode(pfx).decode(), "s": senha})
    try:
        subprocess.run([sys.executable, "-I", "-c", codigo], input=entrada, text=True, timeout=TEMPO_MAX_ABERTURA,
                       capture_output=True, check=False)
    except subprocess.TimeoutExpired as e:
        raise ErroCertificado("Não foi possível abrir o certificado: arquivo fora do padrão.") from e
    except OSError:
        return


def salvar(db: Session, tenant_id: int, pfx: bytes, senha: str, usuario: Usuario | None = None,
           ip: str | None = None) -> Certificado:
    """Valida, cifra e guarda o A1; vincula às empresas do mesmo CNPJ-base."""
    if not pfx or len(pfx) > TAMANHO_MAX_PFX:
        raise ErroCertificado("Arquivo de certificado vazio ou grande demais.")
    _recusar_pfx_lento(pfx, senha)
    a1 = CertificadoA1(pfx, senha)
    info = a1.info
    if info.vencido:
        raise ErroCertificado(f"Este certificado venceu em {info.valido_ate:%d/%m/%Y}.")
    if not info.documento:
        raise ErroCertificado("Não foi possível identificar o CNPJ/CPF do certificado (é um e-CNPJ/e-CPF ICP-Brasil?).")

    cert = db.scalar(select(Certificado).where(Certificado.tenant_id == tenant_id,
                                               Certificado.fingerprint == info.fingerprint))
    if cert is None:
        cert = Certificado(tenant_id=tenant_id, fingerprint=info.fingerprint,
                           criado_por=usuario.id if usuario else None)
        db.add(cert)
    cert.titular, cert.documento, cert.emissor = info.titular[:250], info.documento, (info.emissor or "")[:250]
    cert.serial, cert.valido_de, cert.valido_ate = info.serial, info.valido_de, info.valido_ate
    cert.pfx_cifrado = cifrar(pfx, _ctx(tenant_id, info.fingerprint, "pfx"))
    cert.senha_cifrada = cifrar_texto(senha, _ctx(tenant_id, info.fingerprint, "senha"))
    cert.ativo = True
    db.flush()

    # Vincula às empresas do mesmo CNPJ-base (matriz e filiais) ou mesmo CPF
    filtro = Empresa.documento.like(cert.raiz + "%") if len(cert.documento) == 14 else Empresa.documento == cert.documento
    for emp in db.scalars(select(Empresa).where(Empresa.tenant_id == tenant_id, filtro)):
        atual = emp.certificado
        if atual is None or not atual.ativo or aware(atual.valido_ate) <= aware(cert.valido_ate):
            emp.certificado_id = cert.id
            resolver_alerta(db, tenant_id, f"cert-ausente:{emp.id}")
            # a captura que parou por falta de certificado volta a rodar no próximo ciclo
            db.execute(update(ControleNSU).where(ControleNSU.empresa_id == emp.id, ControleNSU.ultimo_cstat == "cert")
                       .values(proxima_consulta_em=agora(), ultimo_cstat=None, ultimo_motivo=None))
    resolver_alerta(db, tenant_id, f"cert-vence:{cert.documento}")
    auditar(db, "certificado.salvar", usuario=usuario, tenant_id=tenant_id, ip=ip,
            alvo=f"certificado:{cert.id}", detalhes={"titular": cert.titular, "documento": cert.documento,
                                                     "valido_ate": cert.valido_ate.isoformat()})
    return cert


def abrir(cert: Certificado) -> CertificadoA1:
    """Decifra o A1 em memória para uso imediato."""
    pfx = decifrar(cert.pfx_cifrado, _ctx(cert.tenant_id, cert.fingerprint, "pfx"))
    senha = decifrar_texto(cert.senha_cifrada, _ctx(cert.tenant_id, cert.fingerprint, "senha"))
    return CertificadoA1(pfx, senha)


def certificado_da_empresa(db: Session, empresa: Empresa) -> Certificado | None:
    """Certificado válido da empresa (próprio ou de outro CNPJ da mesma raiz)."""
    agora_ = agora()
    c = empresa.certificado
    if c is not None and c.ativo and aware(c.valido_ate) > agora_:
        return c
    filtro = Certificado.documento.like(empresa.raiz + "%") if len(empresa.documento) == 14 \
        else Certificado.documento == empresa.documento
    c = db.scalar(select(Certificado).where(
        Certificado.tenant_id == empresa.tenant_id, Certificado.ativo.is_(True),
        Certificado.valido_ate > agora_, filtro).order_by(Certificado.valido_ate.desc()))
    if c is not None:
        empresa.certificado_id = c.id
    return c


def situacao(cert: Certificado | None) -> tuple[str, str]:
    """(código, rótulo) para exibição: ok | vencendo | vencido | ausente."""
    if cert is None or not cert.ativo:
        return "ausente", "Sem certificado"
    dias = (aware(cert.valido_ate) - agora()).days
    if dias < 0:
        return "vencido", "Vencido"
    if dias <= 30:
        return "vencendo", f"Vence em {dias} dia{'s' if dias != 1 else ''}"
    return "ok", "Válido"


def verificar_vencimentos(db: Session) -> int:
    """Gera alertas de certificados a vencer (30 dias) e vencidos."""
    limite = agora() + timedelta(days=30)
    n = 0
    for c in db.scalars(select(Certificado).where(Certificado.ativo.is_(True), Certificado.valido_ate <= limite)):
        dias = (aware(c.valido_ate) - agora()).days
        # ignora se já existe certificado mais novo para o mesmo documento
        novo = db.scalar(select(Certificado.id).where(
            Certificado.tenant_id == c.tenant_id, Certificado.documento == c.documento,
            Certificado.ativo.is_(True), Certificado.valido_ate > limite))
        if novo:
            continue
        if dias < 0:
            msg, sev = f"O certificado de {c.titular} venceu em {aware(c.valido_ate):%d/%m/%Y}.", "erro"
        else:
            msg, sev = f"O certificado de {c.titular} vence em {dias} dia(s) ({aware(c.valido_ate):%d/%m/%Y}).", "aviso"
        alertar(db, c.tenant_id, f"cert-vence:{c.documento}", "certificado", msg, sev)
        n += 1
    return n
