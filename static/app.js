// Графіки й павутинка: дані лежать у <script type="application/json"> поруч,
// тож у HTML немає жодного inline-скрипта (CSP script-src 'self').
(function () {
  "use strict";
  const css = getComputedStyle(document.documentElement);
  const SERIES = css.getPropertyValue("--series").trim() || "#338ced";
  const PEAK = css.getPropertyValue("--peak").trim() || "#e76624";
  const TEXT3 = css.getPropertyValue("--text-3").trim() || "#949ba4";
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Обкладинки ігор/танків, яких немає на CDN, — заглушка замість «битої» картинки.
  document.addEventListener("error", function (ev) {
    const img = ev.target;
    if (!(img instanceof HTMLImageElement) || !(img.classList.contains("cap") || img.classList.contains("tank"))) return;
    const s = document.createElement("span");
    s.className = img.classList.contains("cap") ? "cap cap-none" : "tank tank-none";
    s.setAttribute("aria-hidden", "true");
    s.textContent = img.classList.contains("cap") ? "🎮" : "🪖";
    img.replaceWith(s);
  }, true);

  function fmtMin(min) {
    min = Math.round(min);
    if (min < 60) return min + " хв";
    const h = Math.floor(min / 60), m = min % 60;
    return m ? h + " год " + m + " хв" : h + " год";
  }

  // ── стовпчикові графіки (Chart.js) ──
  if (window.Chart) {
    Chart.defaults.font.family = css.getPropertyValue("--font");
    Chart.defaults.color = TEXT3;
    document.querySelectorAll("script[data-chart]").forEach(function (node) {
      let d;
      try { d = JSON.parse(node.textContent); } catch (e) { return; }
      const canvas = document.getElementById(node.getAttribute("data-chart"));
      if (!canvas) return;
      const people = d.unit === "people";
      const peak = d.values.reduce(function (best, v, i, a) { return v > a[best] ? i : best; }, 0);
      new Chart(canvas, {
        type: "bar",
        data: {
          labels: d.labels,
          datasets: [{
            label: d.label,
            data: d.values,
            backgroundColor: d.values.map(function (_, i) { return i === peak && d.values[peak] > 0 ? PEAK : SERIES; }),
            borderRadius: { topLeft: 4, topRight: 4 },
            borderSkipped: "bottom",
            maxBarThickness: 24,
            categoryPercentage: 0.8,
            barPercentage: 0.9
          }]
        },
        options: {
          maintainAspectRatio: false,
          animation: reduce ? false : { duration: 500 },
          interaction: { mode: "index", intersect: false },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: "#111214", borderColor: "rgba(255,255,255,.12)", borderWidth: 1, padding: 10,
              displayColors: false,
              callbacks: {
                title: function (items) { return people ? items[0].label + ":00" : items[0].label; },
                label: function (c) { return people ? "~" + c.parsed.y.toFixed(1) + " людей у середньому" : fmtMin(c.parsed.y); },
                afterLabel: function (c) { return d.tips ? d.tips[c.dataIndex] : ""; }
              }
            }
          },
          scales: {
            x: { grid: { display: false }, border: { display: false }, ticks: { color: TEXT3, maxRotation: 0, autoSkipPadding: 8 } },
            y: {
              beginAtZero: true, border: { display: false },
              grid: { color: "rgba(255,255,255,.06)" },
              ticks: {
                color: TEXT3, maxTicksLimit: 5,
                callback: function (v) { return people ? v : Math.round(v / 60 * 10) / 10 + " год"; }
              }
            }
          }
        }
      });
    });
  }

  // ── теплова карта: на вузькому екрані одразу показати останні тижні ──
  document.querySelectorAll(".hm-wrap").forEach(function (w) { w.scrollLeft = w.scrollWidth; });

  // ── павутинка «хто з ким» ──
  const SVG = "http://www.w3.org/2000/svg";
  function el(name, attrs, parent) {
    const n = document.createElementNS(SVG, name);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    if (parent) parent.appendChild(n);
    return n;
  }

  function layout(nodes, edges, W, H) {
    const n = nodes.length;
    nodes.forEach(function (d, i) {      // стартово — по колу, щоб картинка щоразу була однакова
      const a = 2 * Math.PI * i / Math.max(n, 1);
      d.x = W / 2 + Math.cos(a) * W * 0.32;
      d.y = H / 2 + Math.sin(a) * H * 0.32;
    });
    const maxW = Math.max.apply(null, edges.map(function (e) { return e.w; }).concat([1]));
    const k = Math.sqrt(W * H / Math.max(n, 1)) * 0.75;
    let temp = W / 6;
    for (let it = 0; it < 500; it++) {
      nodes.forEach(function (d) { d.dx = 0; d.dy = 0; });
      for (let i = 0; i < n; i++) {
        for (let j = i + 1; j < n; j++) {
          const a = nodes[i], b = nodes[j];
          const dx = a.x - b.x, dy = a.y - b.y, dist = Math.max(1, Math.hypot(dx, dy));
          const f = k * k / dist;
          a.dx += dx / dist * f; a.dy += dy / dist * f;
          b.dx -= dx / dist * f; b.dy -= dy / dist * f;
        }
      }
      edges.forEach(function (e) {
        const a = nodes[e.s], b = nodes[e.t];
        const dx = a.x - b.x, dy = a.y - b.y, dist = Math.max(1, Math.hypot(dx, dy));
        const f = dist * dist / k * (0.25 + 0.75 * e.w / maxW);
        a.dx -= dx / dist * f; a.dy -= dy / dist * f;
        b.dx += dx / dist * f; b.dy += dy / dist * f;
      });
      nodes.forEach(function (d) {
        d.dx += (W / 2 - d.x) * 0.6; d.dy += (H / 2 - d.y) * 0.6;   // тяжіння до центру
        const disp = Math.max(1, Math.hypot(d.dx, d.dy));
        d.x += d.dx / disp * Math.min(disp, temp);
        d.y += d.dy / disp * Math.min(disp, temp);
        d.x = Math.min(W - 40, Math.max(40, d.x));
        d.y = Math.min(H - 40, Math.max(34, d.y));
      });
      temp *= 0.985;
    }
  }

  document.querySelectorAll("script[data-graph]").forEach(function (node) {
    let g;
    try { g = JSON.parse(node.textContent); } catch (e) { return; }
    const box = document.getElementById(node.getAttribute("data-graph"));
    if (!box || !g.nodes.length) return;
    const narrow = box.clientWidth < 600;           // на телефоні — вища й «крупніша» картинка
    const W = narrow ? 480 : 900, H = narrow ? 640 : 620;
    layout(g.nodes, g.edges, W, H);
    box.textContent = "";
    const svg = el("svg", { viewBox: "0 0 " + W + " " + H, class: "graph-svg" }, box);
    const defs = el("defs", {}, svg);
    const clip = el("clipPath", { id: "gclip", clipPathUnits: "objectBoundingBox" }, defs);
    el("circle", { cx: ".5", cy: ".5", r: ".5" }, clip);

    const maxW = Math.max.apply(null, g.edges.map(function (e) { return e.w; }));
    const maxT = Math.max.apply(null, g.nodes.map(function (d) { return d.w; }).concat([1]));
    const tip = document.createElement("div");
    tip.className = "graph-tip";
    tip.setAttribute("role", "status");
    box.appendChild(tip);

    const linkLayer = el("g", { class: "g-links" }, svg);
    const nodeLayer = el("g", { class: "g-nodes" }, svg);
    const neigh = g.nodes.map(function () { return []; });
    g.edges.forEach(function (e, i) {
      e.el = el("line", { class: "g-link", "stroke-width": (1.2 + 9 * Math.sqrt(e.w / maxW)).toFixed(1) }, linkLayer);
      el("title", {}, e.el).textContent = g.nodes[e.s].n + " + " + g.nodes[e.t].n + " · " + e.l;
      neigh[e.s].push(i); neigh[e.t].push(i);
    });

    g.nodes.forEach(function (d, i) {
      const r = 16 + 12 * Math.sqrt(d.w / maxT);
      const a = el("a", { href: "/u/" + d.id, class: "g-node", "aria-label": d.n + ", " + d.t + " у войсі" }, nodeLayer);
      d.el = a;
      el("circle", { r: r + 3, class: "g-ring" }, a);
      el("image", { href: d.a, x: -r, y: -r, width: 2 * r, height: 2 * r, "clip-path": "url(#gclip)", preserveAspectRatio: "xMidYMid slice" }, a);
      const label = el("text", { y: r + 15, class: "g-label", "text-anchor": "middle" }, a);
      label.textContent = d.n.length > 16 ? d.n.slice(0, 15) + "…" : d.n;

      function on() {
        svg.classList.add("dim");
        a.classList.add("on");
        const partners = neigh[i].map(function (k) { return g.edges[k]; })
          .sort(function (x, y) { return y.w - x.w; });
        partners.forEach(function (e) {
          e.el.classList.add("on");
          g.nodes[e.s === i ? e.t : e.s].el.classList.add("on");
        });
        tip.textContent = "";
        const b = document.createElement("strong");
        b.textContent = d.n + " · " + d.t;
        tip.appendChild(b);
        partners.slice(0, 5).forEach(function (e) {
          const line = document.createElement("div");
          line.textContent = "з " + g.nodes[e.s === i ? e.t : e.s].n + " — " + e.l;
          tip.appendChild(line);
        });
        tip.classList.add("show");
      }
      function off() {
        svg.classList.remove("dim");
        svg.querySelectorAll(".on").forEach(function (n) { n.classList.remove("on"); });
        tip.classList.remove("show");
        svg.tapped = null;
      }
      a.addEventListener("mouseenter", on);
      a.addEventListener("focus", on);
      a.addEventListener("mouseleave", off);
      a.addEventListener("blur", off);

      // перетягування: якщо тягнули — не переходимо за посиланням
      let drag = null;
      a.addEventListener("pointerdown", function (ev) {
        drag = { moved: false };
        a.setPointerCapture(ev.pointerId);
      });
      a.addEventListener("pointermove", function (ev) {
        if (!drag) return;
        const pt = svg.createSVGPoint();
        pt.x = ev.clientX; pt.y = ev.clientY;
        const p = pt.matrixTransform(svg.getScreenCTM().inverse());
        if (Math.hypot(p.x - d.x, p.y - d.y) > 3) drag.moved = true;
        d.x = Math.min(W - 20, Math.max(20, p.x));
        d.y = Math.min(H - 20, Math.max(20, p.y));
        draw();
      });
      a.addEventListener("pointerup", function () { setTimeout(function () { drag = null; }, 0); });
      // пальцем: перший дотик підсвічує звʼязки, другий по тій самій людині — відкриває профіль
      let finger = false;
      a.addEventListener("pointerdown", function (ev) { finger = ev.pointerType === "touch"; });
      a.addEventListener("click", function (ev) {
        if (drag && drag.moved) { ev.preventDefault(); return; }
        if (finger && svg.tapped !== a) { ev.preventDefault(); off(); on(); svg.tapped = a; }
      });
    });

    function draw() {
      g.edges.forEach(function (e) {
        const a = g.nodes[e.s], b = g.nodes[e.t];
        e.el.setAttribute("x1", a.x.toFixed(1)); e.el.setAttribute("y1", a.y.toFixed(1));
        e.el.setAttribute("x2", b.x.toFixed(1)); e.el.setAttribute("y2", b.y.toFixed(1));
      });
      g.nodes.forEach(function (d) { d.el.setAttribute("transform", "translate(" + d.x.toFixed(1) + "," + d.y.toFixed(1) + ")"); });
    }
    draw();
  });
})();
