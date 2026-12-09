"""Usuários, escritórios, convites e redefinição de senha.

Regra de login: o e-mail é único em todo o sistema e pertence a um único
escritório. Para usá-lo em outro escritório, ele precisa ser excluído do atual.
"""

from __future__ import annotations

import logging
import re
import secrets
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import agora, aware, sessao
from ..models import Sessao, Tenant, TokenSenha, Usuario
from ..security import senhas
from ..security.crypto import hash_token, novo_token

log = logging.getLogger("synote.usuarios")
_RE_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


class ErroUsuario(Exception):
    pass


def normalizar_email(email: str) -> str:
    return (email or "").strip().lower()


def por_email(db: Session, email: str) -> Usuario | None:
    return db.scalar(select(Usuario).where(Usuario.email == normalizar_email(email)))


def criar_usuario(db: Session, tenant_id: int, nome: str, email: str, papel: str = "operador",
                  senha: str | None = None, superadmin: bool = False) -> Usuario:
    email = normalizar_email(email)
    nome = " ".join((nome or "").split())
    if len(nome) < 2:
        raise ErroUsuario("Informe o nome.")
    if not _RE_EMAIL.match(email) or len(email) > 254:
        raise ErroUsuario("E-mail inválido.")
    if por_email(db, email) is not None:
        raise ErroUsuario("Este e-mail já está em uso. Um e-mail só pode pertencer a um escritório.")
    if senha is not None:
        erro = senhas.validar_politica(senha, email)
        if erro:
            raise ErroUsuario(erro)
    u = Usuario(
        tenant_id=tenant_id, nome=nome[:150], email=email, papel=papel, superadmin=superadmin,
        # sem senha definida: hash de um segredo aleatório (ninguém consegue entrar até definir)
        senha_hash=senhas.gerar_hash(senha if senha is not None else secrets.token_urlsafe(32)),
    )
    db.add(u)
    db.flush()
    return u


def criar_escritorio(db: Session, nome: str, dono_nome: str, dono_email: str, senha: str | None = None,
                     documento: str | None = None, superadmin: bool = False) -> tuple[Tenant, Usuario]:
    nome = " ".join((nome or "").split())
    if len(nome) < 2:
        raise ErroUsuario("Informe o nome do escritório.")
    t = Tenant(nome=nome[:200], documento=documento or None)
    db.add(t)
    db.flush()
    dono = criar_usuario(db, t.id, dono_nome, dono_email, "dono", senha, superadmin)
    return t, dono


def excluir_usuario(db: Session, usuario: Usuario) -> None:
    """Exclusão definitiva: libera o e-mail para outro escritório."""
    if usuario.papel == "dono":
        raise ErroUsuario("O e-mail principal do escritório não pode ser excluído. Transfira a titularidade antes.")
    if usuario.superadmin and (db.scalar(select(func.count(Usuario.id)).where(
            Usuario.superadmin.is_(True), Usuario.ativo.is_(True))) or 0) <= 1:
        raise ErroUsuario("Este é o único administrador da instalação e não pode ser excluído.")
    db.delete(usuario)


def encerrar_sessoes(db: Session, usuario_id: int, exceto_id: int | None = None) -> None:
    q = delete(Sessao).where(Sessao.usuario_id == usuario_id)
    if exceto_id is not None:
        q = q.where(Sessao.id != exceto_id)
    db.execute(q)


# ---------- link de definição/redefinição de senha ----------

def gerar_link_senha(db: Session, usuario: Usuario, horas: int = 48) -> str:
    db.execute(delete(TokenSenha).where(TokenSenha.usuario_id == usuario.id))
    token = novo_token(32)
    db.add(TokenSenha(token_hash=hash_token(token), usuario_id=usuario.id,
                      expira_em=agora() + timedelta(hours=horas)))
    return f"{get_settings().base_url.rstrip('/')}/senha/{token}"


def usuario_do_token(db: Session, token: str) -> tuple[Usuario, TokenSenha] | None:
    reg = db.scalar(select(TokenSenha).where(TokenSenha.token_hash == hash_token(token)))
    if reg is None or reg.usado_em is not None or aware(reg.expira_em) <= agora():
        return None
    u = db.get(Usuario, reg.usuario_id)
    if u is None or not u.ativo:
        return None
    return u, reg


def definir_senha(db: Session, usuario: Usuario, nova: str, manter_sessao_id: int | None = None) -> None:
    erro = senhas.validar_politica(nova, usuario.email)
    if erro:
        raise ErroUsuario(erro)
    usuario.senha_hash = senhas.gerar_hash(nova)
    usuario.trocar_senha = False
    usuario.falhas_login, usuario.bloqueado_ate = 0, None
    encerrar_sessoes(db, usuario.id, manter_sessao_id)


# ---------- e-mail ----------

def email_configurado() -> bool:
    s = get_settings()
    return bool(s.smtp_host and s.smtp_from)


def enviar_email(para: str, assunto: str, corpo: str) -> bool:
    s = get_settings()
    if not email_configurado():
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.smtp_from, para, assunto
    msg.set_content(corpo)
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as e:
        log.warning("Falha ao enviar e-mail: %s", e)
        return False


def enviar_link_senha(usuario: Usuario, link: str, convite: bool = False) -> bool:
    if convite:
        assunto = "Seu acesso ao Synote"
        corpo = (f"Olá, {usuario.nome}.\n\nVocê foi convidado para o Synote. "
                 f"Crie sua senha neste link (válido por 48 horas):\n\n{link}\n")
    else:
        assunto = "Redefinição de senha — Synote"
        corpo = (f"Olá, {usuario.nome}.\n\nPara criar uma nova senha, acesse (válido por 2 horas):\n\n{link}\n\n"
                 "Se você não pediu, ignore este e-mail.")
    return enviar_email(usuario.email, assunto, corpo)


# ---------- primeiro acesso ----------

def sistema_vazio(db: Session) -> bool:
    return (db.scalar(select(func.count(Tenant.id))) or 0) == 0


def _arquivo_codigo():
    return get_settings().data_dir / "codigo-instalacao.txt"


def preparar_primeiro_acesso() -> None:
    """Sem nenhum escritório cadastrado, gera o código de instalação (exigido em produção)."""
    with sessao() as db:
        vazio = sistema_vazio(db)
    arq = _arquivo_codigo()
    if not vazio:
        if arq.exists():
            arq.unlink()
        return
    if not arq.exists():
        arq.write_text(secrets.token_hex(4).upper(), encoding="utf-8")
    log.warning("Primeiro acesso: abra /primeiro-acesso. O código de instalação está no arquivo %s", arq)


def codigo_instalacao_confere(codigo: str) -> bool:
    arq = _arquivo_codigo()
    if not arq.exists():
        return False
    esperado = arq.read_text(encoding="utf-8").strip()
    return secrets.compare_digest(esperado, (codigo or "").strip().upper())
