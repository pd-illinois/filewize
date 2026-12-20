// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  VerificationApiError, VerificationFlow, type VerificationApi, type VerificationStatus,
} from "./VerificationFlow";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const initial: VerificationStatus = {
  consent_recorded: false, liveness: "unavailable", challenge: "incomplete",
  attempts_remaining: 3, assisted_requested: false,
};
let container: HTMLDivElement;
let root: Root;

function makeApi(overrides: Partial<VerificationApi> = {}): VerificationApi {
  return {
    getStatus: vi.fn().mockResolvedValue(initial),
    recordConsent: vi.fn().mockResolvedValue({ ...initial, consent_recorded: true }),
    startLiveness: vi.fn().mockResolvedValue({ ...initial, consent_recorded: true, liveness: "passed" }),
    issueChallenge: vi.fn().mockResolvedValue({
      status: { ...initial, consent_recorded: true }, code: "ABCD-EFGH-JKMN-PQRS",
    }),
    submitChallenge: vi.fn().mockResolvedValue({ ...initial, consent_recorded: true, challenge: "passed" }),
    requestAssisted: vi.fn().mockResolvedValue({ ...initial, assisted_requested: true }),
    ...overrides,
  };
}
async function mount(api: VerificationApi) {
  await act(async () => { root.render(<VerificationFlow api={api} />); });
}
function button(text: string) {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent?.includes(text));
  if (!found) throw new Error(`Button not found: ${text}`);
  return found;
}
async function click(text: string) { await act(async () => { button(text).click(); }); }
async function type(selector: string, value: string) {
  const element = container.querySelector<HTMLInputElement>(selector)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function submit() {
  const form = container.querySelector("form")!;
  await act(async () => { form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
}
async function giveConsent(api: VerificationApi) {
  await mount(api);
  await act(async () => { container.querySelector<HTMLInputElement>("input[type=checkbox]")!.click(); });
  await submit();
}

beforeEach(() => { container = document.createElement("div"); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); });

it("shows the three steps, a heading with focus and the alternate route from the start", async () => {
  await mount(makeApi());
  expect(container.querySelector("h2")?.textContent).toBe("Verify your identity");
  expect(document.activeElement?.tagName).toBe("H2");
  expect(container.querySelectorAll("ol.verification-steps > li")).toHaveLength(3);
  expect(container.textContent).toContain("Synthetic demonstration");
  expect(container.textContent).toContain("not treated as a finding of wrongdoing");
  expect(button("I cannot verify online")).toBeTruthy();
});

it("saves consent given before filing once the case exists, without starting the camera", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...initial, liveness: "not_started" }),
    recordConsent: vi.fn().mockResolvedValue({ ...initial, consent_recorded: true, liveness: "not_started" }),
  });
  await act(async () => { root.render(<VerificationFlow api={api} heldConsent />); });
  expect(api.recordConsent).toHaveBeenCalledOnce();
  expect(api.startLiveness).not.toHaveBeenCalled();
  expect(container.textContent).toContain("Start camera check");
  expect(container.querySelector("input[type=checkbox]")).toBeNull();
});

it("keeps held consent retryable and names the cause when saving it fails", async () => {
  const recordConsent = vi.fn()
    .mockRejectedValueOnce(new VerificationApiError("request_failed"))
    .mockResolvedValueOnce({ ...initial, consent_recorded: true, liveness: "not_started" });
  const api = makeApi({
    recordConsent,
    getStatus: vi.fn().mockResolvedValue({ ...initial, liveness: "not_started" }),
  });
  await act(async () => { root.render(<VerificationFlow api={api} heldConsent />); });
  const alert = container.querySelector<HTMLElement>("[role=alert]")!;
  expect(alert.textContent).toContain("could not complete this request");
  expect(alert.textContent).not.toContain("temporarily unavailable");
  expect(container.textContent).toContain("Waiting for you");
  expect(container.querySelector("input[type=checkbox]")).toBeNull();
  await click("Try saving my consent again");
  expect(recordConsent).toHaveBeenCalledTimes(2);
  expect(container.textContent).toContain("Start camera check");
  expect(container.querySelector("[role=alert]")).toBeNull();
});

it.each([
  ["sign_in_expired", "sign-in has expired"],
  ["dependency_unavailable", "temporarily unavailable"],
])("shows a distinct message for %s", async (code, text) => {
  const api = makeApi({ submitChallenge: vi.fn().mockRejectedValue(new VerificationApiError(code)) });
  await giveConsent(api);
  await type("input[name=challenge-code]", "ABCD-EFGH-JKMN-PQRS");
  await submit();
  expect(container.querySelector("[role=alert]")?.textContent).toContain(text);
});

it("does not record consent that was not given before filing", async () => {
  const api = makeApi();
  await mount(api);
  expect(api.recordConsent).not.toHaveBeenCalled();
});

