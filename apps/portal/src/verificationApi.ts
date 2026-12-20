import type { components } from "./api.generated";
import { ApiError, request } from "./api";
import { FaceRunError, runFaceLiveness, type FaceRunner } from "./faceLiveness";
import {
  VerificationApiError, type LivenessStatus, type VerificationApi, type VerificationStatus,
} from "./VerificationFlow";

type Challenge = components["schemas"]["ReturnChallengeResult"];
type Issued = components["schemas"]["IssuedReturnChallenge"];
type FaceAvailability = components["schemas"]["FaceLivenessAvailability"];
type FaceSession = components["schemas"]["FaceLivenessSession"];
type FaceStatus = components["schemas"]["FaceLivenessStatus"];
type Send = <T>(path: string, init?: RequestInit) => Promise<T>;
type Pause = (milliseconds: number) => Promise<void>;
type RefStore = { get(): string | null; set(ref: string | null): void };

const unavailable = new Set([
  "return_challenge_unavailable", "database_unavailable", "face_liveness_unavailable",
]);
const pollIntervalMs = 1500;
const pollLimit = 12;
const faceLivenessLabels: Record<FaceStatus["status"], LivenessStatus> = {
  pending: "pending",
  verified: "passed",
  failed: "failed",
  review_required: "failed",
  expired: "failed",
  cancelled: "failed",
  unavailable: "unavailable",
};

function translate(cause: unknown): VerificationApiError {
  if (cause instanceof VerificationApiError) return cause;
  if (cause instanceof FaceRunError) return new VerificationApiError(cause.code);
  if (cause instanceof ApiError) {
    if (cause.status === 401 || cause.code === "invalid_access_token") {
      return new VerificationApiError("sign_in_expired");
    }
    if (cause.code && unavailable.has(cause.code)) return new VerificationApiError("dependency_unavailable");
    return new VerificationApiError(cause.code ?? "unknown");
  }
  // The request never produced a service answer (network, blocked request or token failure).
  // This is kept apart from a service outage so the message does not blame the service.
  return new VerificationApiError("request_failed");
}

// Only the transaction reference is kept, so a reload can read the result. The Face session
// token is never stored.
function sessionRefStore(caseId: string): RefStore {
  const key = `filewize.face-transaction.${caseId}`;
  return {
    get() { try { return sessionStorage.getItem(key); } catch { return null; } },
    set(ref) {
      try {
        if (ref) sessionStorage.setItem(key, ref); else sessionStorage.removeItem(key);
      } catch { /* storage unavailable: the check just cannot be resumed after a reload */ }
    },
  };
}

// Used before a case exists, so the filing flow can offer the camera step. A failure means
// "not offered"; it never blocks filing.
export async function faceAvailable(send: Send = request): Promise<boolean> {
  try {
    return (await send<FaceAvailability>("/api/v1/face-liveness/availability")).available;
  } catch {
    return false;
  }
}

export type FaceAvailabilityInfo = { available: boolean; consentVersion: string };

// Like faceAvailable, but also returns the consent wording version a pre-filing draft needs.
export async function faceAvailability(send: Send = request): Promise<FaceAvailabilityInfo> {
  try {
    const result = await send<FaceAvailability>("/api/v1/face-liveness/availability");
    return { available: result.available, consentVersion: result.consent_version };
  } catch {
    return { available: false, consentVersion: "" };
  }
}

export type FaceDraftCheck = {
  liveness: LivenessStatus;
  attemptsRemaining: number | null;
  transactionRef: string | null;
};

export type FaceDraftApi = {
  // `host` receives the camera widget. The backend, not the browser, decides the result.
  start(host: HTMLElement): Promise<FaceDraftCheck>;
  check(transactionRef: string): Promise<FaceDraftCheck>;
};

// A draft carries the consent and the live check made before the claim exists. The filing
// request names the draft; the backend attaches the result to the case it creates.
// Returns null when the backend has the before-filing check switched off, so the caller keeps
// the check-after-filing flow.
export async function createFaceDraft(
  consentVersion: string, send: Send = request,
): Promise<{ draftId: string } | null> {
  try {
    const draft = await send<components["schemas"]["FaceDraft"]>("/api/v1/face-drafts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accepted: true, consent_version: consentVersion }),
    });
    return { draftId: draft.draft_id };
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 503
      && cause.code === "face_before_filing_unavailable") return null;
    throw translate(cause);
  }
}

export function createFaceDraftApi(
  draftId: string,
  send: Send = request,
  runner: FaceRunner = runFaceLiveness,
  pause: Pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds)),
): FaceDraftApi {
  const base = `/api/v1/face-drafts/${encodeURIComponent(draftId)}/sessions`;
  const toCheck = (face: FaceStatus): FaceDraftCheck => ({
    liveness: faceLivenessLabels[face.status],
    attemptsRemaining: face.attempts_remaining,
    transactionRef: face.transaction_ref,
  });
  async function read(transactionRef: string): Promise<FaceDraftCheck> {
    try {
      return toCheck(await send<FaceStatus>(`${base}/${encodeURIComponent(transactionRef)}`));
    } catch (cause) {
      throw translate(cause);
    }
  }
  return {
    check: read,
    async start(host) {
      let session: FaceSession;
      try {
        session = await send<FaceSession>(base, { method: "POST" });
      } catch (cause) {
        throw translate(cause);
      }
      let runFailure: unknown;
      try {
        await runner(host, session.auth_token);
      } catch (cause) {
        runFailure = cause;
      }
      let check: FaceDraftCheck = {
        liveness: "pending", attemptsRemaining: null, transactionRef: session.transaction_ref,
      };
      for (let poll = 0; poll < pollLimit; poll += 1) {
        try {
          check = await read(session.transaction_ref);
        } catch (cause) {
          throw runFailure ? translate(runFailure) : cause;
        }
        if (check.liveness !== "pending" || runFailure) break;
        await pause(pollIntervalMs);
      }
      if (runFailure) throw translate(runFailure);
      return check;
    },
  };
}

