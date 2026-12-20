import type { AccountInfo, EventMessage } from "@azure/msal-browser";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  account: null as AccountInfo | null,
  event: undefined as ((event: EventMessage) => void) | undefined,
  result: null as AccountInfo | null,
  initialize: vi.fn(),
  login: vi.fn(),
  logout: vi.fn(),
  configuration: undefined as unknown,
}));
vi.mock("@azure/msal-browser", async (original) => {
  const actual = await original<typeof import("@azure/msal-browser")>();
  return {
    ...actual,
    PublicClientApplication: class {
      constructor(configuration: unknown) { state.configuration = configuration; }
      initialize = state.initialize;
      loginPopup = state.login;
      logoutRedirect = state.logout;
      getActiveAccount = () => state.account;
      setActiveAccount = (account: AccountInfo | null) => { state.account = account; };
      addEventCallback = (callback: (event: EventMessage) => void) => { state.event = callback; };
    },
  };
});

const account: AccountInfo = {
  homeAccountId: "synthetic-home", localAccountId: "synthetic-user", environment: "synthetic",
  tenantId: "synthetic-tenant", username: "test-taxpayer@example.invalid",
};
beforeEach(() => {
  vi.resetModules();
  state.account = null;
  state.event = undefined;
  state.initialize.mockReset().mockResolvedValue(undefined);
  state.login.mockReset().mockResolvedValue({ account });
  state.logout.mockReset().mockResolvedValue(undefined);
  vi.stubEnv("VITE_PORTAL_CLIENT_ID", "synthetic-client");
  vi.stubEnv("VITE_TENANT_ID", "synthetic-tenant");
  vi.stubEnv("VITE_API_SCOPE", "api://synthetic/Cases.Access");
  vi.stubGlobal("window", { location: { origin: "http://localhost:5173" } });
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

it("publishes identity only after completed login and retains secure callback/cache configuration", async () => {
  const { signIn, subscribeAccount } = await import("./auth");
  const changed = vi.fn();
  subscribeAccount(changed);
  expect(changed).toHaveBeenLastCalledWith(null);
  await signIn();
  expect(changed).toHaveBeenLastCalledWith(account);
  expect(state.configuration).toMatchObject({
    auth: { redirectUri: "http://localhost:5173/auth/callback.html" },
    cache: { cacheLocation: "memoryStorage" },
  });
});

it("does not publish an authenticated identity after failed login", async () => {
  state.login.mockRejectedValue(new Error("synthetic blocked sign-in"));
  const { signIn, subscribeAccount } = await import("./auth");
  const changed = vi.fn();
  subscribeAccount(changed);
  await expect(signIn()).rejects.toThrow("blocked sign-in");
  expect(changed).toHaveBeenCalledExactlyOnceWith(null);
});

it("shares initialization and a single popup across concurrent sign-in requests", async () => {
  let initialized!: () => void;
  state.initialize.mockReturnValueOnce(new Promise<void>((resolve) => { initialized = resolve; }));
  const { signIn } = await import("./auth");
  const first = signIn();
  const second = signIn();
  expect(second).toBe(first);
  expect(state.initialize).toHaveBeenCalledOnce();
  expect(state.login).not.toHaveBeenCalled();
  initialized();
  await Promise.all([first, second]);
  expect(state.login).toHaveBeenCalledExactlyOnceWith({ scopes: ["api://synthetic/Cases.Access"] });
});

it("overrides an interrupted popup only on an explicit restart after failure", async () => {
  state.login.mockRejectedValueOnce(Object.assign(new Error("interaction_in_progress"), {
    errorCode: "interaction_in_progress",
  }));
  const { signIn } = await import("./auth");
  await expect(signIn()).rejects.toThrow("interaction_in_progress");
  expect(state.login).toHaveBeenCalledExactlyOnceWith({ scopes: ["api://synthetic/Cases.Access"] });
  await signIn(true);
  expect(state.login).toHaveBeenLastCalledWith({
    scopes: ["api://synthetic/Cases.Access"], overrideInteractionInProgress: true,
  });
});

it("updates identity on active-account changes and clears it after logout", async () => {
  const { EventType } = await import("@azure/msal-browser");
  const { signIn, subscribeAccount } = await import("./auth");
  const changed = vi.fn();
  const unsubscribe = subscribeAccount(changed);
  await signIn();
  const next = { ...account, username: "other-taxpayer@example.invalid" };
  state.account = next;
  state.event?.({ eventType: EventType.ACTIVE_ACCOUNT_CHANGED } as EventMessage);
  expect(changed).toHaveBeenLastCalledWith(next);
  state.account = null;
  state.event?.({ eventType: EventType.LOGOUT_SUCCESS } as EventMessage);
  expect(changed).toHaveBeenLastCalledWith(null);
  unsubscribe();
  changed.mockClear();
  state.event?.({ eventType: EventType.ACTIVE_ACCOUNT_CHANGED } as EventMessage);
  expect(changed).not.toHaveBeenCalled();
});

it("logs out through Microsoft using only the active account and portal return URL", async () => {
  const { signIn, signOut } = await import("./auth");
  await signIn();
  await signOut();
  expect(state.logout).toHaveBeenCalledExactlyOnceWith({
    account, postLogoutRedirectUri: "http://localhost:5173",
  });
});
