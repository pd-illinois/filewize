import type { pages } from "@microsoft/teams-js";
import { beforeEach, expect, it, vi } from "vitest";

const mock = vi.hoisted(() => ({
  initialize: vi.fn(async () => undefined),
  supported: vi.fn(() => true),
  valid: vi.fn(),
  register: vi.fn(),
  setConfig: vi.fn(async () => undefined),
  status: { textContent: "" },
}));
vi.mock("@microsoft/teams-js", () => ({
  app: { initialize: mock.initialize },
  pages: { config: {
    isSupported: mock.supported, setValidityState: mock.valid,
    registerOnSaveHandler: mock.register, setConfig: mock.setConfig,
  } },
}));

beforeEach(() => {
  vi.resetModules();
  vi.clearAllMocks();
  mock.supported.mockReturnValue(true);
  vi.stubGlobal("window", { location: new URL("https://workbench.example.invalid/teams/config.html") });
  vi.stubGlobal("document", { getElementById: () => mock.status });
});

it("saves only the existing workbench origin without an inferred destination or identity", async () => {
  await (await import("./teams-config")).completion;
  const save = mock.register.mock.calls[0][0] as (event: pages.config.SaveEvent) => void;
  const event = { result: {}, notifySuccess: vi.fn(), notifyFailure: vi.fn() };
  save(event);
  await vi.waitFor(() => expect(event.notifySuccess).toHaveBeenCalledOnce());
  expect(mock.setConfig).toHaveBeenCalledWith({
    entityId: "filewize-examiner", suggestedDisplayName: "Filewize examiner",
    contentUrl: "https://workbench.example.invalid/",
    websiteUrl: "https://workbench.example.invalid/",
  });
  expect(mock.valid).toHaveBeenCalledWith(true);
});

it("does not report a saved tab after a host error", async () => {
  await (await import("./teams-config")).completion;
  mock.setConfig.mockRejectedValueOnce(new Error("synthetic save failure"));
  const save = mock.register.mock.calls[0][0] as (event: pages.config.SaveEvent) => void;
  const event = { result: {}, notifySuccess: vi.fn(), notifyFailure: vi.fn() };
  save(event);
  await vi.waitFor(() => expect(event.notifyFailure).toHaveBeenCalledOnce());
  expect(event.notifySuccess).not.toHaveBeenCalled();
});

it("does not configure a tab outside a supported configuration context", async () => {
  mock.supported.mockReturnValue(false);
  await (await import("./teams-config")).completion;
  expect(mock.register).not.toHaveBeenCalled();
  expect(mock.valid).not.toHaveBeenCalled();
  expect(mock.status.textContent).toContain("unavailable");
});
