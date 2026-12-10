"""Modelos de dados do Synote.

Isolamento multiescritório: toda tabela de negócio carrega ``tenant_id`` e
toda consulta parte de um escopo de escritório (ver ``synote.web.deps``).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, DataHoraUTC, agora

PK = BigInteger().with_variant(Integer, "sqlite")
TS = DataHoraUTC

# Papéis de usuário, do mais ao menos privilegiado
PAPEIS = ("dono", "admin", "gerente", "operador", "leitor", "cliente")
PAPEL_NIVEL = {p: i for i, p in enumerate(reversed(PAPEIS))}  # cliente=0 ... dono=5

TIPOS_DOC = ("nfe", "nfce", "cte", "cteos", "mdfe", "nfse", "cfe")


class Tenant(Base):
    """Escritório contábil (cliente do SaaS)."""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    nome: Mapped[str] = mapped_column(String(200))
    documento: Mapped[str | None] = mapped_column(String(14))
    plano: Mapped[str] = mapped_column(String(30), default="padrao")
    max_empresas: Mapped[int] = mapped_column(Integer, default=0)  # 0 = ilimitado
    max_usuarios: Mapped[int] = mapped_column(Integer, default=0)  # 0 = ilimitado
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    exigir_2fa: Mapped[bool] = mapped_column(Boolean, default=False)
    email_avisos: Mapped[str | None] = mapped_column(String(254))  # recebe os avisos do escritório
    telefone: Mapped[str | None] = mapped_column(String(30))
    observacoes: Mapped[str | None] = mapped_column(Text)  # anotações do administrador do Synote
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)


class Usuario(Base):
    __tablename__ = "usuarios"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    nome: Mapped[str] = mapped_column(String(150))
    email: Mapped[str] = mapped_column(String(254), unique=True)
    senha_hash: Mapped[str] = mapped_column(String(255))
    papel: Mapped[str] = mapped_column(String(20), default="operador")
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    superadmin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Quando True, o usuário só enxerga as empresas listadas em usuario_empresas
    restringe_empresas: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_segredo: Mapped[bytes | None] = mapped_column(LargeBinary)  # cifrado
    totp_ultimo_passo: Mapped[int | None] = mapped_column(Integer)
    totp_ativo: Mapped[bool] = mapped_column(Boolean, default=False)
    codigos_recuperacao: Mapped[list | None] = mapped_column(JSON)  # hashes
    falhas_login: Mapped[int] = mapped_column(Integer, default=0)
    bloqueado_ate: Mapped[datetime | None] = mapped_column(TS)
    trocar_senha: Mapped[bool] = mapped_column(Boolean, default=False)
    ultimo_login_em: Mapped[datetime | None] = mapped_column(TS)
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    tenant: Mapped[Tenant] = relationship(lazy="joined")
    empresas_permitidas: Mapped[list["UsuarioEmpresa"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )


class UsuarioEmpresa(Base):
    __tablename__ = "usuario_empresas"

    usuario_id: Mapped[int] = mapped_column(
        ForeignKey("usuarios.id", ondelete="CASCADE"), primary_key=True
    )
    empresa_id: Mapped[int] = mapped_column(
        ForeignKey("empresas.id", ondelete="CASCADE"), primary_key=True
    )


class Sessao(Base):
    __tablename__ = "sessoes"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id", ondelete="CASCADE"), index=True)
    csrf: Mapped[str] = mapped_column(String(64))
    mfa_pendente: Mapped[bool] = mapped_column(Boolean, default=False)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)
    ultimo_uso_em: Mapped[datetime] = mapped_column(TS, default=agora)
    expira_em: Mapped[datetime] = mapped_column(TS)

    usuario: Mapped[Usuario] = relationship(lazy="joined")


class TokenSenha(Base):
    """Token de redefinição de senha / convite (uso único)."""

    __tablename__ = "tokens_senha"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    usuario_id: Mapped[int] = mapped_column(ForeignKey("usuarios.id", ondelete="CASCADE"))
    expira_em: Mapped[datetime] = mapped_column(TS)
    usado_em: Mapped[datetime | None] = mapped_column(TS)


class Certificado(Base):
    """Certificado digital A1 (PFX) cifrado com envelope encryption."""

    __tablename__ = "certificados"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    titular: Mapped[str] = mapped_column(String(250))
    documento: Mapped[str] = mapped_column(String(14), index=True)  # CNPJ/CPF do titular
    emissor: Mapped[str | None] = mapped_column(String(250))
    serial: Mapped[str] = mapped_column(String(80))
    fingerprint: Mapped[str] = mapped_column(String(64))
    valido_de: Mapped[datetime] = mapped_column(TS)
    valido_ate: Mapped[datetime] = mapped_column(TS, index=True)
    pfx_cifrado: Mapped[bytes] = mapped_column(LargeBinary)
    senha_cifrada: Mapped[bytes] = mapped_column(LargeBinary)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    criado_por: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (UniqueConstraint("tenant_id", "fingerprint", name="uq_cert_tenant_fp"),)

    @property
    def raiz(self) -> str:
        return self.documento[:8]


class Empresa(Base):
    """CNPJ/CPF monitorado."""

    __tablename__ = "empresas"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    documento: Mapped[str] = mapped_column(String(14))
    razao_social: Mapped[str] = mapped_column(String(250))
    fantasia: Mapped[str | None] = mapped_column(String(250))
    uf: Mapped[str] = mapped_column(String(2))
    ie: Mapped[str | None] = mapped_column(String(20))
    im: Mapped[str | None] = mapped_column(String(20))
    cod_municipio: Mapped[str | None] = mapped_column(String(7))
    regime: Mapped[str | None] = mapped_column(String(30))
    codigo_erp: Mapped[str | None] = mapped_column(String(30))  # código da empresa no Domínio
    tags: Mapped[list | None] = mapped_column(JSON)
    observacoes: Mapped[str | None] = mapped_column(Text)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    certificado_id: Mapped[int | None] = mapped_column(
        ForeignKey("certificados.id", ondelete="SET NULL")
    )
    # Serviços de captura habilitados
    capt_nfe: Mapped[bool] = mapped_column(Boolean, default=True)
    capt_cte: Mapped[bool] = mapped_column(Boolean, default=True)
    capt_nfse: Mapped[bool] = mapped_column(Boolean, default=True)
    capt_saida: Mapped[bool] = mapped_column(Boolean, default=True)
    # Manifestação automática: "" (desligada) | "ciencia"
    manifestacao_auto: Mapped[str] = mapped_column(String(20), default="ciencia")
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    certificado: Mapped[Certificado | None] = relationship(lazy="joined")

    __table_args__ = (UniqueConstraint("tenant_id", "documento", name="uq_empresa_tenant_doc"),)

    @property
    def raiz(self) -> str:
        return self.documento[:8]

    @property
    def nome(self) -> str:
        return self.fantasia or self.razao_social


class ControleNSU(Base):
    """Posição da fila de distribuição (NSU) por empresa e serviço."""

    __tablename__ = "controle_nsu"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    servico: Mapped[str] = mapped_column(String(10))  # nfe | cte | nfse
    ult_nsu: Mapped[str] = mapped_column(String(20), default="0")
    max_nsu: Mapped[str] = mapped_column(String(20), default="0")
    proxima_consulta_em: Mapped[datetime | None] = mapped_column(TS, index=True)
    ultima_consulta_em: Mapped[datetime | None] = mapped_column(TS)
    ultimo_cstat: Mapped[str | None] = mapped_column(String(10))
    ultimo_motivo: Mapped[str | None] = mapped_column(String(500))
    erros_seguidos: Mapped[int] = mapped_column(Integer, default=0)
    total_docs: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (UniqueConstraint("empresa_id", "servico", name="uq_nsu_empresa_servico"),)


class Documento(Base):
    """Documento fiscal capturado (NF-e, NFC-e, CT-e, NFS-e, ...)."""

    __tablename__ = "documentos"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    tipo: Mapped[str] = mapped_column(String(6))  # ver TIPOS_DOC
    chave: Mapped[str] = mapped_column(String(60))
    modelo: Mapped[str | None] = mapped_column(String(4))
    serie: Mapped[str | None] = mapped_column(String(10))
    numero: Mapped[int | None] = mapped_column(BigInteger)
    emitido_em: Mapped[datetime | None] = mapped_column(TS)
    # Papel da empresa no documento: emitente | destinatario | tomador | remetente | ... | terceiro
    papel: Mapped[str] = mapped_column(String(15), default="destinatario")
    # Visão do escritório: entrada (recebida/tomada) | saida (emitida/prestada)
    operacao: Mapped[str] = mapped_column(String(8), default="entrada")
    tp_nf: Mapped[str | None] = mapped_column(String(1))  # 0 entrada / 1 saída (visão do emitente)
    natureza: Mapped[str | None] = mapped_column(String(120))
    cfop: Mapped[str | None] = mapped_column(String(4))  # CFOP predominante
    emit_doc: Mapped[str | None] = mapped_column(String(14))
    emit_nome: Mapped[str | None] = mapped_column(String(250))
    emit_uf: Mapped[str | None] = mapped_column(String(2))
    dest_doc: Mapped[str | None] = mapped_column(String(14))
    dest_nome: Mapped[str | None] = mapped_column(String(250))
    dest_uf: Mapped[str | None] = mapped_column(String(2))
    valor: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_icms: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_st: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_ipi: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_pis: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_cofins: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    valor_iss: Mapped[Decimal | None] = mapped_column(Numeric(15, 2))
    # autorizada | cancelada | denegada | inutilizada | desconhecida
    situacao: Mapped[str] = mapped_column(String(15), default="autorizada")
    protocolo: Mapped[str | None] = mapped_column(String(20))
    completo: Mapped[bool] = mapped_column(Boolean, default=False)  # False = só resumo
    # "" | ciencia | confirmada | desconhecida | nao_realizada
    manifestacao: Mapped[str] = mapped_column(String(15), default="")
    origem: Mapped[str] = mapped_column(String(15), default="distdfe")
    nsu: Mapped[str | None] = mapped_column(String(20))
    tags: Mapped[list | None] = mapped_column(JSON)
    verificado_em: Mapped[datetime | None] = mapped_column(TS)  # última consulta de situação
    conferido_em: Mapped[datetime | None] = mapped_column(TS)  # marcada como conferida pela equipe
    conferido_por: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    capturado_em: Mapped[datetime] = mapped_column(TS, default=agora)
    atualizado_em: Mapped[datetime] = mapped_column(TS, default=agora, onupdate=agora)

    empresa: Mapped[Empresa] = relationship(lazy="joined")

    __table_args__ = (
        UniqueConstraint("empresa_id", "chave", name="uq_doc_empresa_chave"),
        Index("ix_doc_tenant_emissao", "tenant_id", "emitido_em"),
        Index("ix_doc_empresa_tipo_emissao", "empresa_id", "tipo", "emitido_em"),
        Index("ix_doc_chave", "chave"),
        Index("ix_doc_emit", "tenant_id", "emit_doc"),
        Index("ix_doc_dest", "tenant_id", "dest_doc"),
        Index("ix_doc_serie_num", "empresa_id", "modelo", "serie", "numero"),
    )


class DocumentoXML(Base):
    """XML do documento, comprimido (zlib)."""

    __tablename__ = "documentos_xml"

    documento_id: Mapped[int] = mapped_column(
        ForeignKey("documentos.id", ondelete="CASCADE"), primary_key=True
    )
    conteudo: Mapped[bytes] = mapped_column(LargeBinary)
    tamanho: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))


class Evento(Base):
    """Evento vinculado a um documento (cancelamento, CC-e, manifestação...)."""

    __tablename__ = "eventos"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    chave: Mapped[str] = mapped_column(String(60), index=True)
    tp_evento: Mapped[str] = mapped_column(String(8))
    n_seq: Mapped[int] = mapped_column(Integer, default=1)
    descricao: Mapped[str | None] = mapped_column(String(120))
    ocorrido_em: Mapped[datetime | None] = mapped_column(TS)
    protocolo: Mapped[str | None] = mapped_column(String(20))
    autor_doc: Mapped[str | None] = mapped_column(String(14))
    conteudo: Mapped[bytes | None] = mapped_column(LargeBinary)  # XML zlib
    origem: Mapped[str] = mapped_column(String(15), default="distdfe")
    capturado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (
        UniqueConstraint("empresa_id", "chave", "tp_evento", "n_seq", name="uq_evento"),
    )


class SerieSaida(Base):
    """Controle da varredura sequencial de notas de saída por modelo/série."""

    __tablename__ = "series_saida"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    modelo: Mapped[str] = mapped_column(String(2), default="55")
    serie: Mapped[int] = mapped_column(Integer)
    ultimo_numero: Mapped[int] = mapped_column(BigInteger, default=0)  # último número resolvido
    ultimo_aamm: Mapped[str | None] = mapped_column(String(4))
    tp_emis: Mapped[str] = mapped_column(String(1), default="1")
    lacunas: Mapped[int] = mapped_column(Integer, default=0)  # números seguidos não encontrados
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    proxima_varredura_em: Mapped[datetime | None] = mapped_column(TS, index=True)
    ultima_varredura_em: Mapped[datetime | None] = mapped_column(TS)
    ultimo_status: Mapped[str | None] = mapped_column(String(500))
    encontradas: Mapped[int] = mapped_column(Integer, default=0)

    empresa: Mapped[Empresa] = relationship(lazy="joined")

    __table_args__ = (
        UniqueConstraint("empresa_id", "modelo", "serie", name="uq_serie_saida"),
    )


class ChavePendente(Base):
    """Chave conhecida cujo XML completo ainda precisa ser baixado."""

    __tablename__ = "chaves_pendentes"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    chave: Mapped[str] = mapped_column(String(60))
    origem: Mapped[str] = mapped_column(String(15), default="saida")
    tentativas: Mapped[int] = mapped_column(Integer, default=0)
    proxima_tentativa_em: Mapped[datetime | None] = mapped_column(TS, index=True)
    ultimo_status: Mapped[str | None] = mapped_column(String(500))
    resolvida: Mapped[bool] = mapped_column(Boolean, default=False)
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (UniqueConstraint("empresa_id", "chave", name="uq_chave_pendente"),)


class Job(Base):
    """Fila de tarefas em banco (sem dependência de Redis)."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    tipo: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    chave_unica: Mapped[str | None] = mapped_column(String(120))  # evita duplicar job pendente
    status: Mapped[str] = mapped_column(String(12), default="pendente")  # pendente|rodando|ok|erro
    executar_em: Mapped[datetime] = mapped_column(TS, default=agora)
    tentativas: Mapped[int] = mapped_column(Integer, default=0)
    max_tentativas: Mapped[int] = mapped_column(Integer, default=3)
    travado_em: Mapped[datetime | None] = mapped_column(TS)
    concluido_em: Mapped[datetime | None] = mapped_column(TS)
    resultado: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    erro: Mapped[str | None] = mapped_column(Text)
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (Index("ix_job_fila", "status", "executar_em"),)


