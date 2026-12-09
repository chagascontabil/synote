"""Janela do Synote Compara SPED (tkinter, só biblioteca padrão)."""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import tkinter as tk
from datetime import date
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from synote.fiscal.chave import formatar_documento
from synote.fiscal.confronto import CATEGORIAS, NOMES_OPERACAO, NOMES_TIPO_SPED, nomes_categoria
from synote.fiscal.leitura_local import ComparacaoLocal, LeituraCancelada, comparar_local
from synote.fiscal.sped import SpedInvalido

NOME = "Synote Compara SPED"

PETROLEO = "#0F6B66"
PETROLEO_ESCURO = "#0B544F"
PETROLEO_CLARO = "#D9EAE8"
FUNDO = "#F7F7F5"
BRANCO = "#FFFFFF"
BORDA = "#DDDDD8"
CINZA = "#EFEFEC"
TEXTO = "#1F2A2A"
SUAVE = "#687270"
ALERTA = "#B4472E"
AVISO_FUNDO = "#FBF4DF"
AVISO_TEXTO = "#6A5514"
FONTE = "Segoe UI"

MAX_LINHAS = 5000  # linhas mostradas na tabela; o Excel leva todas
_NOMES = nomes_categoria("local")
# (campo, título, largura, alinhamento)
_COLUNAS = (
    ("categoria", "Tipo", 160, "w"), ("operacao", "Operação", 76, "w"), ("modelo", "Mod.", 46, "center"),
    ("serie", "Série", 46, "center"), ("numero", "Número", 74, "e"), ("data", "Data", 80, "center"),
    ("participante", "Participante", 130, "w"), ("valor_xml", "Valor XML", 90, "e"),
    ("valor_sped", "Valor SPED", 90, "e"),
)


# ---------------- utilidades ----------------

