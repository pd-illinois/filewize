import { useEffect, useRef, useState } from "react";
import type { Pa40Signature, Pa40SignatureRequest } from "./api";

type Mode = "draw" | "type";
export type SignaturePart = Pick<Pa40SignatureRequest, "method" | "signature_image" | "typed_name">;
const WIDTH = 600;
const HEIGHT = 160;

export const signatureDeclaration = "I declare that I reviewed this PA-40 draft and that the information "
  + "shown is true and complete for this demo. I understand that this is a practice signature recorded by the "
  + "Filewize demo and that nothing is filed with Pennsylvania.";

export function Pa40SignaturePanel({ enabled, busy, signed, onSign }: {
  enabled: boolean; busy: boolean; signed?: Pa40Signature;
  onSign: (request: SignaturePart) => Promise<void>;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const drawing = useRef(false);
  const [mode, setMode] = useState<Mode>("draw");
  const [inked, setInked] = useState(false);
  const [typed, setTyped] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [replacing, setReplacing] = useState(false);

  function context() {
    const ctx = canvas.current?.getContext("2d");
    if (ctx) { ctx.lineWidth = 3; ctx.lineCap = "round"; ctx.lineJoin = "round"; ctx.strokeStyle = "#201f1e"; }
    return ctx;
  }
  function point(event: React.PointerEvent<HTMLCanvasElement>) {
    const box = event.currentTarget.getBoundingClientRect();
    return { x: (event.clientX - box.left) * (WIDTH / box.width), y: (event.clientY - box.top) * (HEIGHT / box.height) };
  }
  function start(event: React.PointerEvent<HTMLCanvasElement>) {
    if (!enabled || busy) return;
    event.currentTarget.setPointerCapture?.(event.pointerId);
    const ctx = context();
    if (!ctx) return;
    const { x, y } = point(event);
    drawing.current = true;
    ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + 0.01, y); ctx.stroke();
    setInked(true);
  }
  function move(event: React.PointerEvent<HTMLCanvasElement>) {
    if (!drawing.current) return;
    const ctx = context();
    if (!ctx) return;
    const { x, y } = point(event);
    ctx.lineTo(x, y); ctx.stroke();
  }
  function stop() { drawing.current = false; }
  function clear() {
    canvas.current?.getContext("2d")?.clearRect(0, 0, WIDTH, HEIGHT);
    setInked(false);
  }
  useEffect(() => { if (!enabled) { clear(); setAccepted(false); setTyped(""); } }, [enabled]);

  const ready = enabled && accepted && !busy && (mode === "draw" ? inked : typed.trim().length >= 2);
  async function submit() {
    if (mode === "draw") {
      const data = canvas.current?.toDataURL("image/png") ?? "";
      await onSign({ method: "drawn", signature_image: data.replace(/^data:image\/png;base64,/, "") });
    } else await onSign({ method: "typed", typed_name: typed.trim() });
    setReplacing(false);
  }

  if (signed && !replacing) {
    return <section className="signature-panel signed" aria-labelledby="signature-title" role="status">
      <h3 id="signature-title">Signed</h3>
      <p>{signed.method === "drawn" ? "Drawn signature" : "Typed signature"} recorded for {signed.signed_name} on{" "}
        {new Date(signed.signed_at).toLocaleString()}.</p>
      <p className="hint">Changing your name, address, or amounts removes this signature.</p>
      <button type="button" className="secondary" disabled={busy} onClick={() => setReplacing(true)}>Sign again</button>
    </section>;
  }
  return <section className="signature-panel" aria-labelledby="signature-title">
    <h3 id="signature-title">Sign your PA-40 draft</h3>
    <p className="hint">{enabled ? "Sign with your mouse, finger, or pen, or type your name instead."
      : "Confirm the PA-40 draft above to unlock signing."}</p>
    <div className="signature-modes" role="group" aria-label="Signature method">
      <button type="button" className={mode === "draw" ? "" : "secondary"} aria-pressed={mode === "draw"}
        disabled={!enabled} onClick={() => setMode("draw")}>Draw signature</button>
      <button type="button" className={mode === "type" ? "" : "secondary"} aria-pressed={mode === "type"}
        disabled={!enabled} onClick={() => setMode("type")}>Type my name instead</button>
    </div>
    <div hidden={mode !== "draw"}>
      <canvas ref={canvas} className="signature-canvas" width={WIDTH} height={HEIGHT}
        role="img" aria-label="Signature drawing area"
        onPointerDown={start} onPointerMove={move} onPointerUp={stop} onPointerLeave={stop} onPointerCancel={stop} />
      <button type="button" className="secondary" disabled={!enabled || !inked} onClick={clear}>Clear</button>
    </div>
    {mode === "type" && <label>Type your full name to sign
      <input value={typed} maxLength={160} disabled={!enabled} autoComplete="off"
        onChange={(event) => setTyped(event.target.value)} /></label>}
    <label className="sample-confirmation"><input type="checkbox" checked={accepted} disabled={!enabled}
      onChange={(event) => setAccepted(event.target.checked)} />{signatureDeclaration}</label>
    <div className="form-actions">
      <button type="button" disabled={!ready} onClick={() => void submit()}>{busy ? "Working..." : "Sign PA-40"}</button>
      {replacing && <button type="button" className="secondary" onClick={() => setReplacing(false)}>Cancel</button>}
    </div>
  </section>;
}
