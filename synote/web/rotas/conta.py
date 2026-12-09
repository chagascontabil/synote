"""Usuários do escritório, minha conta (senha e 2FA), atividade e escritórios."""

from __future__ import annotations

import io

import segno
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import get_db
from ...models import PAPEIS, PAPEL_NIVEL, Auditoria, Empresa, Sessao, Tenant, Usuario
from ...security import senhas
from ...security.crypto import cifrar_texto, decifrar_texto
from ...services import usuarios as svc
from ...services.registro import auditar
from ..deps import (empresas_visiveis, exigir, exigir_superadmin, ip_cliente, render,
                    restringir_usuario_empresas, sessao_atual, usuario_logado, verificar_csrf, voltar, formulario, ids_permitidos)

router = APIRouter()

ACOES = {
    "login.ok": "Entrou no sistema", "login.falha": "Tentativa de entrada recusada",
    "login.bloqueio": "Acesso bloqueado por tentativas", "login.2fa_falha": "Código de verificação incorreto",
    "login.codigo_recuperacao": "Entrou com código de recuperação",
    "senha.definida": "Definiu nova senha", "senha.alterada": "Alterou a senha",
    "senha.pedido_redefinicao": "Pediu redefinição de senha",
    "2fa.ativado": "Ativou a verificação em duas etapas", "2fa.desativado": "Desativou a verificação em duas etapas",
    "usuario.criar": "Adicionou usuário", "usuario.editar": "Editou usuário", "usuario.excluir": "Excluiu usuário",
    "usuario.link_senha": "Gerou link de senha", "usuario.titularidade": "Transferiu o e-mail principal",
    "empresa.criar": "Cadastrou empresa", "empresa.editar": "Editou empresa", "empresa.excluir": "Excluiu empresa",
    "certificado.salvar": "Enviou certificado", "certificado.excluir": "Excluiu certificado",
    "notas.envio": "Enviou XML", "notas.download_zip": "Baixou XML em lote", "notas.download_pdf": "Baixou PDF em lote",
    "notas.relatorio_excel": "Gerou relatório de notas", "notas.relatorio_itens": "Gerou relatório de itens",
    "notas.download_chave": "Baixou nota pela chave", "saida.configurar": "Configurou notas de saída",
    "manifestacao.ciencia": "Manifestou ciência", "manifestacao.confirmada": "Confirmou operação",
    "manifestacao.desconhecida": "Desconheceu operação", "manifestacao.nao_realizada": "Registrou operação não realizada",
    "sped.comparar": "Comparou SPED", "integracao.dominio": "Alterou integração Domínio",
    "api.chave_criar": "Criou chave de API", "api.chave_excluir": "Excluiu chave de API",
    "escritorio.criado": "Criou o escritório", "escritorio.editar": "Editou escritório",
}


def _papeis_que_pode_dar(usuario: Usuario) -> list[str]:
    return [p for p in PAPEIS if p != "dono" and PAPEL_NIVEL[p] < PAPEL_NIVEL[usuario.papel]] \
        if usuario.papel != "dono" else [p for p in PAPEIS if p != "dono"]


def _obter_usuario(db: Session, quem: Usuario, usuario_id: int) -> Usuario:
    u = db.get(Usuario, usuario_id)
    if u is None or u.tenant_id != quem.tenant_id:
        raise HTTPException(404, "Usuário não encontrado.")
    return u


# ---------------- usuários ----------------

@router.get("/usuarios")
def usuarios(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir("admin"))):
    lista = list(db.scalars(select(Usuario).where(Usuario.tenant_id == usuario.tenant_id)
                            .order_by(Usuario.papel != "dono", Usuario.nome)))
    return render(request, "usuarios/lista.html", db, lista=lista, link=None,
                  papeis=_papeis_que_pode_dar(usuario), empresas=empresas_visiveis(db, usuario),
                  email_ok=svc.email_configurado())


def _empresas_do_form(usuario: Usuario, form) -> tuple[list[int], bool]:
    """Empresas marcadas no formulário. Quem tem acesso restrito só concede as próprias
    empresas e sempre cria usuários também restritos."""
    ids = [int(v) for v in form.getlist("empresas") if str(v).isdigit()]
    proprias = ids_permitidos(usuario)
    if proprias is None:
        return ids, False
    return [i for i in ids if i in proprias], True


