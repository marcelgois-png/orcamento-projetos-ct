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

/* Painel de filtros recolhível.
   Marcação: <div class="filtros-ct" data-filtros> <div class="filtros-corpo">campos</div> </div>
   - a barra (botão "Filtros", etiquetas do que está filtrado, "Limpar filtros") é criada aqui;
   - [data-filtros-fixo] fica sempre à vista, na barra (ex.: a busca por texto);
   - [data-filtros-limpar] é o "Limpar" da própria página: a barra o aciona e ele fica escondido;
   - data-rotulo num campo dá o nome da etiqueta quando o campo não tem <label>;
   - aberto/recolhido fica guardado por página. */
(function () {
  var CAMPOS = 'select, input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]):not([type=radio])';
  var ROTULOS = 'label, .form-label, .filtro-label, .filter-label';
  function txt(s) { return (s || '').replace(/\s+/g, ' ').trim(); }
  function el(tag, cls, html) { var e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; }
  function esc(s) { var d = document.createElement('div'); d.textContent = s; return d.innerHTML; }

  document.querySelectorAll('[data-filtros]').forEach(function (box, n) {
    var corpo = box.querySelector('.filtros-corpo');
    if (!corpo) return;
    var chave = 'filtros:' + location.pathname + (n ? ':' + n : '');
    if (!corpo.id) corpo.id = 'filtros-corpo-' + n;

    var barra = el('div', 'filtros-barra');
    var botao = el('button', 'filtros-btn',
      '<i class="bi bi-funnel"></i><span>Filtros</span><span class="n" hidden></span><i class="bi bi-chevron-down chev"></i>');
    botao.type = 'button';
    botao.setAttribute('aria-controls', corpo.id);
    var chips = el('div', 'filtros-chips');
    chips.setAttribute('aria-live', 'polite');
    var limpar = el('button', 'filtros-limpar', '<i class="bi bi-x-lg"></i>Limpar filtros');
    limpar.type = 'button';
    barra.appendChild(botao);
    box.querySelectorAll('[data-filtros-fixo]').forEach(function (f) { f.classList.add('filtros-fixo'); barra.appendChild(f); });
    barra.appendChild(chips);
    barra.appendChild(limpar);
    box.insertBefore(barra, box.firstChild);

    function campos() {
      return Array.prototype.filter.call(corpo.querySelectorAll(CAMPOS), function (c) {
        return !c.closest('.ts-wrapper') && (c.name || c.id);
      });
    }
    function rotulo(c) {
      if (c.dataset.rotulo) return c.dataset.rotulo;
      if (c.id) { var l = corpo.querySelector('label[for="' + c.id + '"]'); if (l) return txt(l.textContent); }
      var p = c.parentElement;
      for (var i = 0; p && p !== corpo && i < 4; i++, p = p.parentElement) {
        var r = p.querySelector(ROTULOS);
        if (r && p.querySelectorAll(CAMPOS).length - p.querySelectorAll('.ts-wrapper input').length <= 1) return txt(r.textContent);
      }
      return txt(c.getAttribute('placeholder')) || 'Filtro';
    }
    function valores(c) {
      if (c.tagName === 'SELECT') {
        return Array.prototype.filter.call(c.options, function (o) { return o.selected && o.value !== ''; })
          .map(function (o) { return txt(o.textContent); });
      }
      return txt(c.value) ? [txt(c.value)] : [];
    }
    function zerar(c) {
      if (c.tomselect) { c.tomselect.clear(true); }
      else if (c.tagName === 'SELECT') { Array.prototype.forEach.call(c.options, function (o) { o.selected = o.value === '' && !c.multiple; }); }
      else c.value = '';
    }
    function aplicar(c) {
      var f = c.form;
      if (f && (f.method || '').toLowerCase() === 'get') { if (f.requestSubmit) f.requestSubmit(); else f.submit(); return; }
      c.dispatchEvent(new Event('input', { bubbles: true }));
      c.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function desenhar() {
      var ativos = campos().map(function (c) { return { c: c, v: valores(c) }; }).filter(function (a) { return a.v.length; });
      chips.innerHTML = '';
      ativos.forEach(function (a) {
        var v = a.v.length > 2 ? a.v.slice(0, 2).join(', ') + ' +' + (a.v.length - 2) : a.v.join(', ');
        var ch = el('span', 'filtro-chip', '<span class="r">' + esc(rotulo(a.c)) + '</span><span class="v">' + esc(v) + '</span>');
        ch.title = rotulo(a.c) + ': ' + a.v.join(', ');
        var x = el('button', '', '<i class="bi bi-x"></i>');
        x.type = 'button';
        x.setAttribute('aria-label', 'Tirar o filtro ' + rotulo(a.c));
        x.addEventListener('click', function () { zerar(a.c); aplicar(a.c); desenhar(); });
        ch.appendChild(x);
        chips.appendChild(ch);
      });
      var fixoAtivo = Array.prototype.some.call(barra.querySelectorAll('.filtros-fixo input'), function (i) { return txt(i.value); });
      if (!ativos.length && !barra.querySelector('.filtros-fixo')) chips.appendChild(el('span', 'filtros-vazio', 'Nenhum filtro ativo'));
      var cont = botao.querySelector('.n');
      cont.textContent = ativos.length; cont.hidden = !ativos.length;
      limpar.hidden = !(ativos.length || fixoAtivo);
    }

    function abrir(sim, salvar) {
      corpo.hidden = !sim;
      box.classList.toggle('aberto', sim);
      botao.setAttribute('aria-expanded', String(sim));
      botao.title = sim ? 'Recolher os filtros' : 'Mostrar os filtros';
      if (salvar) { try { localStorage.setItem(chave, sim ? '1' : '0'); } catch (e) {} }
      window.dispatchEvent(new Event('resize'));  /* quem calcula altura de cabeçalho fixo recalcula */
    }
    botao.addEventListener('click', function () { abrir(corpo.hidden, true); });
    limpar.addEventListener('click', function () {
      var proprio = corpo.querySelector('[data-filtros-limpar]');
      barra.querySelectorAll('.filtros-fixo input').forEach(function (i) { i.value = ''; });
      if (proprio) { proprio.click(); }
      else { var cs = campos(); cs.forEach(zerar); if (cs[0]) aplicar(cs[0]); }
      barra.querySelectorAll('.filtros-fixo input').forEach(function (i) { i.dispatchEvent(new Event('input', { bubbles: true })); });
      desenhar();
    });

    /* listas filtradas na própria página: as etiquetas acompanham cada mudança */
    var noServidor = !!box.querySelector('form[method=get], form:not([method])') || (box.tagName === 'FORM');
    if (!noServidor) {
      box.addEventListener('input', desenhar);
      box.addEventListener('change', desenhar);
    }
    var guardado = null;
    try { guardado = localStorage.getItem(chave); } catch (e) {}
    abrir(guardado === '1', false);
    desenhar();
  });
})();
