if (document.querySelector("[data-refresh]")) {
  setInterval(() => {
    const editing = document.activeElement?.matches("input, textarea, select, button");
    if (!document.hidden && !editing && !document.querySelector("input[type=search]")?.value) {
      window.location.reload();
    }
  }, 12000);
}
window.addEventListener("pageshow", () => {
  for (const box of document.querySelectorAll("[data-bank-attestation]")) {
    box.checked = false;
  }
});
