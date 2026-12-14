const input = document.getElementById("ext-filter-input");
const table = document.getElementById("ext-schedule-table");

if (input && table) {
  const rows = Array.from(table.querySelectorAll("tbody tr"));
  input.addEventListener("input", () => {
    const keyword = input.value.trim().toLowerCase();
    for (const row of rows) {
      const haystack = (row.dataset.search || "").toLowerCase();
      row.hidden = Boolean(keyword) && !haystack.includes(keyword);
    }
  });
}
