import { useEffect, useRef, useState } from "react";
import { documentContentType } from "./documents";
import { Icon } from "./Icon";

function useObjectUrl(file: File) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (typeof URL.createObjectURL !== "function") return;
    const created = URL.createObjectURL(file);
    setUrl(created);
    return () => URL.revokeObjectURL(created);
  }, [file]);
  return url;
}

const isImage = (file: File) => documentContentType(file).startsWith("image/");

function Viewer({ file, onClose }: { file: File; onClose: () => void }) {
  const url = useObjectUrl(file);
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    close.current?.focus();
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("keydown", onKey); previous?.focus(); };
  }, [onClose]);
  return <div className="preview-backdrop" onClick={onClose}>
    <div className="preview-modal" role="dialog" aria-modal="true" aria-label={`Preview of ${file.name}`}
      onClick={(event) => event.stopPropagation()}>
      <div className="preview-modal-header">
        <strong className="document-name">{file.name}</strong>
        <button type="button" ref={close} className="secondary" onClick={onClose}>Close</button>
      </div>
      {url && (isImage(file)
        ? <img src={url} alt={`Enlarged preview of ${file.name}`} />
        : <iframe src={url} title={`Enlarged preview of ${file.name}`} />)}
    </div>
  </div>;
}

function Thumbnail({ file, onOpen }: { file: File; onOpen: () => void }) {
  const url = useObjectUrl(file);
  return <button type="button" className="preview-tile" onClick={onOpen}
    aria-label={`Enlarge preview of ${file.name}`}>
    <span className="preview-thumb">
      {url && isImage(file)
        ? <img src={url} alt="" />
        : <span className="preview-pdf"><Icon name="document" />PDF</span>}
    </span>
    <span className="preview-caption">{file.name}</span>
  </button>;
}

export function DocumentPreview({ files, label }: { files: File[]; label: string }) {
  const [open, setOpen] = useState<File>();
  const [closeViewer] = useState(() => () => setOpen(undefined));
  if (!files.length) return null;
  return <div className="preview-pane" role="group" aria-label={`${label} preview`}>
    <p className="hint">Preview. Select a document to enlarge it.</p>
    <div className="preview-grid">
      {files.map((file, index) => <Thumbnail key={`${file.name}:${index}`} file={file}
        onOpen={() => setOpen(file)} />)}
    </div>
    {open && <Viewer file={open} onClose={closeViewer} />}
  </div>;
}