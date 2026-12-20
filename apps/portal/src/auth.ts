import { EventType, PublicClientApplication, type AccountInfo } from "@azure/msal-browser";

const clientId = import.meta.env.VITE_PORTAL_CLIENT_ID;
const tenant = import.meta.env.VITE_TENANT_ID;
const scope = import.meta.env.VITE_API_SCOPE;
export const identityConfigured = Boolean(clientId && tenant && scope);
let client: PublicClientApplication | undefined;
let initialization: Promise<void> | undefined;
let signInPromise: Promise<void> | undefined;
const accountListeners = new Set<(account: AccountInfo | null) => void>();

export function subscribeAccount(listener: (account: AccountInfo | null) => void) {
  accountListeners.add(listener);
  listener(client?.getActiveAccount() ?? null);
  return () => { accountListeners.delete(listener); };
}

function publishAccount() {
  const account = client?.getActiveAccount() ?? null;
  for (const listener of accountListeners) listener(account);
}

async function identity() {
  if (!identityConfigured) throw new Error("Identity integration is not configured.");
  if (!client) {
    client = new PublicClientApplication({
      auth: {
        clientId,
        authority: `https://login.microsoftonline.com/${tenant}`,
        redirectUri: new URL("/auth/callback.html", window.location.origin).href,
      },
      cache: { cacheLocation: "memoryStorage" },
    });
    client.addEventCallback((event) => {
      if (event.eventType === EventType.ACTIVE_ACCOUNT_CHANGED
        || event.eventType === EventType.LOGOUT_SUCCESS) {
        publishAccount();
      }
    });
    initialization = client.initialize();
  }
  await initialization;
  return client;
}

async function performSignIn(restart: boolean): Promise<void> {
  const instance = await identity();
  const response = await instance.loginPopup({
    scopes: [scope],
    ...(restart ? { overrideInteractionInProgress: true } : {}),
  });
  instance.setActiveAccount(response.account);
  publishAccount();
}

export function signIn(restart = false): Promise<void> {
  signInPromise ??= performSignIn(restart).finally(() => { signInPromise = undefined; });
  return signInPromise;
}

export async function accessToken(): Promise<string> {
  const instance = await identity();
  const account = instance.getActiveAccount();
  if (!account) throw new Error("Sign in before accessing your cases.");
  const response = await instance.acquireTokenSilent({ account, scopes: [scope] });
  return response.accessToken;
}

export async function signOut(): Promise<void> {
  const instance = await identity();
  await instance.logoutRedirect({
    account: instance.getActiveAccount(),
    postLogoutRedirectUri: window.location.origin,
  });
}