@router.post("/usuarios", dependencies=[Depends(verificar_csrf)])
def usuario_criar(request: Request, form=Depends(formulario), db: Session = Depends(get_db),
                        usuario: Usuario = Depends(exigir("admin"))):
    papel = str(form.get("papel") or "operador")
    if papel not in _papeis_que_pode_dar(usuario):
        raise HTTPException(403, "Você não pode atribuir este perfil.")
    try:
        novo = svc.criar_usuario(db, usuario.tenant_id, str(form.get("nome") or ""), str(form.get("email") or ""), papel)
    except svc.ErroUsuario as e:
        db.rollback()
        return voltar("/usuarios", str(e), "erro")
    ids, forcar = _empresas_do_form(usuario, form)
    if papel == "cliente" or ids or forcar:
        novo.restringe_empresas = True
        restringir_usuario_empresas(db, novo, ids)
    link = svc.gerar_link_senha(db, novo)
    auditar(db, "usuario.criar", usuario=usuario, ip=ip_cliente(request), alvo=novo.email, detalhes={"papel": papel})
    db.commit()
    enviado = svc.enviar_link_senha(novo, link, convite=True)
    lista = list(db.scalars(select(Usuario).where(Usuario.tenant_id == usuario.tenant_id)
                            .order_by(Usuario.papel != "dono", Usuario.nome)))
    return render(request, "usuarios/lista.html", db, lista=lista, link=None if enviado else link,
                  link_para=novo, convite_enviado=enviado, papeis=_papeis_que_pode_dar(usuario),
                  empresas=empresas_visiveis(db, usuario), email_ok=svc.email_configurado())


@router.post("/usuarios/duas-etapas", dependencies=[Depends(verificar_csrf)])
def exigir_duas_etapas(request: Request, exigir_: str = Form("", alias="exigir"), db: Session = Depends(get_db),
                       usuario: Usuario = Depends(exigir("dono"))):
    usuario.tenant.exigir_2fa = bool(exigir_)
    auditar(db, "escritorio.duas_etapas", usuario=usuario, ip=ip_cliente(request),
            detalhes={"exigir": bool(exigir_)})
    db.commit()
    return voltar("/usuarios", "Todos os usuários passam a entrar com verificação em duas etapas."
                  if exigir_ else "A verificação em duas etapas voltou a ser opcional.")


@router.get("/usuarios/{usuario_id}")
def usuario_form(request: Request, usuario_id: int, db: Session = Depends(get_db),
                 usuario: Usuario = Depends(exigir("admin"))):
    alvo = _obter_usuario(db, usuario, usuario_id)
    return render(request, "usuarios/form.html", db, alvo=alvo, papeis=_papeis_que_pode_dar(usuario),
                  empresas=empresas_visiveis(db, usuario),
                  marcadas={ue.empresa_id for ue in alvo.empresas_permitidas}, link=None)


@router.post("/usuarios/{usuario_id}", dependencies=[Depends(verificar_csrf)])
def usuario_salvar(request: Request, usuario_id: int, form=Depends(formulario), db: Session = Depends(get_db),
                         usuario: Usuario = Depends(exigir("admin")),
                         sess: Sessao | None = Depends(sessao_atual)):
    alvo = _obter_usuario(db, usuario, usuario_id)
    acao = str(form.get("acao") or "salvar")
    superior = PAPEL_NIVEL[alvo.papel] >= PAPEL_NIVEL[usuario.papel] and alvo.id != usuario.id
    if superior and usuario.papel != "dono":
        raise HTTPException(403, "Você não pode alterar este usuário.")
    if alvo.superadmin and not usuario.superadmin:
        raise HTTPException(403, "Você não pode alterar este usuário.")
    if ids_permitidos(usuario) is not None and ids_permitidos(alvo) is None and alvo.id != usuario.id:
        raise HTTPException(403, "Você não pode alterar este usuário.")

    if acao == "excluir":
        if alvo.id == usuario.id:
            return voltar("/usuarios", "Você não pode excluir o próprio acesso.", "erro")
        try:
            svc.excluir_usuario(db, alvo)
        except svc.ErroUsuario as e:
            return voltar(f"/usuarios/{alvo.id}", str(e), "erro")
        auditar(db, "usuario.excluir", usuario=usuario, ip=ip_cliente(request), alvo=alvo.email)
        db.commit()
        return voltar("/usuarios", "Usuário excluído. O e-mail ficou livre para novo cadastro.")

    if acao == "link":
        link = svc.gerar_link_senha(db, alvo)
        auditar(db, "usuario.link_senha", usuario=usuario, ip=ip_cliente(request), alvo=alvo.email)
        db.commit()
        if svc.enviar_link_senha(alvo, link):
            return voltar(f"/usuarios/{alvo.id}", "Link de nova senha enviado por e-mail.")
        return render(request, "usuarios/form.html", db, alvo=alvo, papeis=_papeis_que_pode_dar(usuario),
                      empresas=empresas_visiveis(db, usuario),
                      marcadas={ue.empresa_id for ue in alvo.empresas_permitidas}, link=link)

    if acao == "titularidade":
        if usuario.papel != "dono" or alvo.id == usuario.id or not alvo.ativo:
            raise HTTPException(403, "Somente o e-mail principal pode transferir a titularidade.")
        alvo.papel, usuario.papel = "dono", "admin"
        alvo.restringe_empresas = False
        auditar(db, "usuario.titularidade", usuario=usuario, ip=ip_cliente(request), alvo=alvo.email)
        db.commit()
        return voltar("/usuarios", f"{alvo.nome} agora é o e-mail principal do escritório.")

    nome = " ".join(str(form.get("nome") or "").split())
    if len(nome) >= 2:
        alvo.nome = nome[:150]
    if alvo.papel != "dono" and alvo.id != usuario.id:
        papel = str(form.get("papel") or alvo.papel)
        if papel not in _papeis_que_pode_dar(usuario):
            raise HTTPException(403, "Você não pode atribuir este perfil.")
        alvo.papel = papel
        alvo.ativo = bool(form.get("ativo"))
        ids, forcar = _empresas_do_form(usuario, form)
        alvo.restringe_empresas = bool(form.get("restringe")) or papel == "cliente" or forcar
        restringir_usuario_empresas(db, alvo, ids if alvo.restringe_empresas else [])
        if not alvo.ativo:
            svc.encerrar_sessoes(db, alvo.id)
    auditar(db, "usuario.editar", usuario=usuario, ip=ip_cliente(request), alvo=alvo.email)
    db.commit()
    return voltar("/usuarios", "Alterações salvas.")