class Auditoria(Base):
    """Trilha de auditoria (quem fez o quê, quando e de onde)."""

    __tablename__ = "auditoria"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    usuario_email: Mapped[str | None] = mapped_column(String(254))
    acao: Mapped[str] = mapped_column(String(60))
    alvo: Mapped[str | None] = mapped_column(String(120))
    detalhes: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    ip: Mapped[str | None] = mapped_column(String(64))
    em: Mapped[datetime] = mapped_column(TS, default=agora, index=True)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    nome: Mapped[str] = mapped_column(String(100))
    prefixo: Mapped[str] = mapped_column(String(12))
    chave_hash: Mapped[str] = mapped_column(String(64), unique=True)
    somente_leitura: Mapped[bool] = mapped_column(Boolean, default=True)
    somente_envio: Mapped[bool] = mapped_column(Boolean, default=False)   # chave do programa de envio
    empresa_id: Mapped[int | None] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    ultimo_uso_em: Mapped[datetime | None] = mapped_column(TS)
    criado_por: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)


class ComparacaoSped(Base):
    __tablename__ = "comparacoes_sped"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    tipo_sped: Mapped[str] = mapped_column(String(20))  # efd_icms | efd_contrib
    arquivo_nome: Mapped[str] = mapped_column(String(250))
    periodo_ini: Mapped[datetime | None] = mapped_column(TS)
    periodo_fim: Mapped[datetime | None] = mapped_column(TS)
    resumo: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    divergencias: Mapped[bytes | None] = mapped_column(LargeBinary)  # JSON zlib
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    empresa: Mapped[Empresa] = relationship(lazy="joined")


