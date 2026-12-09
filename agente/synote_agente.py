#!/usr/bin/env python3
"""Synote — agente local (coletor de XML).

Roda na máquina do cliente ou do escritório e envia ao Synote os XML que o
sistema emissor (ERP, PDV) grava em pastas locais. É assim que entram os XML
completos das notas de saída e das NFC-e.

Só usa a biblioteca padrão do Python (3.9 ou mais novo). Nunca apaga, move ou
altera os XML originais: apenas lê e envia.

Uso:
    python synote_agente.py --configurar     cria o arquivo de configuração
    python synote_agente.py --uma-vez        processa as pastas e sai
    python synote_agente.py                  fica rodando (laço contínuo)

Autor: Hesley.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import logging.handlers
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, List, Optional
from urllib.parse import urlsplit

VERSAO = "1.0.0"

PASTA_SCRIPT = Path(__file__).resolve().parent
CONFIG_PADRAO = PASTA_SCRIPT / "synote-agente.json"
ARQUIVO_LOG = PASTA_SCRIPT / "synote-agente.log"

IDADE_MINIMA_SEGUNDOS = 5              # arquivo mais novo que isso pode estar sendo gravado
TAMANHO_MAX_XML = 5 * 1024 * 1024      # o Synote recusa XML maior que 5 MB
MAX_ARQUIVOS_LOTE = 50
MAX_BYTES_LOTE = 8 * 1024 * 1024       # tamanho máximo do corpo de cada requisição
INTERVALO_MINIMO = 10
ESPERA_MAXIMA = 15 * 60                # teto da espera entre tentativas após falha
TIMEOUT = 120
CAMPOS_RESPOSTA = ("novos", "atualizados", "ignorados", "eventos", "sem_empresa")

log = logging.getLogger("synote.agente")
_avisados: set = set()


class ErroConfig(Exception):
    """Configuração ausente ou inválida (a mensagem diz o que corrigir)."""


class ErroEnvio(Exception):
    """O envio não foi aceito; nada do lote é marcado como enviado."""

    def __init__(self, mensagem: str, status: Optional[int] = None):
        super().__init__(mensagem)
        self.status = status


# ---------------- configuração ----------------

def validar_servidor(url: str) -> str:
    """Devolve o endereço normalizado. Só aceita https (http apenas em localhost)."""
    url = (url or "").strip().rstrip("/")
    partes = urlsplit(url)
    host = (partes.hostname or "").lower()
    local = host in ("localhost", "127.0.0.1", "::1")
    if not host or partes.scheme not in ("http", "https"):
        raise ErroConfig("Endereço do servidor inválido. Exemplo: https://synote.seuescritorio.com.br")
    if partes.scheme != "https" and not local:
        raise ErroConfig("O endereço do servidor precisa começar com https:// "
                         "(sem criptografia a chave de acesso e os XML ficariam expostos).")
    if partes.username or partes.password or partes.query or partes.fragment:
        raise ErroConfig("Informe só o endereço do servidor, sem usuário, senha ou parâmetros.")
    return url


def normalizar_config(dados: dict) -> dict:
    if not isinstance(dados, dict):
        raise ErroConfig("O arquivo de configuração deve conter um objeto JSON.")
    api_key = str(dados.get("api_key") or "").strip()
    if not api_key:
        raise ErroConfig("Falta a chave de acesso (api_key). Gere uma no Synote, na tela Integrações.")
    pastas = dados.get("pastas")
    if isinstance(pastas, str):
        pastas = [pastas]
    if not isinstance(pastas, list) or not [p for p in pastas if str(p).strip()]:
        raise ErroConfig("Informe ao menos uma pasta em \"pastas\".")
    try:
        intervalo = int(dados.get("intervalo_segundos", 60))
    except (TypeError, ValueError):
        raise ErroConfig("\"intervalo_segundos\" deve ser um número inteiro.") from None
    return {
        "servidor": validar_servidor(str(dados.get("servidor") or "")),
        "api_key": api_key,
        "pastas": [str(p).strip() for p in pastas if str(p).strip()],
        "intervalo_segundos": max(INTERVALO_MINIMO, intervalo),
        "incluir_subpastas": bool(dados.get("incluir_subpastas", True)),
    }


def carregar_config(caminho: Path) -> dict:
    try:
        texto = Path(caminho).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ErroConfig(f"Arquivo de configuração não encontrado: {caminho}\n"
                         "Rode primeiro:  python synote_agente.py --configurar") from None
    except OSError as e:
        raise ErroConfig(f"Não foi possível ler {caminho}: {e}") from None
    try:
        dados = json.loads(texto)
    except ValueError as e:
        raise ErroConfig(f"O arquivo {caminho} não é um JSON válido ({e}). "
                         "Dica: nos caminhos de pasta use / em vez de \\ (ex.: C:/ERP/XML).") from None
    return normalizar_config(dados)


def _perguntar(texto: str, padrao: str = "") -> str:
    sufixo = f" [{padrao}]" if padrao else ""
    resposta = input(f"{texto}{sufixo}: ").strip()
    return resposta or padrao


def configurar(caminho: Path) -> None:
    """Assistente interativo: cria (ou refaz) o arquivo de configuração."""
    caminho = Path(caminho)
    atual: dict = {}
    if caminho.exists():
        try:
            atual = json.loads(caminho.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            atual = {}
    print("Configuração do agente Synote")
    print("-----------------------------")
    while True:
        try:
            servidor = validar_servidor(_perguntar("Endereço do Synote (https://...)",
                                                   str(atual.get("servidor") or "")))
            break
        except ErroConfig as e:
            print(f"  {e}")
    tem_chave = bool(atual.get("api_key"))
    while True:
        api_key = input("Chave de acesso (API key)" + (" [Enter mantém a atual]" if tem_chave else "") + ": ").strip()
        api_key = api_key or str(atual.get("api_key") or "")
        if api_key:
            break
        print("  A chave é obrigatória. Gere uma no Synote, na tela Integrações (com permissão de envio).")
    print("Pastas onde o sistema emissor grava os XML (uma por linha; Enter em branco encerra).")
    pastas: List[str] = []
    while True:
        pasta = input(f"  Pasta {len(pastas) + 1}: ").strip().strip('"')
        if not pasta:
            if pastas:
                break
            anteriores = [str(p) for p in atual.get("pastas") or []]
            if anteriores:
                pastas = anteriores
                print(f"  Mantidas as pastas atuais: {', '.join(pastas)}")
                break
            print("  Informe ao menos uma pasta.")
            continue
        if not Path(pasta).is_dir():
            print("  Atenção: essa pasta não existe agora (será usada quando existir).")
        pastas.append(pasta.replace("\\", "/"))
    while True:
        try:
            intervalo = max(INTERVALO_MINIMO, int(_perguntar("Intervalo entre varreduras, em segundos",
                                                             str(atual.get("intervalo_segundos") or 60))))
            break
        except ValueError:
            print("  Digite um número inteiro.")
    subpastas = _perguntar("Incluir subpastas? (s/n)", "s").lower() not in ("n", "nao", "não")
    config = {"servidor": servidor, "api_key": api_key, "pastas": pastas,
              "intervalo_segundos": intervalo, "incluir_subpastas": subpastas}
    gravar_json(caminho, config)
    try:
        os.chmod(caminho, 0o600)
    except OSError:
        pass
    print(f"\nConfiguração gravada em {caminho}")
    print("Teste agora com:  python synote_agente.py --uma-vez")


# ---------------- estado (o que já foi enviado) ----------------

def caminho_estado(caminho_config: Path) -> Path:
    caminho_config = Path(caminho_config)
    return caminho_config.with_name(caminho_config.stem + "-estado.json")


def estado_novo() -> dict:
    # enviados: sha256 -> quando foi aceito; arquivos: caminho -> [tamanho, mtime_ns, sha256]
    return {"versao": 1, "enviados": {}, "arquivos": {}}


def carregar_estado(caminho: Path) -> dict:
    try:
        dados = json.loads(Path(caminho).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return estado_novo()
    except (OSError, ValueError) as e:
        # sem o histórico o agente reenvia tudo; o Synote ignora o que já tem
        log.warning("Histórico de envios ilegível (%s); começando um novo.", e)
        return estado_novo()
    estado = estado_novo()
    if isinstance(dados, dict):
        if isinstance(dados.get("enviados"), dict):
            estado["enviados"] = dados["enviados"]
        if isinstance(dados.get("arquivos"), dict):
            estado["arquivos"] = dados["arquivos"]
    return estado


def gravar_json(caminho: Path, dados: dict) -> None:
    """Gravação atômica: escreve num temporário e troca de uma vez."""
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    tmp = caminho.with_name(f"{caminho.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, caminho)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def salvar_estado(caminho: Path, estado: dict) -> None:
    gravar_json(caminho, estado)


def ja_enviado(estado: dict, sha256: str) -> bool:
    return sha256 in estado["enviados"]


def arquivo_conhecido(estado: dict, caminho: Path, tamanho: int, mtime_ns: int) -> bool:
    """True se o arquivo não mudou desde que foi enviado (dispensa reler e recalcular o hash)."""
    reg = estado["arquivos"].get(str(caminho))
    return (isinstance(reg, list) and len(reg) == 3 and reg[0] == tamanho and reg[1] == mtime_ns
            and reg[2] in estado["enviados"])


def marcar_enviado(estado: dict, arquivo: "Arquivo", quando: Optional[float] = None) -> None:
    estado["enviados"].setdefault(arquivo.sha256, int(quando if quando is not None else time.time()))
    estado["arquivos"][str(arquivo.caminho)] = [arquivo.tamanho, arquivo.mtime_ns, arquivo.sha256]


# ---------------- varredura ----------------

@dataclass(frozen=True)
class Candidato:
    caminho: Path
    tamanho: int
    mtime_ns: int


@dataclass(frozen=True)
class Arquivo:
    caminho: Path
    nome: str
    sha256: str
    conteudo: bytes
    tamanho: int
    mtime_ns: int


def _avisar_uma_vez(chave: str, mensagem: str, *args) -> None:
    if chave not in _avisados:
        _avisados.add(chave)
        log.warning(mensagem, *args)


def varrer(pastas: Iterable[str], incluir_subpastas: bool = True,
           agora: Optional[float] = None) -> List[Candidato]:
    """Lista os *.xml prontos para envio.

    Ficam de fora: arquivo modificado há menos de 5 s (pode estar sendo
    gravado), vazio ou maior que 5 MB.
    """
    agora = time.time() if agora is None else agora
    achados: dict = {}
    for pasta in pastas:
        base = Path(pasta)
        if not base.is_dir():
            _avisar_uma_vez(f"pasta:{pasta}", "Pasta não encontrada (será verificada de novo): %s", pasta)
            continue
        _avisados.discard(f"pasta:{pasta}")
        try:
            for caminho in (base.rglob("*") if incluir_subpastas else base.glob("*")):
                if caminho.suffix.lower() != ".xml":
                    continue
                try:
                    st = caminho.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                    continue
                if st.st_size > TAMANHO_MAX_XML:
                    _avisar_uma_vez(f"grande:{caminho}", "Ignorado (maior que 5 MB): %s", caminho)
                    continue
                if agora - st.st_mtime < IDADE_MINIMA_SEGUNDOS:
                    continue
                achados[str(caminho)] = Candidato(caminho, st.st_size, st.st_mtime_ns)
        except OSError as e:
            log.warning("Falha ao ler a pasta %s: %s", pasta, e)
    return [achados[k] for k in sorted(achados)]


def ler_novos(candidatos: Iterable[Candidato], estado: dict) -> Iterator[Arquivo]:
    """Lê os candidatos e devolve só os que ainda não foram enviados.

    Conteúdo repetido (mesmo SHA-256) é enviado uma vez só; a cópia apenas
    entra no histórico.
    """
    nesta_rodada: set = set()
    for c in candidatos:
        if arquivo_conhecido(estado, c.caminho, c.tamanho, c.mtime_ns):
            continue
        try:
            conteudo = c.caminho.read_bytes()
        except OSError as e:
            log.warning("Não foi possível ler %s: %s", c.caminho, e)
            continue
        if not conteudo or len(conteudo) > TAMANHO_MAX_XML:
            continue
        sha = hashlib.sha256(conteudo).hexdigest()
        if ja_enviado(estado, sha):
            estado["arquivos"][str(c.caminho)] = [c.tamanho, c.mtime_ns, sha]
            continue
        if sha in nesta_rodada:
            continue
        nesta_rodada.add(sha)
        yield Arquivo(c.caminho, c.caminho.name, sha, conteudo, c.tamanho, c.mtime_ns)


def _peso(arquivo: Arquivo) -> int:
    """Bytes que o arquivo ocupa no corpo JSON (base64 + nome + pontuação)."""
    return 4 * ((len(arquivo.conteudo) + 2) // 3) + len(arquivo.nome.encode("utf-8")) + 64


def montar_lotes(arquivos: Iterable[Arquivo], max_arquivos: int = MAX_ARQUIVOS_LOTE,
                 max_bytes: int = MAX_BYTES_LOTE) -> Iterator[List[Arquivo]]:
    """Agrupa em lotes de até ``max_arquivos`` arquivos ou ``max_bytes`` de corpo."""
    lote: List[Arquivo] = []
    peso = 64
    for arquivo in arquivos:
        p = _peso(arquivo)
        if lote and (len(lote) >= max_arquivos or peso + p > max_bytes):
            yield lote
            lote, peso = [], 64
        lote.append(arquivo)
        peso += p
    if lote:
        yield lote


# ---------------- envio ----------------

class _SemRedirecionamento(urllib.request.HTTPRedirectHandler):
    """Não segue redirecionamentos: a chave de acesso não deve ir parar em outro endereço."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# HTTPSHandler padrão: confere o certificado TLS do servidor