# ---------------- minha conta ----------------

@router.get("/conta")
def conta(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado),
          sess: Sessao | None = Depends(sessao_atual)):
    sessoes = list(db.scalars(select(Sessao).where(Sessao.usuario_id == usuario.id)
                              .order_by(Sessao.ultimo_uso_em.desc())))
    return render(request, "conta/conta.html", db, sessoes=sessoes, sessao_id=sess.id if sess else None)


@router.post("/conta", dependencies=[Depends(verificar_csrf)])
def conta_salvar(nome: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    nome = " ".join(nome.split())
    if len(nome) < 2:
        return voltar("/conta", "Informe o nome.", "erro")
    usuario.nome = nome[:150]
    db.commit()
    return voltar("/conta", "Nome atualizado.")


@router.get("/conta/senha")
def senha_form(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    return render(request, "conta/senha.html", db)


@router.post("/conta/senha", dependencies=[Depends(verificar_csrf)])
def senha_salvar(request: Request, atual: str = Form(""), nova: str = Form(""), confirmar: str = Form(""),
                 db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado),
                 sess: Sessao | None = Depends(sessao_atual)):
    if not senhas.verificar(usuario.senha_hash, atual[:200]):
        return render(request, "conta/senha.html", db, status_code=400, erro="A senha atual não confere.")
    if nova != confirmar:
        return render(request, "conta/senha.html", db, status_code=400, erro="As senhas novas não são iguais.")
    try:
        svc.definir_senha(db, usuario, nova, manter_sessao_id=sess.id if sess else None)
    except svc.ErroUsuario as e:
        db.rollback()
        return render(request, "conta/senha.html", db, status_code=400, erro=str(e))
    auditar(db, "senha.alterada", usuario=usuario, ip=ip_cliente(request))
    db.commit()
    return voltar("/conta", "Senha alterada. Os outros acessos foram encerrados.")


@router.post("/conta/sessoes/encerrar", dependencies=[Depends(verificar_csrf)])
def encerrar_outras(db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado),
                    sess: Sessao | None = Depends(sessao_atual)):
    svc.encerrar_sessoes(db, usuario.id, sess.id if sess else None)
    db.commit()
    return voltar("/conta", "Outros acessos encerrados.")