class IntegracaoDominio(Base):
    """Credenciais da API Domínio (Thomson Reuters) do escritório."""

    __tablename__ = "integracao_dominio"

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    modo: Mapped[str] = mapped_column(String(10), default="pasta")  # api | pasta
    client_id: Mapped[bytes | None] = mapped_column(LargeBinary)  # cifrado
    client_secret: Mapped[bytes | None] = mapped_column(LargeBinary)  # cifrado
    pasta_destino: Mapped[str | None] = mapped_column(String(500))
    envio_automatico: Mapped[bool] = mapped_column(Boolean, default=False)
    ativo: Mapped[bool] = mapped_column(Boolean, default=False)
    atualizado_em: Mapped[datetime] = mapped_column(TS, default=agora, onupdate=agora)


class DominioEmpresa(Base):
    """Chave de integração Domínio por empresa."""

    __tablename__ = "dominio_empresas"

    empresa_id: Mapped[int] = mapped_column(
        ForeignKey("empresas.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    chave_integracao: Mapped[bytes | None] = mapped_column(LargeBinary)  # cifrada (x-integration-key)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True)
    ativado_em: Mapped[datetime | None] = mapped_column(TS)


class DominioEnvio(Base):
    __tablename__ = "dominio_envios"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    documento_id: Mapped[int] = mapped_column(ForeignKey("documentos.id", ondelete="CASCADE"), unique=True)
    status: Mapped[str] = mapped_column(String(15), default="pendente")  # pendente|enviado|erro
    lote_id: Mapped[str | None] = mapped_column(String(80))
    mensagem: Mapped[str | None] = mapped_column(String(500))
    tentativas: Mapped[int] = mapped_column(Integer, default=0)
    enviado_em: Mapped[datetime | None] = mapped_column(TS)


class Exportacao(Base):
    """Lote de download (ZIP/Excel) gerado em segundo plano."""

    __tablename__ = "exportacoes"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    tipo: Mapped[str] = mapped_column(String(20))  # zip_xml | zip_pdf | excel | excel_itens
    filtros: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="pendente")
    arquivo: Mapped[str | None] = mapped_column(String(300))  # nome dentro de arquivos_dir
    tamanho: Mapped[int | None] = mapped_column(BigInteger)
    total: Mapped[int | None] = mapped_column(Integer)
    erro: Mapped[str | None] = mapped_column(String(500))
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)
    expira_em: Mapped[datetime | None] = mapped_column(TS)


