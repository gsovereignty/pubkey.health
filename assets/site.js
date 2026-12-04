/* Shared by every page: a tooltip for whatever carries data-tooltip. */
(() => {
  const tip = document.createElement("div");
  tip.className = "tooltip";
  tip.hidden = true;
  document.body.appendChild(tip);
  const show = (element, event) => {
    tip.textContent = element.dataset.tooltip;
    tip.hidden = false;
    const box = tip.getBoundingClientRect();
    tip.style.left = Math.max(4, Math.min(window.innerWidth - box.width - 4, event.clientX - box.width / 2)) + "px";
    tip.style.top = (event.clientY > window.innerHeight - 48 ? event.clientY - box.height - 10 : event.clientY + 14) + "px";
  };
  document.addEventListener("mouseover", (event) => {
    const element = event.target.closest("[data-tooltip]");
    if (element) show(element, event); else tip.hidden = true;
  });
  document.addEventListener("mousemove", (event) => { if (!tip.hidden) show(tip, event); });
  document.addEventListener("scroll", () => { tip.hidden = true; }, { passive: true });
})();