@router.get("/conta/seguranca")
def seguranca(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    ctx: dict = {}
    if not usuario.totp_ativo:
        segredo = senhas.novo_segredo_totp()
        usuario.totp_segredo = cifrar_texto(segredo, f"totp|{usuario.id}")
        db.commit()
        buf = io.BytesIO()
        segno.make(senhas.uri_totp(segredo, usuario.email), error="m").save(
            buf, kind="svg", scale=5, border=2, xmldecl=False, svgns=True, nl=False)
        ctx = {"qr": buf.getvalue().decode(), "segredo": " ".join(segredo[i:i + 4] for i in range(0, len(segredo), 4))}
    return render(request, "conta/seguranca.html", db, **ctx)


@router.post("/conta/seguranca", dependencies=[Depends(verificar_csrf)])
def seguranca_salvar(request: Request, acao: str = Form(""), codigo: str = Form(""), senha: str = Form(""),
                     db: Session = Depends(get_db), usuario: Usuario = Depends(usuario_logado)):
    if acao == "ativar":
        if usuario.totp_ativo or not usuario.totp_segredo:
            return voltar("/conta/seguranca")
        segredo = decifrar_texto(usuario.totp_segredo, f"totp|{usuario.id}")
        if not senhas.verificar_totp(segredo, codigo):
            return voltar("/conta/seguranca", "Código incorreto. Leia o QR code de novo e tente outra vez.", "erro")
        claros, hashes = senhas.gerar_codigos_recuperacao()
        usuario.totp_ativo, usuario.codigos_recuperacao = True, hashes
        auditar(db, "2fa.ativado", usuario=usuario, ip=ip_cliente(request))
        db.commit()
        return render(request, "conta/seguranca.html", db, codigos=claros)
    if acao == "desativar":
        if usuario.tenant.exigir_2fa:
            return voltar("/conta/seguranca", "O escritório exige a verificação em duas etapas.", "erro")
        if not senhas.verificar(usuario.senha_hash, senha[:200]):
            return voltar("/conta/seguranca", "Senha incorreta.", "erro")
        usuario.totp_ativo, usuario.totp_segredo, usuario.codigos_recuperacao = False, None, None
        auditar(db, "2fa.desativado", usuario=usuario, ip=ip_cliente(request))
        db.commit()
        return voltar("/conta/seguranca", "Verificação em duas etapas desativada.")
    raise HTTPException(400)


# ---------------- atividade (auditoria) ----------------

@router.get("/atividade")
def atividade(request: Request, pagina: int = 1, db: Session = Depends(get_db),
              usuario: Usuario = Depends(exigir("admin"))):
    pagina = max(1, pagina)
    q = select(Auditoria).where(Auditoria.tenant_id == usuario.tenant_id).order_by(Auditoria.id.desc())
    registros = list(db.scalars(q.offset((pagina - 1) * 50).limit(51)))
    return render(request, "atividade.html", db, registros=registros[:50], pagina=pagina,
                  tem_mais=len(registros) > 50, acoes=ACOES)


# ---------------- escritórios (dono do sistema) ----------------

def _linhas_escritorios(db: Session) -> list[dict]:
    linhas = []
    for t in db.scalars(select(Tenant).order_by(Tenant.nome)):
        dono = db.scalar(select(Usuario).where(Usuario.tenant_id == t.id, Usuario.papel == "dono"))
        linhas.append({
            "t": t, "dono": dono,
            "empresas": db.scalar(select(func.count(Empresa.id)).where(Empresa.tenant_id == t.id)) or 0,
            "usuarios": db.scalar(select(func.count(Usuario.id)).where(Usuario.tenant_id == t.id)) or 0,
        })
    return linhas


@router.get("/escritorios")
def escritorios(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(exigir_superadmin)):
    return render(request, "escritorios.html", db, linhas=_linhas_escritorios(db), link=None)


@router.post("/escritorios", dependencies=[Depends(verificar_csrf)])
def escritorio_criar(request: Request, nome: str = Form(""), dono_nome: str = Form(""),
                     dono_email: str = Form(""), max_empresas: str = Form("0"),
                     db: Session = Depends(get_db), usuario: Usuario = Depends(exigir_superadmin)):
    try:
        t, dono = svc.criar_escritorio(db, nome, dono_nome, dono_email)
    except svc.ErroUsuario as e:
        db.rollback()
        return voltar("/escritorios", str(e), "erro")
    t.max_empresas = int(max_empresas) if max_empresas.isdigit() else 0
    link = svc.gerar_link_senha(db, dono)
    auditar(db, "escritorio.criado", usuario=usuario, ip=ip_cliente(request), alvo=f"escritorio:{t.id}")
    db.commit()
    if svc.enviar_link_senha(dono, link, convite=True):
        return voltar("/escritorios", f"Escritório criado. Convite enviado para {dono.email}.")
    return render(request, "escritorios.html", db, linhas=_linhas_escritorios(db), link=link, link_para=dono)


@router.post("/escritorios/{tenant_id}", dependencies=[Depends(verificar_csrf)])
def escritorio_editar(request: Request, tenant_id: int, ativo: str = Form(""), max_empresas: str = Form("0"),
                      db: Session = Depends(get_db), usuario: Usuario = Depends(exigir_superadmin)):
    t = db.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404)
    if t.id == usuario.tenant_id and not ativo:
        return voltar("/escritorios", "Você não pode desativar o próprio escritório.", "erro")
    t.ativo = bool(ativo)
    t.max_empresas = int(max_empresas) if max_empresas.isdigit() else 0
    auditar(db, "escritorio.editar", usuario=usuario, ip=ip_cliente(request), alvo=f"escritorio:{t.id}",
            detalhes={"ativo": t.ativo, "max_empresas": t.max_empresas})
    db.commit()
    return voltar("/escritorios", "Escritório atualizado.")
