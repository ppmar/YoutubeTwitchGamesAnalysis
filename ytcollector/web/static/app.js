/* Collecteur Procom — monthly scales use calendar distance, even across gaps. */
(function () {
  "use strict";

  function monthIndex(ym) {
    const [year, month] = ym.split("-").map(Number);
    return 12 * year + month - 1;
  }

  function monthRange(start, end) {
    const months = [];
    const last = monthIndex(end);
    for (let i = monthIndex(start); i <= last; i++) {
      months.push(Math.floor(i / 12) + "-" + String(i % 12 + 1).padStart(2, "0"));
    }
    return months;
  }

  function splitSegments(points) {
    const segments = [];
    let previous;
    for (const point of points) {
      const index = monthIndex(point[0]);
      if (previous === undefined || index - previous > 1) segments.push([]);
      segments[segments.length - 1].push(point);
      previous = index;
    }
    return segments;
  }

  function buildMonthlyScale(start, end, left, width) {
    const months = monthRange(start, end);
    const first = monthIndex(start);
    const step = months.length > 1 ? width / (months.length - 1) : 0;
    const x = ym => left + (step ? (monthIndex(ym) - first) * step : width / 2);
    return {months, step, x};
  }

  const YtcTime = {monthIndex, monthRange, splitSegments, buildMonthlyScale};
  globalThis.YtcTime = YtcTime;
  if (typeof module !== "undefined" && module.exports) module.exports = YtcTime;
  if (typeof document === "undefined") return;

  var state = JSON.parse(document.getElementById("state").textContent);

  var NB = " "; // narrow no-break space, the French thousands separator
  var LEADERS = ["fortnite", "call-of-duty-warzone", "apex-legends", "pubg"];
  // Keep the aggregate distinguishable without relying on colour alone.
  var SERIES_INK = ["--s1", "--s2", "--s3", "--s4", "--s-other"];
  var SERIES_DASH = [null, null, null, null, "5 4"];
  var ROLES = {leader: "leader", precursor: "précurseur", follower: "suiveur", mode: "mode"};
  var MONTHS = ["janv.", "févr.", "mars", "avril", "mai", "juin",
                "juil.", "août", "sept.", "oct.", "nov.", "déc."];

  function n(v) { return (v || 0).toLocaleString("fr-FR").replace(/ /g, NB); }
  function hours(v) {
    if (v >= 1e9) return (v / 1e9).toFixed(2).replace(".", ",") + " Md";
    if (v >= 1e6) return Math.round(v / 1e6) + " M";
    if (v >= 1e3) return Math.round(v / 1e3) + " k";
    return n(v);
  }
  function monthLabel(ym) {
    return MONTHS[parseInt(ym.slice(5, 7), 10) - 1] + " " + ym.slice(0, 4);
  }
  function ink(name) { return "var(" + name + ")"; }
  function $(sel) { return document.querySelector(sel); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function svg(tag, attrs) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) if (attrs[k] !== undefined) e.setAttribute(k, attrs[k]);
    return e;
  }

  const games = new Map(state.games.map(game => [game.id, game]));
  const series = new Map(state.series.map(item => [item.game_id, item]));
  const attention = new Map();
  for (const row of state.attention) {
    if (!attention.has(row.game_id)) attention.set(row.game_id, new Map());
    const ym = row.year + "-" + String(row.month).padStart(2, "0");
    attention.get(row.game_id).set(ym, row);
  }

  function percent(value) {
    return value == null ? "n. d." : (value * 100).toLocaleString("fr-FR", {maximumFractionDigits: 1}) + " %";
  }

  function initTheme() {
    const root = document.documentElement;
    const buttons = document.querySelectorAll("[data-style]");
    function select(theme) {
      root.dataset.theme = theme;
      buttons.forEach(b => b.setAttribute("aria-pressed", String(theme === b.dataset.style)));
    }
    buttons.forEach(button => button.addEventListener("click", () => {
      select(button.dataset.style);
      try { localStorage.setItem("procom-theme", root.dataset.theme); } catch {}
    }));
    select(root.dataset.theme);
    $(".theme").hidden = false;
  }

  function renderCollection() {
    const {quota, progress} = state;
    const warning = $("[data-quota-warning]");
    warning.hidden = !quota.warnings.length;
    warning.querySelector("div").replaceChildren(...quota.warnings.map(msg => el("p", null, msg)));

    const calendar = $("[data-calendar]");
    const perDay = progress.perDay;
    const days = progress.daysTotal;
    for (let i = 0; i < days; i++) {
      const capacity = Math.min(perDay, progress.totalSlices - i * perDay);
      const done = Math.max(0, Math.min(capacity, progress.done - i * perDay));
      const cell = el("span", "cal-day", i + 1);
      cell.classList.add(done === capacity ? "done" : done ? "current" : "future");
      cell.style.setProperty("--fraction", (100 * done / capacity) + "%");
      cell.title = "Jour " + (i + 1) + " · " + done + " / " + capacity + " tranches";
      calendar.append(cell);
    }
    calendar.setAttribute("aria-label", days + " jours de quota, " + n(progress.done)
      + " tranches collectées sur " + n(progress.totalSlices));

    const reset = Date.parse(quota.resetsAt);
    function tick() {
      const minutes = Math.max(0, Math.floor((reset - Date.now()) / 60000));
      const time = Math.floor(minutes / 60) + " h " + String(minutes % 60).padStart(2, "0");
      $("[data-reset]").textContent = time;
      if (state.collector.status === "waiting_quota") {
        $("[data-state-label]").textContent = state.stateLabel.replace(quota.resetsInLabel, time);
      }
    }
    tick();
    setInterval(tick, 30000);
  }

  // Draw only visible charts. A tab or filter may reveal a previously hidden card.
  const charts = new Map();
  function register(box, draw) {
    charts.set(box, draw);
  }

  function repaintAll() {
    for (const [box, draw] of charts) {
      if (box.clientWidth && box.dataset.width !== String(box.clientWidth)) {
        box.dataset.width = box.clientWidth;
        draw();
      }
    }
  }

  let resizing;
  window.addEventListener("resize", () => {
    clearTimeout(resizing);
    resizing = setTimeout(repaintAll, 120);
  });

  const tooltip = el("div", "tip floating");
  tooltip.hidden = true;
  document.body.append(tooltip);
  let activeCursor;
  function dismiss() {
    tooltip.hidden = true;
    if (activeCursor) activeCursor.replaceChildren();
  }
  window.addEventListener("scroll", dismiss, true);
  window.addEventListener("resize", dismiss);
  document.addEventListener("keydown", e => { if (e.key === "Escape") dismiss(); });

  function showTip(x, y, heading, rows, cursor) {
    if (activeCursor && activeCursor !== cursor) activeCursor.replaceChildren();
    activeCursor = cursor;
    tooltip.replaceChildren(el("div", "tip-h", heading), ...rows.map(([label, value, color]) => {
      const row = rowOf(label, value);
      if (color) {
        const swatch = el("i");
        swatch.style.background = color;
        row.prepend(swatch);
      }
      return row;
    }));
    tooltip.hidden = false;
    const width = tooltip.offsetWidth, height = tooltip.offsetHeight;
    const right = document.documentElement.clientWidth - width - 8;
    const left = x + 16 <= right ? x + 16 : Math.min(x - width - 16, right);
    tooltip.style.left = Math.max(8, left) + "px";
    tooltip.style.top = Math.max(8, Math.min(innerHeight - height - 8, y - height / 2)) + "px";
  }

  function canvas(width, height, label) {
    const drawing = svg("svg", {viewBox: "0 0 " + width + " " + height, role: "img", "aria-label": label});
    drawing.addEventListener("pointerleave", dismiss);
    drawing.addEventListener("pointercancel", dismiss);
    drawing.addEventListener("focusout", dismiss);
    return drawing;
  }

  function label(x, y, text, anchor = "middle") {
    const item = svg("text", {x, y, "text-anchor": anchor});
    item.textContent = text;
    return item;
  }

  function niceStep(max) {
    const unit = 10 ** Math.floor(Math.log10(max / 5));
    return [1, 2, 5, 10].find(k => k * unit >= max / 5) * unit;
  }

  function dates(parent, scale, y, width) {
    const {months, x} = scale;
    // The end labels face inward, so leave extra room for them after
    // rounding the tick positions to actual months on short series.
    let intervals = Math.min(months.length - 1, Math.max(1, Math.floor(width / 95)));
    while (intervals > 1 && Math.floor((months.length - 1) / intervals) * scale.step < 100) {
      intervals--;
    }
    for (let i = 0; i <= intervals; i++) {
      const ym = months[Math.round(i * (months.length - 1) / (intervals || 1))];
      const anchor = !intervals ? "middle" : !i ? "start" : i === intervals ? "end" : "middle";
      parent.append(label(x(ym), y, monthLabel(ym), anchor));
    }
  }

  function legendItem(item, interactive = false) {
    const key = el(interactive ? "button" : "span", null, item.name);
    const swatch = el("i");
    swatch.style.borderTop = "2px " + (item.dash ? "dashed " : "solid ") + item.color;
    key.prepend(swatch);
    return key;
  }

  function trace(drawing, item, x, y, windowRange) {
    const draw = (segment, opacity) => {
      if (!segment.length) return;
      if (segment.length === 1) {
        const [month, value] = segment[0];
        drawing.append(svg("circle", {cx: x(month), cy: y(value), r: 3, fill: item.color, opacity}));
        return;
      }
      const d = segment.map(([m, v]) => x(m) + "," + y(v)).join(" L");
      drawing.append(svg("path", {
        d: "M" + d, fill: "none", stroke: item.color, opacity: opacity * (item.opacity ?? 1),
        "stroke-width": item.weight ?? 2.2,
        "stroke-dasharray": item.dash, "stroke-linecap": "round", "stroke-linejoin": "round"
      }));
    };
    for (const segment of YtcTime.splitSegments(item.points)) {
      // Keep the boundary point in both paths, only within a contiguous segment.
      if (windowRange && item.youtube && segment.at(-1)[0] > windowRange.end) {
        draw(segment.filter(([m]) => m <= windowRange.end), 1);
        draw(segment.filter(([m]) => m >= windowRange.end), 0.35);
      } else draw(segment, 1);
    }
    if (item.peak && item.values.has(item.peak) && !item.peakGuide) {
      drawing.append(svg("circle", {cx: x(item.peak), cy: y(item.values.get(item.peak)), r: 4.5,
        fill: item.color, stroke: ink("--paper"), "stroke-width": 1.5}));
    }
  }

  function monthlyChart(box, items, options) {
    const {title, commonWindow, bars, extra, top = 100, interactive = false} = options;
    const datesInData = items.flatMap(item => item.points.map(p => p[0]));
    if (options.rows) datesInData.push(...options.rows.keys());
    if (commonWindow) datesInData.push(commonWindow.start, commonWindow.end);
    datesInData.sort();
    if (!datesInData.length) {
      box.append(el("p", "hint", "Aucune observation pour cette période."));
      return;
    }
    const legend = options.legend || el("div", "legend");
    if (!options.legend) box.before(legend);
    const visible = new Set(items);
    items.forEach(item => {
      item.values = new Map(item.points);
      const key = legendItem(item, interactive);
      if (item.peakGuide) {
        const prefix = item.censored ? "maximum local · " : "";
        key.append(el("b", null, item.peak ? prefix + monthLabel(item.peak) : "sans pic"));
      }
      if (interactive) {
        key.setAttribute("aria-pressed", "true");
        key.addEventListener("click", () => {
          if (visible.has(item) && visible.size === 1) return;
          if (!visible.delete(item)) visible.add(item);
          key.setAttribute("aria-pressed", String(visible.has(item)));
          dismiss();
          draw();
        });
      }
      legend.append(key);
    });
    if (bars) legend.append(el("span", "bars-key", "Méthode A"));

    function draw() {
      const shown = items.filter(item => visible.has(item));
      const width = Math.max(240, box.clientWidth);
      const left = interactive ? 55 : 36, right = width - 12;
      const bottom = interactive ? (width > 600 ? 324 : 232) : 158;
      const baseline = bottom + (bars ? 36 : 0);
      const height = baseline + 26;
      const scale = YtcTime.buildMonthlyScale(datesInData[0], datesInData.at(-1), left, right - left);
      const {months, step, x} = scale;
      const max = interactive ? Math.max(1, ...shown.flatMap(i => i.points.map(p => p[1]))) : top;
      const tick = interactive ? niceStep(max) : top / (top === 1 ? 2 : 4);
      const limit = Math.ceil(max / tick) * tick;
      const y = value => bottom - value / limit * (bottom - 15);
      const drawing = canvas(width, height, title + ". Utilisez les flèches pour parcourir les mois.");
      drawing.setAttribute("tabindex", "0");
      if (commonWindow) {
        const start = x(commonWindow.start), end = x(commonWindow.end);
        drawing.append(svg("rect", {x: start, y: 14, width: Math.max(2, end - start),
          height: bottom - 14, class: "window"}));
      }
      for (let v = 0; v <= limit; v += tick) {
        drawing.append(svg("line", {x1: left, x2: right, y1: y(v), y2: y(v), class: "gridline"}),
          label(left - 8, y(v) + 4, interactive ? hours(v) : n(v), "end"));
      }
      dates(drawing, scale, height - 6, right - left);
      for (const item of shown) {
        if (!item.peakGuide || !item.peak) continue;
        const px = x(item.peak);
        drawing.append(svg("line", {x1: px, x2: px, y1: y(top), y2: bottom,
          stroke: item.color, "stroke-dasharray": "2 3", opacity: 0.55}));
      }
      shown.forEach(item => trace(drawing, item, x, y, commonWindow));
      // Concentric rings keep coincident peaks legible at the same date.
      const rings = new Map();
      for (const item of shown) {
        if (!item.peakGuide || !item.peak) continue;
        const count = rings.get(item.peak) || 0;
        rings.set(item.peak, count + 1);
        drawing.append(svg("circle", {cx: x(item.peak), cy: y(top), r: 3 + count * 2.5,
          fill: count ? "none" : item.censored ? ink("--paper") : item.color,
          stroke: item.color, "stroke-width": 1.8}));
      }
      if (bars) {
        const w = Math.min(14, (step || 18) * 0.78);
        drawing.append(label(left - 8, baseline - 8, "A", "end"),
          svg("line", {x1: left, x2: right, y1: baseline, y2: baseline, class: "gridline"}));
        for (const [month, row] of bars) {
          if (row.share_a == null) continue;
          const h = 24 * row.share_a;
          drawing.append(svg("rect", {x: x(month) - w / 2, y: baseline - h,
            width: w, height: h, class: "share"}));
        }
      }

      const cursor = svg("g", {"pointer-events": "none"});
      drawing.append(cursor);
      let index = 0;
      function inspect(i, event) {
        index = Math.max(0, Math.min(i, months.length - 1));
        const month = months[index], cx = x(month);
        cursor.replaceChildren(svg("line", {x1: cx, x2: cx, y1: 10, y2: baseline, class: "cursor"}));
        const rows = shown.map(item => {
          const value = item.values.get(month);
          if (value != null) cursor.append(svg("circle", {cx, cy: y(value), r: 4,
            fill: item.color, stroke: ink("--paper"), "stroke-width": 1.5}));
          return [item.name, value == null ? "n. d." : (item.format || n)(value), item.color];
        });
        if (extra) rows.push(...extra(month));
        const rect = drawing.getBoundingClientRect();
        showTip(rect.left + cx * rect.width / width, event?.clientY ?? rect.top + rect.height / 2,
          monthLabel(month), rows, cursor);
      }
      drawing.addEventListener("pointermove", event => {
        const rect = drawing.getBoundingClientRect();
        const mouse = (event.clientX - rect.left) * width / rect.width;
        inspect(step ? Math.round((mouse - left) / step) : 0, event);
      });
      drawing.addEventListener("focus", () => inspect(index));
      drawing.addEventListener("keydown", event => {
        const keys = {ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: months.length - 1};
        if (Object.hasOwn(keys, event.key)) {
          event.preventDefault();
          inspect(keys[event.key]);
        }
      });
      box.replaceChildren(drawing);
    }
    register(box, draw);
  }

  function renderTwitch() {
    const items = [...LEADERS.map(id => series.get(id)), state.restOfGenre]
      .map((item, i) => item?.points.length && {
        name: item.name, points: item.points, color: ink(SERIES_INK[i]),
        dash: SERIES_DASH[i] || undefined, format: value => n(value) + " h"
      }).filter(Boolean);
    monthlyChart($("[data-chart-twitch]"), items, {
      title: "Heures regardées sur Twitch", legend: $("[data-legend]"), interactive: true
    });
  }

  function indexed(twitch, youtube, reliability = {}) {
    return [
      {name: "Twitch", points: twitch, peak: reliability.twitchPeak, color: ink("--s2"), dash: "5 4"},
      {name: "YouTube", points: youtube, peak: reliability.youtubePeak, color: ink("--s1"), youtube: true}
    ];
  }

  function metrics(pairs) {
    const list = el("dl", "metrics");
    for (const [key, value] of pairs) {
      const cell = el("div");
      cell.append(el("dt", null, key), el("dd", null, value));
      list.append(cell);
    }
    return list;
  }

  function filterCards(kind, cards) {
    const input = $('[data-filter="' + kind + '"]');
    const count = $('[data-filter-count="' + kind + '"]');
    const container = $("[data-" + kind + "]");
    const controls = $("[data-" + kind + "-controls]");
    const sort = controls.querySelector("select");
    const buttons = controls.querySelectorAll("[data-reliability]");
    controls.hidden = false;
    let status = "all";
    const byName = (a, b) => a.name.localeCompare(b.name, "fr");
    function apply() {
      const query = input.value.trim().toLowerCase();
      const selected = cards.filter(item => (status === "all" || item.status === status)
        && (item.name + " " + item.id).toLowerCase().includes(query));
      const key = sort?.value;
      selected.sort((a, b) => !key || key === "name" ? byName(a, b) : b[key] - a[key] || byName(a, b));
      container.replaceChildren(...selected.map(item => item.card));
      if (!selected.length) container.append(el("p", "empty", "Aucun jeu ne correspond aux filtres."));
      count.textContent = selected.length + " sur " + cards.length + (cards.length > 1 ? " jeux" : " jeu");
      dismiss();
      requestAnimationFrame(repaintAll);
    }
    input.addEventListener("input", apply);
    sort?.addEventListener("change", apply);
    buttons.forEach(button => button.addEventListener("click", () => {
      status = button.dataset.reliability;
      buttons.forEach(b => b.setAttribute("aria-pressed", String(button === b)));
      apply();
    }));
    apply();
  }

  function leadText(lead) {
    if (lead == null) return "Écart indéterminé";
    if (!lead) return "Pics simultanés";
    return (lead > 0 ? "YouTube" : "Twitch") + " en avance de " + Math.abs(lead) + " mois";
  }

  function renderCompare() {
    if (!attention.size) return;
    const cards = [];
    for (const [id, rows] of attention) {
      const name = games.get(id)?.name || id;
      const r = state.reliability[id];
      const reliable = r.status === "fiable";
      const card = el("article", "card comparison");
      const head = el("div", "row");
      head.append(el("h3", null, name), reliable
        ? el("span", "badge reliable", leadText(r.leadMonths)) : el("span", "badge", "Provisoire"));
      card.append(head);
      if (!reliable) card.append(el("p", "reason", r.limitingReason));
      const peaks = [];
      if (r.twitchPeak) peaks.push("Pic Twitch · " + monthLabel(r.twitchPeak));
      if (r.youtubePeak) peaks.push("Pic YouTube · " + monthLabel(r.youtubePeak));
      if (!reliable && r.leadMonths != null) peaks.push("Écart observé · " + leadText(r.leadMonths));
      card.append(el("p", "subtitle", peaks.join("   /   ")));

      const hoursPoints = series.get(id)?.points || [];
      const max = Math.max(1, ...hoursPoints.map(p => p[1]));
      const tw = hoursPoints.map(([m, value]) => [m, value * 100 / max]);
      const yt = Array.from(rows, ([m, row]) => [m, row.index]);
      const box = el("div", "canvas");
      card.append(box);
      monthlyChart(box, indexed(tw, yt, r), {
        title: name + ", indices Twitch et YouTube sur 100", commonWindow: r.commonWindow, bars: rows,
        extra(month) {
          const row = rows.get(month);
          const info = [["Méthode A", percent(row?.share_a)]];
          if (row?.commentsDated != null) info.push(["Commentaires datés", n(row.commentsDated)]);
          return info;
        }
      });
      card.append(metrics([
        ["Méthode A au pic", r.youtubePeak ? percent(r.shareAAtPeak) : "n. d."],
        ["Couverture vues", percent(r.viewCoverage)],
        ["Tranches", n(r.slicesDone) + " / " + n(r.slicesPlanned) + " · " + percent(r.slicesDoneRatio)]
      ]));
      cards.push({card, name, id, status: r.status, coverage: r.viewCoverage,
        hours: games.get(id)?.hours || 0, gap: r.leadMonths == null ? -1 : Math.abs(r.leadMonths)});
    }
    filterCards("compare", cards);
  }

  function renderWho() {
    if (!attention.size) return;
    const cards = [];
    for (const [id, rows] of attention) {
      const name = games.get(id)?.name || id;
      const card = el("article", "card");
      const box = el("div", "canvas");
      card.append(el("h3", null, name), box);
      const specs = [
        ["hhi", "HHI", "--s1", undefined, n],
        ["topShare", "Première chaîne", "--s2", "5 3", percent],
        ["shorts", "Shorts", "--s3", "1 4", percent]
      ];
      const items = specs.map(([key, title, color, dash, format]) => ({
        name: title, color: ink(color), dash, format,
        points: Array.from(rows, ([m, row]) => [m, row[key]]).filter(p => p[1] != null)
      }));
      monthlyChart(box, items, {title: name + ", concentration et formats", top: 1, rows,
        extra(month) {
          const row = rows.get(month);
          return row?.medianSubs == null ? [] : [["Abonnés médians", n(row.medianSubs)]];
        }
      });
      const latest = Array.from(rows).at(-1);
      const values = specs.map(([key, title, , , format]) =>
        [title, latest[1][key] == null ? "n. d." : format(latest[1][key])]);
      const subs = Array.from(rows).reverse().find(([, row]) => row.medianSubs != null);
      if (subs) values.push(["Abonnés médians" + (subs[0] === latest[0] ? "" : " · " + monthLabel(subs[0])),
        n(subs[1].medianSubs)]);
      card.append(el("p", "hint", "Dernier mois · " + monthLabel(latest[0])), metrics(values));
      cards.push({name, id, card});
    }
    filterCards("who", cards);
  }

  function renderFranchises() {
    const grid = $("[data-franchise]");
    for (const f of state.franchises) {
      if (!f.twitch.length && !f.youtube.length) continue;
      $("[data-franchise-empty]").hidden = true;
      grid.hidden = false;
      const card = el("article", "card");
      const box = el("div", "canvas");
      const members = f.membersPresent.map(id => games.get(id)?.name || id);
      card.append(el("h3", null, f.title), el("p", "subtitle", members.join(" + ")), box);
      const items = indexed(f.twitch, f.youtube);
      const peaks = [];
      for (const item of items) {
        if (!item.points.length) continue;
        item.peak = item.points.reduce((best, p) => p[1] > best[1] ? p : best)[0];
        peaks.push(["Pic " + item.name, monthLabel(item.peak)]);
      }
      monthlyChart(box, items, {title: f.title + ", indices par franchise"});
      card.append(metrics(peaks));
      card.append(el("p", "hint", f.youtube.length
        ? "Jeux avec données YouTube · " + f.membersWithAttention.map(id => games.get(id)?.name || id).join(", ")
        : "Données YouTube en attente."));
      grid.append(card);
    }
  }

  function inspectMark(mark, title, rows) {
    mark.setAttribute("tabindex", "0");
    mark.setAttribute("aria-label", [title, ...rows.map(row => row.join(" "))].join(", "));
    mark.addEventListener("pointermove", e => showTip(e.clientX, e.clientY, title, rows));
    mark.addEventListener("pointerleave", dismiss);
    mark.addEventListener("focus", () => {
      const rect = mark.getBoundingClientRect();
      showTip(rect.left + rect.width / 2, rect.top + rect.height / 2, title, rows);
    });
  }

  function renderChrono() {
    const box = $("[data-chart-chrono]");
    const modes = $("[data-chrono-modes]");
    const volume = $("[data-chrono-sort]");
    const points = state.series.flatMap(s => s.points.map(p => p[0])).sort();
    if (!points.length) {
      box.replaceChildren(el("p", "hint", "Aucune série Twitch disponible."));
      return;
    }
    function draw() {
      const list = state.shape.filter(g => g.enabled || modes.checked);
      list.sort((a, b) => volume.checked ? b.hours - a.hours : a.first.localeCompare(b.first));
      const width = Math.max(660, box.clientWidth), left = 184;
      const height = 36 + list.length * 24;
      const span = width - left - 14;
      const cell = span / (monthIndex(points.at(-1)) - monthIndex(points[0]) + 1);
      const scale = buildMonthlyScale(points[0], points.at(-1), left + cell / 2, span - cell);
      const drawing = canvas(width, height, "Présence mensuelle dans le top 200 Twitch");
      drawing.style.minWidth = width + "px";
      dates(drawing, scale, 15, span);
      scale.months.forEach(m => {
        const x = scale.x(m);
        if (m.endsWith("-01")) drawing.append(svg("line", {x1: x, x2: x, y1: 24, y2: height, class: "gridline"}));
      });
      list.forEach((game, i) => {
        const y = 28 + i * 24;
        const row = svg("g", {class: "chrono-row"});
        row.append(svg("rect", {x: 0, y, width, height: 24, class: "heat-row-bg"}),
          label(left - 12, y + 16, game.name.length > 24 ? game.name.slice(0, 23) + "…" : game.name, "end"));
        for (const segment of splitSegments(series.get(game.game_id)?.points || [])) {
          row.append(svg("rect", {x: scale.x(segment[0][0]) - cell / 2, y: y + 6,
            width: cell * segment.length, height: 12, rx: 2,
            fill: ink(game.enabled ? "--s1" : "--s-other"), opacity: 0.67}));
        }
        const x = scale.x(game.peak);
        row.append(svg("line", {x1: x, x2: x, y1: y + 2, y2: y + 21, stroke: ink("--s2"), "stroke-width": 2.5}));
        inspectMark(row, game.name, [
          ["Période", monthLabel(game.first) + " – " + monthLabel(game.last)],
          ["Top 200", n(game.months) + " mois"], ["Pic", monthLabel(game.peak)],
          ["Heures au pic", n(game.peakHours)], ["Heures cumulées", n(game.hours)]
        ]);
        drawing.append(row);
      });
      box.replaceChildren(drawing);
    }
    [modes, volume].forEach(input => input.addEventListener("change", draw));
    register(box, draw);
  }

  function renderShape() {
    const box = $("[data-chart-shape]");
    const points = state.shape.slice().sort((a, b) => b.hours - a.hours);
    if (!points.length) {
      box.append(el("p", "hint", "Aucun cycle disponible."));
      return;
    }
    const maximum = Math.max(1, ...points.flatMap(g => [g.riseMonths, g.halfLifeMonths]));
    const tick = Math.max(1, niceStep(maximum));
    const limit = Math.ceil(maximum / tick) * tick;
    const duration = (value, censored) => (censored ? "au moins " : "") + value + " mois";
    register(box, () => {
      const width = Math.max(260, box.clientWidth);
      const height = Math.min(500, Math.max(310, width * 0.58));
      const x = v => 44 + v / limit * (width - 70);
      const y = v => height - 58 - v / limit * (height - 102);
      const drawing = canvas(width, height, "Montée et demi-vie durable, en mois");
      drawing.append(label(0, 12, "Demi-vie durable (mois)", "start"),
        label(width / 2, height - 5, "Montée jusqu’au pic (mois)"));
      for (let i = 0; i <= limit; i += tick) {
        drawing.append(svg("line", {x1: x(0), x2: x(limit), y1: y(i), y2: y(i), class: "gridline"}),
          svg("line", {y1: y(0), y2: y(limit), x1: x(i), x2: x(i), class: "gridline"}),
          label(19, y(i) + 4, i, "end"), label(x(i), height - 30, i));
      }
      drawing.append(svg("line", {x1: x(0), y1: y(0), x2: x(limit), y2: y(limit), class: "cursor"}));
      for (const game of points) {
        const color = ink(game.enabled ? "--s1" : "--s-other");
        const censored = game.riseCensored || game.halfLifeCensored;
        const mark = svg("circle", {cx: x(game.riseMonths), cy: y(game.halfLifeMonths),
          r: 4 + 13 * Math.sqrt(game.hours / (points[0].hours || 1)),
          fill: censored ? ink("--paper") : color, stroke: color, "stroke-width": 2});
        inspectMark(mark, game.name, [
          ["Montée", duration(game.riseMonths, game.riseCensored)],
          ["Demi-vie durable", duration(game.halfLifeMonths, game.halfLifeCensored)],
          ["Présence après le pic", duration(game.presenceAfterPeakMonths, false)],
          ["Heures cumulées", n(game.hours)]
        ]);
        drawing.append(mark);
      }
      box.replaceChildren(drawing);
    });
  }

  /* ---- comparable peaks ------------------------------------------------- */

  const signals = {
    gtWeb: {name: "GT Web", color: ink("--s3"), lag: "gtWebVsTwitch"},
    gtYoutube: {name: "GT YouTube", color: ink("--s4"), dash: "6 4", lag: "gtYoutubeVsTwitch"},
    twitch: {name: "Twitch", color: ink("--s2")},
    youtube: {name: "Attention YouTube", color: ink("--s1"), lag: "youtubeVsTwitch"},
    composite: {name: "Indice combiné", color: ink("--ink"), opacity: 0.57, weight: 3.5}
  };
  const isReliable = game => game.youtubeReliability?.status === "fiable";
  const youtubeBadge = game => isReliable(game) ? "YouTube fiable"
    : game.youtubeReliability?.status === "provisoire" ? "YouTube provisoire" : "YouTube indisponible";
  const outsideNotice = (game, key) => "Pic hors fenêtre (" + game.peaks[key + "Global"] + ")";
  const signed = value => (value > 0 ? "+" : value < 0 ? "−" : "") + n(Math.abs(value));

  function sourceReadout(games) {
    $("[data-source-total] strong").textContent = n(games.length);
    $("[data-source-three] strong").textContent = n(games.filter(g => g.hasAllThree).length);
    for (const cell of document.querySelectorAll("[data-source-median]")) {
      const values = games.map(g => g.lags[cell.dataset.sourceMedian])
        .filter(value => value != null).sort((a, b) => a - b);
      const size = values.length, mid = Math.floor(size / 2);
      if (size) {
        const median = size % 2 ? values[mid] : (values[mid - 1] + values[mid]) / 2;
        cell.replaceChildren(el("strong", null, signed(median)), " mois");
      } else cell.textContent = "Indisponible";
      cell.append(el("small", null, "n = " + n(size)));
    }
  }

  function peakOverview(box, games, keys) {
    const lag = (game, key) => game.lags[signals[key].lag];
    const rows = games.filter(g => keys.some(k => lag(g, k) != null));
    if (!rows.length) {
      box.replaceChildren(el("p", "hint", "Aucune paire de pics à comparer pour cette sélection."));
      return;
    }
    const width = Math.max(340, box.clientWidth);
    const left = Math.max(140, Math.min(195, width * 0.37)), right = width - 20;
    const max = Math.max(1, ...rows.flatMap(g => keys.map(k => Math.abs(lag(g, k)))));
    const step = [1, 2, 3, 6, 12, 24, 36, 48, 60, 120].find(s =>
      Math.ceil(max / s) <= Math.max(1, Math.floor((right - left) / 90))) || max;
    const limit = Math.ceil(max / step) * step;
    const x = value => left + (value + limit) * (right - left) / (2 * limit);
    const compact = right - left < 300, tickY = compact ? 56 : 37;
    const axis = svg("svg", {viewBox: "0 0 " + width + " " + (tickY + 10),
      class: "offset-axis", "aria-hidden": true});
    axis.append(label(5, tickY, "Jeu", "start"),
      label(left, 16, "← après Twitch", "start"),
      label(x(0), compact ? 34 : 16, "0 = pic Twitch"),
      label(right, 16, "avant Twitch →", "end"));
    const pitch = 46, height = rows.length * pitch;
    const drawing = canvas(width, height, "Écarts de pics en mois. Une valeur positive indique une avance sur Twitch.");
    for (let v = -limit; v <= limit; v += step) {
      axis.append(label(x(v), tickY, signed(v)));
      drawing.append(svg("line", {x1: x(v), x2: x(v), y1: 0, y2: height,
        stroke: ink(v ? "--rule-soft" : "--s2"), "stroke-width": v ? 1 : 2}));
    }
    rows.forEach((game, i) => {
      const y = (i + 0.5) * pitch;
      const row = svg("g", {class: "offset-row"});
      const length = Math.floor((left - 24) / 7);
      const name = game.name.length > length ? game.name.slice(0, length - 1) + "…" : game.name;
      row.append(svg("rect", {x: 0, y: i * pitch, width, height: pitch, class: "heat-row-bg"}),
        label(5, y - 2, name, "start"),
        label(5, y + 13, youtubeBadge(game), "start"));
      const present = keys.filter(k => lag(game, k) != null);
      const positions = present.map(k => x(lag(game, k)));
      const crowded = positions.some((p, j) => positions.slice(j + 1).some(q => Math.abs(p - q) < 12));
      const details = [["Pic Twitch", monthLabel(game.peaks.twitch), signals.twitch.color]];
      const marks = present.map((key, j) => {
        const dx = lag(game, key), cx = positions[j];
        const cy = crowded ? y + (j - (present.length - 1) / 2) * 10 : y;
        const provisional = key === "youtube" && !isReliable(game);
        const color = provisional ? ink("--s-other") : signals[key].color;
        row.append(svg("line", {x1: x(0), x2: cx, y1: cy, y2: cy,
          stroke: color, "stroke-width": 2, opacity: 0.55}));
        details.push([signals[key].name, monthLabel(game.peaks[key]) + " · " + signed(dx) + " mois", color]);
        const attrs = {stroke: color, "stroke-width": 2, fill: provisional ? ink("--paper") : color};
        return key === "gtYoutube"
          ? svg("rect", {...attrs, x: cx - 3, y: cy - 3, width: 6, height: 6,
            transform: "rotate(45 " + cx + " " + cy + ")"})
          : svg("circle", {...attrs, cx, cy, r: 3.7});
      });
      row.append(svg("circle", {cx: x(0), cy: y, r: 3, fill: signals.twitch.color}), ...marks);
      for (const key of keys) {
        if (game.peakOutsideWindow[key]) details.push([signals[key].name, outsideNotice(game, key)]);
      }
      details.push(["Collecte", youtubeBadge(game)]);
      inspectMark(row, game.name, details);
      drawing.append(row);
    });
    box.replaceChildren(axis, drawing);
  }

  function sourceCard(game, keys) {
    const card = el("article", "card");
    const head = el("div", "row");
    const reliable = isReliable(game);
    head.append(el("h3", null, game.name),
      el("span", reliable ? "badge reliable" : "badge", youtubeBadge(game)));
    card.append(head);
    const range = game.window;
    if (range.start && range.end) {
      card.append(el("p", "subtitle", monthLabel(range.start) + " – " + monthLabel(range.end)));
    }
    if (!reliable) card.append(el("p", "reason", "YouTube · " +
      (game.youtubeReliability?.limitingReason || "fiabilité indéterminée")));
    const items = keys.filter(key => game.series[key].length).map(key => ({
      ...signals[key], points: game.series[key], peak: game.peaks[key], peakGuide: true,
      censored: game.peakOutsideWindow[key],
      ...(key === "youtube" && !reliable ? {dash: "3 4", color: ink("--s-other")} : {})
    }));
    const box = el("div", "canvas");
    card.append(box);
    if (items.length) {
      monthlyChart(box, items, {title: game.name + ", indices sur 100", commonWindow: range});
    } else {
      box.append(el("p", "hint", "Aucune observation pour cette sélection."));
    }
    const chips = el("div", "peak-lags");
    for (const [key, title] of [
      ["gtWebVsTwitch", "GT Web / Twitch"], ["gtYoutubeVsTwitch", "GT YT / Twitch"],
      ["youtubeVsTwitch", "YouTube / Twitch"], ["gtYoutubeVsYoutube", "GT YT / YT"]
    ]) {
      const value = game.lags[key];
      if (value == null) continue;
      const chip = el("span", null, title);
      chip.append(el("b", null, signed(value) + " mois"));
      chips.append(chip);
    }
    if (chips.childElementCount) card.append(chips);
    for (const key of ["gtWeb", "gtYoutube"]) {
      if (game.peakOutsideWindow[key]) {
        card.append(el("p", "hint", signals[key].name + " · " + outsideNotice(game, key)));
      }
    }
    if (keys.includes("composite")) {
      const voters = ["gtWeb", "twitch", "youtube"].filter(key => game.peaks[key]);
      const total = new Set(voters.flatMap(key => game.series[key].map(([m]) => m))).size;
      const common = game.series.composite.length;
      const note = common ? common + " mois sur " + total : "aucun mois commun";
      const members = voters.map(key => signals[key].name).join(", ");
      const provisional = common && voters.includes("youtube") && !reliable;
      card.append(el("p", "hint", "Indice combiné · " + note +
        (common ? " (" + members + ")" : "") +
        (provisional ? " · inclut YouTube provisoire" : "")));
    }
    return card;
  }

  function renderSources() {
    const tools = $("[data-source-tools]"), grid = $("[data-source-cards]");
    const search = $("[data-source-search]"), sort = $("[data-source-sort]");
    const composite = $("[data-source-composite]"), overview = $("[data-chart-sources]");
    const all = state.triSource.games;
    let gt = "gtWeb", scope = "all", selected = [], keys = [], cards = new Map();
    register(overview, () => peakOverview(overview, selected, keys));

    function apply() {
      dismiss();
      const query = search.value.trim().toLowerCase();
      selected = all.filter(g => {
        if (!(g.name + " " + g.game_id).toLowerCase().includes(query)) return false;
        if (scope === "three") return g.hasAllThree;
        if (scope === "pair") return g.peaks.gtWeb && g.peaks.twitch;
        if (scope === "reliable") return g.series.youtube.length && isReliable(g);
        return true;
      });
      const rank = g => sort.value === "hours" ? g.hours : g.lags[sort.value] ?? -Infinity;
      selected.sort((a, b) => (sort.value === "name" ? 0 : rank(b) - rank(a))
        || a.name.localeCompare(b.name, "fr"));
      $("[data-source-count]").textContent = selected.length + " sur " + all.length + " jeux";
      sourceReadout(selected);
      $("[data-source-overview]").hidden = !selected.length;
      delete overview.dataset.width;
      grid.replaceChildren(...selected.map(g => cards.get(g.game_id)));
      if (!selected.length) grid.append(el("p", "empty", "Aucun jeu ne correspond aux filtres."));
      requestAnimationFrame(repaintAll);
    }

    function rebuild() {
      for (const card of cards.values()) charts.delete(card.querySelector(".canvas"));
      keys = gt === "both" ? ["gtWeb", "gtYoutube"] : [gt];
      keys.push("youtube");
      const legend = $("[data-source-key]");
      legend.replaceChildren();
      for (const key of [...keys, "provisional"]) {
        const item = el("span", "offset-key " + key, signals[key]?.name || "YouTube provisoire");
        item.style.setProperty("--mark", signals[key]?.color || ink("--s-other"));
        legend.append(item);
      }
      const active = [...keys, "twitch"];
      if (composite.checked) active.push("composite");
      cards = new Map(all.map(game => [game.game_id, sourceCard(game, active)]));
      apply();
    }

    function pills(group, change) {
      const buttons = group.querySelectorAll("button");
      buttons.forEach(button => button.addEventListener("click", () => {
        buttons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
        change(button.value);
      }));
    }
    pills($("[data-source-gt]"), value => { gt = value; rebuild(); });
    pills($("[data-source-scope]"), value => { scope = value; apply(); });
    search.addEventListener("input", apply);
    sort.addEventListener("change", apply);
    composite.addEventListener("change", rebuild);
    tools.hidden = false;
    rebuild();
  }

  /* ---- roster ---------------------------------------------------------- */

  var TEXT_KEYS = ["name", "role", "first", "peak", "reliabilityStatus"];
  var rosterSort = {key: "hours", dir: -1};

  function renderRoster() {
    var body = $("[data-roster]");
    var input = document.querySelector('[data-filter="roster"]');
    var count = document.querySelector('[data-filter-count="roster"]');
    var heads = Array.prototype.slice.call(
      document.querySelectorAll(".roster thead th[data-sort]")
    );
    var maxHours = 0;
    state.games.forEach(function (g) { if ((g.hours || 0) > maxHours) maxHours = g.hours || 0; });

    function selection() {
      var q = ((input && input.value) || "").trim().toLowerCase();
      var list = state.games.filter(function (g) {
        return !q || (g.name || "").toLowerCase().indexOf(q) >= 0
                  || (g.id || "").indexOf(q) >= 0;
      });
      var key = rosterSort.key, dir = rosterSort.dir;
      return list.slice().sort(function (a, b) {
        if (TEXT_KEYS.indexOf(key) >= 0) {
          var x = (a[key] || ""), y = (b[key] || "");
          return x < y ? -dir : x > y ? dir : 0;
        }
        return ((a[key] || 0) - (b[key] || 0)) * dir;
      });
    }

    function row(g) {
      var tr = el("tr");
      tr.dataset.off = g.enabled ? "no" : "yes";

      var name = el("td");
      name.append(el("span", "name", g.name));
      if (!g.enabled) name.append(el("span", "off", "mode seul"));
      tr.append(name);

      tr.append(el("td", null, ROLES[g.role] || g.role));
      tr.append(el("td", "num", n(g.months)));
      tr.append(el("td", null, g.first && g.last ? g.first + " → " + g.last : "—"));
      tr.append(el("td", null, g.peak || "—"));
      tr.append(el("td", "num", g.rank ? "#" + g.rank : "—"));

      var hoursCell = el("td", "num");
      hoursCell.append(document.createTextNode(hours(g.hours || 0) + " h"));
      var bar = el("span", "bar");
      bar.style.width = Math.max(1, Math.round(44 * (g.hours || 0) / (maxHours || 1))) + "px";
      hoursCell.append(bar);
      tr.append(hoursCell);

      tr.append(el("td", "num", n(g.slicesDone) + " / " + n(g.slices)));
      const coverage = el("td", "num", percent(g.viewCoverage));
      const barViews = el("progress");
      barViews.value = g.viewCoverage;
      barViews.setAttribute("aria-label", "Couverture des vues");
      coverage.append(barViews);
      const status = el("td");
      const reliable = g.reliabilityStatus === "fiable";
      status.append(el("span", reliable ? "badge reliable" : "badge",
        reliable ? "Fiable" : g.reliabilityStatus ? "Provisoire" : "n. d."));
      tr.append(coverage, status);
      return tr;
    }

    function paintRows() {
      var list = selection();
      body.replaceChildren.apply(body, list.map(row));
      if (count) {
        count.textContent = list.length === state.games.length
          ? n(list.length) + " entrées"
          : n(list.length) + " sur " + n(state.games.length) + " entrées";
      }
    }

    heads.forEach(function (th) {
      th.replaceChildren(el("button", null, th.textContent));
      th.addEventListener("click", function () {
        var key = th.dataset.sort;
        if (rosterSort.key === key) {
          rosterSort.dir = -rosterSort.dir;
        } else {
          rosterSort.key = key;
          rosterSort.dir = TEXT_KEYS.indexOf(key) >= 0 ? 1 : -1;
        }
        heads.forEach(function (other) { other.removeAttribute("aria-sort"); });
        th.setAttribute("aria-sort", rosterSort.dir > 0 ? "ascending" : "descending");
        paintRows();
      });
    });
    if (input) input.addEventListener("input", paintRows);
    paintRows();
  }

  /* ---- the game x tag matrix -------------------------------------------- */

  /* The matrix is derived from the client exports held under a confidentiality
     agreement, so the server only serves it on an opt-in local run. The tab is
     always there and explains itself when there is nothing to show. */
  var matrix = {payload: null, loading: false, asked: false, tag: null, game: null, order: null};

  var HEAT_STEPS = [0.14, 0.32, 0.52, 0.74, 1];

  function heatOpacity(value, scale) {
    if (!(value > 0) || !scale) return 0;
    var share = Math.min(1, value / scale);
    for (var i = 0; i < HEAT_STEPS.length; i++) {
      if (share <= (i + 1) / HEAT_STEPS.length) return HEAT_STEPS[i];
    }
    return 1;
  }

  function matrixParams() {
    var tag = ($("[data-matrix-tag]").value || "").trim();
    return "?games=" + encodeURIComponent($("[data-matrix-games]").value)
      + "&tags=" + encodeURIComponent($("[data-matrix-tags]").value)
      + (tag ? "&tag=" + encodeURIComponent(tag) : "");
  }

  function loadMatrix() {
    if (!state.genresLocal) {
      matrix.payload = {available: false, reason: "disabled"};
      renderMatrix();
      return;
    }
    if (matrix.loading) return;
    matrix.loading = true;
    var note = $("[data-matrix-count]");
    if (note) note.textContent = "chargement…";
    var reason = $("[data-matrix-reason]");
    if (reason && !matrix.payload) reason.textContent = "Lecture de la matrice locale…";
    fetch("/api/genres/matrix" + matrixParams())
      .then(function (r) { return r.json(); })
      .then(function (payload) {
        matrix.loading = false;
        matrix.payload = payload;
        matrix.game = null;
        matrix.order = null;
        renderMatrix();
      })
      .catch(function (error) {
        matrix.loading = false;
        matrix.payload = {available: false, reason: "network", detail: String(error)};
        renderMatrix();
      });
  }

  var MATRIX_REASONS = {
    disabled: [
      "Cette vue reste locale : le serveur ne la sert pas.",
      "Les deux CSV sources sont des données client sous accord de confidentialité. "
        + "Relancez le serveur en local avec YTC_GENRES_LOCAL=1 pour l'activer ; "
        + "un service déployé ne doit jamais la servir.",
    ],
    missing: [
      "La matrice n'est pas encore construite.",
      "Lancez ytc genres build-matrix (jalon G1). Attendus dans "
        + "data/processed/genres/ : matrix.npz, rows.parquet et cols.parquet.",
    ],
    mismatch: [
      "La matrice et ses étiquettes ne s'accordent pas.",
      "Reconstruisez-la : rows.parquet et cols.parquet doivent décrire exactement "
        + "les lignes et les colonnes de matrix.npz.",
    ],
    unreadable: [
      "La matrice est illisible.",
      "Le fichier attendu est une matrice CSR écrite par scipy.sparse.save_npz.",
    ],
    network: [
      "Le serveur n'a pas répondu.",
      "Rechargez la page ; la vue ne lit rien d'autre que des fichiers locaux.",
    ],
  };

  function renderMatrix() {
    var payload = matrix.payload || {};
    var empty = $("[data-matrix-empty]");
    var body = $("[data-matrix]");

    if (!payload.available) {
      var said = MATRIX_REASONS[payload.reason] || MATRIX_REASONS.unreadable;
      $("[data-matrix-reason]").textContent = said[0];
      var howto = said[1];
      if (payload.detail) howto += " (" + payload.detail + ")";
      if (payload.missing && payload.missing.length) {
        howto += " Manquent : " + payload.missing.join(", ") + ".";
      }
      $("[data-matrix-howto]").textContent = howto;
      empty.hidden = false;
      body.hidden = true;
      return;
    }

    empty.hidden = true;
    body.hidden = false;
    renderMatrixStats(payload);

    var note = $("[data-matrix-count]");
    if (note) {
      note.textContent = payload.games.length + " jeux × " + payload.tags.length
        + " tags, " + n(payload.cells.length) + " cases non nulles";
    }
    renderHeatKey(payload);
    drawHeat();
    renderMatrixDetail();
  }

  function renderMatrixStats(payload) {
    var box = $("[data-matrix-stats]");
    var src = payload.source || {};
    var pairs = [
      ["Jeux retenus", n(src.games)],
      ["Tags en colonnes", n(src.tags)],
      ["Tags par jeu", String(src.tagsPerGame || 0).replace(".", ",")],
      ["Votes médians", n(src.votesMedian)],
    ];
    box.replaceChildren.apply(box, pairs.map(function (pair) {
      var cell = el("div");
      cell.append(el("dt", null, pair[0]), el("dd", null, pair[1]));
      return cell;
    }));
  }

  function renderHeatKey(payload) {
    var box = $("[data-matrix-key]");
    var ramp = el("div", "ramp");
    HEAT_STEPS.forEach(function (step) {
      var cell = el("i");
      cell.style.background = ink("--s1");
      cell.style.opacity = step;
      ramp.append(cell);
    });
    box.replaceChildren(
      el("span", null, "poids TF-IDF faible"),
      ramp,
      el("span", null, "fort (jusqu'à " + String(payload.scale).replace(".", ",") + ")"),
      el("span", "hint", "chaque ligne est de norme 1, les poids d'un jeu sont comparables entre eux")
    );
  }

  function matrixOrder(payload) {
    var mode = $("[data-matrix-sort]").value;
    var order = payload.games.map(function (_, i) { return i; });
    if (mode === "name") {
      order.sort(function (a, b) {
        var x = payload.games[a].name.toLowerCase(), y = payload.games[b].name.toLowerCase();
        return x < y ? -1 : x > y ? 1 : 0;
      });
    } else if (mode === "selected" && matrix.tag !== null) {
      var weight = {};
      payload.cells.forEach(function (c) {
        if (c[1] === matrix.tag) weight[c[0]] = c[2];
      });
      order.sort(function (a, b) { return (weight[b] || 0) - (weight[a] || 0); });
    }
    return order;
  }

  function drawHeat() {
    var payload = matrix.payload;
    var box = $("[data-matrix-heat]");
    if (!payload.games.length || !payload.tags.length) {
      box.replaceChildren(el("p", "note", "Aucun tag ne correspond à ce filtre."));
      return;
    }

    var order = matrixOrder(payload);
    var value = {};
    payload.cells.forEach(function (c) { value[c[0] + ":" + c[1]] = c[2]; });

    var cell = 15, labelW = 168, headH = 104;
    var W = labelW + payload.tags.length * cell + 12;
    var H = headH + order.length * cell + 8;

    var tip = el("div", "tip");
    var s = svg("svg", {viewBox: "0 0 " + W + " " + H, width: W, height: H, role: "img",
      "aria-label": "Matrice de " + order.length + " jeux par " + payload.tags.length
        + " tags, poids TF-IDF"});

    // Tag headers, slanted so long names stay readable; clicking one selects it.
    payload.tags.forEach(function (tag, j) {
      var x = labelW + j * cell + cell / 2;
      var label = svg("text", {x: x, y: headH - 8, class: "heat-label",
        transform: "rotate(-45 " + x + " " + (headH - 8) + ")"});
      label.textContent = tag.tag.length > 22 ? tag.tag.slice(0, 21) + "…" : tag.tag;
      label.setAttribute("data-picked", matrix.tag === j ? "yes" : "no");
      var title = svg("title");
      title.textContent = tag.tag + " — famille " + tag.family + ", présent dans "
        + n(tag.df) + " jeux, idf " + String(tag.idf).replace(".", ",");
      label.append(title);
      label.addEventListener("click", function () {
        matrix.tag = matrix.tag === j ? null : j;
        matrix.game = null;
        drawHeat();
        renderMatrixDetail();
      });
      s.append(label);
    });

    order.forEach(function (gi, rowIndex) {
      var game = payload.games[gi];
      var y = headH + rowIndex * cell;
      var row = svg("g", {class: "heat-row"});
      row.append(svg("rect", {x: 0, y: y, width: W, height: cell, class: "heat-row-bg"}));

      var label = svg("text", {x: labelW - 10, y: y + cell / 2 + 3.5,
        "text-anchor": "end", class: "heat-label"});
      label.textContent = game.name.length > 26 ? game.name.slice(0, 25) + "…" : game.name;
      label.setAttribute("data-picked", matrix.game === gi ? "yes" : "no");
      var gtitle = svg("title");
      gtitle.textContent = game.name + " — appid " + game.appid + ", "
        + n(game.totalVotes) + " votes de tags"
        + (game.releaseDate ? ", sortie " + game.releaseDate : "");
      label.append(gtitle);
      label.addEventListener("click", function () {
        matrix.game = matrix.game === gi ? null : gi;
        matrix.tag = null;
        drawHeat();
        renderMatrixDetail();
      });
      row.append(label);

      payload.tags.forEach(function (tag, j) {
        var v = value[gi + ":" + j] || 0;
        var rect = svg("rect", {x: labelW + j * cell, y: y + 1,
          width: cell - 1, height: cell - 2, class: "heat-cell"});
        rect.style.fill = ink("--s1");
        rect.style.fillOpacity = heatOpacity(v, payload.scale);
        rect.addEventListener("pointerenter", function () {
          tip.replaceChildren(
            el("div", "tip-h", game.name),
            rowOf(tag.tag, v ? String(v).replace(".", ",") : "0"),
            rowOf("famille", tag.family),
            rowOf("tag dans", n(tag.df) + " jeux")
          );
          tip.style.opacity = 1;
          tip.style.left = Math.max(0, Math.min(labelW + j * cell + 18, W - 200)) + "px";
          tip.style.top = Math.max(0, y - 10) + "px";
        });
        row.append(rect);
      });
      s.append(row);
    });

    s.addEventListener("pointerleave", function () { tip.style.opacity = 0; });
    box.replaceChildren(tip, s);
  }

  function rowOf(label, value) {
    var row = el("div", "tip-r");
    row.append(el("span", null, label), el("b", null, value));
    return row;
  }

  /* The detail panel: one game's tag profile, or one tag's heaviest games.
     Both are read from the loaded corner of the matrix, not from the whole
     thing, so they describe what is on screen. */
  function renderMatrixDetail() {
    var payload = matrix.payload;
    var box = $("[data-matrix-detail]");
    if (!payload || (matrix.game === null && matrix.tag === null)) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }

    var items = [];
    var heading, sub;
    if (matrix.game !== null) {
      var game = payload.games[matrix.game];
      heading = game.name;
      sub = "appid " + game.appid + " · " + n(game.totalVotes) + " votes de tags"
        + (game.releaseDate ? " · sortie " + game.releaseDate : "")
        + " — poids parmi les " + payload.tags.length + " tags affichés";
      payload.cells.forEach(function (c) {
        if (c[0] === matrix.game) {
          items.push({label: payload.tags[c[1]].tag, value: c[2]});
        }
      });
    } else {
      var tag = payload.tags[matrix.tag];
      heading = tag.tag;
      sub = "famille " + tag.family + " · présent dans " + n(tag.df) + " jeux · idf "
        + String(tag.idf).replace(".", ",")
        + " — poids parmi les " + payload.games.length + " jeux affichés";
      payload.cells.forEach(function (c) {
        if (c[1] === matrix.tag) {
          items.push({label: payload.games[c[0]].name, value: c[2]});
        }
      });
    }
    items.sort(function (a, b) { return b.value - a.value; });
    items = items.slice(0, 15);

    var top = items.length ? items[0].value : 1;
    var list = el("ol");
    items.forEach(function (item) {
      var li = el("li");
      var meter = el("span", "meter");
      var fill = el("i");
      fill.style.width = Math.max(1, Math.round(100 * item.value / top)) + "%";
      meter.append(fill);
      li.append(el("span", null, item.label), meter,
        el("b", null, String(item.value).replace(".", ",")));
      list.append(li);
    });

    var close = el("button", "close", "Fermer");
    close.type = "button";
    close.addEventListener("click", function () {
      matrix.game = null; matrix.tag = null;
      drawHeat();
      renderMatrixDetail();
    });

    box.replaceChildren(
      el("h3", null, heading),
      el("p", "detail-sub", sub),
      items.length ? list : el("p", "note", "Aucun poids non nul ici."),
      close
    );
    box.hidden = false;
  }

  function wireMatrixControls() {
    var tag = $("[data-matrix-tag]");
    if (!tag) return;  // the tab is not in the page
    var debounce;
    tag.addEventListener("input", function () {
      clearTimeout(debounce);
      debounce = setTimeout(function () { matrix.tag = null; loadMatrix(); }, 280);
    });
    ["[data-matrix-games]", "[data-matrix-tags]"].forEach(function (sel) {
      $(sel).addEventListener("change", function () { matrix.tag = null; loadMatrix(); });
    });
    $("[data-matrix-sort]").addEventListener("change", function () {
      if (matrix.payload && matrix.payload.available) { drawHeat(); }
    });
  }

  /* ---- tabs -------------------------------------------------------------- */

  function tabs() {
    var nav = $("[data-tabs]");
    if (!nav) return;
    var buttons = Array.prototype.slice.call(nav.querySelectorAll('[role="tab"]'));
    if (!buttons.length) return;
    var panels = buttons.map(function (b) {
      return document.getElementById(b.getAttribute("aria-controls"));
    });

    function show(id, focus) {
      dismiss();
      buttons.forEach(function (button, i) {
        var on = button.id === id;
        button.setAttribute("aria-selected", on ? "true" : "false");
        button.tabIndex = on ? 0 : -1;
        if (panels[i]) panels[i].hidden = !on;
      });
      if (id === "t-matrice" && !matrix.asked) { matrix.asked = true; loadMatrix(); }
      if (id === "t-sources" && $("[data-source-tools]").hidden) renderSources();
      // The panel was hidden until now, so its charts could not measure
      // themselves; they draw at the size they actually have.
      repaintAll();
      var button = document.getElementById(id);
      if (focus && button) button.focus();
      if (window.history && history.replaceState) {
        history.replaceState(null, "", "#" + id.slice(2));
      }
    }

    buttons.forEach(function (button, i) {
      button.addEventListener("click", function () { show(button.id, false); });
      button.addEventListener("keydown", function (ev) {
        var next = null;
        if (ev.key === "ArrowRight") next = buttons[(i + 1) % buttons.length];
        else if (ev.key === "ArrowLeft") next = buttons[(i - 1 + buttons.length) % buttons.length];
        else if (ev.key === "Home") next = buttons[0];
        else if (ev.key === "End") next = buttons[buttons.length - 1];
        if (!next) return;
        ev.preventDefault();
        show(next.id, true);
      });
    });

    nav.hidden = false;
    var wanted = "t-" + (location.hash || "").replace(/^#/, "");
    var start = buttons.filter(function (b) { return b.id === wanted; })[0] || buttons[0];
    show(start.id, false);

    window.addEventListener("hashchange", function () {
      var id = "t-" + location.hash.replace(/^#/, "");
      if (buttons.filter(function (b) { return b.id === id; }).length) show(id, false);
    });
  }

  initTheme();
  renderCollection();
  renderTwitch();
  renderCompare();
  renderFranchises();
  renderChrono();
  renderShape();
  renderWho();
  renderRoster();
  wireMatrixControls();
  tabs();
})();
