import { expect, it } from "vitest";
import { documentContentType, emptyDocuments, maxDocumentBytes, validateDocuments } from "./documents";

it.each([
  ["sample.PNG", "image/png"], ["sample.jpg", "image/jpeg"],
  ["sample.JPEG", "image/jpeg"], ["sample.pdf", "application/pdf"],
])("accepts supported document format %s", (name, type) => {
  const file = new File(["synthetic-only"], name, { type });
  expect(documentContentType(file)).toBe(type);
  expect(() => validateDocuments({ w2: [file], driver_license: [file] })).not.toThrow();
});

it("requires a document in every category and rejects unsupported or mismatched types", () => {
  expect(() => validateDocuments(emptyDocuments())).toThrow("at least one");
  const file = new File(["synthetic"], "sample.pdf", { type: "application/pdf" });
  expect(() => validateDocuments({ w2: [file, file], driver_license: [file] })).toThrow("one W-2");
  for (const file of [
    new File(["synthetic"], "script.svg", { type: "image/svg+xml" }),
    new File(["synthetic"], "sample.pdf", { type: "image/png" }),
  ]) {
    expect(() => validateDocuments({ ...emptyDocuments(), w2: [file] }, false)).toThrow();
  }
});

it("checks nonempty files, the exact 10 MB boundary, and the combined size limit", () => {
  const file = new File(["synthetic"], "sample.pdf", { type: "application/pdf" });
  const sized = (size: number) => {
    const result = new File([file], file.name, { type: file.type });
    Object.defineProperty(result, "size", { value: size });
    return result;
  };
  expect(() => validateDocuments({
    w2: [sized(maxDocumentBytes)], driver_license: [sized(maxDocumentBytes), sized(maxDocumentBytes)],
  })).not.toThrow();
  for (const size of [0, maxDocumentBytes + 1])
    expect(() => validateDocuments({ ...emptyDocuments(), w2: [sized(size)] }, false)).toThrow("10 MB");
  expect(() => validateDocuments({
    w2: [sized(maxDocumentBytes)], driver_license: [sized(maxDocumentBytes), sized(maxDocumentBytes), file],
  })).toThrow("30 MB");
});

it("limits a filing to twenty files", () => {
  const file = new File(["synthetic"], "sample.pdf", { type: "application/pdf" });
  expect(() => validateDocuments({
    w2: [file], driver_license: Array<File>(19).fill(file),
  })).not.toThrow();
  expect(() => validateDocuments({
    w2: [file], driver_license: Array<File>(20).fill(file),
  })).toThrow("20 files");
});
