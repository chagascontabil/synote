"""Entrada, saída, verificação em duas etapas, senha e primeiro acesso."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from ...config import get_settings
from ...db import agora, aware, get_db
from ...models import Sessao
from ...security import senhas
from ...security.crypto import decifrar_texto, hash_token
from ...services import usuarios as svc
from ...services.registro import auditar
from ..deps import (cookie_sessao, criar_sessao, definir_cookie_sessao, ip_cliente, limite_login,
                    limite_senha, render, sessao_atual, verificar_csrf, voltar)

router = APIRouter()
ERRO_LOGIN = "E-mail ou senha incorretos. Depois de várias tentativas o acesso fica bloqueado por alguns minutos."


def _destino(proximo: str | None) -> str:
    if proximo and proximo.startswith("/") and not proximo.startswith("//") and "\\" not in proximo:
        return proximo
    return "/"


@router.get("/entrar")
def entrar_form(request: Request, proximo: str = "", db: Session = Depends(get_db),
                sess: Sessao | None = Depends(sessao_atual)):
    if svc.sistema_vazio(db):
        return RedirectResponse("/primeiro-acesso", status_code=303)
    if sess is not None and not sess.mfa_pendente:
        return RedirectResponse("/", status_code=303)
    return render(request, "auth/entrar.html", proximo=proximo)


@router.post("/entrar", dependencies=[Depends(verificar_csrf)])
def entrar(request: Request, email: str = Form(""), senha: str = Form(""), proximo: str = Form(""),
           db: Session = Depends(get_db)):
    s = get_settings()
    ip = ip_cliente(request)
    if not limite_login.permitir(f"ip:{ip}"):
        return render(request, "auth/entrar.html", status_code=429, proximo=proximo, email=email,
                      erro="Muitas tentativas. Aguarde alguns minutos e tente de novo.")
    usuario = svc.por_email(db, email)
    bloqueado = usuario is not None and usuario.bloqueado_ate and aware(usuario.bloqueado_ate) > agora()
    confere = senhas.verificar(usuario.senha_hash if usuario else None, senha[:200])

    if usuario is None or bloqueado or not confere or not usuario.ativo or not usuario.tenant.ativo:
        if usuario is not None and not bloqueado and not confere:
            usuario.falhas_login = (usuario.falhas_login or 0) + 1
            if usuario.falhas_login >= s.login_max_falhas:
                usuario.bloqueado_ate = agora() + timedelta(minutes=s.login_bloqueio_minutos)
                usuario.falhas_login = 0
                auditar(db, "login.bloqueio", usuario=usuario, ip=ip)
        auditar(db, "login.falha", tenant_id=usuario.tenant_id if usuario else None,
                email=svc.normalizar_email(email)[:254], ip=ip)
        db.commit()
        # mesma mensagem com conta bloqueada ou inexistente: não revela quais e-mails têm cadastro
        return render(request, "auth/entrar.html", status_code=401, proximo=proximo, email=email, erro=ERRO_LOGIN)

    usuario.falhas_login, usuario.bloqueado_ate = 0, None
    if senhas.precisa_rehash(usuario.senha_hash):
        usuario.senha_hash = senhas.gerar_hash(senha)
    token = criar_sessao(db, usuario, request, mfa_pendente=usuario.totp_ativo)
    if not usuario.totp_ativo:
        usuario.ultimo_login_em = agora()
        auditar(db, "login.ok", usuario=usuario, ip=ip)
    db.commit()
    destino = "/entrar/codigo" + (f"?proximo={_destino(proximo)}" if proximo else "") \
        if usuario.totp_ativo else _destino(proximo)
    resposta = RedirectResponse(destino, status_code=303)
    definir_cookie_sessao(resposta, token)
    return resposta


@router.get("/entrar/codigo")
def codigo_form(request: Request, proximo: str = "", sess: Sessao | None = Depends(sessao_atual)):
    if sess is None:
        return RedirectResponse("/entrar", status_code=303)
    if not sess.mfa_pendente:
        return RedirectResponse("/", status_code=303)
    return render(request, "auth/codigo.html", proximo=proximo)


@router.post("/entrar/codigo", dependencies=[Depends(verificar_csrf)])
def codigo(request: Request, codigo: str = Form(""), proximo: str = Form(""),
           db: Session = Depends(get_db), sess: Sessao | None = Depends(sessao_atual)):
    if sess is None or not sess.mfa_pendente:
        return RedirectResponse("/entrar", status_code=303)
    usuario = sess.usuario
    if not limite_login.permitir(f"mfa:{usuario.id}"):
        db.delete(sess)
        db.commit()
        return voltar("/entrar", "Muitas tentativas. Entre novamente.", "erro")
    ok = False
    codigo = codigo.strip()
    if usuario.totp_segredo:
        segredo = decifrar_texto(usuario.totp_segredo, f"totp|{usuario.id}")
        passo = senhas.passo_totp(segredo, codigo)
        if passo is not None and passo > (usuario.totp_ultimo_passo or 0):
            usuario.totp_ultimo_passo = passo
            ok = True
    if not ok and usuario.codigos_recuperacao:
        h = hash_token(codigo.lower())
        if h in usuario.codigos_recuperacao:
            usuario.codigos_recuperacao = [c for c in usuario.codigos_recuperacao if c != h]
            ok = True
            auditar(db, "login.codigo_recuperacao", usuario=usuario, ip=ip_cliente(request))
    if not ok:
        auditar(db, "login.2fa_falha", usuario=usuario, ip=ip_cliente(request))
        db.commit()
        return render(request, "auth/codigo.html", status_code=401, proximo=proximo,
                      erro="Código incorreto. Confira o aplicativo autenticador.")
    db.delete(sess)  # sessão nova ao concluir as duas etapas
    token = criar_sessao(db, usuario, request)
    usuario.ultimo_login_em = agora()
    auditar(db, "login.ok", usuario=usuario, ip=ip_cliente(request))
    db.commit()
    resposta = RedirectResponse(_destino(proximo), status_code=303)
    definir_cookie_sessao(resposta, token)
    return resposta


@router.post("/sair", dependencies=[Depends(verificar_csrf)])
def sair(db: Session = Depends(get_db), sess: Sessao | None = Depends(sessao_atual)):
    if sess is not None:
        db.delete(sess)
        db.commit()
    resposta = RedirectResponse("/entrar", status_code=303)
    resposta.delete_cookie(cookie_sessao(), path="/")
    return resposta


# ---------- esqueci a senha ----------

@router.get("/esqueci")
def esqueci_form(request: Request):
    return render(request, "auth/esqueci.html", email_ok=svc.email_configurado())


@router.post("/esqueci", dependencies=[Depends(verificar_csrf)])
def esqueci(request: Request, email: str = Form(""), db: Session = Depends(get_db)):
    if limite_senha.permitir(f"esqueci:{ip_cliente(request)}"):
        usuario = svc.por_email(db, email)
        if usuario is not None and usuario.ativo and svc.email_configurado():
            link = svc.gerar_link_senha(db, usuario, horas=2)
            auditar(db, "senha.pedido_redefinicao", usuario=usuario, ip=ip_cliente(request))
            db.commit()
            svc.enviar_link_senha(usuario, link)
    return render(request, "auth/esqueci.html", enviado=True, email_ok=svc.email_configurado())


@router.get("/senha/{token}")
def senha_form(request: Request, token: str, db: Session = Depends(get_db)):
    achado = svc.usuario_do_token(db, token)
    if achado is None:
        return render(request, "auth/senha.html", status_code=410, invalido=True)
    return render(request, "auth/senha.html", token=token, email=achado[0].email)


@router.post("/senha/{token}", dependencies=[Depends(verificar_csrf)])
def senha_definir(request: Request, token: str, senha: str = Form(""), confirmar: str = Form(""),
                  db: Session = Depends(get_db)):
    if not limite_senha.permitir(f"senha:{ip_cliente(request)}"):
        raise HTTPException(429, "Muitas tentativas. Aguarde e tente de novo.")
    achado = svc.usuario_do_token(db, token)
    if achado is None:
        return render(request, "auth/senha.html", status_code=410, invalido=True)
    usuario, reg = achado
    if senha != confirmar:
        return render(request, "auth/senha.html", status_code=400, token=token, email=usuario.email,
                      erro="As senhas não são iguais.")
    try:
        svc.definir_senha(db, usuario, senha)
    except svc.ErroUsuario as e:
        db.rollback()
        return render(request, "auth/senha.html", status_code=400, token=token, email=usuario.email, erro=str(e))
    reg.usado_em = agora()
    auditar(db, "senha.definida", usuario=usuario, ip=ip_cliente(request))
    db.commit()
    return voltar("/entrar", "Senha criada. Entre com seu e-mail e a nova senha.")


# ---------- primeiro acesso ----------

@router.get("/primeiro-acesso")
def primeiro_form(request: Request, db: Session = Depends(get_db)):
    if not svc.sistema_vazio(db):
        return RedirectResponse("/entrar", status_code=303)
    return render(request, "auth/primeiro.html", pede_codigo=get_settings().is_prod)


@router.post("/primeiro-acesso", dependencies=[Depends(verificar_csrf)])
def primeiro(request: Request, escritorio: str = Form(""), nome: str = Form(""), email: str = Form(""),
             senha: str = Form(""), confirmar: str = Form(""), codigo: str = Form(""),
             db: Session = Depends(get_db)):
    if not svc.sistema_vazio(db):
        return RedirectResponse("/entrar", status_code=303)
    pede_codigo = get_settings().is_prod
    dados = {"escritorio": escritorio, "nome": nome, "email": email, "pede_codigo": pede_codigo}
    if not limite_senha.permitir(f"primeiro:{ip_cliente(request)}"):
        raise HTTPException(429, "Muitas tentativas. Aguarde e tente de novo.")
    if pede_codigo and not svc.codigo_instalacao_confere(codigo):
        return render(request, "auth/primeiro.html", status_code=400, erro="Código de instalação incorreto.", **dados)
    if senha != confirmar:
        return render(request, "auth/primeiro.html", status_code=400, erro="As senhas não são iguais.", **dados)
    try:
        t, dono = svc.criar_escritorio(db, escritorio, nome, email, senha, superadmin=True)
    except svc.ErroUsuario as e:
        db.rollback()
        return render(request, "auth/primeiro.html", status_code=400, erro=str(e), **dados)
    auditar(db, "escritorio.criado", usuario=dono, ip=ip_cliente(request))
    token = criar_sessao(db, dono, request)
    db.commit()
    svc.preparar_primeiro_acesso()
    resposta = RedirectResponse("/", status_code=303)
    definir_cookie_sessao(resposta, token)
    return resposta
