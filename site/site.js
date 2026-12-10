// Ajusta a miniatura da demonstração ao espaço disponível.
(function () {
  var caixa = document.querySelector('.heroi-tela');
  var tela = caixa && caixa.querySelector('iframe');
  if (!tela) return;
  function ajustar() { tela.style.transform = 'scale(' + (caixa.clientWidth / 1360) + ')'; }
  ajustar();
  window.addEventListener('resize', ajustar);
})();
