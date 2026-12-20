import type { AccountInfo, EventMessage } from "@azure/msal-browser";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, expect, it, vi } from "vitest";
import { SignedInIdentity } from "../../portal/src/SignedInIdentity";
import { createSession, signIn, signOut } from "./auth";

const mock = vi.hoisted(() => {
  const state = {
    account: null as AccountInfo | null,
    event: undefined as ((event: EventMessage) => void) | undefined,
  };
  const client = {
    initialize: vi.fn(async () => undefined),
    getActiveAccount: vi.fn(() => state.account),
    setActiveAccount: vi.fn((account: AccountInfo | null) => { state.account = account; }),
    loginPopup: vi.fn(),
    acquireTokenPopup: vi.fn(),
    clearCache: vi.fn(async () => undefined),
    logoutRedirect: vi.fn(async () => undefined),
    addEventCallback: vi.fn((event: (event: EventMessage) => void) => {
      state.event = event; return "synthetic-callback";
    }),
    removeEventCallback: vi.fn(() => { state.event = undefined; }),
  };
  return {
    state, client,
    constructor: vi.fn(function () { return client; }),
    nested: vi.fn(async (...args: unknown[]) => {
      const factory = args[2];
      if (typeof factory === "function") factory(args[0], {});
      return client;
    }),
    teamsInitialize: vi.fn(async () => undefined),
    supported: vi.fn(() => true),
  };
});
vi.mock("@azure/msal-browser", async (original) => ({
  ...await original<typeof import("@azure/msal-browser")>(),
  PublicClientApplication: mock.constructor,
  createNestablePublicClientApplication: mock.nested,
}));
vi.mock("@microsoft/teams-js", () => ({
  app: { initialize: mock.teamsInitialize },
  nestedAppAuth: { isNAAChannelRecommended: mock.supported },
}));

const configuration = {
  configured: true, tenantId: "synthetic-tenant", clientId: "synthetic-client",
  scope: "api://synthetic-workforce/Cases.Access",
};
const account: AccountInfo = {
  homeAccountId: "synthetic-home", localAccountId: "synthetic-user",
  environment: "synthetic", tenantId: "synthetic-tenant",
  name: "Synthetic Examiner", username: "examiner@example.invalid",
};

beforeEach(() => {
  vi.clearAllMocks();
  mock.state.account = null;
  mock.state.event = undefined;
  mock.supported.mockReturnValue(true);
  mock.client.loginPopup.mockResolvedValue({ account });
  mock.client.acquireTokenPopup.mockResolvedValue({ account });
  vi.stubGlobal("window", { location: new URL("https://workbench.example.invalid/") });
});

it("renders no signed-in identity before auth, then renders the actual safe account", async () => {
  let current: AccountInfo | null = null;
  const session = await createSession(configuration, (next) => { current = next; }, false);
  expect(renderToStaticMarkup(<SignedInIdentity account={current} />)).toBe("");
  await signIn(session);
  const output = renderToStaticMarkup(<SignedInIdentity account={current} />);
  expect(output).toContain("Synthetic Examiner");
  expect(output).toContain("examiner@example.invalid");
  expect(mock.constructor).toHaveBeenCalledWith(expect.objectContaining({
    auth: expect.objectContaining({ redirectUri: "https://workbench.example.invalid/auth/callback.html" }),
    cache: { cacheLocation: "memoryStorage" },
  }));
  expect(mock.teamsInitialize).not.toHaveBeenCalled();
});

it("does not publish an authenticated identity after a failed interaction", async () => {
  const changed = vi.fn();
  const session = await createSession(configuration, changed, false);
  mock.client.loginPopup.mockRejectedValueOnce(new Error("synthetic MFA block"));
  await expect(signIn(session)).rejects.toThrow("synthetic MFA block");
  expect(changed).toHaveBeenCalledExactlyOnceWith(null);
  expect(mock.client.setActiveAccount).not.toHaveBeenCalled();
});

it("publishes real account changes and clears identity on logout", async () => {
  const { EventType } = await import("@azure/msal-browser");
  const changed = vi.fn();
  const session = await createSession(configuration, changed, false);
  await signIn(session);
  mock.state.account = { ...account, homeAccountId: "other-home", username: "other@example.invalid" };
  mock.state.event?.({ eventType: EventType.ACTIVE_ACCOUNT_CHANGED } as EventMessage);
  expect(changed).toHaveBeenLastCalledWith(mock.state.account);
  mock.state.account = null;
  mock.state.event?.({ eventType: EventType.LOGOUT_SUCCESS } as EventMessage);
  expect(changed).toHaveBeenLastCalledWith(null);
  session.dispose();
  expect(mock.state.event).toBeUndefined();
});

it("handles an authenticated account with missing profile fields honestly", async () => {
  let current: AccountInfo | null = null;
  mock.client.loginPopup.mockResolvedValueOnce({ account: { ...account, name: undefined, username: "" } });
  const session = await createSession(configuration, (next) => { current = next; }, false);
  await signIn(session);
  expect(renderToStaticMarkup(<SignedInIdentity account={current} />))
    .toContain("Profile name and email are unavailable.");
});

it("initializes Teams before the broker and requests only the existing workforce scope", async () => {
  const changed = vi.fn();
  const session = await createSession(configuration, changed, true);
  expect(mock.teamsInitialize.mock.invocationCallOrder[0])
    .toBeLessThan(mock.nested.mock.invocationCallOrder[0]);
  expect(mock.nested).toHaveBeenCalledWith(expect.objectContaining({
    auth: expect.objectContaining({ redirectUri: "brk-multihub://workbench.example.invalid" }),
    cache: { cacheLocation: "memoryStorage" },
  }), undefined, expect.any(Function));
  await signIn(session);
  expect(mock.client.acquireTokenPopup).toHaveBeenCalledWith({ scopes: [configuration.scope] });
  expect(mock.client.loginPopup).not.toHaveBeenCalled();
  expect(changed).toHaveBeenLastCalledWith(account);
});

it("does not fall back to a nested browser popup in an unsupported Teams client", async () => {
  mock.supported.mockReturnValue(false);
  await expect(createSession(configuration, vi.fn(), true)).rejects.toThrow("Update Teams");
  expect(mock.nested).not.toHaveBeenCalled();
  expect(mock.constructor).not.toHaveBeenCalled();
});

it("uses workforce logout in standalone and clears only workbench cache in Teams", async () => {
  const changed = vi.fn();
  const standalone = await createSession(configuration, changed, false);
  await signIn(standalone);
  await signOut(standalone);
  expect(mock.client.logoutRedirect).toHaveBeenCalledWith({
    account, postLogoutRedirectUri: "https://workbench.example.invalid",
  });
  const embedded = await createSession(configuration, changed, true);
  await signIn(embedded);
  await signOut(embedded);
  expect(mock.client.clearCache).toHaveBeenCalledWith({ account });
  expect(changed).toHaveBeenLastCalledWith(null);
  expect(mock.client.logoutRedirect).toHaveBeenCalledOnce();
});

it("rejects the MSAL standard-client fallback when no native broker is available", async () => {
  mock.nested.mockImplementationOnce(async () => mock.client);
  await expect(createSession(configuration, vi.fn(), true)).rejects.toThrow("broker is unavailable");
  expect(mock.client.loginPopup).not.toHaveBeenCalled();
  expect(mock.client.acquireTokenPopup).not.toHaveBeenCalled();
});
