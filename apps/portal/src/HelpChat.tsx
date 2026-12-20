import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { askHelp } from "./api";
import { Icon } from "./Icon";

type Turn = { role: "you" | "assistant"; text: string };
const MAX_CHARS = 1000;
const GREETING = "Hello, I'm TaxPayer Help. I can explain your claim status and answer general Pennsylvania tax questions.";
const SUGGESTIONS = [
  "What is the status of my claim?",
  "Do I need to verify my identity?",
  "What is the Pennsylvania income tax rate?",
];

// Replies may use **bold**; render only that, as text nodes, never as HTML.
function formatReply(text: string): ReactNode[] {
  return text.split(/\*\*(.+?)\*\*/g).map((part, index) =>
    index % 2 ? <strong key={index}>{part}</strong> : part);
}

export function HelpChat() {
  const [open, setOpen] = useState(false);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const launcher = useRef<HTMLButtonElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (open) field.current?.focus();
  }, [open]);
  useEffect(() => {
    log.current?.scrollTo?.({ top: log.current.scrollHeight });
  }, [turns, busy, open]);

  function close() {
    setOpen(false);
    launcher.current?.focus();
  }

  async function ask(raw: string) {
    const text = raw.trim();
    if (!text || busy) return;
    setBusy(true);
    setError("");
    setTurns((current) => [...current, { role: "you", text }]);
    setMessage("");
    try {
      const { reply } = await askHelp(text);
      setTurns((current) => [...current, { role: "assistant", text: reply }]);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "The assistant could not answer.");
    } finally {
      setBusy(false);
      field.current?.focus();
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void ask(message);
  }

  function composerKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void ask(message);
    }
  }

  return <div className="chat-widget">
    {open && <section className="chat-popover" role="dialog" aria-labelledby="chat-title"
      onKeyDown={(event) => { if (event.key === "Escape") close(); }}>
      <header className="chat-header">
        <span className="chat-avatar" aria-hidden="true"><Icon name="chat" /></span>
        <div className="chat-identity">
          <h2 id="chat-title">TaxPayer Help</h2>
          <p><span className="chat-status" aria-hidden="true" />AI assistant &middot; General information only</p>
        </div>
        <button type="button" className="chat-close" aria-label="Close chat" onClick={close}>
          <Icon name="close" />
        </button>
      </header>
      <div className="chat-log" role="log" aria-live="polite" aria-label="Conversation" ref={log}>
        <div className="chat-row chat-row-assistant">
          <span className="chat-avatar chat-avatar-small" aria-hidden="true"><Icon name="chat" /></span>
          <p className="chat-bubble chat-assistant">{GREETING}</p>
        </div>
        {turns.map((turn, index) => <div key={index} className={`chat-row chat-row-${turn.role}`}>
          {turn.role === "assistant" && <span className="chat-avatar chat-avatar-small" aria-hidden="true">
            <Icon name="chat" /></span>}
          <p className={`chat-bubble chat-${turn.role}`}>
            <span className="sr-only">{turn.role === "you" ? "You: " : "TaxPayer Help: "}</span>
            {turn.role === "assistant" ? formatReply(turn.text) : turn.text}
          </p>
        </div>)}
        {busy && <div className="chat-row chat-row-assistant" role="status">
          <span className="chat-avatar chat-avatar-small" aria-hidden="true"><Icon name="chat" /></span>
          <p className="chat-bubble chat-assistant chat-typing" aria-label="TaxPayer Help is typing">
            <span /><span /><span />
          </p>
        </div>}
        {error && <p role="alert" className="chat-error">{error}</p>}
      </div>
      {turns.length === 0 && <div className="chat-suggestions" aria-label="Suggested questions">
        {SUGGESTIONS.map((text) => <button key={text} type="button" className="chat-chip" disabled={busy}
          onClick={() => void ask(text)}>{text}</button>)}
      </div>}
      <form className="chat-composer" onSubmit={submit}>
        <label className="sr-only" htmlFor="chat-input">Your question</label>
        <textarea id="chat-input" ref={field} rows={1} value={message} maxLength={MAX_CHARS}
          placeholder="Type your question" disabled={busy} onChange={(e) => setMessage(e.target.value)}
          onKeyDown={composerKey} />
        <button type="submit" className="chat-send" aria-label="Send" disabled={busy || !message.trim()}>
          <Icon name="send" />
        </button>
      </form>
      <p className="chat-disclaimer">Not tax or legal advice. Never share a Social Security number or tax ID.</p>
    </section>}
    <button type="button" ref={launcher} className="chat-launcher" aria-expanded={open}
      aria-label={open ? "Close TaxPayer Help chat" : "Open TaxPayer Help chat"}
      onClick={() => (open ? close() : setOpen(true))}>
      <Icon name={open ? "close" : "chat"} />
    </button>
  </div>;
}
