export const documentCategories = [
  { type: "w2", label: "W-2 form", hint: "Sample wage and tax statement." },
  { type: "pa40", label: "PA-40 form", hint: "Sample Pennsylvania personal income tax return." },
  { type: "driver_license", label: "Driver's license", hint: "Sample identification. Add front and back if provided as separate images." },
] as const;
export const filingDocumentCategories = documentCategories.filter((category) => category.type !== "pa40");
export const acceptedDocuments = ".png,.jpg,.jpeg,.pdf,image/png,image/jpeg,application/pdf";
export const maxDocumentBytes = 10 * 1024 * 1024;
export type FilingDocumentType = (typeof filingDocumentCategories)[number]["type"];
export type DocumentSelection = Record<FilingDocumentType, File[]>;
export const emptyDocuments = (): DocumentSelection => ({ w2: [], driver_license: [] });

export function documentContentType(file: File): string {
  const extension = file.name.split(".").pop()?.toLowerCase();
  if (extension === "pdf") return "application/pdf";
  if (extension === "png") return "image/png";
  if (extension === "jpg" || extension === "jpeg") return "image/jpeg";
  throw new Error("Choose PNG, JPG/JPEG, or PDF files only.");
}

export function validateDocuments(selection: DocumentSelection, requireAll = true) {
  const files = Object.values(selection).flat();
  if (files.length > 20) throw new Error("Choose no more than 20 files per filing.");
  if (files.reduce((total, file) => total + file.size, 0) > 30 * 1024 * 1024)
    throw new Error("The combined documents must be 30 MB or less.");
  for (const file of files) {
    const type = documentContentType(file);
    if (file.type && file.type !== "application/octet-stream" && file.type !== type)
      throw new Error("A file's format does not match its extension. Choose PNG, JPG/JPEG, or PDF.");
    if (!file.size || file.size > maxDocumentBytes)
      throw new Error("Each document must be nonempty and 10 MB or less.");
  }
  if (requireAll && (!selection.w2.length || !selection.driver_license.length))
    throw new Error("Add one sample W-2 and at least one driver's-license file.");
  if (requireAll && selection.w2.length !== 1)
    throw new Error("This demo supports one W-2.");
}
