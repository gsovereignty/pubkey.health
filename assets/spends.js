/* The home page: every first spend, one to a line, the latest first.

Each line says the day the output was created ("dormant since 16 Dec 2009") and how long ago it was moved, in round relative time, and links the spending transaction on
mempool.space. What the page carries is written into it last of all (build_site.spend_list) and drawn a few hundred lines at a time as the page is
scrolled, starting as soon as the lines have arrived and not when the whole page has; what the page's own watching finds (live.js) is added as it comes. Spends still in the mempool are not in the list: they are in a box of
their own above it, hidden while there are none.
*/
(() => {
  "use strict";
  // drawn as soon as the lines have arrived: the page calls this straight after them, before the larger watch list that follows has come in;
  // and, failing that, once the page is whole
  let begun = false;
  const begin = () => {
    const carried = document.getElementById("lines");
    if (begun || !carried) return;
    begun = true;
    start(JSON.parse(document.getElementById("data").textContent), JSON.parse(carried.textContent));
  };
  window.sleepingLines = begin;
  document.addEventListener("DOMContentLoaded", begin);

  function start(data, carried) {
    const FIRST = 300, MORE = 1000;     // lines drawn to begin with, and each time the end of them comes into view
    const MINUTE = 60, HOUR = 3600, DAY = 86400, MONTH = 365.25 * DAY / 12, YEAR = 365.25 * DAY;
    const list = document.getElementById("spends"), end = document.getElementById("more");
    const box = document.getElementById("pending"), waiting = document.getElementById("unconfirmed");
    const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const amount = (sats) => `${(sats / 1e8).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} BTC`;
    const whole = (btc) => btc.toLocaleString("en-US", { maximumFractionDigits: 0 });
    const plural = (n, word) => `${n.toLocaleString("en-US")} ${word}${n === 1 ? "" : "s"}`;

    // the value moved in each of the last twelve months (UTC), this one so far: in the mempool or in a block, by when it was moved
    const chartBox = document.getElementById("mchart"), table = document.getElementById("mtable");
    const total = document.getElementById("moved-total"), outputs = document.getElementById("moved-count");
    const tip = document.createElement("div");
    tip.className = "tooltip";
    tip.hidden = true;
    (chartBox.closest(".sc") || document.body).appendChild(tip);   // inside the site's styles
    let chartWas = "";
    function nice(value) {              // the axis's top: a round number at or above the largest month, its half round too
      if (value <= 0) return 1;
      const power = 10 ** Math.floor(Math.log10(value));
      return [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((m) => m * power >= value) * power;
    }
    function totals() {
      const now = new Date(), year = now.getUTCFullYear(), month = now.getUTCMonth();
      const months = Array.from({ length: 12 }, (_, i) => {
        const at = new Date(Date.UTC(year, month - 11 + i, 1));
        return { from: at / 1000, to: Date.UTC(at.getUTCFullYear(), at.getUTCMonth() + 1, 1) / 1000,
                 name: MONTHS[at.getUTCMonth()], year: at.getUTCFullYear(), sats: 0, n: 0, now: i === 11 };
      });
      for (const row of rows.values()) {
        if (row.moved < months[0].from) continue;
        const m = months.find((each) => row.moved >= each.from && row.moved < each.to);
        if (m) { m.sats += row.sats || 0; m.n++; }
      }
      const sats = months.reduce((sum, m) => sum + m.sats, 0), n = months.reduce((sum, m) => sum + m.n, 0);
      const said = JSON.stringify(months.map((m) => [m.from, m.sats, m.n]));
      if (said === chartWas) return;
      chartWas = said;
      total.textContent = amount(sats);
      outputs.textContent = plural(n, "output");
      const top = nice(Math.max(...months.map((m) => m.sats / 1e8)));
      const biggest = months.reduce((best, m) => (m.sats > best.sats ? m : best), months[0]);
      const label = (m) => `${m.name} ${m.year}${m.now ? " so far" : ""}: ${amount(m.sats)} · ${plural(m.n, "output")}`;
      chartBox.innerHTML = `<div class="axis">${[top, top / 2, 0].map((v) => `<span>${whole(v)}</span>`).join("")}</div>`
        + `<div class="plot"><i class="grid" style="bottom:50%"></i><i class="grid" style="bottom:100%"></i>`
        + months.map((m, i) => {
          const btc = m.sats / 1e8, height = (100 * btc) / top;
          const shown = m.sats > 0 && (m === biggest || m.now);          // a value on the largest month and on this one, no more
          return `<div class="col${m.now ? " now" : ""}" data-i="${i}">`
            + (shown ? `<b class="val" style="bottom:${height}%">${whole(btc)}</b>` : "")
            + `<i class="bar" style="height:${height}%"></i></div>`;
        }).join("") + "</div>"
        + `<div class="months">${months.map((m, i) => `<span>${m.name[0]}<em>${m.name.slice(1)}</em>${i === 0 || m.name === "Jan" ? `<small>${m.year}</small>` : ""}</span>`).join("")}</div>`;
      chartBox.labels = months.map(label);
      table.innerHTML = "<caption>BTC moved per month, the last twelve months (UTC)</caption><tr><th>Month</th><th>BTC</th><th>Outputs</th></tr>"
        + months.map((m) => `<tr><td>${m.name} ${m.year}${m.now ? " (so far)" : ""}</td><td>${(m.sats / 1e8).toFixed(2)}</td><td>${m.n}</td></tr>`).join("");
    }
    const point = (col) => {            // the tooltip over a month: hovered, or tapped
      if (!col) { tip.hidden = true; return; }
      tip.textContent = chartBox.labels[col.dataset.i];
      tip.hidden = false;
      const box = col.getBoundingClientRect(), width = tip.offsetWidth;
      tip.style.left = `${Math.max(8, Math.min(window.innerWidth - width - 8, box.left + box.width / 2 - width / 2))}px`;
      tip.style.top = `${Math.max(8, box.top - tip.offsetHeight - 6)}px`;
    };
    chartBox.addEventListener("pointerover", (event) => point(event.target.closest(".col")));
    chartBox.addEventListener("pointerleave", () => point(null));
    chartBox.addEventListener("click", (event) => point(event.target.closest(".col")));   // a tap, on a phone
    window.addEventListener("scroll", () => point(null), { passive: true });
    const rows = new Map();              // output → { made, moved, sats, key, tx, mempool }
    let order = [], drawn = 0, target = FIRST;

    for (const [made, moved, sats, key, tx] of carried) rows.set(key, { made, moved, sats, key, tx, mempool: false });   // the page carries spends in a block only

    function ago(seconds) {             // "just now", "5 minutes ago", "3 hours ago", "2 days ago", "7 months ago", "17 years ago"
      const s = Math.max(0, seconds);
      if (s < 45) return "just now";
      for (const [size, name] of [[YEAR, "year"], [MONTH, "month"], [DAY, "day"], [HOUR, "hour"], [MINUTE, "minute"]]) {
        if (s >= size * 0.85) { const n = Math.round(s / size); return `${n} ${name}${n === 1 ? "" : "s"} ago`; }
      }
      return `${Math.round(s)} seconds ago`;
    }
    const day = (at) => { const d = new Date(at * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
    const when = (word, at) => (at ? `<span class="t" data-at="${at}" data-word="${word}">${word} ${ago(Date.now() / 1000 - at)}</span>`
                                   : '<span class="t">—</span>');
    const line = (row) => {
      const btc = row.sats == null ? "" : amount(row.sats);
      return `<li${row.mempool ? ' class="mempool"' : ""}><b class="val">${btc}</b>`
        + (row.made ? `<span class="t">dormant since ${day(row.made)}</span>` : '<span class="t">—</span>')
        + `<span class="m">${when("moved", row.moved)}<a class="go" href="${data.explorer}${row.tx}" target="_blank" rel="noopener"`
        + ` title="The spending transaction on mempool.space" aria-label="The spending transaction on mempool.space">↗</a></span></li>`;
    };

    function render() {                 // the mempool in its box, the rest the latest moved first: drawn again as far as it was drawn
      const all = [...rows.values()].sort((x, y) => y.moved - x.moved);
      const pending = all.filter((row) => row.mempool);
      waiting.innerHTML = pending.map(line).join("");
      box.hidden = !pending.length;
      order = all.filter((row) => !row.mempool);
      list.innerHTML = "";
      for (drawn = 0; drawn < Math.min(target, order.length); drawn++) list.insertAdjacentHTML("beforeend", line(order[drawn]));
      end.hidden = drawn >= order.length;
      totals();
    }
    new IntersectionObserver(() => {    // the end of the lines comes into view: the next thousand
      if (drawn >= order.length) return;
      target = drawn + MORE;
      for (; drawn < Math.min(target, order.length); drawn++) list.insertAdjacentHTML("beforeend", line(order[drawn]));
      end.hidden = drawn >= order.length;
    }).observe(end);
    const narrow = window.matchMedia("(max-width:900px)");          // on a narrow screen the whole row opens the spend, not only its small link
    document.addEventListener("click", (event) => {
      const li = event.target.closest(".spends li");
      if (!li || !narrow.matches || event.target.closest("a")) return;
      const link = li.querySelector("a.go");
      if (link) window.open(link.href, "_blank", "noopener");
    });
    const menus = document.querySelectorAll(".shell details");   // one of the head's menus open at a time
    for (const menu of menus) menu.addEventListener("toggle", () => { if (menu.open) for (const other of menus) if (other !== menu) other.open = false; });
    const top = document.getElementById("totop");
    const lift = () => { top.hidden = window.scrollY < 600; };       // back to the top: shown once the page is scrolled well down
    window.addEventListener("scroll", lift, { passive: true });
    lift();
    setInterval(() => {                 // the lines say how long ago: said again as time passes
      const now = Date.now() / 1000;
      for (const cell of document.querySelectorAll(".spends [data-at]")) cell.textContent = `${cell.dataset.word} ${ago(now - cell.dataset.at)}`;
      totals();
    }, 60000);

    // what the page's own watching finds, and how far it has got
    window.sleepingSpends = {
      add(items) {
        let changed = false;
        for (const item of items) {
          const have = rows.get(item.key);
          if (have) {                    // seen in the mempool already: the same spend again is nothing new, in a block it is moved
            if (have.mempool && (item.mempool ? item.tx !== have.tx : true)) {
              Object.assign(have, item, { made: item.made || have.made, sats: item.sats ?? have.sats, mempool: item.mempool });
              changed = true;
            }
            continue;
          }
          rows.set(item.key, Object.assign({}, item));
          changed = true;
        }
        if (changed) render();
      },
      gone(key) {                       // the tracker last saw it spent in the mempool, and the servers no longer show a spend of it
        if (rows.delete(key)) render();
      },
      state(text) {
        const place = document.getElementById("watching");
        place.textContent = text;
        place.hidden = !text;
      }
    };
    render();
  }
})();
