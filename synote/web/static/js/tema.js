// Aplica o tema salvo antes de a página aparecer (evita "piscar").
(function () {
  var raiz = document.documentElement, salvo = null, lateral = null;
  try { salvo = localStorage.getItem("synote-tema"); lateral = localStorage.getItem("synote-lateral"); } catch (e) {}
  var escuro = salvo ? salvo === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
  raiz.setAttribute("data-theme", escuro ? "dark" : "light");
  if (lateral === "recolhida") raiz.setAttribute("data-lateral", "recolhida");
})();
