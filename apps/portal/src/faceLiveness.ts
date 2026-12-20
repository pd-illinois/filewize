// Browser side of the demo liveness check. The Azure AI Vision Face SDK is gated: it is
// fetched at build time by tools/fetch-face-sdk.mjs and is not part of the repository.
// When it is missing the loader fails and the flow falls back to assisted verification.
export type FaceRunErrorCode = "face_sdk_unavailable" | "camera_unavailable" | "liveness_not_completed";

export class FaceRunError extends Error {
  constructor(readonly code: FaceRunErrorCode) { super(code); }
}

// Resolves when the browser part finished. The backend still decides the result.
export type FaceRunner = (host: HTMLElement, authToken: string) => Promise<void>;

type FaceElement = HTMLElement & { start(sessionAuthorizationToken: string): Promise<unknown> };

const sdkPath = "/face-sdk/FaceLivenessDetector.js";
const elementName = "azure-ai-vision-face-ui";
const cameraErrors = new Set(["CameraPermissionDenied", "CameraStartupFailure"]);

let loading: Promise<void> | undefined;

function loadSdk(): Promise<void> {
  loading ??= import(/* @vite-ignore */ sdkPath).then(() => undefined).catch(() => {
    loading = undefined;
    throw new FaceRunError("face_sdk_unavailable");
  });
  return loading;
}

function classify(cause: unknown): FaceRunError {
  const liveness = (cause as { livenessError?: unknown } | null)?.livenessError;
  return new FaceRunError(typeof liveness === "string" && cameraErrors.has(liveness)
    ? "camera_unavailable" : "liveness_not_completed");
}

export const runFaceLiveness: FaceRunner = async (host, authToken) => {
  await loadSdk();
  if (!customElements.get(elementName)) throw new FaceRunError("face_sdk_unavailable");
  const element = document.createElement(elementName) as FaceElement;
  host.replaceChildren(element);
  try {
    await element.start(authToken);
  } catch (cause) {
    throw classify(cause);
  } finally {
    element.remove();
  }
};
