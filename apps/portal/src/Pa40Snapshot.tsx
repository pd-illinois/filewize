import type { DocumentReview, Pa40Signature } from "./api";

type Pa40Draft = NonNullable<DocumentReview["pa40_draft"]>;
const currency = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", maximumFractionDigits: 0,
});
export const pa40Money = (cents: number) => currency.format(cents / 100);

const NOT_ENTERED = "Not entered";

export function splitName(fullName: string) {
  const parts = fullName.trim().split(/\s+/).filter(Boolean);
  if (parts.length < 2) return { first: "", last: parts[0] ?? "" };
  return { first: parts.slice(0, -1).join(" "), last: parts[parts.length - 1] };
}

export function splitAddress(address: string) {
  const lines = address.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  const last = lines[lines.length - 1] ?? "";
  const match = /^(.*?)[,\s]+([A-Za-z]{2})\s+(\d{5}(?:-\d{4})?)$/.exec(last);
  if (!match) return { line1: lines[0] ?? "", line2: lines.slice(1).join(", "), city: "", state: "", zip: "" };
  if (lines.length > 1) {
    return {
      line1: lines[0], line2: lines.slice(1, -1).join(", "),
      city: match[1].trim(), state: match[2].toUpperCase(), zip: match[3],
    };
  }
  // A one-line address such as "221B Baker Street, London, PA 18042".
  const commaSplit = /^(.*),\s*([^,]+)$/.exec(match[1]);
  if (commaSplit) {
    return { line1: commaSplit[1].trim(), line2: "", city: commaSplit[2].trim(), state: match[2].toUpperCase(), zip: match[3] };
  }
  // W-2 OCR often drops the comma ("221B BAKER STREET LONDON, PA 18042"). Split after the last street suffix.
  const words = match[1].trim().split(/\s+/);
  let cut = -1;
  words.forEach((word, i) => { if (i > 0 && i < words.length - 1 && STREET_SUFFIX.test(word)) cut = i; });
  if (cut > 0) {
    return {
      line1: words.slice(0, cut + 1).join(" "), line2: "",
      city: words.slice(cut + 1).join(" "), state: match[2].toUpperCase(), zip: match[3],
    };
  }
  return { line1: "", line2: "", city: match[1].trim(), state: match[2].toUpperCase(), zip: match[3] };
}

const STREET_SUFFIX = /^(st|street|ave|avenue|rd|road|dr|drive|ln|lane|blvd|boulevard|ct|court|way|pl|place|pike|ter|terrace|cir|circle|hwy|highway|pkwy|parkway|sq|square|alley|trl|trail)\.?$/i;

type Row = readonly [line: string, label: string, value: string];

function LineTable({ caption, rows, highlight }: { caption: string; rows: Row[]; highlight: string[] }) {
  return <table className="pa40-table">
    <caption>{caption}</caption>
    <thead><tr><th scope="col">Line</th><th scope="col">Description</th><th scope="col" className="amount">Amount</th></tr></thead>
    <tbody>{rows.map(([line, label, value]) =>
      <tr key={line} className={highlight.includes(line) ? "key-line" : undefined}>
        <th scope="row">{line}</th><td>{label}</td><td className="amount">{value}</td>
      </tr>)}</tbody>
  </table>;
}

export function maskedSsn(last4?: string | null) {
  return last4 && /^\d{4}$/.test(last4) ? `***-**-${last4}` : "Not read from the W-2";
}