it("requires consent, then opens the code step and is honest that the camera check is unavailable", async () => {
  const api = makeApi();
  await mount(api);
  expect(container.querySelector("#challenge-code, input[name=challenge-code]")).toBeNull();
  await submit();
  expect(api.recordConsent).not.toHaveBeenCalled();
  expect(container.querySelector("[role=alert]")?.textContent).toContain("Select the consent box");
  await act(async () => { container.querySelector<HTMLInputElement>("input[type=checkbox]")!.click(); });
  await submit();
  expect(api.recordConsent).toHaveBeenCalledOnce();
  expect(container.textContent).toContain("Not available right now");
  expect(container.textContent).toContain("Nothing has gone wrong with your filing");
  expect(container.querySelector("input[name=challenge-code]")).not.toBeNull();
});

it("labels the code field, never keeps the code and shows success without overclaiming release", async () => {
  const api = makeApi();
  await giveConsent(api);
  const field = container.querySelector<HTMLInputElement>("input[name=challenge-code]")!;
  expect(container.querySelector(`label[for="${field.id}"]`)).not.toBeNull();
  expect(field.getAttribute("aria-describedby")).toBeTruthy();
  expect(field.autocomplete).toBe("off");
  await type("input[name=challenge-code]", " ABCD-EFGH-JKMN-PQRS ");
  await submit();
  expect(api.submitChallenge).toHaveBeenCalledWith("ABCD-EFGH-JKMN-PQRS");
  expect(container.textContent).not.toContain("ABCD-EFGH");
  expect(container.textContent).toContain("Completed");
  expect(container.textContent).not.toContain("hold has been released");
  expect(container.textContent).not.toContain("Your verification steps are complete");
});

it("maps errors to plain language, moves focus to the error and never fabricates success", async () => {
  const api = makeApi({
    submitChallenge: vi.fn().mockRejectedValue(new VerificationApiError("rate_limited")),
  });
  await giveConsent(api);
  await type("input[name=challenge-code]", "ABCD-EFGH-JKMN-PQRS");
  await submit();
  const alert = container.querySelector<HTMLElement>("[role=alert]")!;
  expect(alert.textContent).toContain("did not use up an attempt");
  expect(document.activeElement).toBe(alert);
  expect(container.textContent).not.toContain("Code checked");
});

it("falls back to a generic message for unknown or unexpected failures", async () => {
  const api = makeApi({ submitChallenge: vi.fn().mockRejectedValue(new Error("boom: secret detail")) });
  await giveConsent(api);
  await type("input[name=challenge-code]", "ABCD-EFGH-JKMN-PQRS");
  await submit();
  expect(container.querySelector("[role=alert]")?.textContent).toContain("nothing was decided");
  expect(container.textContent).not.toContain("secret detail");
});

it("requests assisted verification and says nothing was decided against the applicant", async () => {
  const api = makeApi();
  await mount(api);
  await click("I cannot verify online");
  expect(api.requestAssisted).toHaveBeenCalledOnce();
  expect(container.textContent).toContain("Assisted verification was requested");
  expect(container.textContent).toContain("Nothing was decided against you");
  expect(container.textContent).not.toContain("I cannot verify online");
});

it("offers the assisted route after an exhausted or expired code", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, challenge: "failed", attempts_remaining: 0,
    }),
  });
  await mount(api);
  expect(container.textContent).toContain("Not completed");
  expect(container.querySelector("input[name=challenge-code]")).toBeNull();
  expect(container.textContent).toContain("we suggest this route");
});

it("shows the issued code once, with no message channel claimed, and drops it after success", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...initial, challenge: "not_issued", attempts_remaining: null }),
    recordConsent: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, challenge: "not_issued", attempts_remaining: null,
    }),
  });
  await giveConsent(api);
  expect(container.querySelector("input[name=challenge-code]")).toBeNull();
  await click("Get my code");
  expect(api.issueChallenge).toHaveBeenCalledOnce();
  expect(container.querySelector("code")?.textContent).toBe("ABCD-EFGH-JKMN-PQRS");
  expect(container.textContent).toContain("shown here once");
  expect(container.querySelector("input[name=challenge-code]")).not.toBeNull();
  await type("input[name=challenge-code]", "ABCD-EFGH-JKMN-PQRS");
  await submit();
  expect(container.querySelector("code")).toBeNull();
  expect(container.textContent).not.toContain("ABCD-EFGH");
});

it("says the code was emailed, never shows it, and can resend", async () => {
  const sent = {
    status: { ...initial, consent_recorded: true, challenge: "incomplete" as const },
    code: null, sentTo: "a***@example.test",
  };
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...initial, challenge: "not_issued", attempts_remaining: null }),
    recordConsent: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, challenge: "not_issued", attempts_remaining: null,
    }),
    issueChallenge: vi.fn().mockResolvedValue(sent),
  });
  await giveConsent(api);
  await click("Get my code");
  expect(container.querySelector("code")).toBeNull();
  expect(container.textContent).toContain("We emailed a code to a***@example.test");
  expect(container.textContent).not.toContain("shown here once");
  await click("Resend code");
  expect(api.issueChallenge).toHaveBeenCalledTimes(2);
});

