/* Casca da identidade do CT: menu lateral recolhível (desktop) e gaveta (celular). */
(function () {
  var sidebar = document.getElementById('sidebar');
  var mainWrap = document.getElementById('main-wrapper');
  var hamburger = document.getElementById('btn-hamburger');
  var veu = document.querySelector('.sb-veu');
  var chave = document.body.getAttribute('data-sb-chave') || 'sb-col';
  var dicas = [];
  var celular = function () { return window.matchMedia('(max-width: 820px)').matches; };

  function limparDicas() { dicas.forEach(function (t) { try { t.dispose(); } catch (e) {} }); dicas = []; }
  function criarDicas() {
    if (!sidebar || !window.bootstrap) return;
    sidebar.querySelectorAll('.sb-link[data-sb-label]').forEach(function (el) {
      dicas.push(new bootstrap.Tooltip(el, { title: el.dataset.sbLabel, placement: 'right', trigger: 'hover', boundary: 'window' }));
    });
  }
  function recolher(sim, salvar) {
    limparDicas();
    if (!sidebar) return;
    sidebar.classList.toggle('sb-col', sim);
    if (mainWrap) mainWrap.classList.toggle('mw-exp', sim);
    if (sim && !celular()) criarDicas();
    if (hamburger) hamburger.setAttribute('aria-expanded', String(!sim));
    if (salvar) { try { localStorage.setItem(chave, sim ? '1' : '0'); } catch (e) {} }
  }
  function gaveta(aberta) {
    document.body.classList.toggle('menu-aberto', aberta);
    if (hamburger) hamburger.setAttribute('aria-expanded', String(aberta));
  }

  if (sidebar) { try { if (localStorage.getItem(chave) === '1') recolher(true, false); } catch (e) {} }
  if (hamburger) hamburger.addEventListener('click', function () {
    if (!sidebar) return;
    if (celular()) gaveta(!document.body.classList.contains('menu-aberto'));
    else recolher(!sidebar.classList.contains('sb-col'), true);
  });
  if (veu) veu.addEventListener('click', function () { gaveta(false); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') gaveta(false); });

  /* HTMX: envia o token CSRF */
  document.addEventListener('htmx:configRequest', function (evt) {
    var m = document.cookie.split('; ').find(function (r) { return r.indexOf('csrftoken=') === 0; });
    if (m) evt.detail.headers['X-CSRFToken'] = m.split('=')[1];
  });
})();
