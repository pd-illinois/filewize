import {
  EventType, PublicClientApplication, createNestablePublicClientApplication,
  type AccountInfo, type IPublicClientApplication,
} from "@azure/msal-browser";
import { app, nestedAppAuth } from "@microsoft/teams-js";

export interface Configuration {
  tenantId: string; clientId: string; scope: string; configured: boolean;
}
export interface Session {
  client: IPublicClientApplication; scope: string; embedded: boolean;
  publishAccount: () => void; dispose: () => void;
}

export async function createSession(
  configuration: Configuration, onAccount: (account: AccountInfo | null) => void,
  embedded = window.self !== window.top,
): Promise<Session> {
  if (!configuration.configured) throw new Error("Workforce identity is not configured.");
  if (embedded) {
    await app.initialize();
    if (!nestedAppAuth.isNAAChannelRecommended()) {
      throw new Error("This Teams client does not support secure nested sign-in. Update Teams or use the direct workbench in Edge.");
    }
  }
  const options = {
    auth: {
      clientId: configuration.clientId,
      authority: `https://login.microsoftonline.com/${configuration.tenantId}`,
      redirectUri: embedded
        ? `brk-multihub://${window.location.host}`
        : new URL("/auth/callback.html", window.location.origin).href,
      supportsNestedAppAuth: embedded,
    },
    cache: { cacheLocation: "memoryStorage" as const },
  };
  let brokered = false;
  const client = embedded
    ? await createNestablePublicClientApplication(options, undefined, (configuration, controller) => {
      brokered = true;
      return new PublicClientApplication(configuration, controller);
    })
    : new PublicClientApplication(options);
  if (embedded && !brokered) {
    throw new Error("The Teams authentication broker is unavailable. Update Teams or use the direct workbench in Edge.");
  }
  if (!embedded) await client.initialize();
  onAccount(null);
  const publishAccount = () => onAccount(client.getActiveAccount());
  const callback = client.addEventCallback((event) => {
    if (event.eventType === EventType.ACTIVE_ACCOUNT_CHANGED
      || event.eventType === EventType.LOGOUT_SUCCESS) publishAccount();
  });
  return {
    client, scope: configuration.scope, embedded, publishAccount,
    dispose: () => { if (callback) client.removeEventCallback(callback); },
  };
}

export async function signIn(current: Session) {
  const request = { scopes: [current.scope] };
  const response = current.embedded
    ? await current.client.acquireTokenPopup(request)
    : await current.client.loginPopup(request);
  if (!response.account) throw new Error("Sign-in returned no authenticated account.");
  current.client.setActiveAccount(response.account);
  current.publishAccount();
}

export async function signOut(current: Session) {
  const account = current.client.getActiveAccount();
  if (current.embedded) {
    await current.client.clearCache({ account: account ?? undefined });
    current.client.setActiveAccount(null);
    current.publishAccount();
    return;
  }
  await current.client.logoutRedirect({
    account, postLogoutRedirectUri: window.location.origin,
  });
}