def _milhar(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _moeda(valor: float | None) -> str:
    if valor is None:
        return ""
    return f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _dia(iso: str | None) -> str:
    return date.fromisoformat(iso).strftime("%d/%m/%Y") if iso else ""


def _recurso(nome: str) -> Path:
    """Arquivo que acompanha o programa (no executável fica na pasta interna)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / nome


def _nitidez() -> None:
    """Texto nítido em telas com escala acima de 100% (Windows)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Synote.ComparaSPED")
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class Preferencias:
    """Últimas pastas usadas, em %LOCALAPPDATA%\\Synote\\compara_sped.json."""

    def __init__(self) -> None:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        self.arquivo = Path(base) / "Synote" / "compara_sped.json"
        self.dados: dict[str, str] = {}
        try:
            lido = json.loads(self.arquivo.read_text(encoding="utf-8"))
            if isinstance(lido, dict):
                self.dados = {k: v for k, v in lido.items() if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError):
            pass

    def pasta(self, chave: str) -> str:
        valor = self.dados.get(chave, "")
        return valor if valor and os.path.isdir(valor) else ""

    def lembrar(self, chave: str, pasta: str | os.PathLike) -> None:
        pasta = str(pasta)
        if not pasta or self.dados.get(chave) == pasta:
            return
        self.dados[chave] = pasta
        try:
            self.arquivo.parent.mkdir(parents=True, exist_ok=True)
            self.arquivo.write_text(json.dumps(self.dados, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass


# ---------------- janela ----------------

class Janela(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.withdraw()
        self.title(NOME)
        self.escala = self.winfo_fpixels("1i") / 96.0
        self.prefs = Preferencias()
        self.fontes: list[str] = []
        self._fonte_da_linha: dict[str, str] = {}
        self.resultado: ComparacaoLocal | None = None
        self._fila: queue.Queue = queue.Queue()
        self._cancelar = threading.Event()
        self._trabalho: threading.Thread | None = None
        self._fechar_ao_terminar = False
        self._itens: list[dict[str, Any]] = []     # divergências filtradas, na ordem da tabela
        self._categoria = ""                        # "" = todas
        self._ordem: tuple[str, bool] | None = None
        self._busca_agendada: str | None = None

        self._estilos()
        self.configure(background=FUNDO)
        try:
            self.iconbitmap(default=str(_recurso("synote.ico")))
        except tk.TclError:
            pass
        self._tela_inicio = self._montar_inicio()
        self._tela_resultado = self._montar_resultado()
        self._mostrar(self._tela_inicio)

        largura, altura = self.px(1120), self.px(720)
        x = max(0, (self.winfo_screenwidth() - largura) // 2)
        y = max(0, (self.winfo_screenheight() - altura) // 3)
        self.geometry(f"{largura}x{altura}+{x}+{y}")
        self.minsize(self.px(940), self.px(600))
        self.protocol("WM_DELETE_WINDOW", self._fechar)
        self.report_callback_exception = self._erro_inesperado
        self.deiconify()

    def px(self, n: float) -> int:
        return int(round(n * self.escala))

    # ----- aparência -----

    def _estilos(self) -> None:
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=FUNDO, foreground=TEXTO, font=(FONTE, 10), bordercolor=BORDA,
                     focuscolor=PETROLEO)
        st.configure("TFrame", background=FUNDO)
        st.configure("Cartao.TFrame", background=BRANCO, relief="solid", borderwidth=1, bordercolor=BORDA)
        st.configure("Branco.TFrame", background=BRANCO)
        st.configure("TLabel", background=FUNDO, foreground=TEXTO)
        st.configure("Marca.TLabel", font=(FONTE, 15, "bold"), foreground=PETROLEO)
        st.configure("Secao.TLabel", background=BRANCO, font=(FONTE, 11, "bold"))
        st.configure("Dica.TLabel", background=BRANCO, foreground=SUAVE, font=(FONTE, 9))
        st.configure("Suave.TLabel", foreground=SUAVE, font=(FONTE, 9))
        st.configure("Sub.TLabel", foreground=SUAVE)
        st.configure("Numero.TLabel", background=BRANCO, font=(FONTE, 17, "bold"))
        st.configure("Rotulo.TLabel", background=BRANCO, foreground=SUAVE, font=(FONTE, 9))
        st.configure("Detalhe.TLabel", background=BRANCO, foreground=TEXTO)
        st.configure("Chave.TLabel", background=BRANCO, foreground=SUAVE, font=("Consolas", 10))

        st.configure("TButton", background=BRANCO, foreground=TEXTO, bordercolor="#CFCFC9", lightcolor=BRANCO,
                     darkcolor=BRANCO, padding=(self.px(12), self.px(5)), focusthickness=0)
        fundos = [("disabled", FUNDO), ("pressed", "#E6E6E2"), ("active", CINZA)]
        st.map("TButton", background=fundos, lightcolor=fundos, darkcolor=fundos,
               foreground=[("disabled", "#A5ABAA")], bordercolor=[("disabled", BORDA), ("focus", PETROLEO)])
        st.configure("Primario.TButton", background=PETROLEO, foreground=BRANCO, bordercolor=PETROLEO,
                     lightcolor=PETROLEO, darkcolor=PETROLEO, font=(FONTE, 10, "bold"),
                     padding=(self.px(22), self.px(7)))
        mapa = [("disabled", "#A9C8C5"), ("pressed", PETROLEO_ESCURO), ("active", PETROLEO_ESCURO)]
        st.map("Primario.TButton", background=mapa, bordercolor=mapa, lightcolor=mapa, darkcolor=mapa,
               foreground=[("disabled", BRANCO)])

        st.configure("TEntry", fieldbackground=BRANCO, bordercolor=BORDA, lightcolor=BRANCO, darkcolor=BRANCO,
                     padding=self.px(6), insertcolor=TEXTO)
        st.map("TEntry", bordercolor=[("focus", PETROLEO)], lightcolor=[("focus", BRANCO)],
               fieldbackground=[("readonly", BRANCO)])
        st.configure("Treeview", background=BRANCO, fieldbackground=BRANCO, foreground=TEXTO, borderwidth=0,
                     rowheight=self.px(26), font=(FONTE, 10))
        st.configure("Treeview.Heading", background=CINZA, foreground=TEXTO, relief="flat", font=(FONTE, 9, "bold"),
                     padding=(self.px(6), self.px(5)), bordercolor=BORDA, lightcolor=CINZA, darkcolor=CINZA)
        st.map("Treeview.Heading", background=[("active", "#E4E4E0")])
        st.map("Treeview", background=[("selected", PETROLEO_CLARO)], foreground=[("selected", TEXTO)])
        st.configure("Lista.Treeview", rowheight=self.px(30))
        st.layout("Lista.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        st.configure("Horizontal.TProgressbar", troughcolor="#E4E4E0", background=PETROLEO, bordercolor="#E4E4E0",
                     lightcolor=PETROLEO, darkcolor=PETROLEO, thickness=self.px(8))
        for orientacao in ("Vertical", "Horizontal"):
            st.configure(f"{orientacao}.TScrollbar", background="#D2D2CD", troughcolor=FUNDO, bordercolor=FUNDO,
                         lightcolor="#D2D2CD", darkcolor="#D2D2CD", arrowcolor=SUAVE, relief="flat",
                         arrowsize=self.px(12))
            st.map(f"{orientacao}.TScrollbar", background=[("active", "#BDBDB7")])

    def _cartao(self, pai: tk.Misc) -> ttk.Frame:
        return ttk.Frame(pai, style="Cartao.TFrame", padding=self.px(16))

    def _cabecalho(self, pai: tk.Misc) -> ttk.Frame:
        barra = ttk.Frame(pai)
        marca = tk.Canvas(barra, width=self.px(26), height=self.px(26), background=FUNDO, highlightthickness=0)
        self._desenhar_marca(marca, self.px(26))
        marca.pack(side="left", padx=(0, self.px(10)))
        ttk.Label(barra, text="Compara SPED", style="Marca.TLabel").pack(side="left")
        return barra

    @staticmethod
    def _desenhar_marca(tela: tk.Canvas, lado: int) -> None:
        """A marca do Synote: quadrado arredondado com os traços brancos."""
        u, r = lado / 24.0, lado / 4.0
        for x0, y0 in ((0, 0), (lado - 2 * r, 0), (0, lado - 2 * r), (lado - 2 * r, lado - 2 * r)):
            tela.create_oval(x0, y0, x0 + 2 * r, y0 + 2 * r, fill=PETROLEO, outline=PETROLEO)
        tela.create_rectangle(r, 0, lado - r, lado, fill=PETROLEO, outline=PETROLEO)
        tela.create_rectangle(0, r, lado, lado - r, fill=PETROLEO, outline=PETROLEO)
        traco = dict(fill=BRANCO, width=max(2, round(2 * u)), capstyle="round", joinstyle="round")
        tela.create_line(8 * u, 7.5 * u, 16 * u, 7.5 * u, **traco)
        tela.create_line(8 * u, 12 * u, 13 * u, 12 * u, **traco)
        tela.create_line(8 * u, 16.5 * u, 10 * u, 18.5 * u, 15 * u, 13.5 * u, **traco)

    def _mostrar(self, tela: ttk.Frame) -> None:
        for outra in (self._tela_inicio, self._tela_resultado):
            if outra is not tela:
                outra.pack_forget()
        tela.pack(fill="both", expand=True)

    # ----- tela inicial -----

    def _montar_inicio(self) -> ttk.Frame:
        m = self.px
        tela = ttk.Frame(self, padding=(m(28), m(22), m(28), m(22)))
        self._cabecalho(tela).pack(fill="x", pady=(0, m(18)))

        cartao = self._cartao(tela)
        cartao.pack(fill="x")
        ttk.Label(cartao, text="Arquivo do SPED", style="Secao.TLabel").grid(row=0, column=0, sticky="w")
        self.var_sped = tk.StringVar()
        campo = ttk.Entry(cartao, textvariable=self.var_sped, state="readonly")
        campo.grid(row=1, column=0, sticky="ew", pady=(m(8), m(6)), padx=(0, m(10)))
        self.btn_sped = ttk.Button(cartao, text="Escolher…", command=self._escolher_sped)
        self.btn_sped.grid(row=1, column=1, pady=(m(8), m(6)))
        ttk.Label(cartao, text="EFD ICMS/IPI ou EFD-Contribuições (.txt)", style="Dica.TLabel").grid(
            row=2, column=0, sticky="w")
        cartao.columnconfigure(0, weight=1)

        cartao = self._cartao(tela)
        cartao.pack(fill="both", expand=True, pady=(m(14), 0))
        ttk.Label(cartao, text="XML das notas", style="Secao.TLabel").grid(row=0, column=0, sticky="w")
        botoes = ttk.Frame(cartao, style="Branco.TFrame")
        botoes.grid(row=0, column=1, columnspan=2, sticky="e")
        self.btn_pasta = ttk.Button(botoes, text="Adicionar pasta", command=self._adicionar_pasta)
        self.btn_arquivos = ttk.Button(botoes, text="Adicionar ZIP ou XML", command=self._adicionar_arquivos)
        self.btn_remover = ttk.Button(botoes, text="Remover", command=self._remover_fontes, state="disabled")
        self.btn_pasta.pack(side="left")
        self.btn_arquivos.pack(side="left", padx=m(8))
        self.btn_remover.pack(side="left")

        moldura = ttk.Frame(cartao, style="Cartao.TFrame", padding=1)
        moldura.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(m(10), m(6)))
        self.lista_fontes = ttk.Treeview(moldura, columns=("tipo", "local"), show="tree", style="Lista.Treeview",
                                         selectmode="extended", height=6)
        self.lista_fontes.column("#0", width=0, minwidth=0, stretch=False)
        self.lista_fontes.column("tipo", width=m(70), stretch=False)
        self.lista_fontes.column("local", width=m(600), stretch=True)
        rolagem = ttk.Scrollbar(moldura, orient="vertical", command=self.lista_fontes.yview)
        self.lista_fontes.configure(yscrollcommand=rolagem.set)
        self.lista_fontes.pack(side="left", fill="both", expand=True)
        rolagem.pack(side="right", fill="y")
        self.lista_fontes.bind("<<TreeviewSelect>>", lambda e: self._atualizar_botoes())
        self.lista_fontes.bind("<Delete>", lambda e: self._remover_fontes())
        ttk.Label(cartao, text="Pastas incluem as subpastas. Os ZIP podem conter outros ZIP.",
                  style="Dica.TLabel").grid(row=2, column=0, columnspan=3, sticky="w")
        cartao.columnconfigure(0, weight=1)
        cartao.rowconfigure(1, weight=1)

        rodape = ttk.Frame(tela)
        rodape.pack(fill="x", pady=(m(16), 0))
        rodape.columnconfigure(0, weight=1)
        self.area_progresso = ttk.Frame(rodape)
        self.rotulo_progresso = ttk.Label(self.area_progresso, text="", style="Sub.TLabel")
        self.rotulo_progresso.pack(anchor="w")
        self.barra = ttk.Progressbar(self.area_progresso, mode="determinate", maximum=1000)
        self.barra.pack(fill="x", pady=(m(6), 0))
        self.btn_cancelar = ttk.Button(rodape, text="Cancelar", command=self._pedir_cancelamento)
        self.btn_comparar = ttk.Button(rodape, text="Comparar", style="Primario.TButton", command=self._comparar,
                                       state="disabled")
        self.btn_comparar.grid(row=0, column=1, sticky="e")
        return tela

    def _escolher_sped(self) -> None:
        caminho = filedialog.askopenfilename(
            parent=self, title="Arquivo do SPED", initialdir=self.prefs.pasta("pasta_sped") or None,
            filetypes=[("SPED (*.txt)", "*.txt"), ("Todos os arquivos", "*.*")])
        if caminho:
            caminho = os.path.normpath(caminho)
            self.var_sped.set(caminho)
            self.prefs.lembrar("pasta_sped", os.path.dirname(caminho))
            self._atualizar_botoes()

    def _adicionar_pasta(self) -> None:
        pasta = filedialog.askdirectory(parent=self, title="Pasta com os XML", mustexist=True,
                                        initialdir=self.prefs.pasta("pasta_xml") or None)
        if pasta:
            pasta = os.path.normpath(pasta)
            self.prefs.lembrar("pasta_xml", pasta)
            self._incluir_fontes([pasta])

    def _adicionar_arquivos(self) -> None:
        arquivos = filedialog.askopenfilenames(
            parent=self, title="Arquivos ZIP ou XML", initialdir=self.prefs.pasta("pasta_arquivos") or None,
            filetypes=[("ZIP ou XML", "*.zip *.xml"), ("Todos os arquivos", "*.*")])
        if arquivos:
            arquivos = [os.path.normpath(a) for a in arquivos]
            self.prefs.lembrar("pasta_arquivos", os.path.dirname(arquivos[0]))
            self._incluir_fontes(arquivos)

    def _incluir_fontes(self, caminhos: list[str]) -> None:
        for caminho in caminhos:
            if caminho in self.fontes:
                continue
            self.fontes.append(caminho)
            tipo = "Pasta" if os.path.isdir(caminho) else "ZIP" if caminho.lower().endswith(".zip") else "XML"
            linha = self.lista_fontes.insert("", "end", values=(tipo, caminho))
            self._fonte_da_linha[linha] = caminho
        self._atualizar_botoes()

    def _remover_fontes(self) -> None:
        if self._trabalho is not None:
            return
        for linha in self.lista_fontes.selection():
            self.lista_fontes.delete(linha)
            self.fontes.remove(self._fonte_da_linha.pop(linha))
        self._atualizar_botoes()

    def _atualizar_botoes(self) -> None:
        ocupado = self._trabalho is not None
        livre = "disabled" if ocupado else "normal"
        for botao in (self.btn_sped, self.btn_pasta, self.btn_arquivos):
            botao.configure(state=livre)
        self.btn_remover.configure(state="normal" if self.lista_fontes.selection() and not ocupado else "disabled")
        pronto = bool(self.var_sped.get() and self.fontes) and not ocupado
        self.btn_comparar.configure(state="normal" if pronto else "disabled")

    # ----- comparação (fora da thread da interface) -----

    def _comparar(self) -> None:
        if self._trabalho is not None:
            return
        self._cancelar.clear()
        sped, fontes = self.var_sped.get(), list(self.fontes)

        def progresso(etapa: str, feitos: int, total: int) -> None:
            self._fila.put(("progresso", etapa, feitos, total))

        def trabalhar() -> None:
            try:
                resultado = comparar_local(sped, fontes, progresso=progresso, cancelar=self._cancelar)
            except LeituraCancelada:
                self._fila.put(("cancelado",))
            except SpedInvalido as e:
                self._fila.put(("erro", str(e)))
            except OSError as e:
                self._fila.put(("erro", f"Não foi possível ler o arquivo do SPED.\n{e.strerror or e}"))
            except Exception as e:  # nada pode travar a janela
                self._fila.put(("erro", f"A comparação falhou.\n{type(e).__name__}: {e}"))
            else:
                self._fila.put(("fim", resultado))

        self._trabalho = threading.Thread(target=trabalhar, name="comparacao", daemon=True)
        self.btn_comparar.grid_remove()
        self.area_progresso.grid(row=0, column=0, sticky="ew", padx=(0, self.px(16)))
        self.btn_cancelar.configure(state="normal", text="Cancelar")
        self.btn_cancelar.grid(row=0, column=1, sticky="e")
        self.rotulo_progresso.configure(text="Lendo o SPED…")
        self.barra.configure(mode="indeterminate")
        self.barra.start(12)
        self._atualizar_botoes()
        self._trabalho.start()
        self.after(60, self._acompanhar)

    def _pedir_cancelamento(self) -> None:
        self._cancelar.set()
        self.btn_cancelar.configure(state="disabled", text="Cancelando…")

    def _acompanhar(self) -> None:
        ultima = None
        try:
            while True:
                mensagem = self._fila.get_nowait()
                if mensagem[0] != "progresso":
                    self._encerrar_trabalho(mensagem)
                    return
                ultima = mensagem
        except queue.Empty:
            pass
        if ultima is not None and not self._cancelar.is_set():
            _, etapa, feitos, total = ultima
            if etapa == "leitura" and total:
                if str(self.barra.cget("mode")) != "determinate":
                    self.barra.stop()
                    self.barra.configure(mode="determinate")
                self.barra.configure(value=1000 * feitos / total)
                self.rotulo_progresso.configure(text=f"Lendo os XML…  {_milhar(feitos)} de {_milhar(total)}")
            elif etapa == "leitura":
                self.rotulo_progresso.configure(text="Procurando os XML…")
            elif etapa == "confronto":
                self.barra.configure(value=1000)
                self.rotulo_progresso.configure(text="Comparando…")
        self.after(60, self._acompanhar)

    def _encerrar_trabalho(self, mensagem: tuple) -> None:
        self._trabalho = None
        self.barra.stop()
        self.barra.configure(mode="determinate", value=0)
        self.area_progresso.grid_remove()
        self.btn_cancelar.grid_remove()
        self.btn_comparar.grid()
        self._atualizar_botoes()
        if self._fechar_ao_terminar:
            self.destroy()
        elif mensagem[0] == "fim":
            self._exibir_resultado(mensagem[1])
        elif mensagem[0] == "erro":
            messagebox.showerror(NOME, mensagem[1], parent=self)

    # ----- tela de resultado -----

    def _montar_resultado(self) -> ttk.Frame:
        m = self.px
        tela = ttk.Frame(self, padding=(m(28), m(22), m(28), m(18)))

        topo = ttk.Frame(tela)
        topo.pack(fill="x")
        self._cabecalho(topo).pack(side="left")
        self.btn_excel = ttk.Button(topo, text="Salvar em Excel", style="Primario.TButton", command=self._salvar_excel)
        self.btn_excel.pack(side="right")
        ttk.Button(topo, text="Nova comparação", command=lambda: self._mostrar(self._tela_inicio)).pack(
            side="right", padx=m(10))
        self.rotulo_empresa = ttk.Label(tela, text="", font=(FONTE, 11, "bold"))
        self.rotulo_empresa.pack(anchor="w", pady=(m(14), 0))
        self.rotulo_arquivo = ttk.Label(tela, text="", style="Sub.TLabel")
        self.rotulo_arquivo.pack(anchor="w", pady=(m(2), m(12)))

        quadro = ttk.Frame(tela)
        quadro.pack(fill="x")
        self.numeros: dict[str, ttk.Label] = {}
        for i, (campo, rotulo) in enumerate((("total_sped", "No SPED"), ("total_cofre", "XML no período"),
                                             ("conferidos", "Conferidos"), ("total_divergencias", "Divergências"),
                                             ("total_informativas", "Informativas"))):
            cartao = ttk.Frame(quadro, style="Cartao.TFrame", padding=(m(14), m(10)))
            cartao.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else m(10), 0))
            self.numeros[campo] = ttk.Label(cartao, text="0", style="Numero.TLabel")
            self.numeros[campo].pack(anchor="w")
            ttk.Label(cartao, text=rotulo, style="Rotulo.TLabel").pack(anchor="w")
            quadro.columnconfigure(i, weight=1, uniform="numeros")

        self.area_avisos = tk.Frame(tela, background=AVISO_FUNDO, padx=m(12), pady=m(8))
        self.rotulo_avisos = tk.Label(self.area_avisos, background=AVISO_FUNDO, foreground=AVISO_TEXTO, justify="left",
                                      anchor="w", font=(FONTE, 9))
        self.rotulo_avisos.pack(side="left", fill="x", expand=True)
        self.btn_erros = ttk.Button(self.area_avisos, text="Ver arquivos", command=self._ver_erros)
        self.rotulo_avisos.bind("<Configure>", lambda e: self.rotulo_avisos.configure(wraplength=max(200, e.width)))

        self.corpo = corpo = ttk.Frame(tela)
        corpo.pack(fill="both", expand=True, pady=(m(12), 0))
        corpo.columnconfigure(1, weight=1)
        corpo.rowconfigure(1, weight=1)

        ttk.Label(corpo, text="Filtrar", style="Suave.TLabel").grid(row=0, column=0, sticky="sw", pady=(0, m(6)))
        moldura = ttk.Frame(corpo, style="Cartao.TFrame", padding=1)
        moldura.grid(row=1, column=0, sticky="nsw", padx=(0, m(12)))
        self.lista_categorias = ttk.Treeview(moldura, columns=("nome", "total"), show="tree", style="Lista.Treeview",
                                             selectmode="browse")
        self.lista_categorias.column("#0", width=0, minwidth=0, stretch=False)
        self.lista_categorias.column("nome", width=m(176), stretch=False)
        self.lista_categorias.column("total", width=m(54), stretch=False, anchor="e")
        self.lista_categorias.pack(fill="both", expand=True)
        self.lista_categorias.bind("<<TreeviewSelect>>", self._escolher_categoria)

        barra_busca = ttk.Frame(corpo)
        barra_busca.grid(row=0, column=1, sticky="ew", pady=(0, m(6)))
        ttk.Label(barra_busca, text="Buscar", style="Suave.TLabel").pack(side="left", padx=(0, m(8)))
        self.var_busca = tk.StringVar()
        self.campo_busca = ttk.Entry(barra_busca, textvariable=self.var_busca, width=44)
        self.campo_busca.pack(side="left")
        ttk.Label(barra_busca, text="número, chave ou participante", style="Suave.TLabel").pack(
            side="left", padx=m(10))
        self.var_busca.trace_add("write", self._agendar_busca)
        self.campo_busca.bind("<Escape>", lambda e: self.var_busca.set(""))

        moldura = ttk.Frame(corpo, style="Cartao.TFrame", padding=1)
        moldura.grid(row=1, column=1, sticky="nsew")
        moldura.columnconfigure(0, weight=1)
        moldura.rowconfigure(0, weight=1)
        self.tabela = ttk.Treeview(moldura, columns=[c[0] for c in _COLUNAS], show="headings", selectmode="browse")
        for campo, titulo, largura, alinhamento in _COLUNAS:
            self.tabela.heading(campo, text=titulo, anchor=alinhamento,
                                command=lambda c=campo: self._ordenar_por(c))
            self.tabela.column(campo, width=m(largura), minwidth=m(40), anchor=alinhamento,
                               stretch=campo == "participante")
        vertical = ttk.Scrollbar(moldura, orient="vertical", command=self.tabela.yview)
        horizontal = ttk.Scrollbar(moldura, orient="horizontal", command=self.tabela.xview)

        def rolagem_horizontal(inicio: str, fim: str) -> None:
            horizontal.set(inicio, fim)
            if float(inicio) <= 0.0 and float(fim) >= 1.0:  # só aparece em janela estreita
                horizontal.grid_remove()
            else:
                horizontal.grid(row=1, column=0, sticky="ew")

        self.tabela.configure(yscrollcommand=vertical.set, xscrollcommand=rolagem_horizontal)
        self.tabela.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        self.tabela.bind("<<TreeviewSelect>>", self._mostrar_detalhe)
        self.tabela.bind("<Double-1>", self._copiar_chave)
        self.tabela.bind("<Control-c>", self._copiar_chave)

        painel = ttk.Frame(corpo, style="Cartao.TFrame", padding=(m(12), m(8)))
        painel.grid(row=2, column=1, sticky="ew", pady=(m(10), 0))
        painel.columnconfigure(0, weight=1)
        self.rotulo_detalhe = ttk.Label(painel, text="", style="Detalhe.TLabel", anchor="w", justify="left")
        self.rotulo_detalhe.grid(row=0, column=0, sticky="ew")
        self.rotulo_detalhe.bind("<Configure>",
                                 lambda e: self.rotulo_detalhe.configure(wraplength=max(200, e.width)))
        self.rotulo_chave = ttk.Label(painel, text="", style="Chave.TLabel", anchor="w")
        self.rotulo_chave.grid(row=1, column=0, sticky="w", pady=(m(2), 0))
        self.btn_copiar = ttk.Button(painel, text="Copiar chave", command=self._copiar_chave, state="disabled")
        self.btn_copiar.grid(row=0, column=1, rowspan=2, sticky="e", padx=(m(12), 0))
        self.rotulo_rodape = ttk.Label(tela, text="", style="Suave.TLabel")
        self.rotulo_rodape.pack(anchor="w", pady=(m(8), 0))
        return tela

    def _exibir_resultado(self, c: ComparacaoLocal) -> None:
        self.resultado = c
        r = c.resumo
        self.rotulo_empresa.configure(text=f"{c.nome or 'Contribuinte'}  ·  {formatar_documento(c.cnpj)}")
        self.rotulo_arquivo.configure(
            text=f"{NOMES_TIPO_SPED.get(c.tipo_sped, c.tipo_sped)}  ·  {c.periodo_ini:%d/%m/%Y} a "
                 f"{c.periodo_fim:%d/%m/%Y}  ·  {c.arquivo_nome}")
        for campo, rotulo in self.numeros.items():
            rotulo.configure(text=_milhar(r.get(campo, 0)), foreground=TEXTO)
        self.numeros["total_divergencias"].configure(foreground=ALERTA if r["total_divergencias"] else PETROLEO)

        avisos = list(r.get("avisos") or [])
        if avisos:
            self.rotulo_avisos.configure(text="\n".join(avisos))
            if c.leitura.erros:
                self.btn_erros.pack(side="right", padx=(self.px(10), 0))
            else:
                self.btn_erros.pack_forget()
            self.area_avisos.pack(fill="x", pady=(self.px(12), 0), before=self.corpo)
        else:
            self.area_avisos.pack_forget()

        self.lista_categorias.delete(*self.lista_categorias.get_children())
        self.lista_categorias.insert("", "end", iid="todas", values=("Todas", _milhar(len(c.itens))))
        presentes = [cat for cat in CATEGORIAS if r.get(cat)]
        for cat in presentes:
            self.lista_categorias.insert("", "end", iid=cat, values=(_NOMES[cat], _milhar(r[cat])))
        self.lista_categorias.configure(height=max(6, len(presentes) + 1))

        lt = c.leitura
        tempo = f"{c.segundos:.1f}".replace(".", ",") if c.segundos < 100 else f"{c.segundos:.0f}"
        partes = [f"{_milhar(lt.arquivos)} XML lidos em {tempo} s"]
        for total, nome in ((lt.duplicados, "repetidos"), (lt.eventos, "eventos"),
                            (lt.nao_reconhecidos + lt.outros, "de outros tipos")):
            if total:
                partes.append(f"{_milhar(total)} {nome}")
        self._texto_leitura = "  ·  ".join(partes)

        self._ordem = None
        self._categoria = ""
        if self.var_busca.get():
            self.var_busca.set("")
        self._mostrar(self._tela_resultado)
        self.lista_categorias.selection_set("todas")
        self._preencher_tabela()
        self.btn_excel.configure(state="normal")

    def _escolher_categoria(self, _evento=None) -> None:
        escolha = self.lista_categorias.selection()
        self._categoria = "" if not escolha or escolha[0] == "todas" else escolha[0]
        self._preencher_tabela()

    def _agendar_busca(self, *_args) -> None:
        if self._busca_agendada is not None:
            self.after_cancel(self._busca_agendada)
        self._busca_agendada = self.after(220, self._preencher_tabela)

    def _ordenar_por(self, campo: str) -> None:
        invertido = self._ordem is not None and self._ordem[0] == campo and not self._ordem[1]
        self._ordem = (campo, invertido)
        self._preencher_tabela()

    def _preencher_tabela(self) -> None:
        self._busca_agendada = None
        if self.resultado is None:
            return
        itens = self.resultado.itens
        if self._categoria:
            itens = [i for i in itens if i["categoria"] == self._categoria]
        termo = self.var_busca.get().strip().casefold()
        if termo:
            sem_mascara = "".join(c for c in termo if c.isalnum())
            itens = [i for i in itens
                     if termo in (i["participante"] or "").casefold()
                     or (sem_mascara and (sem_mascara in i["chave"].casefold()
                                          or sem_mascara in str(i["numero"] or "")
                                          or sem_mascara in "".join(c for c in i["participante"] if c.isalnum())))]
        if self._ordem is not None:
            campo, invertido = self._ordem
            if campo == "categoria":
                def valor(i): return _NOMES.get(i["categoria"], "")
            elif campo in ("numero", "valor_xml", "valor_sped"):
                def valor(i): return i[campo] or 0
            else:
                def valor(i): return str(i[campo] or "").casefold()
            vazios = [i for i in itens if i[campo] in (None, "")]
            itens = sorted((i for i in itens if i[campo] not in (None, "")), key=valor, reverse=invertido) + vazios
        self._itens = itens

        for campo, titulo, _, _ in _COLUNAS:
            seta = ""
            if self._ordem is not None and self._ordem[0] == campo:
                seta = "  ▼" if self._ordem[1] else "  ▲"
            self.tabela.heading(campo, text=titulo + seta)
        self.tabela.delete(*self.tabela.get_children())
        for n, i in enumerate(itens[:MAX_LINHAS]):
            self.tabela.insert("", "end", iid=str(n), values=(
                _NOMES.get(i["categoria"], i["categoria"]), NOMES_OPERACAO.get(i["operacao"], ""), i["modelo"],
                i["serie"], i["numero"] if i["numero"] is not None else "", _dia(i["data"]), i["participante"],
                _moeda(i["valor_xml"]), _moeda(i["valor_sped"])))
        self.tabela.yview_moveto(0)
        self._mostrar_detalhe()
        if len(itens) > MAX_LINHAS:
            contagem = f"Mostrando {_milhar(MAX_LINHAS)} de {_milhar(len(itens))} — o Excel traz todas"
        elif itens:
            contagem = f"{_milhar(len(itens))} linha(s)"
        else:
            contagem = "Nenhuma divergência" if not self.resultado.itens else "Nada encontrado"
        self.rotulo_rodape.configure(text=f"{contagem}  ·  {self._texto_leitura}")

    def _item_selecionado(self) -> dict[str, Any] | None:
        escolha = self.tabela.selection()
        return self._itens[int(escolha[0])] if escolha else None

    def _mostrar_detalhe(self, _evento=None) -> None:
        item = self._item_selecionado()
        if item is None:
            self.rotulo_detalhe.configure(text="Selecione uma linha para ver o detalhe." if self._itens else "",
                                          foreground=SUAVE)
            self.rotulo_chave.configure(text="")
        else:
            self.rotulo_detalhe.configure(text=item["detalhe"], foreground=TEXTO)
            self.rotulo_chave.configure(text=item["chave"], foreground=SUAVE)
        self.btn_copiar.configure(state="normal" if item and item["chave"] else "disabled")

    def _copiar_chave(self, _evento=None) -> None:
        item = self._item_selecionado()
        if item and item["chave"]:
            self.clipboard_clear()
            self.clipboard_append(item["chave"])
            self.rotulo_chave.configure(text=f"{item['chave']}  (copiada)", foreground=PETROLEO)

    def _ver_erros(self) -> None:
        if self.resultado is None:
            return
        erros = self.resultado.leitura.erros
        janela = tk.Toplevel(self)
        janela.title("Arquivos que não puderam ser lidos")
        janela.configure(background=FUNDO)
        janela.geometry(f"{self.px(760)}x{self.px(420)}")
        janela.transient(self)
        quadro = ttk.Frame(janela, padding=self.px(14))
        quadro.pack(fill="both", expand=True)
        texto = tk.Text(quadro, wrap="word", font=(FONTE, 9), background=BRANCO, foreground=TEXTO, relief="flat",
                        highlightthickness=1, highlightbackground=BORDA, padx=self.px(8), pady=self.px(8))
        rolagem = ttk.Scrollbar(quadro, orient="vertical", command=texto.yview)
        texto.configure(yscrollcommand=rolagem.set)
        rolagem.pack(side="right", fill="y")
        texto.pack(side="left", fill="both", expand=True)
        texto.insert("1.0", "\n".join(erros))
        if len(erros) >= 200:
            texto.insert("end", "\n… (lista limitada aos primeiros 200)")
        texto.configure(state="disabled")

    # ----- Excel -----

    def _salvar_excel(self) -> None:
        c = self.resultado
        if c is None:
            return
        destino = filedialog.asksaveasfilename(
            parent=self, title="Salvar em Excel", defaultextension=".xlsx",
            initialdir=self.prefs.pasta("pasta_excel") or self.prefs.pasta("pasta_sped") or None,
            initialfile=f"Compara SPED {c.cnpj} {c.periodo_ini:%Y-%m}.xlsx",
            filetypes=[("Planilha do Excel (*.xlsx)", "*.xlsx")])
        if not destino:
            return
        destino = os.path.normpath(destino)
        self.prefs.lembrar("pasta_excel", os.path.dirname(destino))
        self.btn_excel.configure(state="disabled", text="Salvando…")

        def gravar() -> None:
            try:
                Path(destino).write_bytes(c.excel())
            except OSError as e:
                self._fila.put(("excel", destino, f"Não foi possível salvar a planilha.\n{e.strerror or e}"))
            except Exception as e:
                self._fila.put(("excel", destino, f"Não foi possível gerar a planilha.\n{type(e).__name__}: {e}"))
            else:
                self._fila.put(("excel", destino, ""))

        threading.Thread(target=gravar, name="excel", daemon=True).start()
        self.after(80, self._aguardar_excel)

    def _aguardar_excel(self) -> None:
        try:
            _, destino, erro = self._fila.get_nowait()
        except queue.Empty:
            self.after(80, self._aguardar_excel)
            return
        self.btn_excel.configure(state="normal", text="Salvar em Excel")
        if erro:
            messagebox.showerror(NOME, erro, parent=self)
        elif messagebox.askyesno(NOME, "Planilha salva. Abrir agora?", parent=self):
            try:
                os.startfile(destino)  # type: ignore[attr-defined]
            except (OSError, AttributeError):
                pass

    # ----- encerramento -----

    def _fechar(self) -> None:
        if self._trabalho is not None:
            # espera a leitura parar para não deixar processos trabalhando sem janela
            self._fechar_ao_terminar = True
            self._pedir_cancelamento()
            return
        self.destroy()

    def _erro_inesperado(self, tipo, valor, _rastro) -> None:
        messagebox.showerror(NOME, f"Erro inesperado.\n{tipo.__name__}: {valor}", parent=self)


def abrir() -> int:
    _nitidez()
    Janela().mainloop()
    return 0
