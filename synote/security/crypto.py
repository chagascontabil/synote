"""Criptografia em repouso (envelope encryption, AES-256-GCM).

Cada segredo recebe uma chave de dados (DEK) aleatória; a DEK é embrulhada
pela chave mestra (KEK), que fica fora do banco (variável de ambiente ou,
futuramente, um KMS). O contexto (AAD) amarra o texto cifrado ao dono do
dado — um blob copiado para outro escritório/registro não decifra.

Formato do blob:  b"SY1" | len(kid) | kid | nonce_kek(12) | dek_cifrada(48)
                  | nonce(12) | ciphertext+tag
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import get_settings

_MAGIC = b"SY1"


class ErroCripto(Exception):
    pass


def cifrar(dado: bytes, contexto: str) -> bytes:
    s = get_settings()
    kid = s.master_key_id.encode()
    kek = s.master_keys()[s.master_key_id]
    aad = contexto.encode()
    dek = AESGCM.generate_key(256)
    n_kek = secrets.token_bytes(12)
    dek_cif = AESGCM(kek).encrypt(n_kek, dek, _MAGIC + kid + aad)
    nonce = secrets.token_bytes(12)
    ct = AESGCM(dek).encrypt(nonce, dado, aad)
    return _MAGIC + bytes([len(kid)]) + kid + n_kek + dek_cif + nonce + ct


def decifrar(blob: bytes, contexto: str) -> bytes:
    try:
        if blob[:3] != _MAGIC:
            raise ErroCripto("Formato de dado cifrado desconhecido.")
        tam = blob[3]
        kid = blob[4:4 + tam]
        p = 4 + tam
        n_kek, dek_cif = blob[p:p + 12], blob[p + 12:p + 60]
        nonce, ct = blob[p + 60:p + 72], blob[p + 72:]
        chaves = get_settings().master_keys()
        kek = chaves.get(kid.decode())
        if kek is None:
            raise ErroCripto(f"Chave mestra '{kid.decode()}' indisponível.")
        aad = contexto.encode()
        dek = AESGCM(kek).decrypt(n_kek, dek_cif, _MAGIC + kid + aad)
        return AESGCM(dek).decrypt(nonce, ct, aad)
    except InvalidTag as e:
        raise ErroCripto("Falha ao decifrar: dado adulterado ou contexto incorreto.") from e
    except (IndexError, ValueError) as e:
        raise ErroCripto("Dado cifrado corrompido.") from e


def cifrar_texto(texto: str, contexto: str) -> bytes:
    return cifrar(texto.encode("utf-8"), contexto)


def decifrar_texto(blob: bytes, contexto: str) -> str:
    return decifrar(blob, contexto).decode("utf-8")


def precisa_recifrar(blob: bytes) -> bool:
    """True se o blob foi cifrado com uma chave mestra antiga (rotação)."""
    tam = blob[3]
    return blob[4:4 + tam].decode() != get_settings().master_key_id


def novo_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    """Hash de tokens de alta entropia (sessão, API key, reset de senha)."""
    chave = get_settings().secret_key.encode()
    return hmac.new(chave, token.encode(), hashlib.sha256).hexdigest()


def comparar(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
