import page from "../auth/callback.html?raw";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const bridge = vi.hoisted(() => vi.fn());
vi.mock("@azure/msal-browser/redirect-bridge", () => ({ broadcastResponseToMainFrame: bridge }));

beforeEach(() => {
  vi.resetModules();
  bridge.mockReset().mockResolvedValue(undefined);
  vi.stubGlobal("document", { body: { textContent: "" } });
});
afterEach(() => vi.unstubAllGlobals());

it("hands callback processing to the SDK bridge without mounting the examiner", async () => {
  expect(page).toContain('/src/auth-callback.ts');
  expect(page).not.toContain("main.tsx");
  expect(page).not.toContain('id="root"');
  await (await import("./auth-callback")).completion;
  expect(bridge).toHaveBeenCalledExactlyOnceWith();
  expect(document.body.textContent).toBe("");
});

it("never displays SDK errors or response material when bridge processing fails", async () => {
  bridge.mockRejectedValue(new Error("synthetic-sensitive-response"));
  await (await import("./auth-callback")).completion;
  expect(document.body.textContent).toContain("original examiner");
  expect(document.body.textContent).not.toContain("synthetic-sensitive-response");
});