it("reports a failed delivery without claiming a code was sent", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...initial, challenge: "not_issued", attempts_remaining: null }),
    recordConsent: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, challenge: "not_issued", attempts_remaining: null,
    }),
    issueChallenge: vi.fn().mockRejectedValue(new VerificationApiError("challenge_delivery_failed")),
  });
  await giveConsent(api);
  await click("Get my code");
  expect(container.querySelector("[role=alert]")?.textContent).toContain("could not send your code");
  expect(container.textContent).not.toContain("We emailed");
});

it("reports a mismatched code without claiming success and keeps the attempt count", async () => {
  const api = makeApi({
    submitChallenge: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, attempts_remaining: 2, last_attempt_mismatched: true,
    }),
  });
  await giveConsent(api);
  await type("input[name=challenge-code]", "ABCD-EFGH-JKMN-PQRS");
  await submit();
  expect(container.querySelector("[role=alert]")?.textContent).toContain("did not match");
  expect(container.textContent).toContain("2 attempts left");
  expect(container.textContent).not.toContain("Your verification steps are complete");
});

it("offers a new code after expiry but not after a pass or an assisted request", async () => {
  const expired = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...initial, consent_recorded: true, challenge: "expired" }),
  });
  await mount(expired);
  expect(button("Get a new code")).toBeTruthy();
  await act(async () => root.unmount());
  root = createRoot(container);
  await mount(makeApi({
    getStatus: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, challenge: "assisted_required", assisted_requested: true,
    }),
  }));
  expect(container.textContent).not.toContain("Get a new code");
});

it("shows an honest error when the status cannot be loaded", async () => {
  await mount(makeApi({ getStatus: vi.fn().mockRejectedValue(new Error("x")) }));
  expect(container.querySelector("[role=alert]")?.textContent).toContain("Nothing was decided");
  expect(container.querySelector("input")).toBeNull();
});

const cameraReady: VerificationStatus = { ...initial, liveness: "not_started", liveness_attempts_remaining: 3 };

it("labels the camera check as demonstration grade and holds the code step until it is done", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...cameraReady, challenge: "not_issued", attempts_remaining: null }),
    recordConsent: vi.fn().mockResolvedValue({
      ...cameraReady, consent_recorded: true, challenge: "not_issued", attempts_remaining: null,
    }),
  });
  await mount(api);
  expect(container.textContent).toContain("not government ID proofing");
  expect(container.textContent).toContain("Available after step 1");
  await giveConsent(api);
  expect(button("Start camera check")).toBeTruthy();
  expect(container.textContent).toContain("Available after the camera check in step 2");
  expect(container.textContent).not.toContain("Get my code");
});

it("starts the camera check, then opens the code step only from the backend result", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({ ...cameraReady, challenge: "not_issued", attempts_remaining: null }),
    recordConsent: vi.fn().mockResolvedValue({
      ...cameraReady, consent_recorded: true, challenge: "not_issued", attempts_remaining: null,
    }),
    startLiveness: vi.fn().mockResolvedValue({
      ...cameraReady, consent_recorded: true, liveness: "passed", challenge: "not_issued", attempts_remaining: null,
    }),
  });
  await giveConsent(api);
  await click("Start camera check");
  expect(api.startLiveness).toHaveBeenCalledWith(container.querySelector(".face-camera"));
  expect(container.textContent).toContain("Completed");
  expect(button("Get my code")).toBeTruthy();
});

it("reports a camera problem plainly and offers another try or the assisted route", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValueOnce(cameraReady)
      .mockResolvedValue({ ...cameraReady, consent_recorded: true }),
    recordConsent: vi.fn().mockResolvedValue({ ...cameraReady, consent_recorded: true }),
    startLiveness: vi.fn().mockRejectedValue(new VerificationApiError("camera_unavailable")),
  });
  await giveConsent(api);
  await click("Start camera check");
  expect(container.querySelector("[role=alert]")?.textContent).toContain("could not use your camera");
  expect(button("Start camera check")).toBeTruthy();
  expect(button("I cannot verify online")).toBeTruthy();
  expect(container.textContent).not.toContain("Camera check completed");
});

it("does not offer another camera attempt when none remain", async () => {
  const api = makeApi({
    getStatus: vi.fn().mockResolvedValue({
      ...initial, consent_recorded: true, liveness: "failed", liveness_attempts_remaining: 0,
    }),
  });
  await mount(api);
  expect(container.textContent).toContain("not treated as a finding of wrongdoing");
  expect(container.textContent).not.toContain("Try the camera check again");
  expect(button("I cannot verify online")).toBeTruthy();
});
