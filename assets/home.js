/* The home page: Year panels. The figures are in the page itself; nothing is fetched. */
(() => {
  const data = JSON.parse(document.getElementById("data").textContent);
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const nf = (n, d = 0) => n.toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: d });
  const btc = (n) => nf(n, 2);                                  // the totals to the satoshi, as the starting data has them
  const date = (t) => { const d = new Date(t * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
  const dayMonth = (t) => { const d = new Date(t * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`; };
  const slept = (a, b) => `${((b - a) / 31557600).toFixed(1)} yrs`;
  const page = (o) => data.explorer + o[3];   // an output opens the transaction that made it
  const tx = (id) => data.explorer + id;
  const short = (id, vout) => `${id.slice(0, 8)}…:${vout}`;
  const t = data.totals;
  document.getElementById("stats").innerHTML =
      `<div class="stat"><b>${nf(t.outputs)}</b><span>outputs tracked · ${btc(t.btc)} BTC</span></div>`
    + `<div class="stat"><b>${nf(t.spent)}</b><span>spent at least once · ${btc(t.spent_btc)} BTC</span></div>`
    + `<div class="stat"><b>${nf(t.unspent)}</b><span>never spent · ${btc(t.unspent_btc)} BTC</span></div>`
    + `<div class="stat now"><b>${nf(data.today.n)}</b><span>first spends on ${data.today.label} · ${btc(data.today.btc)} BTC · ${t.pending} more in the mempool</span></div>`;
  const feed = document.getElementById("latest");
  feed.innerHTML = data.pending.map((p) => `<li class="pending"><span class="date">mempool</span>`
      + `<a href="${page(p)}" target="_blank" rel="noopener">${short(p[3], p[4])}</a><b class="val">${nf(p[2], 2)} BTC</b>`
      + `<span class="dim">mined ${date(p[0])}, never spent until now · <a href="${tx(p[5])}" target="_blank" rel="noopener">${p[5].slice(0, 12)}…</a></span></li>`).join("")
    + data.latest.slice(0, 8).map((l) => `<li><span class="date">${dayMonth(l[1])}</span>`
      + `<a href="${page(l)}" target="_blank" rel="noopener">${short(l[3], l[4])}</a><b class="val">${nf(l[2], 2)} BTC</b>`
      + `<span class="dim">mined ${date(l[0])} · slept ${slept(l[0], l[1])} · <a href="${tx(l[5])}" target="_blank" rel="noopener">${l[5].slice(0, 12)}…</a></span></li>`).join("");
  document.getElementById("never").innerHTML = data.never.map((n) => `<li class="wide"><b class="val">${nf(n[0], 2)} BTC</b>`
    + `<a href="${data.explorer}${n[3]}" target="_blank" rel="noopener">${short(n[3], n[4])}</a><span class="dim">mined ${date(n[1])} · block ${nf(n[2])}</span></li>`).join("");
  if (t.flagged) {
    document.getElementById("flagged").hidden = false;
    document.getElementById("flagged").textContent = `${t.flagged} output${t.flagged === 1 ? "" : "s"} flagged: the servers disagree, or what they say does not hold. Nothing is published as settled for them.`;
  }
  const years = document.getElementById("years");
  let mode = "n";
  function drawYears() {
    years.innerHTML = data.years.map((y) => {
      const vals = mode === "n" ? y.m : y.mb;
      const max = Math.max(1, ...vals);
      const bars = vals.map((v, i) => `<rect x="${i * 11}" y="${(60 - (v / max) * 56).toFixed(1)}" width="8" height="${((v / max) * 56).toFixed(1)}" rx="1.5" fill="currentColor" data-tooltip="${MONTHS[i]} ${y.y}: ${nf(v, mode === "n" ? 0 : 2)} ${mode === "n" ? "outputs" : "BTC"}"/>`).join("");
      return `<figure class="yp${y.y === data.lastYear ? " now" : ""}"><figcaption><b>${y.y}${y.y === data.lastYear ? " so far" : ""}</b><span>${nf(mode === "n" ? y.n : y.btc)}</span></figcaption>`
        + `<svg viewBox="0 0 132 60" height="56" role="img" aria-label="${y.y}: ${nf(y.n)} first spends">${bars}</svg></figure>`;
    }).join("");
  }
  document.querySelectorAll(".seg button").forEach((button) => button.addEventListener("click", () => {
    mode = button.dataset.mode;
    document.querySelectorAll(".seg button").forEach((x) => x.setAttribute("aria-pressed", String(x === button)));
    drawYears();
  }));
  function drawSleep() {
    const el = document.getElementById("sleep");
    const w = Math.max(320, el.clientWidth), h = 200, padL = 48, padT = 18, plotH = h - padT - 30, slots = data.slots;
    const gw = (w - padL - 10) / slots, bw = Math.min(15, gw * 0.37), max = Math.max(1, ...data.sleep.map((s) => s.n), ...data.ages.map((s) => s.n));
    let out = "";
    for (let d = 0; d < slots; d++) {
      const x = padL + d * gw + (gw - bw * 2 - 2) / 2;
      const s = (data.sleep.find((v) => v.yr === d) || { n: 0 }).n, n = (data.ages.find((v) => v.yr === d) || { n: 0 }).n;
      const hs = (s / max) * plotH, hn = (n / max) * plotH, top = Math.max(hs, hn);
      if (s) out += `<rect x="${x.toFixed(1)}" y="${(padT + plotH - hs).toFixed(1)}" width="${bw.toFixed(1)}" height="${hs.toFixed(1)}" rx="2" fill="var(--accent)" data-tooltip="spent after ${d} year${d === 1 ? "" : "s"}: ${nf(s)} outputs"/>`;
      if (n) out += `<rect x="${(x + bw + 2).toFixed(1)}" y="${(padT + plotH - hn).toFixed(1)}" width="${bw.toFixed(1)}" height="${hn.toFixed(1)}" rx="2" fill="var(--never)" data-tooltip="never spent, ${d} years old: ${nf(n)} outputs"/>`;
      if (Math.max(s, n) / max > 0.08) out += `<text x="${(x + bw + 1).toFixed(1)}" y="${(padT + plotH - top - 5).toFixed(1)}" text-anchor="middle">${nf(Math.max(s, n))}</text>`;
      const every = gw >= 24 ? 1 : gw >= 13 ? 3 : 6;
      if (d % every === 0 || d === slots - 1) out += `<text class="tick" x="${(x + bw + 1).toFixed(1)}" y="${h - 9}" text-anchor="middle">${d}</text>`;
    }
    out += `<text class="tick" x="${padL - 8}" y="${padT + 4}" text-anchor="end">${nf(max)}</text>`
      + `<line x1="${padL - 4}" x2="${padL - 4}" y1="${padT - 6}" y2="${padT + plotH}" stroke="var(--line)"/>`
      + `<line x1="${padL - 4}" x2="${w - 10}" y1="${padT + plotH}" y2="${padT + plotH}" stroke="var(--line)"/>`;
    el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="Years between creation and first spend">${out}</svg>`;
  }
  drawYears();
  drawSleep();
  new ResizeObserver(drawSleep).observe(document.getElementById("sleep"));
})();
