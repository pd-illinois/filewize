import { app, pages } from "@microsoft/teams-js";

export async function configureTab() {
  await app.initialize();
  if (!pages.config.isSupported()) throw new Error("Open this page from Teams when adding a channel tab.");
  const contentUrl = new URL("/", window.location.origin).href;
  pages.config.registerOnSaveHandler((event) => {
    void pages.config.setConfig({
      entityId: "filewize-examiner",
      suggestedDisplayName: "Filewize examiner",
      contentUrl,
      websiteUrl: contentUrl,
    }).then(() => event.notifySuccess()).catch(() => {
      event.notifyFailure("The examiner tab could not be saved. Retry in Teams.");
    });
  });
  pages.config.setValidityState(true);
}

export const completion = configureTab().catch(() => {
  document.getElementById("status")!.textContent =
    "Tab configuration is unavailable. Add this tab from a supported Teams client.";
});
