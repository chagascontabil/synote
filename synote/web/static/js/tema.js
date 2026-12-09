// Aplica o tema salvo antes de a página aparecer (evita "piscar").
(function () {
  var salvo = null;
  try { salvo = localStorage.getItem("synote-tema"); } catch (e) {}
  var escuro = salvo ? salvo === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.setAttribute("data-theme", escuro ? "dark" : "light");
})();
