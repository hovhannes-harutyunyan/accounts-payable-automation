const worksheet = document.getElementById("worksheet");
worksheet.addEventListener("submit", (event) => {
  event.preventDefault();
  const packet = {invoice_hash: document.getElementById("source-invoice").value,
    thread: JSON.parse(document.getElementById("source-thread").value), disposition: "reconciled",
    reference: worksheet.elements.reference.value.trim(), documents: {}};
  for (const group of worksheet.querySelectorAll("fieldset")) {
    const disposition = group.querySelector("[name=disposition]").value;
    const terms = Object.fromEntries([...group.querySelectorAll("[data-term]")].map(input => [input.dataset.term, input.value.trim()]));
    const reason = group.querySelector("[name=reason]").value.trim();
    const mandate = Number(group.querySelector("[name=mandate]").value);
    if ((disposition === "irrelevant" && !reason) ||
        (disposition === "verified" && (!mandate || Object.values(terms).some(value => !value)))) {
      alert("Complete the verified terms and mandate, or document why this attachment is unrelated.");
      return;
    }
    packet.documents[group.dataset.document] = disposition === "verified" ? {disposition, mandate_id: mandate, terms} : {disposition, reason};
  }
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(packet, null, 2)], {type: "application/json"}));
  link.download = worksheet.dataset.name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});