export function Pa40Snapshot({ draft, income, name, address, current, ssnLast4, signed }: {
  draft: Pa40Draft; income?: number | null; name: string; address: string; current: boolean;
  ssnLast4?: string | null; signed?: Pa40Signature;
}) {
  const amount = (cents: number | null | undefined) =>
    !current || cents == null ? "Not calculated" : pa40Money(cents);
  const zero = pa40Money(0);
  const { first, last } = splitName(name);
  const where = splitAddress(address);
  const taxpayer: [string, string][] = [
    ["Last name", last || NOT_ENTERED],
    ["First name / MI", first || NOT_ENTERED],
    ["Social Security number", maskedSsn(ssnLast4)],
    ["First line of address", where.line1 || address.trim() || NOT_ENTERED],
    ["Second line of address", where.line2 || "None"],
    ["City or post office", where.city || NOT_ENTERED],
    ["State / ZIP code", [where.state, where.zip].filter(Boolean).join(" ") || NOT_ENTERED],
    ["Residency status", "R - Pennsylvania resident (full year)"],
    ["Filing status", "S - Single (demo scenario)"],
    ["Extension / Amended return / Farmer", "Not selected"],
    ["Occupation / school district", "Not collected in this demo"],
  ];
  const income1 = amount(income);
  const owed = amount(draft.balance_due_cents);
  const refund = amount(draft.refund_cents);
  const side1: Row[] = [
    ["1a", "Gross compensation", income1],
    ["1b", "Unreimbursed employee business expenses", zero],
    ["1c", "Net compensation (1a minus 1b)", income1],
    ["2", "Interest income", zero],
    ["3", "Dividend and capital gains distributions income", zero],
    ["4", "Net income or loss from a business, profession, or farm", zero],
    ["5", "Net gain or loss from sale, exchange, or disposition of property", zero],
    ["6", "Net income or loss from rents, royalties, patents, or copyrights", zero],
    ["7", "Estate or trust income", zero],
    ["8", "Gambling and lottery winnings", zero],
    ["9", "Total PA taxable income", income1],
    ["10", "Other deductions", zero],
    ["11", "Adjusted PA taxable income (9 minus 10)", income1],
  ];
  const side2: Row[] = [
    ["12", "PA tax liability (line 11 x 3.07%)", amount(draft.tax_liability_cents)],
    ["13", "Total PA tax withheld", amount(draft.total_withheld_cents)],
    ["14", "Credit from your prior-year PA income tax return", zero],
    ["15", "Estimated installment payments", zero],
    ["16", "Extension payment", zero],
    ["17", "Nonresident tax withheld (PA Schedule NRK-1)", zero],
    ["18", "Total estimated payments and credits", zero],
    ["19-21", "Tax Forgiveness Credit (PA Schedule SP)", zero],
    ["22", "Resident credit (PA Schedule G-L or RK-1)", zero],
    ["23", "Total other credits (PA Schedule OC or DC)", zero],
    ["24", "Total payments and credits (13 + 18 + 21 + 22 + 23)", amount(draft.total_withheld_cents)],
    ["25", "Use tax", zero],
    ["26", "Tax due", owed],
    ["27", "Penalties and interest", zero],
    ["28", "Total payment due", owed],
    ["29", "Overpayment", refund],
    ["30", "Refund (check mailed to you)", refund],
    ["31", "Credit to your next-year estimated account", zero],
    ["32-36", "Refund donation lines", zero],
  ];
  return <section className="document-category pa40-snapshot" aria-labelledby="pa40-title">
    <h3 id="pa40-title">{draft.tax_year} Pennsylvania PA-40 draft</h3>
    <p className="hint">Demo only. Not filed with Pennsylvania. Lines follow the official PA-40 order;
      lines with no income in this one-W-2 scenario show {zero}.</p>
    {!current && <p className="hint" role="status">Recalculate to see the amounts for your latest W-2 entries.</p>}
    <table className="pa40-table">
      <caption>Side 1 - Taxpayer information</caption>
      <thead><tr><th scope="col">Field</th><th scope="col">Entry</th></tr></thead>
      <tbody>{taxpayer.map(([label, value]) => <tr key={label}><th scope="row">{label}</th><td>{value}</td></tr>)}</tbody>
    </table>
    <LineTable caption="Side 1 - Income (lines 1a-11)" rows={side1} highlight={["9", "11"]} />
    <LineTable caption="Side 2 - Tax, payments, and refund (lines 12-36)" rows={side2}
      highlight={["12", "13", "28", "30"]} />
    <p className="hint pa40-signature-line">{signed
      ? `Signed electronically (${signed.method === "drawn" ? "drawn" : "typed"}) by ${signed.signed_name} on ${new Date(signed.signed_at).toLocaleDateString()}. Practice signature only.`
      : "Not signed yet. Sign below after you confirm the draft."} Preparer sections are not part of this demo.</p>
  </section>;
}
