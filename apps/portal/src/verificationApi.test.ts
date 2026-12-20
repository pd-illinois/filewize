// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { createFaceDraft, createFaceDraftApi, createVerificationApi, heldRefStore } from "./verificationApi";
import { FaceRunError } from "./faceLiveness";
import { VerificationApiError } from "./VerificationFlow";

const CASE = "11111111-1111-4111-8111-111111111111";
const CHALLENGE = "22222222-2222-4222-8222-222222222222";
const result = (over: Record<string, unknown> = {}) => ({
  challenge_id: CHALLENGE, status: "incomplete", attempts_remaining: 3, ...over,
});
const send = (impl: (path: string, init?: RequestInit) => unknown) =>
  vi.fn(async (path: string, init?: RequestInit) => impl(path, init)) as never;

describe("verification API adapter", () => {
  it("reports no challenge, and never a liveness pass, when none was issued", async () => {
    const api = createVerificationApi(CASE, send(() => {
      throw new ApiError("x", "challenge_not_found", 404);
    }));
    expect(await api.getStatus()).toEqual({
      consent_recorded: false, liveness: "unavailable", liveness_attempts_remaining: null,
      challenge: "not_issued", attempts_remaining: null, assisted_requested: false,
    });
  });

  it("issues with an idempotency key and returns the code only from the issue response", async () => {
    const fn = send(() => ({ challenge: result(), token: "ABCD-EFGH-JKMN-PQRS" }));
    const api = createVerificationApi(CASE, fn);
    const issued = await api.issueChallenge();
    expect(issued.code).toBe("ABCD-EFGH-JKMN-PQRS");
    expect(issued.status.challenge).toBe("incomplete");
    const [path, init] = (fn as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[0];
    expect(path).toBe(`/api/v1/cases/${CASE}/return-challenges`);
    expect((init.headers as Record<string, string>)["Idempotency-Key"]).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("returns no code on an idempotent replay", async () => {
    const api = createVerificationApi(CASE, send(() => ({ challenge: result(), token: null })));
    expect((await api.issueChallenge()).code).toBeNull();
  });

  it("returns the masked destination, and no code, when the code was emailed", async () => {
    const api = createVerificationApi(CASE, send(() => ({
      challenge: result(), delivery: { channel: "email", destination: "a***@example.test" },
    })));
    expect(await api.issueChallenge()).toMatchObject({ code: null, sentTo: "a***@example.test" });
  });

  it("submits the code in the body to the issued challenge and flags a mismatch", async () => {
    const fn = send((path) => path.endsWith("/verification")
      ? result({ attempts_remaining: 2 }) : { challenge: result(), token: "ABCD-EFGH-JKMN-PQRS" });
    const api = createVerificationApi(CASE, fn);
    await api.issueChallenge();
    const status = await api.submitChallenge("ABCD-EFGH-JKMN-PQRS");
    expect(status.last_attempt_mismatched).toBe(true);
    expect(status.attempts_remaining).toBe(2);
    const call = (fn as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[1];
    expect(call[0]).toBe(`/api/v1/cases/${CASE}/return-challenges/${CHALLENGE}/verification`);
    expect(JSON.parse(call[1].body as string)).toEqual({ token: "ABCD-EFGH-JKMN-PQRS" });
  });

  it("treats a pass as completed challenge only and keeps the camera check unavailable", async () => {
    const api = createVerificationApi(CASE, send(() => result({ status: "passed" })));
    await api.getStatus();
    const status = await api.submitChallenge("ABCD-EFGH-JKMN-PQRS");
    expect(status.challenge).toBe("passed");
    expect(status.liveness).toBe("unavailable");
    expect(status.last_attempt_mismatched).toBeUndefined();
  });

  it("preserves backend error codes and maps outages to dependency_unavailable", async () => {
    const coded = createVerificationApi(CASE, send(() => { throw new ApiError("m", "attempt_limit_reached", 409); }));
    await expect(coded.issueChallenge()).rejects.toMatchObject({ code: "attempt_limit_reached" });
    const down = createVerificationApi(CASE, send(() => { throw new ApiError("m", "return_challenge_unavailable", 503); }));
    await expect(down.issueChallenge()).rejects.toMatchObject({ code: "dependency_unavailable" });
    const offline = createVerificationApi(CASE, send(() => { throw new Error("network detail"); }));
    const failure = await offline.issueChallenge().catch((cause: unknown) => cause);
    expect(failure).toBeInstanceOf(VerificationApiError);
    expect((failure as VerificationApiError).code).toBe("request_failed");
    expect((failure as VerificationApiError).message).not.toContain("network detail");
  });

  it("keeps an expired sign-in apart from a service outage", async () => {
    const expired = createVerificationApi(CASE, send(() => { throw new ApiError("m", "invalid_access_token", 401); }));
    await expect(expired.issueChallenge()).rejects.toMatchObject({ code: "sign_in_expired" });
    const bare = createVerificationApi(CASE, send(() => { throw new ApiError("m", undefined, 401); }));
    await expect(bare.issueChallenge()).rejects.toMatchObject({ code: "sign_in_expired" });
  });

  it("refuses to submit when no challenge exists", async () => {
    const api = createVerificationApi(CASE, send(() => result()));
    await expect(api.submitChallenge("ABCD-EFGH-JKMN-PQRS")).rejects.toMatchObject({ code: "challenge_not_found" });
  });

  it("requests the assisted route, issuing a challenge first only if none exists", async () => {
    const fn = send((path) => path.endsWith("/assisted")
      ? result({ status: "assisted_required" }) : { challenge: result(), token: "x" });
    const api = createVerificationApi(CASE, fn);
    const status = await api.requestAssisted();
    expect(status.assisted_requested).toBe(true);
    expect((fn as unknown as { mock: { calls: unknown[] } }).mock.calls).toHaveLength(2);
  });
});

describe("live camera check", () => {
  const FACE = `/api/v1/cases/${CASE}/face-liveness`;
  const REF = "idv_abcdefgh12345678";
  const face = (status: string, over: Record<string, unknown> = {}) => ({
    transaction_ref: REF, status, reason_codes: [], attempts_used: 1, attempts_remaining: 2,
    updated_at: "2026-12-12T00:00:00Z", ...over,
  });
  const memory = (initial: string | null = null) => {
    let held = initial;
    return { get: () => held, set: (ref: string | null) => { held = ref; } };
  };
  const noPause = () => Promise.resolve();
  const notFound = () => { throw new ApiError("x", "challenge_not_found", 404); };
  function backend(overrides: Record<string, () => unknown> = {}, statuses: string[] = ["verified"]) {
    const queue = [...statuses];
    return send((path, init) => {
      if (path === "/api/v1/face-liveness/availability") {
        return { available: true, consent_version: "face-demo-v1", assurance_label: "liveness_match_demo" };
      }
      for (const [suffix, handler] of Object.entries(overrides)) if (path.endsWith(suffix)) return handler();
      if (path === `${FACE}/consent`) return undefined;
      if (path === FACE && init?.method === "POST") {
        return { transaction_ref: REF, session_id: "sess", auth_token: "one-time-token", expires_at: "x" };
      }
      if (path === `${FACE}/${REF}`) return face(queue.length > 1 ? queue.shift()! : queue[0]);
      return notFound();
    });
  }

  it("is not started when available and nothing was attempted, and unavailable when the service is off", async () => {
    const ready = createVerificationApi(CASE, backend(), vi.fn(), noPause, memory());
    expect((await ready.getStatus()).liveness).toBe("not_started");
    const off = createVerificationApi(CASE, send((path) => path.includes("availability")
      ? { available: false, consent_version: "face-demo-v1", assurance_label: "liveness_match_demo" }
      : notFound()), vi.fn(), noPause, memory());
    expect((await off.getStatus()).liveness).toBe("unavailable");
  });

  it("records the consent version the backend asks for", async () => {
    const fn = backend();
    const api = createVerificationApi(CASE, fn, vi.fn(), noPause, memory());
    expect((await api.recordConsent()).consent_recorded).toBe(true);
    const calls = (fn as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls;
    const consent = calls.find(([path]) => path === `${FACE}/consent`)!;
    expect(JSON.parse(consent[1].body as string)).toEqual({ accepted: true, consent_version: "face-demo-v1" });
  });

  it("passes the one-time token only to the camera widget and polls until the backend decides", async () => {
    const runner = vi.fn().mockResolvedValue(undefined);
    const store = memory();
    const api = createVerificationApi(CASE, backend({}, ["pending", "verified"]), runner, noPause, store);
    const host = document.createElement("div");
    const status = await api.startLiveness(host);
    expect(runner).toHaveBeenCalledWith(host, "one-time-token");
    expect(status.liveness).toBe("passed");
    expect(JSON.stringify(status)).not.toContain("one-time-token");
    expect(store.get()).toBe(REF);
  });

  it("does not report a pass when the camera failed, and keeps the backend answer", async () => {
    const runner = vi.fn().mockRejectedValue(new FaceRunError("camera_unavailable"));
    const api = createVerificationApi(CASE, backend({}, ["pending"]), runner, noPause, memory());
    await expect(api.startLiveness(document.createElement("div"))).rejects.toMatchObject({
      code: "camera_unavailable",
    });
    expect((await api.getStatus()).liveness).toBe("pending");
  });

  it("treats a failed or review result as not completed, never as a pass", async () => {
    for (const outcome of ["failed", "review_required", "expired"]) {
      const api = createVerificationApi(CASE, backend({}, [outcome]), vi.fn().mockResolvedValue(undefined),
        noPause, memory());
      const status = await api.startLiveness(document.createElement("div"));
      expect(status.liveness).toBe("failed");
      expect(status.liveness_attempts_remaining).toBe(2);
    }
  });

  it("treats an already verified identity as passed", async () => {
    const api = createVerificationApi(CASE, backend({
      "/face-liveness": () => { throw new ApiError("m", "identity_already_verified", 409); },
    }), vi.fn(), noPause, memory());
    await api.getStatus();
    expect((await api.startLiveness(document.createElement("div"))).liveness).toBe("passed");
  });

  it("maps a Face outage to dependency_unavailable and runs no camera", async () => {
    const runner = vi.fn();
    const api = createVerificationApi(CASE, backend({
      "/face-liveness": () => { throw new ApiError("m", "face_liveness_unavailable", 503); },
    }), runner, noPause, memory());
    await expect(api.startLiveness(document.createElement("div"))).rejects.toMatchObject({
      code: "dependency_unavailable",
    });
    expect(runner).not.toHaveBeenCalled();
  });

  it("resumes the stored attempt after a reload and forgets an unknown one", async () => {
    const api = createVerificationApi(CASE, backend({}, ["verified"]), vi.fn(), noPause, memory(REF));
    expect((await api.getStatus()).liveness).toBe("passed");
    const store = memory(REF);
    const stale = createVerificationApi(CASE, backend({
      [REF]: () => { throw new ApiError("m", "transaction_not_found", 404); },
    }), vi.fn(), noPause, store);
    expect((await stale.getStatus()).liveness).toBe("not_started");
    expect(store.get()).toBeNull();
  });
});

describe("live camera check before filing", () => {
  const DRAFT = "33333333-3333-4333-8333-333333333333";
  const BASE = `/api/v1/face-drafts/${DRAFT}/sessions`;
  const REF = "idv_abcdefgh12345678";
  const status = (value: string) => ({
    transaction_ref: REF, status: value, reason_codes: [], attempts_used: 1, attempts_remaining: 4,
    updated_at: "2026-12-12T00:00:00Z",
  });
  const noPause = () => Promise.resolve();

  it("creates a draft with the consent version, and returns null when the flag is off", async () => {
    const fn = send(() => ({ draft_id: DRAFT }));
    expect(await createFaceDraft("face-demo-v1", fn)).toEqual({ draftId: DRAFT });
    const [path, init] = (fn as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[0];
    expect(path).toBe("/api/v1/face-drafts");
    expect(JSON.parse(init.body as string)).toEqual({ accepted: true, consent_version: "face-demo-v1" });
    expect(await createFaceDraft("v", send(() => {
      throw new ApiError("off", "face_before_filing_unavailable", 503);
    }))).toBeNull();
    await expect(createFaceDraft("v", send(() => {
      throw new ApiError("m", "consent_version_mismatch", 409);
    }))).rejects.toBeInstanceOf(VerificationApiError);
  });

  it("runs the camera with the one-time token and polls until the backend decides", async () => {
    const runner = vi.fn().mockResolvedValue(undefined);
    const queue = ["pending", "verified"];
    const api = createFaceDraftApi(DRAFT, send((path, init) => {
      if (path === BASE && init?.method === "POST") {
        return { transaction_ref: REF, session_id: "s", auth_token: "one-time-token", expires_at: "x" };
      }
      return status(queue.length > 1 ? queue.shift()! : queue[0]);
    }), runner, noPause);
    const host = document.createElement("div");
    const check = await api.start(host);
    expect(runner).toHaveBeenCalledWith(host, "one-time-token");
    expect(check).toMatchObject({ liveness: "passed", transactionRef: REF, attemptsRemaining: 4 });
    expect(JSON.stringify(check)).not.toContain("one-time-token");
  });

  it("surfaces a camera failure instead of reporting a pass", async () => {
    const api = createFaceDraftApi(DRAFT, send((path, init) =>
      path === BASE && init?.method === "POST"
        ? { transaction_ref: REF, session_id: "s", auth_token: "t", expires_at: "x" } : status("pending")),
    vi.fn().mockRejectedValue(new FaceRunError("camera_unavailable")), noPause);
    await expect(api.start(document.createElement("div"))).rejects.toMatchObject({ code: "camera_unavailable" });
  });

  it("seeds the post-filing flow with the draft's transaction reference", () => {
    expect(heldRefStore(REF).get()).toBe(REF);
    expect(heldRefStore(null).get()).toBeNull();
  });
});
