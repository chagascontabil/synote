"""Infra de testes: banco SQLite temporário, SEFAZ simulada e certificado de teste."""

import datetime as dt
import os
import tempfile

import pytest

# Reaproveita o diretório se o módulo for importado de novo (ex.: "from tests.conftest import ...").
_TMP = os.environ.get("SYNOTE_TEST_DIR") or tempfile.mkdtemp(prefix="synote-test-")
os.environ["SYNOTE_TEST_DIR"] = _TMP
os.environ["SYNOTE_ENV"] = "test"
os.environ["SYNOTE_DATA_DIR"] = _TMP
os.environ["SYNOTE_DATABASE_URL"] = ""
os.environ["SYNOTE_SEFAZ_SIMULADO"] = "true"
os.environ["SYNOTE_ENV_FILE"] = os.path.join(_TMP, "nao-existe.env")


def gerar_pfx(cnpj: str = "11222333000181", nome: str = "EMPRESA TESTE LTDA", senha: str = "senha-teste",
              dias: int = 365) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sujeito = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{nome}:{cnpj}")])
    agora = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(sujeito).issuer_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AC TESTE SYNOTE")]))
        .public_key(chave.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(agora - dt.timedelta(days=1)).not_valid_after(agora + dt.timedelta(days=dias))
        .sign(chave, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(b"teste", chave, cert, None,
                                                 serialization.BestAvailableEncryption(senha.encode()))


@pytest.fixture()
def db():
    from synote import db as dbmod
    from synote.config import get_settings

    get_settings.cache_clear()
    dbmod.reset_engine()
    caminho = os.path.join(_TMP, "synote.sqlite3")
    for sufixo in ("", "-wal", "-shm"):
        if os.path.exists(caminho + sufixo):
            os.remove(caminho + sufixo)
    dbmod.criar_tabelas()
    sessao = dbmod.SessionLocal()
    yield sessao
    sessao.close()
    dbmod.reset_engine()


@pytest.fixture()
def escritorio(db):
    from synote.models import Empresa, Tenant

    t = Tenant(nome="Escritório Teste")
    db.add(t)
    db.flush()
    e = Empresa(tenant_id=t.id, documento="11222333000181", razao_social="EMPRESA TESTE LTDA", uf="SE")
    db.add(e)
    db.commit()
    return t, e
