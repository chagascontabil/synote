"""Aplicação web do Synote (FastAPI + templates renderizados no servidor)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..config import get_settings
from ..db import criar_tabelas
from .deps import PASTA, Redirecionar, render

log = logging.getLogger("synote")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; "
    "form-action 'self'; frame-ancestors 'none'"
)
TAMANHO_MAX_REQUISICAO = 320 * 1024 * 1024


@asynccontextmanager
async def _ciclo(app: FastAPI):
    s = get_settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    criar_tabelas()
    from ..services.usuarios import preparar_primeiro_acesso

    preparar_primeiro_acesso()
    parar = None
    if s.worker_embutido:
        from ..worker import iniciar_em_segundo_plano

        parar = iniciar_em_segundo_plano()
    yield
    if parar is not None:
        parar()


TETO_FORMULARIO = 6 * 1024 * 1024
TETO_API = 16 * 1024 * 1024
ROTAS_DE_ARQUIVO = ("/notas/enviar", "/sped")


def _teto_do_corpo(caminho: str, cabecalhos: dict[bytes, bytes]) -> int:
    if caminho.startswith("/api/"):
        return TETO_API
    biscoitos = cabecalhos.get(b"cookie", b"")
    if caminho.startswith(ROTAS_DE_ARQUIVO) and (b"synote_sessao=" in biscoitos or b"__Host-synote=" in biscoitos):
        return TAMANHO_MAX_REQUISICAO
    return TETO_FORMULARIO


class LimiteDeCorpo:
    """Recusa corpos acima do teto da rota, contando o que chega de fato (inclusive chunked)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        cabecalhos = dict(scope["headers"])
        maximo = _teto_do_corpo(scope["path"], cabecalhos)
        declarado = cabecalhos.get(b"content-length", b"")
        if declarado.isdigit() and int(declarado) > maximo:
            resposta = JSONResponse({"detail": "Arquivo grande demais."}, status_code=413)
            return await resposta(scope, receive, send)
        lidos = 0

        async def receber():
            nonlocal lidos
            mensagem = await receive()
            if mensagem["type"] == "http.request":
                lidos += len(mensagem.get("body", b""))
                if lidos > maximo:
                    raise HTTPException(413, "Arquivo grande demais.")
            return mensagem

        await self.app(scope, receber, send)


def criar_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="Synote", version=__version__, lifespan=_ciclo,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(PASTA / "static")), name="static")
    app.add_middleware(LimiteDeCorpo)

    @app.middleware("http")
    async def seguranca(request: Request, call_next):
        tamanho = request.headers.get("content-length")
        if tamanho and tamanho.isdigit() and int(tamanho) > TAMANHO_MAX_REQUISICAO:
            return JSONResponse({"detail": "Arquivo grande demais."}, status_code=413)
        resposta = await call_next(request)
        h = resposta.headers
        h.setdefault("Content-Security-Policy", CSP)
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if s.is_prod:
            h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if not request.url.path.startswith("/static"):
            h.setdefault("Cache-Control", "no-store")
        return resposta

    @app.exception_handler(Redirecionar)
    async def _redirecionar(request: Request, exc: Redirecionar):
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _erro_http(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"erro": exc.detail}, status_code=exc.status_code)
        titulos = {403: "Acesso não permitido", 404: "Página não encontrada",
                   413: "Arquivo grande demais", 429: "Muitas tentativas"}
        detalhe = exc.detail if isinstance(exc.detail, str) and exc.status_code != 404 else ""
        return render(request, "erro.html", status_code=exc.status_code,
                      titulo=titulos.get(exc.status_code, "Algo deu errado"),
                      detalhe=detalhe if detalhe not in ("Not Found", "Forbidden") else "")

    @app.exception_handler(Exception)
    async def _erro_geral(request: Request, exc: Exception):
        log.exception("Erro não tratado em %s", request.url.path)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"erro": "Erro interno."}, status_code=500)
        return render(request, "erro.html", status_code=500, titulo="Algo deu errado",
                      detalhe="Tente novamente em instantes.")

    from ..api import v1
    from .rotas import (admin, arquivos, auth, compartilhar, conta, empresas, fechamento, ferramentas, monitor,
                        notas, painel, parceiros, relatorios)

    for modulo in (auth, painel, notas, empresas, ferramentas, conta, monitor, arquivos, relatorios,
                   fechamento, parceiros, compartilhar, admin):
        app.include_router(modulo.router)
    app.include_router(v1.router)

    @app.get("/saude", include_in_schema=False)
    def saude():
        return {"ok": True}

    return app


app = criar_app()
