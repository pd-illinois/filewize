import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./auth", () => ({ accessToken: vi.fn(async () => "synthetic-unit-test-token") }));
import { downloadClaimDocument, getSubmittedClaim, listCases, refundCents, submitFiling, uploadDocument } from "./api";

describe("filing amounts", () => {
  it("uses integer cents without floating point rounding errors", () => {
    expect(refundCents("1200.01")).toBe(120001);
    expect(refundCents("0.29")).toBe(29);
    expect(refundCents("1.2")).toBe(120);
  });
  it.each(["-1", "NaN", "1.999", "1e3", "1000000.01", ""])("rejects invalid %s", (value) => {
    expect(() => refundCents(value)).toThrow();
  });
});

describe("case service boundary", () => {
  beforeEach(() => vi.restoreAllMocks());
  it("preserves the caller's retry key and authorized request", async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ case_id: "synthetic-case" })));
    vi.stubGlobal("fetch", fetch);
    const filing = {
      schema_version: "1" as const, synthetic: true as const,
      synthetic_reference: "SYN-TEST-001", tax_year: 2025, requested_refund_cents: 0,
      simulation_scenario: "unavailable" as const,
      documents: ["w2-reference", "pa40-reference", "license-reference"],
    };
    await submitFiling(filing, "same-submission-key");
    await submitFiling(filing, "same-submission-key");
    expect(fetch.mock.calls[0]).toEqual(fetch.mock.calls[1]);
  });
  it("does not convert outages into empty case lists", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network unavailable"); }));
    await expect(listCases()).rejects.toThrow("unreachable");
  });
  it("does not render untrusted server details", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
      error: { code: "unknown", detail: "restricted internal content" },
    }), { status: 503 })));
    await expect(listCases()).rejects.toThrow("The case request failed (503)");
  });
  it("authenticates submitted-detail and binary document requests without using public URLs", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response("%PDF-1.7\nsample-download", { headers: { "Content-Type": "application/pdf" } }));
    vi.stubGlobal("fetch", fetch);
    const document = await downloadClaimDocument("case-one", "document-one");
    expect(await document.text()).toContain("%PDF-1.7");
    expect(fetch.mock.calls[0][0]).toContain("/api/v1/cases/case-one/documents/document-one");
    expect(fetch.mock.calls[0][1]?.headers).toMatchObject({ Authorization: "Bearer synthetic-unit-test-token" });
    fetch.mockResolvedValueOnce(new Response(JSON.stringify({ case_id: "case-one" })));
    await getSubmittedClaim("case-one");
    expect(fetch.mock.calls[1][0]).toContain("/api/v1/cases/case-one/submission");
    fetch.mockResolvedValueOnce(new Response(JSON.stringify({ error: { code: "document_not_found" } }), { status: 404 }));
    await expect(downloadClaimDocument("case-one", "document-one")).rejects.toThrow("unavailable");
  });
  it("uploads file bytes with authorization and a stable retry key, without sending the filename", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response(JSON.stringify({ document_id: "synthetic-document" })));
    vi.stubGlobal("fetch", fetch);
    const file = new File(["%PDF-1.7\nsynthetic-only"], "sample-w2.pdf", { type: "application/pdf" });
    await uploadDocument("w2", file, "application/pdf", "same-upload-key");
    const [url, options] = fetch.mock.calls[0];
    if (!options) throw new Error("Missing upload request");
    expect(url).toContain("/api/v1/documents/w2");
    expect(options.body).toBe(file);
    expect(options.headers).toMatchObject({
      "Content-Type": "application/pdf", "Idempotency-Key": "same-upload-key",
      Authorization: "Bearer synthetic-unit-test-token",
    });
    expect(JSON.stringify(options.headers)).not.toContain(file.name);
  });
});
