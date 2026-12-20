// @vitest-environment jsdom
import { expect, it } from "vitest";
import { FaceRunError, runFaceLiveness } from "./faceLiveness";

it("reports the SDK as unavailable, never as a pass, when it was not fetched", async () => {
  const failure = await runFaceLiveness(document.createElement("div"), "token").catch((cause: unknown) => cause);
  expect(failure).toBeInstanceOf(FaceRunError);
  expect((failure as FaceRunError).code).toBe("face_sdk_unavailable");
});
