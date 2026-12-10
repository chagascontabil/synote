"""Dependências web: sessão, autorização, CSRF, escopo por escritório e renderização."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import __version__
from ..config import get_settings
from ..db import agora, aware, get_db
from ..fiscal.chave import formatar_chave, formatar_documento
from ..models import PAPEL_NIVEL, Alerta, Empresa, Sessao, Usuario, UsuarioEmpresa
from ..security.crypto import comparar, hash_token, novo_token

PASTA = Path(__file__).parent
templates = Jinja2Templates(directory=str(PASTA / "templates"))

COOKIE_CSRF = "synote_csrf"
COOKIE_FLASH = "synote_aviso"


def cookie_sessao() -> str:
    return "__Host-synote" if get_settings().is_prod else "synote_sessao"


class Redirecionar(Exception):
    def __init__(self, url: str):
        self.url = url


# ---------------- utilidades de requisição ----------------

def ip_cliente(request: Request) -> str:
    direto = request.client.host if request.client else "?"
    confiaveis = {p.strip() for p in get_settings().trusted_proxies.split(",") if p.strip()}
    if direto in confiaveis:
        encaminhado = request.headers.get("x-forwarded-for", "")
        if encaminhado:
            return encaminhado.split(",")[-1].strip()[:64] or direto
    return direto[:64]


class LimiteTaxa:
    """Janela deslizante em memória (por processo)."""

    def __init__(self, maximo: int, janela_seg: int):
        self.maximo, self.janela = maximo, janela_seg
        self._dados: dict[str, deque] = defaultdict(deque)
        self._trava = threading.Lock()

    def permitir(self, chave: str) -> bool:
        agora_ = time.monotonic()
        with self._trava:
            fila = self._dados[chave]
            while fila and agora_ - fila[0] > self.janela:
                fila.popleft()
            if len(fila) >= self.maximo:
                return False
            fila.append(agora_)
            if len(self._dados) > 20000:
                self._dados.clear()
            return True


limite_login = LimiteTaxa(20, 600)
limite_api = LimiteTaxa(240, 60)
limite_senha = LimiteTaxa(8, 3600)


# ---------------- sessão ----------------

def criar_sessao(db: Session, usuario: Usuario, request: Request, mfa_pendente: bool = False) -> str:
    s = get_settings()
    token = novo_token(32)
    db.add(Sessao(
        token_hash=hash_token(token), usuario_id=usuario.id, csrf=novo_token(24),
        mfa_pendente=mfa_pendente, ip=ip_cliente(request),
        user_agent=(request.headers.get("user-agent") or "")[:300],
        expira_em=agora() + timedelta(hours=s.sessao_horas),
    ))
    return token


def definir_cookie_sessao(resposta, token: str) -> None:
    s = get_settings()
    resposta.set_cookie(cookie_sessao(), token, max_age=s.sessao_horas * 3600, httponly=True,
                        secure=s.is_prod, samesite="lax", path="/")


def sessao_atual(request: Request, db: Session = Depends(get_db)) -> Sessao | None:
    if hasattr(request.state, "sessao"):
        return request.state.sessao
    request.state.sessao = None
    token = request.cookies.get(cookie_sessao())
    if not token:
        return None
    sess = db.scalar(select(Sessao).where(Sessao.token_hash == hash_token(token)))
    if sess is None:
        return None
    agora_ = agora()
    ocioso = timedelta(minutes=get_settings().sessao_ociosa_minutos)
    if aware(sess.expira_em) <= agora_ or aware(sess.ultimo_uso_em) + ocioso <= agora_ \
            or not sess.usuario.ativo or not sess.usuario.tenant.ativo:
        db.delete(sess)
        db.commit()
        return None
    if agora_ - aware(sess.ultimo_uso_em) > timedelta(seconds=60):
        sess.ultimo_uso_em = agora_
        db.commit()
    request.state.sessao = sess
    return sess


def usuario_logado(request: Request, sess: Sessao | None = Depends(sessao_atual)) -> Usuario:
    if sess is None:
        destino = request.url.path
        raise Redirecionar("/entrar" + (f"?proximo={destino}" if destino not in ("/", "/sair") else ""))
    if sess.mfa_pendente:
        raise Redirecionar("/entrar/codigo")
    usuario = sess.usuario
    if usuario.trocar_senha and request.url.path not in ("/conta/senha", "/sair"):
        raise Redirecionar("/conta/senha")
    if usuario.tenant.exigir_2fa and not usuario.totp_ativo and \
            not request.url.path.startswith(("/conta", "/sair", "/static")):
        raise Redirecionar("/conta/seguranca")
    request.state.usuario = usuario
    return usuario


def exigir(papel_minimo: str):
    nivel = PAPEL_NIVEL[papel_minimo]

    def dep(usuario: Usuario = Depends(usuario_logado)) -> Usuario:
        if PAPEL_NIVEL.get(usuario.papel, 0) < nivel:
            raise HTTPException(403, "Você não tem permissão para esta ação.")
        return usuario

    return dep


def exigir_superadmin(usuario: Usuario = Depends(usuario_logado)) -> Usuario:
    if not usuario.superadmin:
        raise HTTPException(404)
    return usuario


def pode(usuario: Usuario, papel_minimo: str) -> bool:
    return PAPEL_NIVEL.get(usuario.papel, 0) >= PAPEL_NIVEL[papel_minimo]


# ---------------- CSRF ----------------

def token_csrf(request: Request) -> str:
    sess = getattr(request.state, "sessao", None)
    if sess is not None:
        return sess.csrf
    token = getattr(request.state, "csrf_anon", None) or request.cookies.get(COOKIE_CSRF)
    if not token or len(token) < 20:
        token = novo_token(24)
        request.state.csrf_novo = token
    request.state.csrf_anon = token
    return token


async def verificar_csrf(request: Request, sess: Sessao | None = Depends(sessao_atual)) -> None:
    """Token sincronizado (sessão) ou double-submit (anônimo) + conferência de origem."""
    origem = request.headers.get("origin")
    if origem:
        esperado = urlparse(get_settings().base_url)
        recebido = urlparse(origem)
        mesmo_host = recebido.netloc == request.headers.get("host")
        if not mesmo_host and (recebido.scheme, recebido.netloc) != (esperado.scheme, esperado.netloc):
            raise HTTPException(403, "Origem da requisição não permitida.")
    enviado = request.headers.get("x-csrf-token")
    if not enviado:
        try:
            form = await request.form()
            enviado = str(form.get("_csrf") or "")
        except Exception:
            enviado = ""
    esperado_token = sess.csrf if sess is not None else request.cookies.get(COOKIE_CSRF, "")
    if not enviado or not esperado_token or not comparar(enviado, esperado_token):
        raise HTTPException(403, "Sua sessão expirou. Recarregue a página e tente de novo.")


# ---------------- avisos (flash) ----------------

def _assinar(dado: bytes) -> str:
    return hmac.new(get_settings().secret_key.encode(), dado, hashlib.sha256).hexdigest()[:32]


def avisar(resposta, mensagem: str, tipo: str = "ok") -> None:
    dado = base64.urlsafe_b64encode(json.dumps([tipo, mensagem[:400]]).encode())
    resposta.set_cookie(COOKIE_FLASH, f"{dado.decode()}.{_assinar(dado)}", max_age=60, httponly=True,
                        secure=get_settings().is_prod, samesite="lax", path="/")


def _ler_aviso(request: Request) -> tuple[str, str] | None:
    bruto = request.cookies.get(COOKIE_FLASH)
    if not bruto or "." not in bruto:
        return None
    dado, assinatura = bruto.rsplit(".", 1)
    if not hmac.compare_digest(assinatura, _assinar(dado.encode())):
        return None
    try:
        tipo, mensagem = json.loads(base64.urlsafe_b64decode(dado))
        return str(tipo), str(mensagem)
    except (ValueError, TypeError):
        return None


def voltar(url: str, mensagem: str | None = None, tipo: str = "ok") -> RedirectResponse:
    """Redireciona (padrão POST → GET) com aviso opcional."""
    if not url.startswith("/") or url.startswith("//"):
        url = "/"
    r = RedirectResponse(url, status_code=303)
    if mensagem:
        avisar(r, mensagem, tipo)
    return r


# ---------------- escopo por escritório ----------------

async def formulario(request: Request):
    """Formulário já lido, para rotas síncronas (que rodam fora do laço de eventos)."""
    return await request.form()


def ids_permitidos(usuario: Usuario) -> list[int] | None:
    """None = todas as empresas do escritório."""
    if usuario.restringe_empresas or usuario.papel == "cliente":
        return [ue.empresa_id for ue in usuario.empresas_permitidas]
    return None


def empresas_visiveis(db: Session, usuario: Usuario, somente_ativas: bool = False) -> list[Empresa]:
    q = select(Empresa).where(Empresa.tenant_id == usuario.tenant_id)
    ids = ids_permitidos(usuario)
    if ids is not None:
        q = q.where(Empresa.id.in_(ids or [-1]))
    if somente_ativas:
        q = q.where(Empresa.ativo.is_(True))
    return list(db.scalars(q.order_by(Empresa.razao_social)))


def obter_empresa(db: Session, usuario: Usuario, empresa_id: int) -> Empresa:
    emp = db.get(Empresa, empresa_id)
    ids = ids_permitidos(usuario)
    if emp is None or emp.tenant_id != usuario.tenant_id or (ids is not None and emp.id not in ids):
        raise HTTPException(404, "Empresa não encontrada.")
    return emp


# ---------------- renderização ----------------

def _moeda(valor) -> str:
    if valor is None:
        return "—"
    txt = f"{float(valor):,.2f}"
    return txt.replace(",", "X").replace(".", ",").replace("X", ".")


def _data(valor, formato: str = "%d/%m/%Y") -> str:
    if valor is None:
        return "—"
    valor = aware(valor)
    from datetime import timezone as _tz
    return valor.astimezone(_tz(timedelta(hours=-3))).strftime(formato)


def _datahora(valor) -> str:
    return _data(valor, "%d/%m/%Y %H:%M")


def _inteiro(valor) -> str:
    return f"{int(valor or 0):,}".replace(",", ".")


def _navegador(ua: str | None) -> str:
    """Resume o user-agent em "Navegador · Sistema"."""
    ua = ua or ""
    nav = next((n for chave, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                                   ("Chrome/", "Chrome"), ("Safari/", "Safari")) if chave in ua), "Navegador")
    so = next((n for chave, n in (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"),
                                  ("iPad", "iPad"), ("Mac OS", "Mac"), ("Linux", "Linux")) if chave in ua), "")
    return f"{nav} · {so}" if so else nav


templates.env.filters.update(navegador=_navegador, moeda=_moeda, data=_data, datahora=_datahora, doc=formatar_documento,
                             chave=formatar_chave, inteiro=_inteiro)


def _versao_estatica() -> str:
    """Versão dos arquivos estáticos: muda quando qualquer um deles muda, para o navegador não usar cópia antiga."""
    resumo = hashlib.sha256()
    pasta = Path(__file__).parent / "static"
    for arq in sorted(pasta.rglob("*")):
        if arq.is_file():
            resumo.update(arq.name.encode())
            resumo.update(arq.read_bytes())
    return f"{__version__}-{resumo.hexdigest()[:10]}"


templates.env.globals.update(versao=_versao_estatica())

TIPOS_ROTULO = {"nfe": "NF-e", "nfce": "NFC-e", "cte": "CT-e", "cteos": "CT-e OS", "mdfe": "MDF-e",
                "nfse": "NFS-e", "cfe": "CF-e"}
SITUACAO_ROTULO = {"autorizada": "Autorizada", "cancelada": "Cancelada", "denegada": "Denegada",
                   "inutilizada": "Inutilizada", "desconhecida": "Não verificada"}
MANIFESTACAO_ROTULO = {"": "Sem manifestação", "ciencia": "Ciência", "confirmada": "Confirmada",
                       "desconhecida": "Desconhecida", "nao_realizada": "Não realizada"}
PAPEL_ROTULO = {"dono": "Principal", "admin": "Administrador", "gerente": "Gerente", "operador": "Equipe",
                "leitor": "Consulta", "cliente": "Cliente"}
SELO_SITUACAO = {"autorizada": "ok", "cancelada": "erro", "denegada": "erro", "inutilizada": "alerta"}
SELO_CERTIFICADO = {"ok": "ok", "vencendo": "alerta", "vencido": "erro", "ausente": ""}


def _icone(nome: str, classe: str = "") -> Markup:
    """Ícone do sprite SVG embutido na página."""
    extra = f" {escape(classe)}" if classe else ""
    return Markup(f'<svg class="icone{extra}" aria-hidden="true"><use href="#i-{escape(nome)}"/></svg>')


templates.env.globals.update(TIPOS=TIPOS_ROTULO, SITUACOES=SITUACAO_ROTULO, MANIFESTACOES=MANIFESTACAO_ROTULO,
                             PAPEIS=PAPEL_ROTULO, pode=pode, icone=_icone, SELO_SITUACAO=SELO_SITUACAO,
                             SELO_CERTIFICADO=SELO_CERTIFICADO,
                             TIPOS_COM_PDF=("nfe", "nfce", "cte", "mdfe", "nfse"))


def render(request: Request, nome: str, /, db: Session | None = None, status_code: int = 200, **ctx):
    # "nome" é só posicional: as telas podem receber uma variável chamada "nome" no contexto.
    usuario = getattr(request.state, "usuario", None)
    ctx.setdefault("usuario", usuario)
    ctx["csrf"] = token_csrf(request)
    ctx["aviso"] = _ler_aviso(request)
    ctx["caminho"] = request.url.path
    ctx["simulado"] = get_settings().sefaz_simulado
    if usuario is not None and db is not None:
        q_alertas = select(func.count(Alerta.id)).where(Alerta.tenant_id == usuario.tenant_id,
                                                         Alerta.resolvido.is_(False))
        proprias = ids_permitidos(usuario)
        if proprias is not None:
            q_alertas = q_alertas.where(Alerta.empresa_id.in_(proprias or [-1]))
        ctx["alertas_abertos"] = db.scalar(q_alertas) or 0
    resposta = templates.TemplateResponse(request, nome, ctx, status_code=status_code)
    if ctx["aviso"]:
        resposta.delete_cookie(COOKIE_FLASH, path="/")
    novo = getattr(request.state, "csrf_novo", None)
    if novo:
        resposta.set_cookie(COOKIE_CSRF, novo, max_age=8 * 3600, httponly=True,
                            secure=get_settings().is_prod, samesite="lax", path="/")
    return resposta


def restringir_usuario_empresas(db: Session, usuario: Usuario, ids: list[int]) -> None:
    validos = set(db.scalars(select(Empresa.id).where(Empresa.tenant_id == usuario.tenant_id,
                                                     Empresa.id.in_(ids or [-1]))))
    usuario.empresas_permitidas = [UsuarioEmpresa(usuario_id=usuario.id, empresa_id=i) for i in validos]
