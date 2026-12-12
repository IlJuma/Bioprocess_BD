// Time-course charts shared by the run pages (Chart.js 4).
// Style follows one fixed rule set: colour per entity (never by rank),
// harvest also dashed so it differs without colour, markers only for sparse
// series (< 20 points), legend only with 2+ series, y-only light grid.

const LOCATION_STYLE = {
  reactor: {color: "#2a78d6", dash: []},
  online:  {color: "#2a78d6", dash: []},
  harvest: {color: "#e34948", dash: [6, 4]},
};

// series: {location: [{x: day, y: value}, ...]}
// opts:   {title, yLabel, xLabel (omit to hide), xMax (days, optional)}
function timeChart(canvas, series, opts) {
  const datasets = Object.entries(series).map(([location, points]) => ({
    label: location,
    data: points,
    showLine: true,
    borderColor: LOCATION_STYLE[location].color,
    backgroundColor: LOCATION_STYLE[location].color,
    borderDash: LOCATION_STYLE[location].dash,
    borderWidth: 1.5,
    pointRadius: points.length < 20 ? 3 : 0,
  }));
  return new Chart(canvas, {
    type: "scatter",
    data: {datasets},
    options: {
      animation: false,
      plugins: {
        title: {display: Boolean(opts.title), text: opts.title, align: "start"},
        legend: {display: datasets.length > 1, align: "end"},
      },
      scales: {
        x: {min: 0, max: opts.xMax ?? undefined, grid: {display: false},
            title: {display: Boolean(opts.xLabel), text: opts.xLabel}},
        y: {title: {display: true, text: opts.yLabel}, grid: {color: "#eee"}},
      },
    },
  });
}
