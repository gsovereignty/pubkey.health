/* Creation to spend: a circle for each month of creation and year of first spend; size is outputs. */
(() => {
  const data = JSON.parse(document.getElementById("data").textContent);
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const nf = (n, d = 0) => n.toLocaleString("en-US", { maximumFractionDigits: d });
  const btc = (n) => nf(n, 2);                                  // the totals to the satoshi, as the starting data has them
  const dayMonth = (t) => { const d = new Date(t * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`; };
  const date = (t) => { const d = new Date(t * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
  const short = (id, vout) => `${id.slice(0, 8)}…:${vout}`;
  const t = data.totals;
  document.getElementById("stats").innerHTML =
      `<div class="stat"><b>${nf(t.outputs)}</b><span>outputs tracked · ${btc(t.btc)} BTC</span></div>`
    + `<div class="stat"><b>${nf(t.spent)}</b><span>spent at least once · ${btc(t.spent_btc)} BTC</span></div>`
    + `<div class="stat"><b>${nf(t.unspent)}</b><span>never spent · ${btc(t.unspent_btc)} BTC</span></div>`
    + `<div class="stat now"><b>${nf(data.today.n)}</b><span>first spends on ${data.today.label} · ${btc(data.today.btc)} BTC · ${t.pending} more in the mempool</span></div>`;
  document.getElementById("latest").innerHTML = data.pending.map((p) => `<li class="pending"><span class="date">mempool</span>`
      + `<a href="${data.explorer}${p[3]}" target="_blank" rel="noopener">${short(p[3], p[4])}</a><b class="val">${nf(p[2], 2)} BTC</b>`
      + `<span class="dim">mined ${date(p[0])}, never spent until now · <a href="${data.explorer}${p[5]}" target="_blank" rel="noopener">${p[5].slice(0, 12)}…</a></span></li>`).join("")
    + data.latest.slice(0, 6).map((l) => `<li><span class="date">${dayMonth(l[1])}</span>`
      + `<a href="${data.explorer}${l[3]}" target="_blank" rel="noopener">${short(l[3], l[4])}</a><b class="val">${nf(l[2], 2)} BTC</b>`
      + `<span class="dim">mined ${date(l[0])} · <a href="${data.explorer}${l[5]}" target="_blank" rel="noopener">${l[5].slice(0, 12)}…</a></span></li>`).join("");
  const grid = document.getElementById("grid"), detail = document.getElementById("detail");
  let cell = data.cells.reduce((best, k) => (!best || k.n > best.n ? k : best), null);     // the busiest to begin with
  const label = (cy) => (cy === data.neverRow ? "Never" : String(data.firstYear + cy));
  const rowOf = (cy) => (cy === data.neverRow ? 0 : data.neverRow - cy);
  function draw() {
    const w = Math.max(320, grid.clientWidth), padL = 56, padT = 6, rowH = 24, rows = data.neverRow + 1, h = padT + rows * rowH + 24;
    const gw = (w - padL - 8) / data.months, nmax = Math.max(1, ...data.cells.map((k) => k.n)), rmax = Math.min(11.5, gw * 0.46, rowH * 0.46);
    const rad = (n) => Math.max(2.2, rmax * Math.sqrt(n / nmax));
    let labels = "", dots = "", hits = "";
    for (let r = 0; r < rows; r++) labels += `<text class="tick${r === 0 ? " on" : ""}" x="${padL - 10}" y="${(padT + r * rowH + rowH / 2 + 4).toFixed(1)}" text-anchor="end">${label(data.neverRow - r)}</text>`;
    labels += `<text class="tick" x="${(padL + 6 * gw).toFixed(1)}" y="${h - 5}" text-anchor="middle">made in ${data.firstMade}</text>`
      + `<text class="tick" x="${(padL + 18 * gw).toFixed(1)}" y="${h - 5}" text-anchor="middle">made in ${data.firstMade + 1}</text>`;
    data.cells.forEach((k) => {
      const x = (padL + k.cx * gw + gw / 2).toFixed(1), y = (padT + rowOf(k.cy) * rowH + rowH / 2).toFixed(1), r = rad(k.n).toFixed(1);
      dots += `<circle cx="${x}" cy="${y}" r="${r}" fill="${k.cy === data.neverRow ? "var(--never)" : "currentColor"}"/>`;
      if (cell && cell.cx === k.cx && cell.cy === k.cy) dots += `<circle cx="${x}" cy="${y}" r="${(rad(k.n) + 4).toFixed(1)}" fill="none" stroke="var(--fg)" stroke-width="1.5" stroke-opacity="0.85"/>`;
      hits += `<circle class="hit" cx="${x}" cy="${y}" r="${Math.max(11, rad(k.n)).toFixed(1)}" fill="transparent" data-cx="${k.cx}" data-cy="${k.cy}" data-tooltip="made ${MONTHS[k.cx % 12]} ${data.firstMade + Math.floor(k.cx / 12)} · ${k.cy === data.neverRow ? "never spent" : "first spent in " + label(k.cy)}: ${nf(k.n)} outputs · ${nf(k.btc)} BTC"/>`;
    });
    grid.innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="Outputs by month made and year of first spend">`
      + `<line x1="${padL - 5}" x2="${padL - 5}" y1="${padT}" y2="${h - 22}" stroke="var(--line)"/>` + labels + dots + hits + `</svg>`;
  }
  function describe() {
    if (!cell) { detail.innerHTML = `<p>Nothing here yet.</p>`; return; }
    const made = `made ${MONTHS[cell.cx % 12]} ${data.firstMade + Math.floor(cell.cx / 12)}`;
    const when = cell.cy === data.neverRow ? "never spent" : `first spent in ${label(cell.cy)}`;
    detail.innerHTML = `<h3><b>${made}</b> → ${when}</h3><p>${nf(cell.n)} outputs · ${nf(cell.btc)} BTC · ${(cell.n / t.outputs * 100).toFixed(1)}% of the set · largest in this group:</p>`
      + `<ul>${cell.top.map((o) => `<li><b class="val">${nf(o[0], 2)} BTC</b><a class="mono" href="${data.explorer}${o[3]}" target="_blank" rel="noopener" data-tooltip="${o[3]}:${o[4]}">${short(o[3], o[4])}</a><span class="dim">${o[2] ? `spent ${date(o[2])}` : "never spent"}</span></li>`).join("")}</ul>`;
  }
  grid.addEventListener("click", (event) => {
    const hit = event.target.closest("[data-cx]");
    if (!hit) return;
    cell = data.cells.find((k) => k.cx === Number(hit.dataset.cx) && k.cy === Number(hit.dataset.cy));
    draw();
    describe();
  });
  draw();
  describe();
  new ResizeObserver(draw).observe(grid);
})();
