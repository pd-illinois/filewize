export function Brand({ subtitle = "Taxpayer portal" }: { subtitle?: string }) {
  return <a className="brand" href="/" aria-label="Filewize home">
    <img src="/brand/app-icon-96.png" width="40" height="40" alt="" />
    <span>Filewize<span className="brand-caption">{subtitle}</span></span>
  </a>;
}