_ABRIDOR = urllib.request.build_opener(_SemRedirecionamento)


def corpo_do_lote(lote: List[Arquivo]) -> bytes:
    return json.dumps({"arquivos": [
        {"nome": a.nome, "xml_base64": base64.b64encode(a.conteudo).decode("ascii")} for a in lote
    ]}).encode("utf-8")


def enviar_lote(servidor: str, api_key: str, lote: List[Arquivo], timeout: int = TIMEOUT,
                abrir: Optional[Callable] = None) -> dict:
    """POST {servidor}/api/v1/xml. Devolve o JSON da resposta; só HTTP 200 conta como aceito."""
    requisicao = urllib.request.Request(
        validar_servidor(servidor) + "/api/v1/xml", data=corpo_do_lote(lote), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "X-API-Key": api_key, "User-Agent": f"synote-agente/{VERSAO}"})
    try:
        with (abrir or _ABRIDOR.open)(requisicao, timeout=timeout) as resposta:
            status = getattr(resposta, "status", None) or resposta.getcode()
            texto = resposta.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        raise ErroEnvio(_mensagem_http(e.code), status=e.code) from None
    except (urllib.error.URLError, OSError) as e:  # inclui timeout e falha de certificado
        motivo = getattr(e, "reason", e)
        raise ErroEnvio(f"Sem comunicação com o Synote ({motivo}).") from None
    if status != 200:
        raise ErroEnvio(_mensagem_http(status), status=status)
    try:
        dados = json.loads(texto.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        dados = None
    if not isinstance(dados, dict) or not any(c in dados for c in CAMPOS_RESPOSTA):
        raise ErroEnvio("O servidor respondeu algo inesperado. Confira o endereço do Synote na configuração.")
    return dados


def _mensagem_http(status: int) -> str:
    if status in (401, 403):
        return ("O Synote recusou a chave de acesso (API key). Gere uma nova chave com permissão de envio "
                "e rode --configurar.")
    if status in (301, 302, 303, 307, 308):
        return "O servidor redirecionou a requisição. Confira o endereço do Synote na configuração (use https://)."
    if status == 404:
        return "Endereço não encontrado no servidor (404). Confira o endereço do Synote na configuração."
    if status == 413:
        return "O servidor recusou o lote por ser grande demais (413)."
    if status == 429:
        return "O Synote pediu para reduzir o ritmo (429)."
    if status >= 500:
        return f"O Synote está indisponível no momento (erro {status})."
    return f"O Synote recusou o envio (erro {status})."


def espera_apos_falha(falhas: int, intervalo: int) -> int:
    """Espera exponencial entre tentativas: dobra a cada falha, até 15 minutos."""
    base = max(int(intervalo), 30)
    return int(min(ESPERA_MAXIMA, base * (2 ** min(max(falhas, 1) - 1, 10))))


# ---------------- ciclo ----------------

def _enviar_com_divisao(config: dict, lote: List[Arquivo], enviar: Callable) -> Iterator[tuple]:
    """Envia o lote; se o servidor achar grande demais (413), tenta arquivo por arquivo."""
    try:
        yield lote, enviar(config["servidor"], config["api_key"], lote)
        return
    except ErroEnvio as e:
        if e.status != 413:
            raise
    if len(lote) > 1:
        log.warning("Lote grande demais para o servidor; reenviando um arquivo por vez.")
    for arquivo in lote:
        try:
            resposta = enviar(config["servidor"], config["api_key"], [arquivo])
        except ErroEnvio as e:
            if e.status != 413:
                raise
            # um arquivo que o servidor não aceita não pode travar a fila dos demais
            _avisar_uma_vez(f"413:{arquivo.sha256}", "O servidor não aceita este arquivo por causa do "
                            "tamanho (ele fica sem enviar): %s", arquivo.caminho)
            continue
        yield [arquivo], resposta


def ciclo(config: dict, arq_estado: Path, estado: dict, enviar: Callable = enviar_lote) -> dict:
    """Uma varredura completa. Levanta ``ErroEnvio`` se algum lote não for aceito."""
    total = {"encontrados": 0, "enviados": 0, "novos": 0, "atualizados": 0, "ignorados": 0,
             "eventos": 0, "sem_empresa": 0, "erros": 0}
    candidatos = varrer(config["pastas"], config["incluir_subpastas"])
    total["encontrados"] = len(candidatos)
    conhecidos_antes = len(estado["arquivos"])
    try:
        for lote in montar_lotes(ler_novos(candidatos, estado)):
            for parte, resposta in _enviar_com_divisao(config, lote, enviar):
                for arquivo in parte:
                    marcar_enviado(estado, arquivo)
                salvar_estado(arq_estado, estado)
                total["enviados"] += len(parte)
                for campo in CAMPOS_RESPOSTA:
                    try:
                        total[campo] += int(resposta.get(campo) or 0)
                    except (TypeError, ValueError):
                        pass
                erros = resposta.get("erros") or []
                if isinstance(erros, list):
                    total["erros"] += len(erros)
                    for erro in erros[:10]:
                        log.warning("O Synote recusou um XML: %s", str(erro)[:300])
    finally:
        if len(estado["arquivos"]) != conhecidos_antes:
            try:
                salvar_estado(arq_estado, estado)
            except OSError as e:
                log.warning("Não foi possível gravar o histórico de envios: %s", e)
    if total["enviados"]:
        log.info("Enviados %d arquivo(s): %d novo(s), %d atualizado(s), %d evento(s), %d já existente(s), "
                 "%d sem empresa, %d com erro.", total["enviados"], total["novos"], total["atualizados"],
                 total["eventos"], total["ignorados"], total["sem_empresa"], total["erros"])
        if total["sem_empresa"]:
            log.warning("%d XML são de CNPJ não cadastrado no Synote. Cadastre a empresa e rode o agente "
                        "com --reenviar para mandá-los de novo.", total["sem_empresa"])
    else:
        log.debug("Nada novo (%d arquivo(s) nas pastas).", total["encontrados"])
    return total


# ---------------- linha de comando ----------------

def configurar_logs(detalhado: bool = False) -> None:
    formato = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%d/%m/%Y %H:%M:%S")
    raiz = logging.getLogger()
    raiz.setLevel(logging.DEBUG if detalhado else logging.INFO)
    for fluxo in (sys.stdout, sys.stderr):
        try:
            fluxo.reconfigure(errors="replace")  # console antigo do Windows
        except (AttributeError, ValueError):
            pass
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formato)
    raiz.addHandler(console)
    try:
        arquivo = logging.handlers.RotatingFileHandler(ARQUIVO_LOG, maxBytes=1_000_000, backupCount=5,
                                                       encoding="utf-8")
        arquivo.setFormatter(formato)
        raiz.addHandler(arquivo)
    except OSError as e:
        log.warning("Sem permissão para gravar o log em %s (%s); seguindo só com o console.", ARQUIVO_LOG, e)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agente local do Synote: envia os XML fiscais das pastas "
                                             "configuradas para o servidor.")
    ap.add_argument("--config", default=str(CONFIG_PADRAO), help="arquivo de configuração "
                    "(padrão: synote-agente.json ao lado do script)")
    ap.add_argument("--configurar", action="store_true", help="cria/refaz a configuração (interativo)")
    ap.add_argument("--uma-vez", action="store_true", help="processa as pastas uma vez e sai "
                    "(para o Agendador de Tarefas)")
    ap.add_argument("--reenviar", action="store_true", help="esquece o histórico e envia todos os XML de novo")
    ap.add_argument("--detalhado", action="store_true", help="mostra mais detalhes no log")
    ap.add_argument("--versao", action="version", version=f"synote-agente {VERSAO}")
    args = ap.parse_args(argv)
    arq_config = Path(args.config)

    if args.configurar:
        try:
            configurar(arq_config)
        except (KeyboardInterrupt, EOFError):
            print("\nConfiguração cancelada.")
            return 1
        return 0

    configurar_logs(args.detalhado)
    try:
        config = carregar_config(arq_config)
    except ErroConfig as e:
        log.error("%s", e)
        return 2
    arq_estado = caminho_estado(arq_config)
    estado = estado_novo() if args.reenviar else carregar_estado(arq_estado)
    log.info("Agente Synote %s iniciado. Servidor: %s. Pastas: %s", VERSAO, config["servidor"],
             "; ".join(config["pastas"]))

    if args.uma_vez:
        try:
            ciclo(config, arq_estado, estado)
        except ErroEnvio as e:
            log.error("%s Os XML pendentes serão enviados na próxima execução.", e)
            return 1
        except Exception:
            log.exception("Erro inesperado; os XML pendentes serão enviados na próxima execução.")
            return 1
        return 0

    falhas = 0
    try:
        while True:
            try:
                ciclo(config, arq_estado, estado)
                falhas, espera = 0, config["intervalo_segundos"]
            except ErroEnvio as e:
                falhas += 1
                espera = espera_apos_falha(falhas, config["intervalo_segundos"])
                log.error("%s Nova tentativa em %d s.", e, espera)
            except Exception:  # o agente não pode morrer por um erro inesperado
                falhas += 1
                espera = espera_apos_falha(falhas, config["intervalo_segundos"])
                log.exception("Erro inesperado; nova tentativa em %d s.", espera)
            time.sleep(espera)
    except KeyboardInterrupt:
        log.info("Agente encerrado pelo usuário.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
