import { broadcastResponseToMainFrame } from "@azure/msal-browser/redirect-bridge";

export const completion = broadcastResponseToMainFrame().catch(() => {
  document.body.textContent = "Sign-in could not finish. Close this window and retry from the original examiner.";
});
