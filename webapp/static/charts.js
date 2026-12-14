// Time-course charts of the run pages (Chart.js 4).
//
// Style rules (same for every chart):
//  - colour follows the entity, never its rank: fixed palette slots
//  - harvest series are also dashed, so they differ without colour
//  - markers (hollow, one shape per slot) only on sparse series (< 20 points)
//  - legend only with 2+ series; y-only light grid; no axis border lines
//  - stacked panels of one group share a vertical hover line (crosshair),
//    so the same day can be read across panels

// Palette slots 1-4 (blue, red, green, yellow) and the matching marker
// shapes (square, triangle, circle, diamond): red and green are a weak pair
// for colour-blind readers, so they always differ by shape too.
const PALETTE = ["#2a78d6", "#e34948", "#008300", "#eda100"];
const SHAPES = ["rect", "triangle", "circle", "rectRot"];
const SPARSE = 20;         // fewer points than this -> draw markers

Chart.defaults.font.family = "system-ui, sans-serif";
Chart.defaults.font.size = 12;
Chart.defaults.color = "#595959";

// ---------------------------------------------------------------------------
// Datasets
// ---------------------------------------------------------------------------
// series: {location: [{x: day, y: value}, ...]}, location = reactor|harvest|online

// One variable, coloured by location (process-view panels).
function locationDatasets(series, unit) {
  const slotOf = {reactor: 0, online: 0, harvest: 1};
  return Object.entries(series).map(([location, points]) =>
    dataset(location, points, slotOf[location], location === "harvest", unit));
}

// Several variables, coloured by their slot in the selection (compare chart).
function variableDatasets(items) {
  return items.flatMap(item =>
    Object.entries(item.series).map(([location, points]) =>
      dataset(location === "harvest" ? `${item.variable.name} (harvest)` : item.variable.name,
              points, item.slot, location === "harvest", item.variable.unit)));
}

function dataset(label, points, slot, dashed, unit) {
  const sparse = points.length < SPARSE;
  return {
    label, data: points, unit,
    showLine: true,
    borderColor: PALETTE[slot],
    backgroundColor: PALETTE[slot],
    borderWidth: 2,
    borderDash: dashed ? [6, 4] : [],
    pointStyle: SHAPES[slot],
    pointRadius: sparse ? 4 : 0,
    pointBackgroundColor: "#fff",
    pointBorderWidth: 1.5,
    pointHoverRadius: 5,
  };
}

// ---------------------------------------------------------------------------
// Crosshair shared by the charts of one group
// ---------------------------------------------------------------------------
const GROUPS = {};          // group name -> [charts]
const HOVER_DAY = {};       // group name -> day under the mouse (or null)

function setHoverDay(group, day) {
  HOVER_DAY[group] = day;
  (GROUPS[group] || []).forEach(chart => chart.draw());
}

const crosshair = {
  id: "crosshair",
  afterEvent(chart, args) {
    const group = chart.options.plugins.crosshair.group;
    const e = args.event;
    if (!group) return;
    if (e.type === "mouseout") setHoverDay(group, null);
    else if (e.type === "mousemove" && args.inChartArea) {
      setHoverDay(group, chart.scales.x.getValueForPixel(e.x));
    }
  },
  afterDatasetsDraw(chart) {
    const day = HOVER_DAY[chart.options.plugins.crosshair.group];
    if (day == null) return;
    const x = chart.scales.x.getPixelForValue(day);
    const {top, bottom, left, right} = chart.chartArea;
    if (x < left || x > right) return;
    const ctx = chart.ctx;
    ctx.save();
    ctx.strokeStyle = "rgba(20, 20, 20, 0.35)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    ctx.stroke();
    ctx.restore();
  },
};

// ---------------------------------------------------------------------------
// Chart
// ---------------------------------------------------------------------------
// opts: {title, yLabel, xLabel (omit to hide), xMax (days), group (crosshair)}
function timeChart(canvas, datasets, opts) {
  const chart = new Chart(canvas, {
    type: "scatter",
    data: {datasets},
    plugins: [crosshair],
    options: {
      // Lines draw in over 400 ms when the page opens; hover stays instant
      // (transitions.active = 0), and no animation at all for users who
      // switched motion off in the OS.
      animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? false
                 : {duration: 400, easing: "easeOutQuart"},
      transitions: {active: {animation: {duration: 0}}},
      maintainAspectRatio: false,   // height comes from the .chart-card box
      layout: {padding: {top: 4, right: 8}},
      interaction: {mode: "nearest", axis: "x", intersect: false},
      plugins: {
        crosshair: {group: opts.group},
        title: {display: Boolean(opts.title), text: opts.title, align: "start",
                color: "#141414", font: {size: 13, weight: "600"}, padding: {bottom: 6}},
        legend: {display: datasets.length > 1, align: "end",
                 labels: {usePointStyle: true, boxWidth: 8, boxHeight: 8}},
        tooltip: {
          backgroundColor: "rgba(20, 20, 20, 0.9)",
          padding: 8,
          usePointStyle: true,
          callbacks: {
            title: items => `day ${items[0].parsed.x.toFixed(2)}`,
            label: item => ` ${item.dataset.label}: ${formatValue(item.parsed.y)} ${item.dataset.unit || ""}`,
          },
        },
      },
      scales: {
        x: {min: 0, max: opts.xMax ?? undefined, grid: {display: false},
            border: {display: false},
            ticks: {stepSize: opts.xMax > 10 ? 2 : 1},
            title: {display: Boolean(opts.xLabel), text: opts.xLabel}},
        y: {title: {display: true, text: opts.yLabel}, grid: {color: "#e6e6e6"},
            border: {display: false}},
      },
    },
  });
  if (opts.group) (GROUPS[opts.group] ||= []).push(chart);
  return chart;
}

// 3 significant digits, as in the sample table.
function formatValue(y) {
  return Number(y.toPrecision(3)).toLocaleString("en-US");
}
