// Графіки: дані лежать у <script type="application/json" data-chart> поруч із <canvas>,
// тож у HTML немає жодного inline-скрипта (CSP script-src 'self').
(function () {
  "use strict";
  if (!window.Chart) return;
  const css = getComputedStyle(document.documentElement);
  const SERIES = css.getPropertyValue("--series").trim() || "#338ced";
  const PEAK = css.getPropertyValue("--peak").trim() || "#e76624";
  const TEXT3 = css.getPropertyValue("--text-3").trim() || "#949ba4";
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function fmt(min) {
    min = Math.round(min);
    if (min < 60) return min + " хв";
    const h = Math.floor(min / 60), m = min % 60;
    return m ? h + " год " + m + " хв" : h + " год";
  }

  Chart.defaults.font.family = css.getPropertyValue("--font");
  Chart.defaults.color = TEXT3;

  document.querySelectorAll("script[data-chart]").forEach(function (node) {
    let d;
    try { d = JSON.parse(node.textContent); } catch (e) { return; }
    const canvas = document.getElementById(node.getAttribute("data-chart"));
    if (!canvas) return;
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
            callbacks: { label: function (c) { return fmt(c.parsed.y); } }
          }
        },
        scales: {
          x: { grid: { display: false }, border: { display: false }, ticks: { color: TEXT3, maxRotation: 0, autoSkipPadding: 8 } },
          y: {
            beginAtZero: true, border: { display: false },
            grid: { color: "rgba(255,255,255,.06)" },
            ticks: { color: TEXT3, maxTicksLimit: 5, callback: function (v) { return Math.round(v / 60 * 10) / 10 + " год"; } }
          }
        }
      }
    });
  });
})();