class Alerta(Base):
    __tablename__ = "alertas"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int | None] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    tipo: Mapped[str] = mapped_column(String(30))
    severidade: Mapped[str] = mapped_column(String(10), default="aviso")  # info|aviso|erro
    mensagem: Mapped[str] = mapped_column(String(500))
    chave_unica: Mapped[str] = mapped_column(String(150))
    resolvido: Mapped[bool] = mapped_column(Boolean, default=False)
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)
    atualizado_em: Mapped[datetime] = mapped_column(TS, default=agora, onupdate=agora)

    __table_args__ = (UniqueConstraint("tenant_id", "chave_unica", name="uq_alerta"),)


class ConsultaLog(Base):
    """Histórico das consultas de captura (uma linha por rodada de cada empresa e serviço)."""

    __tablename__ = "consultas_log"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"), index=True)
    servico: Mapped[str] = mapped_column(String(10))  # nfe | cte | nfse | sc | spnfce | serie | pendentes ...
    iniciado_em: Mapped[datetime] = mapped_column(TS, default=agora)
    duracao_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    cstat: Mapped[str | None] = mapped_column(String(10))
    mensagem: Mapped[str | None] = mapped_column(String(500))
    novos: Mapped[int] = mapped_column(Integer, default=0)
    atualizados: Mapped[int] = mapped_column(Integer, default=0)
    eventos: Mapped[int] = mapped_column(Integer, default=0)

    empresa: Mapped[Empresa] = relationship(lazy="joined")

    __table_args__ = (Index("ix_consulta_tenant_quando", "tenant_id", "iniciado_em"),)


