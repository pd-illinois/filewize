import type { AccountInfo } from "@azure/msal-browser";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { SignedInIdentity } from "./SignedInIdentity";

const account: AccountInfo = {
  homeAccountId: "synthetic-home", localAccountId: "synthetic-user", environment: "synthetic",
  tenantId: "synthetic-tenant", username: "test-taxpayer@example.invalid", name: "Synthetic Taxpayer",
};

it("does not claim authentication before an account is available", () => {
  expect(renderToStaticMarkup(<SignedInIdentity account={null} />)).toBe("");
});

it("shows only the current authenticated account name and username as safe text", () => {
  const output = renderToStaticMarkup(<SignedInIdentity account={{ ...account, name: "<script>unsafe</script>" }} />);
  expect(output).toContain("Signed in");
  expect(output).toContain("test-taxpayer@example.invalid");
  expect(output).toContain("&lt;script&gt;unsafe&lt;/script&gt;");
  expect(output).not.toContain("<script>");
});

it("honestly handles partial or missing profile information", () => {
  const partial = renderToStaticMarkup(<SignedInIdentity account={{ ...account, name: undefined }} />);
  expect(partial).toContain(account.username);
  const missing = renderToStaticMarkup(<SignedInIdentity account={{ ...account, name: undefined, username: "" }} />);
  expect(missing).toContain("Signed in");
  expect(missing).toContain("Profile name and email are unavailable.");
});
