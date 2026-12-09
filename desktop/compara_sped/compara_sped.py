"""Synote Compara SPED — programa de mesa.

Confronta um arquivo SPED (EFD ICMS/IPI ou EFD-Contribuições) com os XML que
estão no computador do usuário, com o mesmo motor do Synote. Criado por Hesley.

Sem argumentos abre a janela. Com ``--sped`` roda em linha de comando:

    compara_sped.py --sped efd.txt --xml C:\\notas notas.zip --saida relatorio.xlsx
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

NOME = "Synote Compara SPED"
VERSAO = "1.0.0"
AUTOR = "Hesley"

if not getattr(sys, "frozen", False):  # executado direto do código-fonte
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _garantir_saida() -> None:
    """O executável é de janela: sem console próprio, usa o de quem o chamou."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    fluxo = None
    if os.name == "nt":
        try:
            import ctypes
            nucleo = ctypes.windll.kernel32
            if nucleo.AttachConsole(-1):
                fluxo = open("CONOUT$", "w", encoding=f"cp{nucleo.GetConsoleOutputCP()}", errors="replace")
        except Exception:
            fluxo = None
    if fluxo is None:
        fluxo = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or fluxo
    sys.stderr = sys.stderr or fluxo


def _milhar(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _argumentos(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="SynoteComparaSPED", description=f"{NOME} {VERSAO} — confronta um SPED com XML locais. "
        "Sem argumentos, abre a janela do programa.")
    p.add_argument("--sped", metavar="ARQUIVO", help="arquivo do SPED (.txt): EFD ICMS/IPI ou EFD-Contribuições")
    p.add_argument("--xml", metavar="FONTE", nargs="+", action="append", default=[],
                   help="pastas (com subpastas), arquivos .zip ou .xml")
    p.add_argument("--saida", metavar="XLSX", help="grava a planilha da comparação")
    p.add_argument("--json", metavar="ARQUIVO", help="grava resumo e divergências em JSON")
    p.add_argument("--tolerancia", default="0.02", help="diferença de valor aceita, em reais (padrão: 0.02)")
    p.add_argument("--processos", type=int, default=None, help="processos de leitura (padrão: automático)")
    p.add_argument("--quieto", action="store_true", help="não mostra o resumo na tela")
    p.add_argument("--versao", action="version", version=f"{NOME} {VERSAO}")
    return p.parse_args(argv)


def _linha_de_comando(args: argparse.Namespace) -> int:
    from synote.fiscal.confronto import CATEGORIAS, NOMES_TIPO_SPED, nomes_categoria
    from synote.fiscal.leitura_local import comparar_local
    from synote.fiscal.sped import SpedInvalido

    fontes = [f for grupo in args.xml for f in grupo]
    try:
        tolerancia = Decimal(args.tolerancia.replace(",", "."))
    except InvalidOperation:
        print(f"Tolerância inválida: {args.tolerancia}", file=sys.stderr)
        return 2
    if not fontes:
        print("Informe ao menos uma fonte de XML com --xml.", file=sys.stderr)
        return 2
    try:
        c = comparar_local(args.sped, fontes, tolerancia=tolerancia, processos=args.processos)
    except SpedInvalido as e:
        print(f"SPED inválido: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"Não foi possível ler o SPED: {e.strerror or e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelado.", file=sys.stderr)
        return 1

    try:
        if args.saida:
            Path(args.saida).write_bytes(c.excel())
        if args.json:
            dados = {
                "programa": NOME, "versao": VERSAO, "arquivo": c.arquivo_nome, "tipo_sped": c.tipo_sped,
                "cnpj": c.cnpj, "nome": c.nome, "periodo_ini": c.periodo_ini.isoformat(),
                "periodo_fim": c.periodo_fim.isoformat(), "segundos": round(c.segundos, 3),
                "leitura": asdict(c.leitura), "resumo": c.resumo, "divergencias": c.itens,
            }
            Path(args.json).write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        print(f"Não foi possível gravar o resultado: {e.strerror or e}", file=sys.stderr)
        return 1

    if not args.quieto:
        r, lt, nomes = c.resumo, c.leitura, nomes_categoria("local")
        print(f"{NOME} {VERSAO}")
        print(f"SPED: {c.arquivo_nome} | {NOMES_TIPO_SPED.get(c.tipo_sped, c.tipo_sped)} | {c.nome} | "
              f"{c.periodo_ini:%d/%m/%Y} a {c.periodo_fim:%d/%m/%Y}")
        print(f"XML lidos: {_milhar(lt.arquivos)} em {lt.segundos:.1f} s ({lt.processos} processo(s)) | "
              f"notas: {_milhar(lt.notas)} | eventos: {_milhar(lt.eventos)} | repetidos: {_milhar(lt.duplicados)} | "
              f"ilegíveis: {_milhar(lt.invalidos)} | outros: {_milhar(lt.nao_reconhecidos + lt.outros)}")
        print(f"No SPED: {_milhar(r['total_sped'])} | XML no período: {_milhar(r['total_cofre'])} | "
              f"conferidos: {_milhar(r['conferidos'])} | tempo total: {c.segundos:.1f} s")
        print(f"Divergências: {_milhar(r['total_divergencias'])} | informativas: {_milhar(r['total_informativas'])}")
        for cat in CATEGORIAS:
            if r[cat]:
                print(f"  {nomes[cat]}: {_milhar(r[cat])}")
        for aviso in r["avisos"]:
            print(f"Aviso: {aviso}")
        if args.saida:
            print(f"Planilha: {Path(args.saida).resolve()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _garantir_saida()
    args = _argumentos(argv)
    if args.sped:
        return _linha_de_comando(args)
    if args.xml or args.saida or args.json:
        print("Informe o arquivo do SPED com --sped.", file=sys.stderr)
        return 2
    import janela
    return janela.abrir()


if __name__ == "__main__":
    multiprocessing.freeze_support()  # processos de leitura do executável empacotado
    sys.exit(main())