// After filing, the case-scoped flow reads the draft's result by its transaction reference,
// which the case inherits. Only the reference is held; no session token is kept.
export function heldRefStore(ref: string | null): RefStore {
  let held = ref;
  return { get: () => held, set: (next) => { held = next; } };
}

// Consent is recorded by the backend when the live check is available. Without it the
// consent step only acknowledges the code step. Liveness is never reported as passed
// unless the backend says so.
export function createVerificationApi(
  caseId: string,
  send: Send = request,
  runner: FaceRunner = runFaceLiveness,
  pause: Pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds)),
  refs: RefStore = sessionRefStore(caseId),
): VerificationApi {
  const base = `/api/v1/cases/${encodeURIComponent(caseId)}/return-challenges`;
  const faceBase = `/api/v1/cases/${encodeURIComponent(caseId)}/face-liveness`;
  let consent = false;
  let challengeId: string | undefined;
  let liveness: LivenessStatus = "unavailable";
  let livenessAttemptsRemaining: number | null = null;
  let faceAvailable: boolean | undefined;
  let consentVersion = "";
  function toStatus(challenge: Challenge | null, mismatched = false): VerificationStatus {
    challengeId = challenge?.challenge_id;
    const status: VerificationStatus = {
      consent_recorded: consent,
      liveness,
      liveness_attempts_remaining: livenessAttemptsRemaining,
      challenge: challenge?.status ?? "not_issued",
      attempts_remaining: challenge ? challenge.attempts_remaining : null,
      assisted_requested: challenge?.status === "assisted_required",
    };
    if (mismatched) status.last_attempt_mismatched = true;
    return status;
  }

  async function call<T>(path: string, init?: RequestInit): Promise<T> {
    try {
      return await send<T>(path, init);
    } catch (cause) {
      throw translate(cause);
    }
  }

  function active(): string {
    if (!challengeId) throw new VerificationApiError("challenge_not_found");
    return `${base}/${encodeURIComponent(challengeId)}`;
  }

  function applyFace(face: FaceStatus) {
    liveness = faceLivenessLabels[face.status];
    livenessAttemptsRemaining = face.attempts_remaining;
  }

  async function readFace(): Promise<FaceStatus | null> {
    const ref = refs.get();
    if (!ref) return null;
    try {
      return await send<FaceStatus>(`${faceBase}/${encodeURIComponent(ref)}`);
    } catch (cause) {
      if (cause instanceof ApiError && cause.code === "transaction_not_found") refs.set(null);
      return null;
    }
  }

  async function refreshFace() {
    if (faceAvailable === undefined) {
      try {
        const availability = await send<FaceAvailability>("/api/v1/face-liveness/availability");
        faceAvailable = availability.available;
        consentVersion = availability.consent_version;
      } catch {
        liveness = "unavailable";
        return;
      }
    }
    if (!faceAvailable) { liveness = "unavailable"; return; }
    liveness = "not_started";
    const face = await readFace();
    if (face) applyFace(face);
  }

  async function latest(): Promise<Challenge | null> {
    try {
      return await send<Challenge>(`${base}/latest`);
    } catch (cause) {
      if (cause instanceof ApiError && cause.code === "challenge_not_found") return null;
      throw translate(cause);
    }
  }

  return {
    async getStatus() {
      await refreshFace();
      return toStatus(await latest());
    },
    async recordConsent() {
      await refreshFace();
      if (faceAvailable) {
        await call<void>(`${faceBase}/consent`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ accepted: true, consent_version: consentVersion }),
        });
      }
      consent = true;
      return toStatus(await latest());
    },
    async startLiveness(host) {
      let session: FaceSession;
      try {
        session = await call<FaceSession>(faceBase, { method: "POST" });
      } catch (cause) {
        if (cause instanceof VerificationApiError && cause.code === "identity_already_verified") {
          liveness = "passed";
          return toStatus(await latest());
        }
        throw cause;
      }
      refs.set(session.transaction_ref);
      liveness = "pending";
      let runFailure: unknown;
      try {
        await runner(host, session.auth_token);
      } catch (cause) {
        runFailure = cause;
      }
      const statusPath = `${faceBase}/${encodeURIComponent(session.transaction_ref)}`;
      for (let poll = 0; poll < pollLimit; poll += 1) {
        let face: FaceStatus;
        try {
          face = await call<FaceStatus>(statusPath);
        } catch (cause) {
          throw runFailure ? translate(runFailure) : cause;
        }
        applyFace(face);
        if (face.status !== "pending" || runFailure) break;
        await pause(pollIntervalMs);
      }
      if (runFailure) throw translate(runFailure);
      return toStatus(await latest());
    },
    async issueChallenge() {
      const issued = await call<Issued>(base, {
        method: "POST",
        headers: { "Idempotency-Key": crypto.randomUUID() },
      });
      return {
        status: toStatus(issued.challenge),
        code: issued.token ?? null,
        sentTo: issued.delivery?.destination ?? null,
      };
    },
    async submitChallenge(token) {
      const result = await call<Challenge>(`${active()}/verification`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      });
      return toStatus(result, result.status === "incomplete");
    },
    async requestAssisted() {
      if (!challengeId) {
        const issued = await call<Issued>(base, {
          method: "POST",
          headers: { "Idempotency-Key": crypto.randomUUID() },
        });
        challengeId = issued.challenge.challenge_id;
      }
      return toStatus(await call<Challenge>(`${active()}/assisted`, { method: "POST" }));
    },
  };
}
