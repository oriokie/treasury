/* Selection totals use minor units, independent of display separators.
   Inputs on each row are server-rendered, unlocalized decimal strings. */
function selectionAmount(rows, currency) {
  let total = 0n;
  for (const row of rows) {
    const value = row.dataset.amount;
    if (!/^-?\d+(\.\d{1,2})?$/.test(value)) return "—";
    const [whole, part = ""] = value.replace("-", "").split(".");
    total += BigInt(whole) * 100n + BigInt(part.padEnd(2, "0"));
  }
  const units = (total / 100n).toLocaleString("en-US");
  return currency + " " + units + "." + String(total % 100n).padStart(2, "0");
}
