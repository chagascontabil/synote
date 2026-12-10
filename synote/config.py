"""Configuração central do Synote.

Tudo vem de variáveis de ambiente com prefixo ``SYNOTE_`` (ou de um arquivo
.env). Segredos nunca ficam no repositório: em desenvolvimento eles são
gerados automaticamente em ``<data_dir>/secrets.json``; em produção são
obrigatórios no ambiente.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    if os.environ.get("SYNOTE_DATA_DIR"):
        return Path(os.environ["SYNOTE_DATA_DIR"])
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Synote"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "synote"


def _env_files() -> tuple[str, ...]:
    files = []
    explicit = os.environ.get("SYNOTE_ENV_FILE")
    if explicit:
        files.append(explicit)
    files.append(str(_default_data_dir() / ".env"))
    files.append(".env")
    return tuple(files)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SYNOTE_", env_file=_env_files(), extra="ignore")

    env: Literal["dev", "prod", "test"] = "dev"
    data_dir: Path = Field(default_factory=_default_data_dir)
    database_url: str = ""
    base_url: str = "http://localhost:8000"

    # Segredos (base64 urlsafe de 32 bytes)
    secret_key: str = ""
    master_key: str = ""
    master_key_id: str = "k1"
    # Chaves antigas para rotação: JSON {"k0": "<base64>"}
    master_keys_antigas: str = ""

    # Sessão / login
    sessao_horas: int = 12
    sessao_ociosa_minutos: int = 120
    login_max_falhas: int = 5
    login_bloqueio_minutos: int = 15
    senha_tamanho_minimo: int = 10
    permitir_cadastro: bool = False  # autoatendimento de novos escritórios

    # SEFAZ: 1 = produção, 2 = homologação
    sefaz_ambiente: int = 1
    sefaz_timeout: int = 60
    # Simulador interno (para desenvolvimento/testes, sem tocar na SEFAZ)
    sefaz_simulado: bool = False

    # Worker
    # Roda o worker dentro do processo web (prático em desenvolvimento / instalação simples)
    worker_embutido: bool = True
    worker_intervalo_segundos: int = 15
    worker_threads: int = 4
    captura_intervalo_minutos: int = 65  # > 1h exigida pela SEFAZ entre consultas vazias
    saida_consultas_por_hora: int = 40   # teto de consultas de protocolo por CNPJ/hora
    saida_lacunas_max: int = 30          # números seguidos inexistentes até parar a varredura
    # Download do XML das notas emitidas no portal da SVRS (UFs autorizadas pela SVRS)
    svrs_download: bool = True
    svrs_downloads_por_hora: int = 60    # teto de notas baixadas por CNPJ/hora
    svrs_intervalo_segundos: float = 5   # intervalo mínimo entre requisições ao portal (cerca de 15 s por nota)
    svrs_timeout: int = 30

    # E-mail (alertas / redefinição de senha)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""

    # Consulta de CNPJ em bases públicas (cadastro da Receita). Desligada, só o que já foi guardado é usado.
    consulta_cnpj: bool = True

    # Proxy reverso confiável (para ler X-Forwarded-For)
    trusted_proxies: str = "127.0.0.1"

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def db_url(self) -> str:
        if self.database_url:
            url = self.database_url
            if url.startswith("postgres://"):
                url = "postgresql+psycopg://" + url[len("postgres://"):]
            elif url.startswith("postgresql://"):
                url = "postgresql+psycopg://" + url[len("postgresql://"):]
            return url
        return f"sqlite:///{(self.data_dir / 'synote.sqlite3').as_posix()}"

    @property
    def arquivos_dir(self) -> Path:
        p = self.data_dir / "arquivos"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def master_keys(self) -> dict[str, bytes]:
        keys = {self.master_key_id: _b64key(self.master_key)}
        if self.master_keys_antigas:
            for kid, val in json.loads(self.master_keys_antigas).items():
                keys[kid] = _b64key(val)
        return keys


def _b64key(value: str) -> bytes:
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(raw) != 32:
        raise ValueError("Chave mestra inválida: esperado 32 bytes em base64 urlsafe.")
    return raw


def gerar_chave() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


def _carregar_segredos_dev(s: Settings) -> None:
    """Em dev/test, gera e persiste segredos fora do repositório."""
    s.data_dir.mkdir(parents=True, exist_ok=True)
    arq = s.data_dir / "secrets.json"
    dados: dict[str, str] = {}
    if arq.exists():
        dados = json.loads(arq.read_text(encoding="utf-8"))
    mudou = False
    for campo in ("secret_key", "master_key"):
        if not getattr(s, campo):
            if campo not in dados:
                dados[campo] = gerar_chave()
                mudou = True
            setattr(s, campo, dados[campo])
    if mudou:
        arq.write_text(json.dumps(dados, indent=2), encoding="utf-8")
        try:
            os.chmod(arq, 0o600)
        except OSError:
            pass


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.env == "prod":
        faltando = [c for c in ("secret_key", "master_key", "database_url") if not getattr(s, c)]
        if faltando:
            raise RuntimeError(
                "Configuração de produção incompleta. Defina: "
                + ", ".join("SYNOTE_" + c.upper() for c in faltando)
            )
        if not s.base_url.startswith("https://"):
            raise RuntimeError("Em produção SYNOTE_BASE_URL deve usar https://")
        if len(s.secret_key) < 32:
            raise RuntimeError("SYNOTE_SECRET_KEY curta demais. Gere com: python -m synote gerar-chave")
        if s.sefaz_simulado:
            raise RuntimeError("SYNOTE_SEFAZ_SIMULADO não pode ficar ligado em produção.")
    else:
        _carregar_segredos_dev(s)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.master_keys()  # valida formato
    return s
