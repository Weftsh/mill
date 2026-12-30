# Security Policy

Weft Factory (`Weftsh/mill`) is pre-implementation. Once code exists, report vulnerabilities privately through GitHub Security Advisories on this repository. Do not open a public issue.

## Scope and assumptions

- The control plane stores metadata only: no customer source code, transcripts, diffs, logs, model keys, consumer subscription tokens or secret values.
- Customer servers and workers are treated as untrusted for multi-tenant isolation; a worker must never obtain tokens, secrets or jobs belonging to another workspace.
- The agent runtime is untrusted code execution. The per-job sandbox, not agent policy text, is the security boundary.
- Blood is early pre-alpha. Its ownership checker has known gaps, and pure-Blood cryptography/TLS is unaudited. Production code uses `crypto.awslc` / `tls.awslc` or terminates TLS in front of Blood; Blood's memory safety is defense in depth, not the sandbox.
- Imported native libraries and SDK bridges are trusted code. Keep bridges stateless and minimal.

## Reporting

Include the affected component, commit, reproduction steps and impact. Never include real credentials, customer data or consumer subscription tokens in a report.
