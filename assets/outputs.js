/* Outputs: every output, filtered in the browser out of one file; an address goes straight to its page. */
(() => {
  const data = JSON.parse(document.getElementById("data").textContent);
  const nf = (n, d = 0) => n.toLocaleString("en-US", { maximumFractionDigits: d });
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const date = (t) => { const d = new Date(t * 1000); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
  const status = { spent: "spent", unspent: "never spent", mempool: "in the mempool", flagged: "flagged" };
  const go = document.getElementById("go"), table = document.getElementById("rows"), more = document.getElementById("more");
  const counts = document.getElementById("counts"), made = document.getElementById("made"), state = document.getElementById("state");
  let shown = 0;
  function row(o) {
    const tr = document.createElement("tr");
    if (o[4] === "mempool" || o[4] === "flagged") tr.className = "pending";
    tr.innerHTML = `<td><a href="o/${o[0]}.html" data-tooltip="${o[0]}">${o[0]}</a></td><td class="r">${nf(o[1] / 1e8, 2)}</td>`
      + `<td>${o[2]} · ${date(o[3])}</td><td>${o[4] === "spent" ? `${o[5]} · ${date(o[6])}` : status[o[4]]}</td>`;
    return tr;
  }
  function find() {
    const needle = go.value.trim().toLowerCase();
    if (/^[13][a-km-zA-HJ-NP-Z1-9]{25,34}$/.test(needle)) { location.href = `o/${needle}.html`; return; }
    table.innerHTML = "";
    shown = 0;
    more.hidden = true;
    if (!needle) { counts.textContent = "Type an address, or the first characters of one."; return; }
    const hits = data.outputs.filter((o) => o[0].toLowerCase().startsWith(needle));
    counts.textContent = `${nf(hits.length)} output${hits.length === 1 ? "" : "s"} on addresses that begin so`;
    if (hits.length === 1) { location.href = `o/${hits[0][0]}.html`; return; }
    table.appendChild(row(hits[0]));
    shown = 1;
  }
  function list(reset) {
    const want = state.value, year = made.value;
    if (reset) { table.innerHTML = ""; shown = 0; }
    const PAGE = 200;
    let added = 0;
    for (let i = shown; i < data.outputs.length && added < PAGE; i++) {
      const o = data.outputs[i];
      if ((want === "all" || o[4] === want) && (year === "all" || new Date(o[3] * 1000).getUTCFullYear() === Number(year))) { table.appendChild(row(o)); added++; }
      shown = i + 1;
    }
    more.hidden = shown >= data.outputs.length;
    more.textContent = "More";
  }
  go.addEventListener("input", find);
  go.addEventListener("change", find);
  more.addEventListener("click", () => list(false));
  [made, state].forEach((select) => select.addEventListener("change", () => list(true)));
  counts.textContent = `${nf(data.totals.outputs)} outputs. Type an address to open its page, or pick a year made and a state.`;
  list(true);
})();
