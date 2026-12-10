"""Gera o site estático do Synote: página de apresentação + demonstração navegável.

Uso:  python scripts/site.py <pasta-de-saida>

A demonstração é uma cópia somente leitura das telas reais, montada com dados
fictícios criados aqui mesmo (SEFAZ simulada, banco temporário). Nada de dados
reais entra no site, e os botões não executam ações.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

_TMP = tempfile.mkdtemp(prefix="synote-site-")
os.environ.update({
    "SYNOTE_ENV": "dev", "SYNOTE_DATA_DIR": _TMP, "SYNOTE_DATABASE_URL": "", "SYNOTE_SEFAZ_SIMULADO": "true",
    "SYNOTE_WORKER_EMBUTIDO": "false", "SYNOTE_ENV_FILE": os.path.join(_TMP, "nao-existe.env"),
    "SYNOTE_BASE_URL": "https://synote.exemplo.com.br", "SYNOTE_CONSULTA_CNPJ": "false",
})

SENHA = "Visita-guiada-2026-xz"
EMAIL = "demo@exemplo.com.br"
BR = dt.timezone(dt.timedelta(hours=-3))

EMPRESAS = [
    ("910000010001", "MERCEARIA BOA COMPRA LTDA (DEMO)", "SE", True),
    ("910000020001", "PADARIA PAO DOURADO LTDA (DEMO)", "SE", True),
    ("910000030001", "AUTO PECAS SERRANA LTDA (DEMO)", "SE", True),
    ("910000040001", "CLINICA VIDA PLENA LTDA (DEMO)", "SE", True),
    ("910000050001", "CONSTRUTORA HORIZONTE LTDA (DEMO)", "BA", False),
]
CLIENTES = [
    ("920000010001", "SUPERMERCADO CENTRAL LTDA (DEMO)", "SE"),
    ("920000020001", "RESTAURANTE SABOR DA SERRA (DEMO)", "SE"),
    ("920000030001", "COMERCIAL AGRESTE LTDA (DEMO)", "AL"),
    ("920000040001", "HOTEL VALE VERDE LTDA (DEMO)", "BA"),
    ("920000050001", "OFICINA DOIS IRMAOS (DEMO)", "SE"),
]
CFOP_SAIDA = ("5102", "5102", "5405", "6102", "5101")
CFOP_ENTRADA = ("5102", "6102", "5403", "5101")


def _pfx(cnpj: str, nome: str, senha: str, dias: int) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    agora = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{nome}:{cnpj}")]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AC DEMONSTRACAO SYNOTE")]))
        .public_key(chave.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(agora - dt.timedelta(days=30)).not_valid_after(agora + dt.timedelta(days=dias))
        .sign(chave, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(b"demo", chave, cert, None,
                                                 serialization.BestAvailableEncryption(senha.encode()))


def _csrf(resposta) -> str:
    return re.search(r'name="_csrf" value="([^"]+)"', resposta.text).group(1)


def _popular(c) -> None:
    """Cria o escritório de demonstração usando as telas e os serviços reais."""
    from sqlalchemy import select

    from synote import db as dbmod
    from synote.fiscal.chave import montar
    from synote.fiscal.simulador import _FORNECEDORES, _cnpj, _h, _nfe_xml
    from synote.models import Alerta, Documento, Empresa
    from synote.services import captura, ingestao
    from synote.services import usuarios as svc

    with dbmod.sessao() as db:
        t, _ = svc.criar_escritorio(db, "Contabilidade Modelo", "Hesley", EMAIL, SENHA, superadmin=True)
        t.email_avisos, t.telefone, t.plano = "fiscal@exemplo.com.br", "(79) 3000-0000", "completo"
        for nome, email, papel in (("Ana Gerente", "ana@exemplo.com.br", "gerente"),
                                   ("Bruno Equipe", "bruno@exemplo.com.br", "operador"),
                                   ("Carla Consulta", "carla@exemplo.com.br", "leitor")):
            svc.criar_usuario(db, t.id, nome, email, papel, SENHA)
        tenant_id = t.id

    c.post("/entrar", data={"_csrf": _csrf(c.get("/entrar")), "email": EMAIL, "senha": SENHA})
    tok = lambda: _csrf(c.get("/conta"))  # noqa: E731

    for i, (base, nome, uf, com_cert) in enumerate(EMPRESAS):
        cnpj = _cnpj(base)
        if com_cert:
            pfx = _pfx(cnpj, nome, "senha-demo", 22 if i == 2 else 300 + i * 20)
            c.post("/certificados", data={"_csrf": tok(), "senha": "senha-demo", "uf": uf},
                   files={"arquivo": (f"{cnpj}.pfx", pfx, "application/x-pkcs12")})
        else:
            c.post("/empresas/nova", data={"_csrf": tok(), "documento": cnpj, "razao_social": nome, "uf": uf})

    hoje = dt.datetime.now(BR).replace(hour=10, minute=0, second=0, microsecond=0)
    with dbmod.sessao() as db:
        empresas = list(db.scalars(select(Empresa).where(Empresa.tenant_id == tenant_id).order_by(Empresa.id)))
        for e in empresas:
            if e.certificado_id:
                for servico in ("nfe", "cte", "nfse"):
                    captura.capturar(db, e, servico)
        for n, e in enumerate(empresas):
            numero = 100 + n * 37
            for meses in range(11, -1, -1):
                base_mes = (hoje.replace(day=1) - dt.timedelta(days=meses * 30)).replace(day=1)
                dias = min(27, hoje.day - 1) if meses == 0 else 27
                for j in range(3 + _h(e.documento, "qs", meses) % 5):          # notas emitidas (saídas)
                    numero += 1
                    if _h(e.documento, "falta", numero) % 23 == 0:              # deixa lacunas na numeração
                        numero += 1
                    quando = base_mes + dt.timedelta(days=_h(e.documento, "ds", meses, j) % (dias + 1), hours=j)
                    cli = CLIENTES[_h(e.documento, "cl", meses, j) % len(CLIENTES)]
                    valor = 180 + (_h(e.documento, "vs", meses, j) % 420000) / 100
                    chave = montar(e.uf, quando.strftime("%y%m"), e.documento, "55", 1, numero, "1",
                                   _h(e.documento, "ks", numero) % 10**8)
                    xml = _nfe_xml(chave, (e.documento, e.razao_social, e.uf), _cnpj(cli[0]), cli[1], cli[2], valor,
                                   quando, cfop=CFOP_SAIDA[_h(chave) % len(CFOP_SAIDA)])
                    ingestao.registrar_xml(db, tenant_id, xml, "sefaz", empresa=e)
                for j in range(2 + _h(e.documento, "qe", meses) % 4):          # notas recebidas (entradas)
                    forn = _FORNECEDORES[_h(e.documento, "fo", meses, j) % len(_FORNECEDORES)]
                    quando = base_mes + dt.timedelta(days=_h(e.documento, "de", meses, j) % (dias + 1), hours=j + 3)
                    valor = 90 + (_h(e.documento, "ve", meses, j) % 260000) / 100
                    chave = montar(forn[2], quando.strftime("%y%m"), forn[0], "55", 1,
                                   2000 + _h(e.documento, "ne", meses, j) % 7000, "1", _h(e.documento, "ke", meses, j) % 10**8)
                    xml = _nfe_xml(chave, forn, e.documento, e.razao_social, e.uf, valor, quando,
                                   cfop=CFOP_ENTRADA[_h(chave) % len(CFOP_ENTRADA)])
                    ingestao.registrar_xml(db, tenant_id, xml, "sefaz", empresa=e)
        db.flush()
        for doc in db.scalars(select(Documento).where(Documento.tenant_id == tenant_id)):
            if doc.emitido_em is not None:      # as notas antigas não contam como "chegaram hoje"
                doc.criado_em = doc.emitido_em
        cancelada = db.scalar(select(Documento).where(Documento.tenant_id == tenant_id, Documento.operacao == "saida")
                              .order_by(Documento.emitido_em.desc()).offset(4))
        if cancelada is not None:
            cancelada.situacao = "cancelada"
        db.add(Alerta(tenant_id=tenant_id, empresa_id=empresas[2].id, tipo="certificado", severidade="aviso",
                      mensagem=f"O certificado de {empresas[2].razao_social} vence em 22 dias.",
                      chave_unica=f"cert-vence:{empresas[2].id}"))
        db.add(Alerta(tenant_id=tenant_id, empresa_id=empresas[4].id, tipo="captura", severidade="erro",
                      mensagem=f"{empresas[4].razao_social} está sem certificado: a captura não roda.",
                      chave_unica=f"sem-cert:{empresas[4].id}"))
        ids = [e.id for e in empresas]

    # ações feitas pelas telas, para que os históricos da demonstração tenham conteúdo
    mes_passado = (hoje.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    for emp in ids[:2]:
        c.post("/fechamento/fechar", data={"_csrf": tok(), "empresa_id": str(emp), "mes": mes_passado})
    c.post("/links", data={"_csrf": tok(), "empresa_id": str(ids[0]), "mes": mes_passado, "operacao": "",
                           "validade": "30", "descricao": "Notas do mês para o cliente"})
    with dbmod.sessao() as db:
        e = db.get(Empresa, ids[1])
        enviados = []
        for j in range(3):                                   # XML entregues pelo cliente, enviados pela tela
            quando = hoje - dt.timedelta(days=j + 1)
            chave = montar(e.uf, quando.strftime("%y%m"), e.documento, "55", 2, 40 + j, "1", 7000 + j)
            enviados.append(("arquivos", (f"{chave}.xml", _nfe_xml(
                chave, (e.documento, e.razao_social, e.uf), _cnpj(CLIENTES[j][0]), CLIENTES[j][1], CLIENTES[j][2],
                350.0 + 120 * j, quando), "text/xml")))
    c.post("/notas/enviar", data={"_csrf": tok()}, files=enviados)
    c.post("/notas/acao", data={"_csrf": tok(), "acao": "conferir", "todos": "1", "empresa": str(ids[0]),
                                "operacao": "entrada", "ate": (hoje - dt.timedelta(days=20)).strftime("%Y-%m-%d")})
    c.post("/notas/acao", data={"_csrf": tok(), "acao": "zip", "todos": "1", "empresa": str(ids[0]),
                                "de": hoje.replace(day=1).strftime("%Y-%m-%d")})


PAGINAS = [
    ("/", "index.html"), ("/notas", "notas.html"), ("/notas?manifestacao=pendente", "manifestacao.html"),
    ("/notas/enviar", "enviar.html"), ("/capturas", "capturas.html"), ("/capturas/historico", "capturas-historico.html"),
    ("/avisos", "avisos.html"), ("/downloads", "downloads.html"), ("/importacoes", "importacoes.html"),
    ("/links", "links.html"), ("/fechamento", "fechamento.html"), ("/relatorios", "relatorios.html"),
    ("/sped", "sped.html"), ("/empresas", "empresas.html"), ("/certificados", "certificados.html"),
    ("/parceiros", "parceiros.html"), ("/usuarios", "usuarios.html"), ("/integracoes", "integracoes.html"),
    ("/atividade", "atividade.html"), ("/escritorio", "escritorio.html"), ("/admin", "admin.html"),
    ("/admin/escritorios/1", "admin-escritorio.html"), ("/admin/escritorios/novo", "admin-novo.html"),
    ("/conta", "conta.html"), ("/conta/senha", "senha.html"),
    ("/empresas/nova", "empresa-nova.html"),
]
_AVISO = ("Demonstração com dados fictícios. Os botões não executam ações.")


def _converter(html: str, mapa: dict[str, str]) -> str:
    def destino(url: str) -> str:
        if url.startswith("/static/"):
            return url[1:].split("?")[0]
        caminho = url.split("#")[0]
        if caminho in mapa:
            return mapa[caminho]
        so_caminho = caminho.split("?")[0]
        if re.fullmatch(r"/notas/\d+", so_caminho):
            return mapa.get("nota", "notas.html")
        if re.fullmatch(r"/empresas/\d+", so_caminho):
            return mapa.get("empresa", "empresas.html")
        if re.fullmatch(r"/parceiros/\d+", so_caminho):
            return mapa.get("parceiro", "parceiros.html")
        return mapa.get(so_caminho, "#")

    html = re.sub(r'\b(href|src|data-href)="(/[^"]*)"', lambda m: f'{m.group(1)}="{destino(m.group(2))}"', html)
    html = re.sub(r'\baction="[^"]*"', 'action="#"', html)
    html = re.sub(r'\bformaction="[^"]*"', 'formaction="#"', html)
    html = re.sub(r'name="_csrf" value="[^"]*"', 'name="_csrf" value=""', html)
    html = html.replace("Modo demonstração: as consultas à SEFAZ são simuladas.", _AVISO)
    html = html.replace("https://synote.exemplo.com.br/c/", "https://seu-endereco/c/")
    return html.replace("</body>", '<script src="tour.js"></script>\n</body>')


def gerar(saida: Path) -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from synote import db as dbmod
    from synote.models import Documento, Empresa
    from synote.web.app import app

    dbmod.criar_tabelas()
    tour = saida / "tour"
    tour.mkdir(parents=True, exist_ok=True)
    for arq in (RAIZ / "site").iterdir():
        if arq.is_file():
            shutil.copy2(arq, saida / arq.name)
    for nome in ("simbolo-escuro.png", "favicon.png", "favicon.ico", "apple-touch-icon.png"):
        shutil.copy2(RAIZ / "synote" / "web" / "static" / "img" / nome, saida / nome)
    shutil.copytree(RAIZ / "synote" / "web" / "static", tour / "static", dirs_exist_ok=True)
    (saida / ".nojekyll").write_text("", encoding="utf-8")

    with TestClient(app, follow_redirects=False) as c:
        _popular(c)
        with dbmod.sessao() as db:
            nota = db.scalar(select(Documento.id).where(Documento.operacao == "entrada", Documento.completo.is_(True))
                             .order_by(Documento.emitido_em.desc()))
            empresa = db.scalar(select(Empresa.id).order_by(Empresa.id))
            fornecedor = db.scalar(select(Documento.emit_doc).where(Documento.operacao == "entrada"))
        paginas = list(PAGINAS) + [(f"/notas/{nota}", "nota.html"), (f"/empresas/{empresa}", "empresa.html"),
                                   (f"/parceiros/{fornecedor}?tipo=fornecedor", "parceiro.html")]
        for visao in ("cfop", "uf", "parceiros", "impostos", "canceladas", "numeracao", "produtos"):
            paginas.append((f"/relatorios?visao={visao}", f"relatorios-{visao}.html"))
        mapa = {url: arq for url, arq in paginas}
        mapa.update({"nota": "nota.html", "empresa": "empresa.html", "parceiro": "parceiro.html"})
        feitas = 0
        for url, arq in paginas:
            r = c.get(url)
            if r.status_code != 200:
                print(f"  pulada ({r.status_code}): {url}")
                continue
            (tour / arq).write_text(_converter(r.text, mapa), encoding="utf-8", newline="\n")
            feitas += 1
    (tour / "tour.js").write_text(
        "// Demonstração: os formulários não enviam nada.\n"
        "document.addEventListener('submit', function (e) { e.preventDefault(); }, true);\n",
        encoding="utf-8", newline="\n")
    print(f"Site gerado em {saida} ({feitas} telas).")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    gerar(Path(sys.argv[1]).resolve())
