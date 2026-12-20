# Security policy

Filewize is an **educational prototype** that uses **synthetic data only**. It is not a
production tax system and must never be used with real taxpayer information.

## Reporting a vulnerability

Please report suspected vulnerabilities privately using GitHub's
[private vulnerability reporting](https://github.com/pd-illinois/filewize/security/advisories/new)
rather than a public issue. Include the affected component, reproduction steps and impact.
You can expect an acknowledgement within a few business days; this is a best-effort,
volunteer-maintained project.

## Scope and handling of secrets

- Never commit credentials, tokens, tenant or subscription identifiers belonging to a real
  environment, or real identity documents.
- If you find a secret in the repository, report it privately; do not open a public issue.
- Deployments are created in your own Azure tenant. You are responsible for their cost,
  network exposure and data handling.
