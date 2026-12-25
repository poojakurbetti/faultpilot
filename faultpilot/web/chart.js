// Shared by the console and the HTML reports. Two stacked charts on one time
// axis (never a dual axis), the fault window shaded, the SLO as a dashed line.
const FP = {
  esc: (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]),
  pct: (v) => v == null ? '–' : (v * 100).toFixed(v > 0 && v < 0.1 ? 1 : 0) + '%',
  ms: (v) => v == null ? '–' : Math.round(v).toLocaleString('en-US') + ' ms',
  badge: (v) => `<span class="badge ${FP.esc(v)}">${({ HELD: '✓', BROKE: '✕', ABORTED: '■', ERROR: '!', INCONCLUSIVE: '?' })[v] || ''} ${FP.esc(v)}</span>`,

  chart(el, { series, marks = {}, slo = {}, span }) {
    const W = Math.max(320, el.clientWidth || 720), L = 68, R = 14, H = 112, T = 36, GAP = 26;
    const end = Math.max(span || 0, series.length ? series[series.length - 1].t + 1 : 10);
    const x = (t) => L + (t / end) * (W - L - R);
    const nice = (v) => { const p = 10 ** Math.floor(Math.log10(v)); return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= v); };
    const rows = [
      { key: 'error_rate', title: 'Failed requests', fmt: FP.pct, limit: slo.max_error_rate, max: 1 },
      { key: 'p95_ms', title: 'p95 latency', fmt: FP.ms, limit: slo.p95_ms,
        max: nice(Math.max(1, (slo.p95_ms || 0) * 1.25, ...series.map((d) => d.p95_ms || 0))) },
    ];
    const total = rows.length * (H + T) + GAP;
    let s = `<svg viewBox="0 0 ${W} ${total}" width="100%" height="${total}" role="img" aria-label="Failed requests and p95 latency over time">`;
    rows.forEach((r, i) => {
      const top = i * (H + T) + T, y = (v) => top + H - (Math.min(v, r.max) / r.max) * H;
      r.y = y;
      if (marks.inject != null) {
        const a = x(marks.inject), b = x(Math.min(end, marks.revert ?? (series.length ? series[series.length - 1].t + 1 : end)));
        s += `<rect class="band" x="${a}" y="${top}" width="${Math.max(0, b - a)}" height="${H}"/>`;
        if (!i) s += `<text class="tick" x="${a + 6}" y="${top + 13}">fault active</text>`;
      }
      s += `<text class="title" x="${L}" y="${top - 9}">${r.title}</text>`;
      [0, 0.5, 1].forEach((f) => {
        s += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(f * r.max)}" y2="${y(f * r.max)}"/>` +
          `<text class="tick" text-anchor="end" x="${L - 7}" y="${y(f * r.max) + 4}">${r.fmt(f * r.max)}</text>`;
      });
      if (r.limit != null) {
        s += `<line class="limit" x1="${L}" x2="${W - R}" y1="${y(r.limit)}" y2="${y(r.limit)}"/>` +
          `<text class="tick" text-anchor="end" x="${W - R}" y="${y(r.limit) - 5}">SLO ${r.fmt(r.limit)}</text>`;
      }
      const pts = series.filter((d) => d[r.key] != null);
      s += `<path class="line" d="${pts.map((d, j) => `${j ? 'L' : 'M'}${x(d.t + 0.5).toFixed(1)},${y(d[r.key]).toFixed(1)}`).join('')}"/>`;
    });
    const step = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600].find((v) => end / v <= 8) || 1200;
    for (let t = 0; t <= end; t += step) s += `<text class="tick" text-anchor="middle" x="${x(t)}" y="${total - 6}">${t}s</text>`;
    s += `<line class="cross" y1="${T}" y2="${total - GAP}" visibility="hidden"/></svg><div class="tip" hidden></div>`;
    el.classList.add('chart');
    el.innerHTML = s;
    const svg = el.querySelector('svg'), cross = el.querySelector('.cross'), tip = el.querySelector('.tip');
    svg.onpointerleave = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); };
    svg.onpointermove = (e) => {
      if (!series.length) return;
      const box = svg.getBoundingClientRect(), t = ((e.clientX - box.left) * (W / box.width) - L) / (W - L - R) * end - 0.5;
      const d = series.reduce((a, b) => Math.abs(b.t - t) < Math.abs(a.t - t) ? b : a), px = x(d.t + 0.5);
      cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
      tip.hidden = false;
      tip.innerHTML = `<b>${d.t}s</b><br>${FP.pct(d.error_rate)} failed<br>p95 ${FP.ms(d.p95_ms)}<br>${d.requests} requests`;
      const left = px * (box.width / W);
      tip.style.left = `${left > box.width - 150 ? left - 140 : left + 12}px`;
    };
  },

  result(el, r) {
    const p = r.phases || {}, e = r.experiment;
    const cell = (s) => s ? `<td>${s.requests}</td><td>${FP.pct(s.error_rate)}</td><td>${FP.ms(s.p50_ms)}</td><td>${FP.ms(s.p95_ms)}</td>` : '<td colspan="4">–</td>';
    const row = (n, s) => s ? `<tr><th>${n}</th>${cell(s)}</tr>` : '';
    el.innerHTML = `
      <header class="rhead">${FP.badge(r.verdict)}<h2>${FP.esc(e.name)}</h2></header>
      <p class="headline">${FP.esc(r.headline)}</p>
      ${e.hypothesis ? `<p class="muted">Hypothesis: ${FP.esc(e.hypothesis)}</p>` : ''}
      ${r.reasons.length && r.reasons[0] !== r.headline ? `<ul>${r.reasons.map((x) => `<li>${FP.esc(x)}</li>`).join('')}</ul>` : ''}
      ${r.series.length ? '<div class="plot"></div>' : ''}
      ${Object.keys(p).length ? `<div class="scroll"><table><thead><tr><th>Phase</th><th>Requests</th><th>Failed</th><th>p50</th><th>p95</th></tr></thead><tbody>
        ${row('Baseline', p.baseline)}${row('Fault', p.fault)}${row('Recovery', p.recovery)}</tbody></table></div>` : ''}
      ${r.endpoints ? `<h3>During the fault, by endpoint</h3><div class="scroll"><table><thead><tr><th>Endpoint</th><th>Requests</th><th>Failed</th><th>p50</th><th>p95</th><th></th></tr></thead><tbody>
        ${Object.entries(r.endpoints).map(([n, v]) => `<tr><th>${FP.esc(n)}</th>${cell(v.fault)}<td>${v.affected ? 'outside limits' : 'ok'}</td></tr>`).join('')}</tbody></table></div>` : ''}
      ${r.recovery_s != null ? `<p>Back within the SLO ${r.recovery_s ? `${r.recovery_s}s after the fault was undone` : 'as soon as the fault was undone'}.</p>` : ''}
      ${Object.entries(r.evidence || {}).some(([, v]) => v.error || v.changes.length) ? `<h3>What changed inside the system</h3>${Object.entries(r.evidence).map(([n, v]) => v.error ? `<p class="muted">${FP.esc(n)}: could not be read (${FP.esc(v.error)})</p>` : v.changes.map((c) => `<p>${FP.esc(n)}: ${FP.esc(c.text)}</p>`).join('')).join('')}` : ''}
      ${r.explanation ? `<h3>Explanation from ${FP.esc(r.explained_by)}</h3><p class="pre">${FP.esc(r.explanation)}</p>` : ''}
      ${r.advice ? `<h3>Usual fix</h3><p>${FP.esc(r.advice)}</p>` : ''}
      ${(r.notes || []).map((n) => `<p class="muted">${FP.esc(n)}</p>`).join('')}
      ${r.series.length ? `<details><summary>Per-second data</summary><div class="scroll"><table><thead><tr><th>Second</th><th>Requests</th><th>Failed</th><th>p95</th></tr></thead><tbody>
        ${r.series.map((d) => `<tr><th>${d.t}</th><td>${d.requests}</td><td>${FP.pct(d.error_rate)}</td><td>${FP.ms(d.p95_ms)}</td></tr>`).join('')}</tbody></table></div></details>` : ''}`;
    const plot = el.querySelector('.plot');
    if (plot) FP.chart(plot, { series: r.series, marks: r.marks, slo: r.slo });
  },
};
