// Synote — comportamentos da interface. Criado por Hesley.
(function () {
  "use strict";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

  // ----- tema claro/escuro -----
  $$("[data-tema]").forEach(function (b) {
    b.addEventListener("click", function () {
      var novo = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", novo);
      try { localStorage.setItem("synote-tema", novo); } catch (e) {}
    });
  });

  // ----- menu lateral: recolher (computador) e gaveta (celular) -----
  var raiz = document.documentElement;
  $$("[data-recolher]").forEach(function (b) {
    b.addEventListener("click", function () {
      var recolhida = raiz.getAttribute("data-lateral") === "recolhida";
      if (recolhida) raiz.removeAttribute("data-lateral"); else raiz.setAttribute("data-lateral", "recolhida");
      try { localStorage.setItem("synote-lateral", recolhida ? "aberta" : "recolhida"); } catch (e) {}
    });
  });
  $$("[data-gaveta]").forEach(function (b) {
    b.addEventListener("click", function (ev) { ev.stopPropagation(); raiz.setAttribute("data-gaveta", "aberta"); });
  });
  document.addEventListener("click", function (ev) {
    if (raiz.getAttribute("data-gaveta") === "aberta" && !ev.target.closest("#lateral")) raiz.removeAttribute("data-gaveta");
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      raiz.removeAttribute("data-gaveta");
      $$(".menu.aberto").forEach(function (m) { m.classList.remove("aberto"); });
    }
  });

  // ----- avisos -----
  $$("[data-fechar]").forEach(function (b) {
    b.addEventListener("click", function () { b.closest(".aviso").remove(); });
  });
  var passageiro = $(".aviso[data-some]");
  if (passageiro) setTimeout(function () { passageiro.remove(); }, 6000);

  // ----- filtros aplicam na hora -----
  $$("form[data-auto] select, form[data-auto] input[type=date], form[data-auto] input[type=month]").forEach(function (el) {
    el.addEventListener("change", function () { el.form.submit(); });
  });

  // ----- linha clicável -----
  $$("tr[data-href]").forEach(function (tr) {
    tr.addEventListener("click", function (ev) {
      if (ev.target.closest("a, button, input, label, .menu")) return;
      window.location.href = tr.getAttribute("data-href");
    });
  });

  // ----- menus -----
  document.addEventListener("click", function (ev) {
    var gatilho = ev.target.closest("[data-menu]");
    $$(".menu.aberto").forEach(function (m) { if (!gatilho || m !== gatilho.parentNode) m.classList.remove("aberto"); });
    if (gatilho) { gatilho.parentNode.classList.toggle("aberto"); ev.preventDefault(); }
  });

  // ----- copiar -----
  $$("[data-copiar]").forEach(function (b) {
    b.addEventListener("click", function () {
      var alvo = $(b.getAttribute("data-copiar"));
      if (!alvo || !navigator.clipboard) return;
      navigator.clipboard.writeText(alvo.textContent.trim()).then(function () {
        var antes = b.textContent; b.textContent = "Copiado";
        setTimeout(function () { b.textContent = antes; }, 1500);
      });
    });
  });

  // ----- diálogo de confirmação -----
  var dlg = $("#dlg-confirmar");
  var pendente = null;
  function confirmar(form, botao) {
    if (!dlg || !dlg.showModal) return window.confirm(botao.getAttribute("data-confirmar"));
    $("#dlg-titulo").textContent = botao.getAttribute("data-confirmar");
    $("#dlg-texto").textContent = botao.getAttribute("data-detalhe") || "";
    $("#dlg-texto").classList.toggle("oculto", !botao.getAttribute("data-detalhe"));
    var ok = $("#dlg-ok");
    ok.textContent = botao.getAttribute("data-ok") || "Confirmar";
    ok.className = "btn " + (botao.hasAttribute("data-perigo") ? "perigo" : "primario");
    pendente = { form: form, botao: botao };
    dlg.showModal();
    return false;
  }
  document.addEventListener("click", function (ev) {
    var botao = ev.target.closest("[data-confirmar]");
    if (!botao || botao.dataset.confirmado) return;
    var form = botao.form || botao.closest("form");
    if (!form) return;
    ev.preventDefault();
    if (confirmar(form, botao) === true) enviar(form, botao);
  });
  function enviar(form, botao) {
    botao.dataset.confirmado = "1";
    if (form.requestSubmit) form.requestSubmit(botao); else form.submit();
    delete botao.dataset.confirmado;
  }
  if (dlg) {
    $("#dlg-ok").addEventListener("click", function () {
      dlg.close();
      if (pendente) enviar(pendente.form, pendente.botao);
      pendente = null;
    });
    $("#dlg-cancelar").addEventListener("click", function () { dlg.close(); pendente = null; });
  }

  // ----- seleção em lote -----
  var lista = $("#form-lote");
  if (lista) {
    var caixas = $$("input[name=ids]", lista);
    var todas = $("#marcar-todas");
    var barra = $("#lote");
    var qtd = $("#lote-qtd");
    var campoTodos = $("input[name=todos]", lista);
    var total = parseInt(lista.getAttribute("data-total") || "0", 10);
    var linkTodos = $("#lote-todos");
    var atualizar = function () {
      var n = caixas.filter(function (c) { return c.checked; }).length;
      caixas.forEach(function (c) { c.closest("tr").classList.toggle("marcada", c.checked); });
      var tudo = campoTodos.value === "1";
      barra.classList.toggle("oculto", n === 0);
      qtd.textContent = tudo ? total.toLocaleString("pt-BR") + " selecionadas"
        : n + (n === 1 ? " selecionada" : " selecionadas");
      if (todas) { todas.checked = n > 0 && n === caixas.length; todas.indeterminate = n > 0 && n < caixas.length; }
      if (linkTodos) linkTodos.classList.toggle("oculto", tudo || n < caixas.length || total <= caixas.length);
    };
    caixas.forEach(function (c) { c.addEventListener("change", function () { campoTodos.value = "0"; atualizar(); }); });
    if (todas) todas.addEventListener("change", function () {
      caixas.forEach(function (c) { c.checked = todas.checked; });
      campoTodos.value = "0"; atualizar();
    });
    if (linkTodos) linkTodos.addEventListener("click", function () { campoTodos.value = "1"; atualizar(); });
    var limpar = $("#lote-limpar");
    if (limpar) limpar.addEventListener("click", function () {
      caixas.forEach(function (c) { c.checked = false; }); campoTodos.value = "0"; atualizar();
    });
    atualizar();
  }

  // ----- justificativa de "operação não realizada" -----
  var dj = $("#dlg-justificativa");
  var formJust = null;
  $$("[data-justificar]").forEach(function (b) {
    b.addEventListener("click", function (ev) {
      ev.preventDefault();
      formJust = b.closest("form");
      $$(".menu.aberto").forEach(function (m) { m.classList.remove("aberto"); });
      if (dj && dj.showModal) dj.showModal();
    });
  });
  if (dj) {
    $("#dj-cancelar").addEventListener("click", function () { dj.close(); });
    $("#dj-ok").addEventListener("click", function () {
      var texto = $("#dj-texto").value.trim();
      if (texto.length < 15 || !formJust) { $("#dj-texto").focus(); return; }
      $("input[name=justificativa]", formJust).value = texto;
      dj.close();
      $("[data-nao-realizada]", formJust).click();
    });
  }

  // ----- área de soltar arquivos -----
  $$(".soltar").forEach(function (area) {
    var entrada = $("input[type=file]", area);
    var rotulo = $(".escolhidos", area);
    var mostrar = function () {
      var n = entrada.files.length;
      if (rotulo) rotulo.textContent = n === 0 ? "" : (n === 1 ? entrada.files[0].name : n + " arquivos escolhidos");
    };
    entrada.addEventListener("change", mostrar);
    ["dragenter", "dragover"].forEach(function (t) {
      area.addEventListener(t, function (ev) { ev.preventDefault(); area.classList.add("sobre"); });
    });
    ["dragleave", "drop"].forEach(function (t) {
      area.addEventListener(t, function (ev) { ev.preventDefault(); area.classList.remove("sobre"); });
    });
    area.addEventListener("drop", function (ev) {
      if (ev.dataTransfer && ev.dataTransfer.files.length) { entrada.files = ev.dataTransfer.files; mostrar(); }
    });
  });

  // ----- evita envio duplo -----
  $$("form").forEach(function (f) {
    f.addEventListener("submit", function (ev) {
      if (ev.submitter && ev.submitter.hasAttribute("data-baixa")) return;
      $$("button[type=submit], button:not([type])", f).forEach(function (b) {
        if (b.hasAttribute("data-baixa")) return;
        setTimeout(function () { b.disabled = true; }, 0);
        setTimeout(function () { b.disabled = false; }, 8000);
      });
    });
  });

  // ----- mostra/esconde blocos conforme um seletor -----
  $$("[data-mostra]").forEach(function (sel) {
    var aplicar = function () {
      $$("[data-quando]").forEach(function (b) {
        b.classList.toggle("oculto", b.getAttribute("data-quando").split(" ").indexOf(sel.value) < 0);
      });
    };
    sel.addEventListener("change", aplicar); aplicar();
  });
})();
