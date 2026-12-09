"""Senhas (Argon2id), política de senha e 2FA (TOTP)."""

from __future__ import annotations

import hmac
import secrets
import time

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from ..config import get_settings
from .crypto import hash_token

_ph = PasswordHasher(time_cost=3, memory_cost=64 * 1024, parallelism=2)

# Hash usado para igualar o tempo de resposta quando o e-mail não existe
_HASH_FALSO = _ph.hash("synote-usuario-inexistente")

_SENHAS_FRACAS = {
    "123456789", "1234567890", "12345678910", "senha12345", "password123", "qwertyuiop",
    "synote1234", "contabilidade", "escritorio123", "admin12345", "abcdefghij",
}


def gerar_hash(senha: str) -> str:
    return _ph.hash(senha)


def verificar(senha_hash: str | None, senha: str) -> bool:
    try:
        return _ph.verify(senha_hash or _HASH_FALSO, senha) and senha_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def precisa_rehash(senha_hash: str) -> bool:
    return _ph.check_needs_rehash(senha_hash)


def validar_politica(senha: str, email: str = "") -> str | None:
    """Devolve a mensagem de erro, ou None se a senha é aceitável."""
    minimo = get_settings().senha_tamanho_minimo
    if len(senha) < minimo:
        return f"A senha deve ter pelo menos {minimo} caracteres."
    if len(senha) > 200:
        return "Senha longa demais."
    if senha.lower() in _SENHAS_FRACAS or len(set(senha)) < 5:
        return "Senha muito comum ou repetitiva. Escolha outra."
    if email and email.split("@")[0].lower() in senha.lower() and len(email.split("@")[0]) >= 4:
        return "A senha não pode conter o seu e-mail."
    classes = sum(
        [any(c.islower() for c in senha), any(c.isupper() for c in senha),
         any(c.isdigit() for c in senha), any(not c.isalnum() for c in senha)]
    )
    if classes < 3 and len(senha) < 16:
        return "Use ao menos 3 tipos entre minúsculas, maiúsculas, números e símbolos (ou 16+ caracteres)."
    return None


# ---------- 2FA ----------

def novo_segredo_totp() -> str:
    return pyotp.random_base32()


def uri_totp(segredo: str, email: str) -> str:
    return pyotp.TOTP(segredo).provisioning_uri(name=email, issuer_name="Synote")


def verificar_totp(segredo: str, codigo: str) -> bool:
    codigo = "".join(ch for ch in codigo if ch.isdigit())
    if len(codigo) != 6:
        return False
    return pyotp.TOTP(segredo).verify(codigo, valid_window=1)


def passo_totp(segredo: str, codigo: str) -> int | None:
    """Passo de tempo (30 s) ao qual o código pertence, ou None se não confere.
    Guardar o último passo aceito impede que o mesmo código seja usado duas vezes."""
    codigo = "".join(ch for ch in codigo if ch.isdigit())
    if len(codigo) != 6:
        return None
    totp, atual = pyotp.TOTP(segredo), int(time.time()) // 30
    for passo in (atual, atual - 1, atual + 1):
        if hmac.compare_digest(totp.at(passo * 30), codigo):
            return passo
    return None


def gerar_codigos_recuperacao(n: int = 8) -> tuple[list[str], list[str]]:
    """Devolve (códigos em claro para mostrar uma vez, hashes para guardar)."""
    codigos = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)]
    return codigos, [hash_token(c) for c in codigos]
