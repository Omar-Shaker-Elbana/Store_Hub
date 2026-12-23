(function () {
  'use strict';

  var reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var finePointer = window.matchMedia('(pointer: fine)').matches;
  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };

  // Toasts fade out on their own
  $$('#toast-stack .toast').forEach(function (toast, i) {
    setTimeout(function () {
      toast.classList.add('out');
      setTimeout(function () { toast.remove(); }, 400);
    }, 4200 + i * 150);
  });

  // Nav shrinks on scroll and shows reading progress
  var nav = $('#nav');
  function onScroll() {
    var max = document.documentElement.scrollHeight - window.innerHeight;
    nav.classList.toggle('scrolled', window.scrollY > 10);
    nav.style.setProperty('--p', max > 0 ? window.scrollY / max : 0);
  }
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();

  // Calls cb(isVisible) as an element enters and leaves the screen
  function watch(el, cb, threshold) {
    if (!('IntersectionObserver' in window)) { cb(true); return; }
    new IntersectionObserver(function (entries) {
      cb(entries[entries.length - 1].isIntersecting);
    }, { threshold: threshold || 0.15 }).observe(el);
  }

  $$('.reveal').forEach(function (el) {
    watch(el, function (visible) { if (visible) el.classList.add('in'); }, 0.1);
  });

  // Hero loop: pick an item, send it to the cart, notify the merchant
  var scene = $('#scene');
  var items = $$('.item');
  var bars = $$('.bars i');
  var note = $('#orderNote');
  var chip = $('.cart-chip');
  var next = 0, count = 0, sceneVisible = true;

  function center(el) {
    var a = el.getBoundingClientRect(), b = scene.getBoundingClientRect();
    return { x: a.left - b.left + a.width / 2, y: a.top - b.top + a.height / 2 };
  }

  function fly(from, to, done) {
    if (!document.body.animate) { done(); return; }
    var dot = document.createElement('span');
    var a = center(from), b = center(to);
    dot.className = 'flyer';
    scene.appendChild(dot);
    var anim = dot.animate([
      { left: a.x + 'px', top: a.y + 'px', transform: 'scale(1.4)' },
      { left: (a.x + b.x) / 2 + 'px', top: Math.min(a.y, b.y) - 50 + 'px', transform: 'scale(1)', offset: 0.5 },
      { left: b.x + 'px', top: b.y + 'px', transform: 'scale(.6)' }
    ], { duration: 750, easing: 'cubic-bezier(.45,0,.35,1)', fill: 'forwards' });
    anim.onfinish = function () { dot.remove(); done(); };
  }

  function cycle() {
    if (!sceneVisible || document.hidden) return;
    var item = items[next++ % items.length];
    note.classList.remove('show');
    item.classList.add('picked');
    fly(item, chip, function () {
      count = count % 9 + 1;
      $('#cartCount').textContent = count;
      chip.classList.remove('bump');
      void chip.offsetWidth; // restart the animation
      chip.classList.add('bump');
      fly(chip, note, function () {
        $('#orderText').textContent = item.dataset.name + ', ' + item.dataset.price;
        note.classList.add('show');
        item.classList.remove('picked');
        bars.forEach(function (bar) {
          bar.style.height = 30 + Math.round(Math.random() * 65) + '%';
        });
      });
    });
  }

  if (!reduced) {
    watch(scene, function (v) { sceneVisible = v; });
    setTimeout(cycle, 1400);
    setInterval(cycle, 3600);
  }

  // Parallax and magnetic buttons for mouse users
  if (finePointer && !reduced) {
    var layers = $$('.layer');
    layers.forEach(function (l) { l.style.setProperty('--d', l.dataset.depth + 'px'); });
    $('.hero').addEventListener('pointermove', function (e) {
      var r = this.getBoundingClientRect();
      scene.style.setProperty('--px', (e.clientX - r.left) / r.width - 0.5);
      scene.style.setProperty('--py', (e.clientY - r.top) / r.height - 0.5);
    });
    $$('.magnetic').forEach(function (btn) {
      btn.addEventListener('pointermove', function (e) {
        var r = btn.getBoundingClientRect();
        btn.style.setProperty('--mx', (e.clientX - r.left - r.width / 2) * 0.08 + 'px');
        btn.style.setProperty('--my', (e.clientY - r.top - r.height / 2) * 0.18 + 'px');
      });
      btn.addEventListener('pointerleave', function () {
        btn.style.removeProperty('--mx');
        btn.style.removeProperty('--my');
      });
    });
    $$('.tile').forEach(function (tile) {
      tile.addEventListener('pointermove', function (e) {
        var r = tile.getBoundingClientRect();
        tile.style.setProperty('--x', e.clientX - r.left + 'px');
        tile.style.setProperty('--y', e.clientY - r.top + 'px');
      });
    });
  }

  // Arrow keys move between tabs
  function tabKeys(tabs, select) {
    tabs.forEach(function (tab, i) {
      tab.addEventListener('keydown', function (e) {
        var step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
        if (!step) return;
        e.preventDefault();
        var j = (i + step + tabs.length) % tabs.length;
        select(j);
        tabs[j].focus();
      });
    });
  }

  // Order journey: plays by itself until the visitor picks a step
  var stages = $$('.stages button');
  var track = $('#track');
  var stage = 0, timer = null, trackVisible = false, takenOver = false;

  function setStage(i) {
    stage = i;
    track.style.setProperty('--t', i / (stages.length - 1));
    stages.forEach(function (b, j) {
      b.setAttribute('aria-selected', j === i);
      b.tabIndex = j === i ? 0 : -1;
      b.classList.toggle('done', j < i);
    });
    ['shopper', 'merchant'].forEach(function (who) {
      var p = $('#' + who + 'Text');
      p.textContent = stages[i].dataset[who];
      p.classList.remove('swap');
      void p.offsetWidth;
      p.classList.add('swap');
    });
  }

  function stop() { clearInterval(timer); timer = null; }
  function play() {
    if (timer || takenOver || reduced || !trackVisible) return;
    timer = setInterval(function () { setStage((stage + 1) % stages.length); }, 2600);
  }
  function choose(i) {
    takenOver = true;
    stop();
    $('.views').setAttribute('aria-live', 'polite');
    setStage(i);
  }
  stages.forEach(function (b, i) { b.addEventListener('click', function () { choose(i); }); });
  tabKeys(stages, choose);
  setStage(0);
  watch(track, function (v) { trackVisible = v; if (v) play(); else stop(); }, 0.4);
  track.addEventListener('pointerenter', stop);
  track.addEventListener('pointerleave', play);

  // Merchant / shopper switch
  var how = $('#how');
  var tabs = $$('.switch button');
  function setRole(i) {
    how.classList.toggle('shopping', i === 1);
    tabs.forEach(function (t, j) {
      t.setAttribute('aria-selected', j === i);
      t.tabIndex = j === i ? 0 : -1;
      $('#' + t.getAttribute('aria-controls')).classList.toggle('active', j === i);
    });
  }
  tabs.forEach(function (t, i) { t.addEventListener('click', function () { setRole(i); }); });
  tabKeys(tabs, setRole);
  $$('.nav-anchor[data-role]').forEach(function (a) {
    a.addEventListener('click', function () { setRole(a.dataset.role === 'shopper' ? 1 : 0); });
  });
  if (location.hash === '#customers') setRole(1);

  // Search box types example queries
  var typed = $('#typed');
  var words = ['wireless headphones', 'blue hoodie', 'ceramic mug'];
  if (reduced) {
    typed.textContent = words[0];
  } else {
    var w = 0, n = 0, dir = 1;
    (function type() {
      n += dir;
      typed.textContent = words[w].slice(0, n);
      var wait = dir > 0 ? 90 : 40;
      if (n === words[w].length) { dir = -1; wait = 1600; }
      else if (n === 0) { dir = 1; w = (w + 1) % words.length; wait = 400; }
      setTimeout(type, wait);
    })();
  }
})();