class Importacao(Base):
    """Histórico dos envios de arquivos (tela, API ou programa de envio)."""

    __tablename__ = "importacoes"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    usuario_nome: Mapped[str | None] = mapped_column(String(150))
    origem: Mapped[str] = mapped_column(String(10), default="upload")  # upload | api | agente
    descricao: Mapped[str | None] = mapped_column(String(250))  # nome do arquivo ou da chave de API
    arquivos: Mapped[int] = mapped_column(Integer, default=0)
    novos: Mapped[int] = mapped_column(Integer, default=0)
    atualizados: Mapped[int] = mapped_column(Integer, default=0)
    eventos: Mapped[int] = mapped_column(Integer, default=0)
    ignorados: Mapped[int] = mapped_column(Integer, default=0)
    erros: Mapped[list | None] = mapped_column(JSON)  # primeiras mensagens de erro
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (Index("ix_importacao_tenant_quando", "tenant_id", "criado_em"),)


class Fechamento(Base):
    """Fechamento mensal de uma empresa (competência conferida e encerrada pela equipe)."""

    __tablename__ = "fechamentos"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    competencia: Mapped[str] = mapped_column(String(6))  # AAAAMM
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    usuario_nome: Mapped[str | None] = mapped_column(String(150))
    observacao: Mapped[str | None] = mapped_column(String(500))
    resumo: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # números no momento do fechamento
    fechado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    __table_args__ = (UniqueConstraint("empresa_id", "competencia", name="uq_fechamento"),)


