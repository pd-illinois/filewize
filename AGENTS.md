# Guidance for AI coding agents and contributors

These rules apply to anyone (human or AI assistant) changing this repository.

## Project ground rules

1. Private endpoints, VNets and private networking are optional and not required for this
   project. Do not add new networking infrastructure unless explicitly requested. Preserve
   existing security controls.

## 1. Project objective

Filewize is an educational prototype for preventing identity-theft tax-refund fraud while
reducing unnecessary holds and examiner workload. The system must help:

- Identify suspicious returns for appropriate review.
- Verify a taxpayer's identity through secure, authorized proofing workflows.
- Verify that the person is responding about the specific tax return in question.
- Route unresolved or suspicious cases to an authorized examiner.
- Release a hold only through an approved, auditable backend process.

Optimize for correctness, explainability, privacy, accessibility, maintainability and a working
end-to-end demonstration, not for maximum automation at the expense of legitimate taxpayers.

## 2. Business process

1. A tax return is received and evaluated by the Fraud capability.
2. The Fraud agent calls the fraud-scoring service and receives a risk result and indicators.
3. Policy decides whether the return proceeds, is held, or requires review. A model score is a
   risk signal, not a finding of fraud.
4. When identity verification is required, the case is referred to the Verification agent.
5. The Verification agent starts a secure verification session and guides the applicant.
6. Document processing extracts ID fields and may assess manipulation. This does not by itself
   establish that the document is genuine or that the applicant owns the identity.
7. An authorized identity-proofing provider, or an explicitly identified demo adapter, returns
   the identity-proofing result.
8. A separate return-specific challenge confirms the applicant is responding about the relevant
   return. Do not use personal-history or public-record questions as identity proof.
9. A deterministic backend policy service evaluates all required results, outstanding fraud
   signals, case state and approval requirements.
10. Incomplete, inconsistent, suspicious or out-of-policy cases go to an examiner. Hold release
    requires an authorized backend action and an audit record.

A failed or unavailable digital verification route must not automatically be treated as
confirmed fraud. Provide a pending, assisted or examiner-review path.

## 3. Agent boundaries

- **Fraud agent:** orchestrates fraud scoring and communicates risk indicators. It does not
  determine guilt, deny a refund, or release a hold.
- **Verification agent:** orchestrates identity proofing, document submission and analysis,
  return-specific verification, status communication and examiner escalation. It does not
  independently establish identity or release a hold.
- **Taxpayer Help and Examiner Assistant agents:** advisory, read-only assistants with narrow
  scopes.
- **Backend services:** perform model inference, document extraction and analysis, assertion
  validation, challenge validation, policy evaluation, case updates and hold-release operations.

Agents are connected through shared, authenticated case/workflow APIs and queues. Do not
replace an agent's identity, instructions or orchestration as a shortcut.

## 4. Architecture principles

- Inspect the repository before choosing frameworks, SDKs or integration mechanisms.
- Reuse existing patterns, clients, configuration, authentication, logging and tests.
- Keep LLM orchestration separate from deterministic business decisions.
- Treat backend services and persisted case state as authoritative; never trust an
  LLM-generated status, score, approval or identity claim.
- Keep model inference and policy decisions behind typed, validated service interfaces.
- Make operations that change case or hold state authenticated, authorized, auditable and
  idempotent.
- Fail closed for release operations.
- Prefer simple, modular components over new frameworks or large abstractions.

## 5. Data and model rules

- Use synthetic taxpayer, return, device and identity data only.
- Never place real taxpayer information, Federal Tax Information, real SSNs/ITINs, real licence
  numbers, real identity documents or production credentials in source control, sample files,
  tests, prompts or ordinary logs.
- Treat public fraud datasets as general benchmarks only; they are not tax-return data and must
  not be represented as such.
- Treat synthetic ID-document research datasets as support for a document-tampering prototype,
  not proof that a real licence is genuine. Check dataset licences before use.
- Keep raw datasets out of Git. Track source, version, permitted use, checksums, labels,
  preprocessing and split methodology in a concise manifest.
- Prevent train/test leakage across related records, originals and manipulated variants,
  taxpayers and devices.
- Report precision, recall, PR-AUC, confusion matrix and threshold rationale. Do not report
  unmeasured results, and do not describe an uncalibrated score as a real-world probability.
- Document synthetic-data assumptions wherever model results are presented.

## 6. Identity and verification rules

- Separate document reading, tampering assessment, identity proofing and return-specific
  verification. They answer different questions.
- OCR success is not authenticity; a low tampering score is not identity proof; a document match
  is not proof of live presence.
- Use only approved identity providers and authorized interfaces. Do not scrape government
  systems or invent availability of private verification APIs.
- Validate provider, signature, audience, expiry and nonce/transaction binding on external
  assertions before accepting them.
- Use short-lived, single-use challenge tokens with retry limits and replay protection.
- Keep raw ID images in protected storage; pass agents only minimal result metadata.
- Provide an accessible alternative or examiner-assisted route.

## 7. Hold-release and examiner controls

- Hold-release eligibility is calculated by deterministic backend policy, not by an LLM.
- Distinguish `eligible_for_release_review` from `hold_released`.
- Require explicit authorized examiner approval before release.
- A release must validate case state, policy result, caller authorization, approval evidence and
  idempotency, then write an audit event.
- Never allow an agent to manufacture, reuse or bypass an approval token.
- Record who/what acted, when, the policy/model version and the outcome, without logging
  sensitive document contents or secrets.

## 8. Coding and collaboration rules

- Make the smallest coherent change that meets the objective; do not refactor unrelated code.
- Preserve existing public interfaces unless the change explicitly calls for it.
- Do not invent environment variables, resource names, credentials, endpoints or test results.
- Do not add dependencies without checking they are necessary and well maintained.
- Do not create Azure resources, incur costs or deploy without the maintainer's approval.
- Comments should explain non-obvious business rules or security constraints only.
- Update the relevant README, API contract or data dictionary when behaviour changes.

## 9. Testing expectations

Run the most relevant checks and report the actual commands and outcomes. At minimum cover
success paths and validation failures; missing, malformed, stale or inconclusive inputs; timeouts
and safe retries; authorization failures; replayed challenge or release requests; case-state
transitions and audit events; agent tool failures without fabricated success; and privacy-safe
logging. Use synthetic fixtures and never call real identity providers in automated tests.

## 10. Definition of done

- The behaviour is implemented within the existing architecture.
- Relevant tests pass, or remaining failures are identified.
- Error and inconclusive paths are handled safely.
- Security, authorization, privacy and audit requirements are preserved.
- Only necessary documentation is updated.
- The summary states what changed, what was tested, limitations and manual steps required.
