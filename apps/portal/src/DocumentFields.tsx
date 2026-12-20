import {
  acceptedDocuments, filingDocumentCategories, type DocumentSelection, type FilingDocumentType,
} from "./documents";
import { DocumentPreview } from "./DocumentPreview";
import { Icon } from "./Icon";

export function DocumentFields({ selection, onChange, error, disabled = false }: {
  selection: DocumentSelection;
  onChange: (kind: FilingDocumentType, files: File[]) => void;
  error: string;
  disabled?: boolean;
}) {
  return <section className="document-fields" aria-labelledby="documents-title">
    <h3 id="documents-title">Required supporting documents</h3>
    <p className="hint" id="documents-guidance">Add one sample W-2 and a sample driver's license.
      PNG, JPG/JPEG, or PDF. Up to 10 MB per file, 30 MB combined, and 20 files per filing.</p>
    {error && <p className="error" id="document-error" role="alert">{error}</p>}
    <div className="document-categories">
      {filingDocumentCategories.map(({ type, label, hint }) => <div className="document-category" key={type}>
        <div className="document-category-heading"><Icon name="document" />
          <div><label htmlFor={`document-${type}`}>{label}<span className="required-label">Required</span></label>
            <p className="hint" id={`hint-${type}`}>{hint}</p></div>
        </div>
        <div className="document-upload-row">
          <div className="document-upload-controls">
            <input id={`document-${type}`} type="file" accept={acceptedDocuments}
              multiple={type === "driver_license"} disabled={disabled}
              required={selection[type].length === 0} aria-invalid={Boolean(error)}
              aria-describedby={`documents-guidance hint-${type}${error ? " document-error" : ""}`}
              onChange={(event) => {
                const files = Array.from(event.currentTarget.files || []);
                if (files.length) onChange(type, files);
                event.currentTarget.value = "";
              }} />
            {selection[type].length > 0 && <ul className="document-list" aria-label={`${label} selected files`}>
              {selection[type].map((file, index) => <li key={`${file.name}:${index}`}>
                <span className="document-name">{file.name}</span>
                <span className="hint">{file.size < 1024 * 1024
                  ? `${Math.max(1, Math.ceil(file.size / 1024))} KB`
                  : `${(file.size / (1024 * 1024)).toFixed(1)} MB`}</span>
                <button type="button" className="text-button" disabled={disabled}
                  aria-label={`Remove ${file.name} from ${label}`}
                  onClick={() => onChange(type, selection[type].filter((_, position) => position !== index))}>Remove</button>
              </li>)}
            </ul>}
          </div>
          <DocumentPreview files={selection[type]} label={label} />
        </div>
      </div>)}
    </div>
    <p className="hint">Files are uploaded when you choose Read my documents. Uploads stay in private Azure quarantine
      and are <strong>not malware-scanned</strong>. Uploading a license does not verify identity.
      Re-selecting files replaces that category's selection.</p>
  </section>;
}
