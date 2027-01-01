/* ==========================================================================
   Wanchurk Studio — Operations Overview Command Deck Controller (CSP-Safe)
   rAF 3D Spring Fan Deck | 1:1 Pointer Drag + Flick | Persistent SVG Donut
   ========================================================================== */
(function () {
  'use strict';

  var SPRING_DAMPING_RATIO = 0.86;
  var SPRING_RESPONSE = 0.36;
  var SPRING_OMEGA = (2 * Math.PI) / SPRING_RESPONSE;
  var SPRING_STIFFNESS = SPRING_OMEGA * SPRING_OMEGA;
  var SPRING_DAMPING = 2 * SPRING_DAMPING_RATIO * SPRING_OMEGA;
  var CHART_VARS = ['--chart-1', '--chart-2', '--chart-3', '--chart-4', '--chart-5', '--chart-6'];
  var DONUT_R = 52;
  var DONUT_CIRC = 2 * Math.PI * DONUT_R;
  var SVG_NS = 'http://www.w3.org/2000/svg';
  var STATUS_ZH = { healthy: '正常', expiring: '待续期', error: '异常', ready: '未连接' };

  function prefersReducedMotion() {
    return Boolean(
      typeof window !== 'undefined' &&
      window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    );
  }
  function mod(n, m) { return m ? ((n % m) + m) % m : 0; }
  function wrapDiff(d, n) {
    if (!n) return 0;
    var r = mod(d, n);
    return r > n / 2 ? r - n : r;
  }

  function initOverviewDeck() {
    var host = document.querySelector('[data-overview-deck]');
    if (!host || host.dataset.deckBound === '1') return;
    host.dataset.deckBound = '1';

    var isZh = host.dataset.uiLang === 'zh';
    var track = host.querySelector('#fan-cards-track');
    var viewport = host.querySelector('#fan-viewport');
    var dotsBar = host.querySelector('#fan-dots-bar');
    var dotsPillBg = host.querySelector('#fan-dots-pill-bg');
    var prevBtn = host.querySelector('#deck-prev-btn');
    var nextBtn = host.querySelector('#deck-next-btn');

    var cards = track ? Array.prototype.slice.call(track.querySelectorAll('.fan-card')) : [];
    var chips = dotsBar ? Array.prototype.slice.call(dotsBar.querySelectorAll('.fan-chip-pill')) : [];
    var count = cards.length;
    if (!count) return;

    var items = cards.map(function (card, idx) {
      var shareNum = Number(card.dataset.share);
      var share = Number.isFinite(shareNum) ? shareNum : 0;
      return {
        idx: idx,
        card: card,
        platform: card.dataset.platform || 'default',
        name: card.dataset.name || card.dataset.platform || '',
        accounts: card.dataset.accounts || '0',
        followersFmt: card.dataset.followersFmt || '—',
        posts: card.dataset.posts || '0',
        viewsFmt: card.dataset.viewsFmt || '',
        likesFmt: card.dataset.likesFmt || '',
        commentsFmt: card.dataset.commentsFmt || '',
        share: share,
        shareFmt: card.dataset.shareFmt || (share.toFixed(1) + '%'),
        status: card.dataset.status || 'healthy',
        nextSlot: card.dataset.nextSlot || '—',
        colorVar: CHART_VARS[idx % CHART_VARS.length]
      };
    });

    var state = {
      activeIdx: 0, pos: 0, vel: 0, target: 0, rafId: null, lastTime: 0,
      pointerId: null, pending: false, dragging: false, startX: 0, startPos: 0,
      history: [], suppressClickUntil: 0
    };

    function applyTransforms(pos) {
      if (count === 1) {
        cards[0].style.transform = 'translate3d(0px, 0px, 0px) rotateY(0deg) scale(1)';
        cards[0].style.opacity = '1';
        cards[0].style.zIndex = '20';
        cards[0].style.pointerEvents = 'auto';
        cards[0].classList.add('is-focused');
        return;
      }
      var narrow = window.innerWidth <= 560;
      var spreadBase = narrow ? 156 : 192;
      var spreadOuterCompress = narrow ? 36 : 48;

      for (var i = 0; i < count; i++) {
        var card = cards[i];
        var d = wrapDiff(i - pos, count);
        var absD = Math.abs(d);
        var sign = d < 0 ? -1 : 1;

        var x = d * spreadBase - sign * Math.max(0, absD - 1) * spreadOuterCompress;
        var y = Math.min(absD, 2.5) * 5;
        var z = -absD * 54;
        var rotY = Math.max(-22, Math.min(22, -d * 10.5));
        var scale = Math.max(0.70, 1 - absD * 0.105);

        var opacity = narrow
          ? (absD <= 0.65 ? 1 - absD * 0.25 : Math.max(0, 1 - (absD - 0.65) * 2.2))
          : (absD <= 1 ? 1 - absD * 0.08 : absD <= 2 ? 0.92 - (absD - 1) * 0.28 : absD <= 2.75 ? 0.64 * (1 - (absD - 2) / 0.75) : 0);

        card.style.transform =
          'translate3d(' + x.toFixed(2) + 'px, ' + y.toFixed(2) + 'px, ' + z.toFixed(2) + 'px) ' +
          'rotateY(' + rotY.toFixed(2) + 'deg) scale(' + scale.toFixed(4) + ')';
        card.style.opacity = opacity.toFixed(3);
        card.style.zIndex = String(Math.round(20 - absD * 6));
        card.style.pointerEvents = opacity < 0.15 ? 'none' : 'auto';
        card.classList.toggle('is-focused', absD < 0.35);
      }
    }

    function startSpring() {
      if (count <= 1 || prefersReducedMotion()) {
        state.pos = mod(state.target, count);
        state.target = state.pos;
        state.vel = 0;
        applyTransforms(state.pos);
        return;
      }
      if (state.rafId) return;
      state.lastTime = performance.now();

      function tick(now) {
        var dt = Math.min(0.032, Math.max(0.004, (now - state.lastTime) / 1000));
        state.lastTime = now;
        var accel = -SPRING_STIFFNESS * (state.pos - state.target) - SPRING_DAMPING * state.vel;
        state.vel += accel * dt;
        state.pos += state.vel * dt;

        if (Math.abs(state.pos - state.target) < 0.0008 && Math.abs(state.vel) < 0.002) {
          state.pos = mod(state.target, count);
          state.target = state.pos;
          state.vel = 0;
          applyTransforms(state.pos);
          state.rafId = null;
          return;
        }
        applyTransforms(state.pos);
        state.rafId = requestAnimationFrame(tick);
      }
      state.rafId = requestAnimationFrame(tick);
    }

    function syncDotsIndicator() {
      var activeChip = chips[state.activeIdx];
      if (!dotsPillBg || !activeChip || !activeChip.offsetWidth) return;
      dotsPillBg.style.width = activeChip.offsetWidth + 'px';
      dotsPillBg.style.height = activeChip.offsetHeight + 'px';
      dotsPillBg.style.transform = 'translate3d(' + activeChip.offsetLeft + 'px, ' + activeChip.offsetTop + 'px, 0)';
    }

    // ── Persistent SVG Donut (native CSS var(--chart-N) tracks Light/Dark) ─
    var donutSvg = host.querySelector('#ov-donut-svg');
    var donutLegend = host.querySelector('#ov-donut-legend');
    var donutPctEl = host.querySelector('#donut-center-pct');
    var donutNameEl = host.querySelector('#donut-center-name');
    var donutSegs = [];
    var donutRows = [];

    if (donutSvg && donutLegend) {
      while (donutSvg.firstChild) donutSvg.removeChild(donutSvg.firstChild);
      while (donutLegend.firstChild) donutLegend.removeChild(donutLegend.firstChild);

      var bgCircle = document.createElementNS(SVG_NS, 'circle');
      bgCircle.setAttribute('cx', '70');
      bgCircle.setAttribute('cy', '70');
      bgCircle.setAttribute('r', String(DONUT_R));
      bgCircle.setAttribute('fill', 'none');
      bgCircle.setAttribute('stroke', 'var(--surface-1)');
      bgCircle.setAttribute('stroke-width', '14');
      donutSvg.appendChild(bgCircle);

      var offset = 0;
      items.forEach(function (it, idx) {
        var segLen = (it.share / 100) * DONUT_CIRC;
        var circle = document.createElementNS(SVG_NS, 'circle');
        circle.setAttribute('cx', '70');
        circle.setAttribute('cy', '70');
        circle.setAttribute('r', String(DONUT_R));
        circle.setAttribute('fill', 'none');
        circle.setAttribute('stroke', 'var(' + it.colorVar + ')');
        circle.setAttribute(
          'stroke-dasharray',
          segLen <= 0.5 ? ('0 ' + DONUT_CIRC.toFixed(2)) : (Math.max(segLen - 2, 2).toFixed(2) + ' ' + DONUT_CIRC.toFixed(2))
        );
        circle.setAttribute('stroke-dashoffset', (-offset).toFixed(2));
        circle.setAttribute('transform', 'rotate(-90 70 70)');
        circle.setAttribute('class', 'donut-seg');
        circle.dataset.deckIdx = String(idx);
        circle.addEventListener('click', function () { goToIndex(idx); });
        donutSvg.appendChild(circle);
        donutSegs.push(circle);
        offset += segLen;

        var row = document.createElement('button');
        row.type = 'button';
        row.className = 'donut-legend-row';
        var swatch = document.createElement('span');
        swatch.className = 'donut-swatch';
        swatch.style.background = 'var(' + it.colorVar + ')';
        var labelSpan = document.createElement('span');
        labelSpan.className = 'donut-legend-label';
        labelSpan.textContent = it.name;
        var pctSpan = document.createElement('span');
        pctSpan.className = 'donut-legend-pct tabular-nums';
        pctSpan.textContent = it.shareFmt;
        row.appendChild(swatch);
        row.appendChild(labelSpan);
        row.appendChild(pctSpan);
        row.addEventListener('click', function () { goToIndex(idx); });
        donutLegend.appendChild(row);
        donutRows.push(row);
      });
    }

    function updateDonut() {
      if (!donutSegs.length) return;
      var active = items[state.activeIdx];
      items.forEach(function (_it, idx) {
        var isAct = idx === state.activeIdx;
        donutSegs[idx].setAttribute('stroke-width', isAct ? '19' : '13.5');
        donutSegs[idx].style.opacity = isAct ? '1' : '0.78';
        donutRows[idx].classList.toggle('is-active', isAct);
      });
      if (donutPctEl) donutPctEl.textContent = active.shareFmt;
      if (donutNameEl) donutNameEl.textContent = active.name;
    }

    // ── Persistent Selected Platform Detail Triplet ────────────────────
    var detailEmblem = host.querySelector('#ov-detail-emblem');
    var detailName = host.querySelector('#ov-detail-plat-name');
    var detailMeta = host.querySelector('#ov-detail-meta');
    var detailTriplet = host.querySelector('#ov-detail-triplet');
    var detailCols = detailTriplet ? Array.prototype.slice.call(detailTriplet.querySelectorAll('.detail-col')) : [];

    function updateDetail() {
      var p = items[state.activeIdx];
      if (!p) return;

      if (detailEmblem) {
        while (detailEmblem.firstChild) detailEmblem.removeChild(detailEmblem.firstChild);
        var srcSq = p.card.querySelector('.sq-squircle');
        if (srcSq) {
          var clone = srcSq.cloneNode(true);
          clone.classList.remove('sq-squircle-lg');
          // Keep md (36px, 26px YouTube logo height) to uphold Policy III.F.2.a.
          clone.classList.add('sq-squircle-md');
          detailEmblem.appendChild(clone);
        }
      }
      if (detailName) detailName.textContent = p.name;
      if (detailMeta) {
        detailMeta.textContent = isZh
          ? ('占比 ' + p.shareFmt + ' · 授权账号 ' + p.accounts + ' · 已发作品 ' + p.posts + ' · 下一排期 ' + p.nextSlot)
          : ('Share ' + p.shareFmt + ' · Accounts ' + p.accounts + ' · Published ' + p.posts + ' · Next ' + p.nextSlot);
      }

      var specs = [
        { big: p.viewsFmt, v1: p.followersFmt, v2: p.accounts },
        { big: p.likesFmt, v1: p.posts, v2: p.shareFmt },
        { big: p.commentsFmt, v1: p.nextSlot, v2: isZh ? (STATUS_ZH[p.status] || p.status) : p.status }
      ];
      specs.forEach(function (spec, i) {
        var col = detailCols[i];
        if (!col) return;
        var bigEl = col.querySelector('[data-detail-big]');
        var v1El = col.querySelector('[data-detail-v1]');
        var v2El = col.querySelector('[data-detail-v2]');
        if (v1El) v1El.textContent = spec.v1;
        if (v2El) v2El.textContent = spec.v2;
        if (bigEl) {
          var missing = !spec.big;
          bigEl.textContent = missing ? '—' : spec.big;
          bigEl.classList.toggle('metric-missing', missing);
        }
      });
    }

    function updateSelectionUI() {
      cards.forEach(function (c, i) { c.setAttribute('aria-selected', String(i === state.activeIdx)); });
      chips.forEach(function (ch, i) { ch.classList.toggle('is-active', i === state.activeIdx); });
      syncDotsIndicator();
      updateDonut();
      updateDetail();
    }

    function goToIndex(idx) {
      var targetMod = mod(idx, count);
      state.target = state.pos + wrapDiff(targetMod - state.pos, count);
      state.activeIdx = targetMod;
      updateSelectionUI();
      startSpring();
    }

    function stepDeck(dir) {
      if (count <= 1) return;
      state.target = Math.round(state.target) + dir;
      state.activeIdx = mod(Math.round(state.target), count);
      updateSelectionUI();
      startSpring();
    }

    cards.forEach(function (card, idx) {
      card.addEventListener('click', function (e) {
        if (performance.now() < state.suppressClickUntil) { e.preventDefault(); return; }
        goToIndex(idx);
      });
    });
    chips.forEach(function (chip, idx) {
      chip.addEventListener('click', function () { goToIndex(idx); });
    });
    if (prevBtn) prevBtn.addEventListener('click', function () { stepDeck(-1); });
    if (nextBtn) nextBtn.addEventListener('click', function () { stepDeck(1); });

    // Connected matrix badges focus the deck card; unconnected (is-ready) links navigate to connect.
    var matrixButtons = host.querySelectorAll('[data-matrix-platform]');
    Array.prototype.forEach.call(matrixButtons, function (btn) {
      btn.addEventListener('click', function (e) {
        if (btn.classList.contains('is-ready')) return;
        var plat = btn.dataset.matrixPlatform;
        for (var i = 0; i < items.length; i++) {
          if (items[i].platform === plat) {
            e.preventDefault();
            goToIndex(i);
            return;
          }
        }
      });
    });

    // 1:1 Pointer Drag + Momentum Projection on #fan-viewport
    if (viewport && count > 1) {
      var DRAG_PX_PER_CARD = 188;
      viewport.addEventListener('pointerdown', function (e) {
        if (e.button !== 0 && e.pointerType === 'mouse') return;
        if (e.target && e.target.closest && e.target.closest('.deck-nav-btn')) return;
        state.pointerId = e.pointerId;
        state.pending = true;
        state.dragging = false;
        state.startX = e.clientX;
        state.startPos = state.pos;
        state.history = [{ x: e.clientX, t: performance.now() }];
      });

      viewport.addEventListener('pointermove', function (e) {
        if (!state.pending || e.pointerId !== state.pointerId) return;
        var dx = e.clientX - state.startX;
        var now = performance.now();
        if (!state.dragging && Math.abs(dx) > 6) {
          state.dragging = true;
          viewport.classList.add('is-dragging');
          if (state.rafId) { cancelAnimationFrame(state.rafId); state.rafId = null; }
          try { viewport.setPointerCapture(e.pointerId); } catch (_) {}
        }
        if (state.dragging) {
          state.pos = state.startPos - dx / DRAG_PX_PER_CARD;
          state.history.push({ x: e.clientX, t: now });
          while (state.history.length > 2 && now - state.history[0].t > 90) state.history.shift();
          applyTransforms(state.pos);
        }
      });

      function finishDrag(e) {
        if (!state.pending || (e && e.pointerId !== state.pointerId)) return;
        var wasDragging = state.dragging;
        state.pending = false;
        state.dragging = false;
        state.pointerId = null;
        viewport.classList.remove('is-dragging');
        if (!wasDragging) return;

        state.suppressClickUntil = performance.now() + 180;
        var vxPxPerSec = 0;
        var h = state.history;
        if (h.length >= 2) {
          vxPxPerSec = ((h[h.length - 1].x - h[0].x) / Math.max(8, h[h.length - 1].t - h[0].t)) * 1000;
        }
        var vCardsPerSec = -vxPxPerSec / DRAG_PX_PER_CARD;
        var projectedPos = state.pos + (vCardsPerSec / 1000) * 0.992 / 0.008;
        var snapTarget = Math.round(Math.max(state.pos - 2, Math.min(state.pos + 2, projectedPos)));

        state.target = snapTarget;
        state.vel = vCardsPerSec;
        state.activeIdx = mod(snapTarget, count);
        updateSelectionUI();
        startSpring();
      }

      viewport.addEventListener('pointerup', finishDrag);
      viewport.addEventListener('pointercancel', finishDrag);
      viewport.addEventListener('keydown', function (e) {
        if (e.key === 'ArrowLeft') { e.preventDefault(); stepDeck(-1); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); stepDeck(1); }
      });
    }

    window.addEventListener('resize', function () { applyTransforms(state.pos); syncDotsIndicator(); });
    applyTransforms(0);
    updateSelectionUI();
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(syncDotsIndicator);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initOverviewDeck);
  } else {
    initOverviewDeck();
  }
})();
