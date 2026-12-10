"""Linha de comando do Synote.

    python -m synote web                 # servidor web (com worker embutido, se habilitado)
    python -m synote worker              # somente o worker de captura
    python -m synote criar-escritorio    # cria um escritório e o e-mail principal
    python -m synote gerar-chave         # gera um valor para SECRET_KEY / MASTER_KEY
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
import threading


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="synote", description="Synote — captura de documentos fiscais.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    web = sub.add_parser("web", help="inicia o servidor web")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker", help="inicia o worker de captura")
    esc = sub.add_parser("criar-escritorio", help="cria um escritório e o e-mail principal")
    esc.add_argument("--nome", required=True)
    esc.add_argument("--responsavel", required=True)
    esc.add_argument("--email", required=True)
    esc.add_argument("--dono-do-sistema", action="store_true", help="dá acesso à administração do Synote")
    esc.add_argument("--senha-provisoria", action="store_true",
                     help="gera uma senha provisória; a troca é exigida no primeiro acesso")
    sub.add_parser("gerar-chave", help="gera uma chave aleatória de 32 bytes (base64)")
    args = ap.parse_args(argv)

    if args.cmd == "gerar-chave":
        from .config import gerar_chave

        print(gerar_chave())
        return 0

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "web":
        import uvicorn

        from .config import get_settings

        s = get_settings()
        uvicorn.run("synote.web.app:app", host=args.host, port=args.port, proxy_headers=False,
                    server_header=False, log_level="info" if not s.is_prod else "warning")
        return 0

    from .db import criar_tabelas, sessao

    criar_tabelas()
    if args.cmd == "worker":
        from .worker import executar

        parar = threading.Event()
        try:
            executar(parar)
        except KeyboardInterrupt:
            parar.set()
        return 0

    if args.cmd == "criar-escritorio":
        from .services import usuarios

        if args.senha_provisoria:
            import secrets

            senha = f"Synote-{secrets.token_urlsafe(8)}-{secrets.randbelow(90) + 10}"
        else:
            senha = getpass.getpass("Senha do e-mail principal: ")
            if senha != getpass.getpass("Repita a senha: "):
                print("As senhas não são iguais.", file=sys.stderr)
                return 1
        try:
            with sessao() as db:
                t, dono = usuarios.criar_escritorio(db, args.nome, args.responsavel, args.email, senha,
                                                    superadmin=args.dono_do_sistema)
                dono.trocar_senha = args.senha_provisoria
                t.email_avisos = dono.email
                print(f"Escritório '{t.nome}' criado. Entre com {dono.email}.")
                if args.senha_provisoria:
                    print(f"Senha provisória: {senha}")
        except usuarios.ErroUsuario as e:
            print(str(e), file=sys.stderr)
            return 1
        usuarios.preparar_primeiro_acesso()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
