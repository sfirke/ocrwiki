// Empty the Add form once its submission was queued, so pressing Add again can't file
// the same text twice. After a rejection the form keeps its contents for fixing.
document.addEventListener("htmx:afterSwap", (event) => {
  const results = event.target;
  if (!results || results.id !== "ingest-results") return;
  if (!results.querySelector("tr.outcome-queued")) return;
  const form = document.querySelector("form[data-clear-after-add]");
  if (form) form.reset();
});