class CadastroCNPJ(Base):
    """Dados públicos de um CNPJ (cadastro da Receita Federal), guardados para não repetir consultas."""

    __tablename__ = "cadastros_cnpj"

    cnpj: Mapped[str] = mapped_column(String(14), primary_key=True)
    razao_social: Mapped[str | None] = mapped_column(String(250))
    fantasia: Mapped[str | None] = mapped_column(String(250))
    situacao: Mapped[str | None] = mapped_column(String(30))  # ATIVA | BAIXADA | INAPTA | SUSPENSA | NULA
    situacao_desde: Mapped[str | None] = mapped_column(String(10))
    uf: Mapped[str | None] = mapped_column(String(2))
    municipio: Mapped[str | None] = mapped_column(String(120))
    cnae: Mapped[str | None] = mapped_column(String(10))
    cnae_descricao: Mapped[str | None] = mapped_column(String(250))
    natureza: Mapped[str | None] = mapped_column(String(150))
    porte: Mapped[str | None] = mapped_column(String(60))
    simples: Mapped[bool | None] = mapped_column(Boolean)
    mei: Mapped[bool | None] = mapped_column(Boolean)
    abertura: Mapped[str | None] = mapped_column(String(10))
    dados: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    consultado_em: Mapped[datetime] = mapped_column(TS, default=agora)


class Compartilhamento(Base):
    """Link com validade para o cliente baixar as notas de uma empresa sem ter usuário."""

    __tablename__ = "compartilhamentos"

    id: Mapped[int] = mapped_column(PK, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    empresa_id: Mapped[int] = mapped_column(ForeignKey("empresas.id", ondelete="CASCADE"))
    usuario_id: Mapped[int | None] = mapped_column(ForeignKey("usuarios.id", ondelete="SET NULL"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    descricao: Mapped[str | None] = mapped_column(String(150))
    filtros: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # período, operação, tipo
    expira_em: Mapped[datetime] = mapped_column(TS)
    acessos: Mapped[int] = mapped_column(Integer, default=0)
    ultimo_acesso_em: Mapped[datetime | None] = mapped_column(TS)
    revogado: Mapped[bool] = mapped_column(Boolean, default=False)
    criado_em: Mapped[datetime] = mapped_column(TS, default=agora)

    empresa: Mapped[Empresa] = relationship(lazy="joined")
