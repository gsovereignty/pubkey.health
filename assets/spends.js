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
    const cells = [...document.querySelectorAll("#moved [data-window]")];
    const amount = (sats) => `${(sats / 1e8).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} BTC`;

    function totals() {                 // the value moved in the last day, week, month and year: in the mempool or in a block, by when it was moved
      const now = Date.now() / 1000;
      for (const cell of cells) {
        let sats = 0, count = 0;
        for (const row of rows.values()) if (row.moved >= now - cell.dataset.window) { sats += row.sats || 0; count++; }
        cell.querySelector("b").textContent = amount(sats);
        cell.querySelector("small").textContent = `${count.toLocaleString("en-US")} output${count === 1 ? "" : "s"}`;
      }
    }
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
    const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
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
