# Trusted code execution runtime

## Boundary

The engineering stages `spring-cloud-code`, `web-frontend-code`, and `fullstack-integration` are not semantic Author jobs. They require an explicit code execution contract at Session initialization. The external implementation Agent may edit only the bound Git worktree and allowlisted roots. It does not decide whether verification passed.

Runtime executes the frozen command vectors with `shell=false`, captures stdout/stderr and exit codes, binds every log by SHA-256, verifies the complete Git changeset, and only then runs the semantic/trace Gate. A model-authored build or test claim has no authority.

## Contract

The JSON supplied through `init --code-execution-contract` must conform to `schemas/execution/code-execution-contract.schema.json` and bind:

- exact stage, absolute Git root, and 40-character base commit;
- clean starting worktree;
- allowed write roots and protected paths;
- network policy declaration;
- argv arrays, working directories, timeouts, and all mandatory command kinds.

The contract is hash-bound into the Session. Any later mutation fails closed.

For `web-frontend-code`, the contract must also bind a `technology_baseline`.
The supported `VUE3_TYPESCRIPT_VITE_VITEST_PLAYWRIGHT` profile is projected
verbatim into every Request together with its SHA-256. Before any project-defined
command runs, Runtime validates the real `package.json` and lockfile, Vue 3 and
TypeScript source, Vite/Vue configuration, Vitest TypeScript tests, Playwright
browser tests, and the approved semantic-component policy. Project scripts such
as `node --test` or a custom syntax checker cannot substitute for these tools.

`OFFLINE_REQUIRED` is a Host requirement and is recorded in the request and command environment; the process runner does not claim to create an operating-system network namespace. The Host must provide that isolation. Use `PROJECT_DEFAULT` unless the Host can prove offline isolation.

## Request and acceptance

`prepare-code` writes one code task containing the current task only, scope-map-filtered hash-verified upstream unit Artifacts, the frozen worktree and command contract, a dynamically compiled result Schema limited to the current Unit and scoped upstream IDs, and prior Runtime failure evidence for a bounded repair.

When a technology baseline is present, the Request also contains the full
baseline and `technology_baseline_sha256`; the implementation Agent must not
replace it merely because the starting worktree has no package manifest.

Before invoking a strict Structured Output Provider, run `scripts/code_agent_host_adapter.py prepare`. New Requests bind both the authoritative Runtime `result_schema` and the Provider-only strict `host_result_schema`; historical Requests are compiled deterministically by the adapter without rewriting the frozen Request. The Provider returns the strict `{response: ...}` envelope. Run `scripts/code_agent_host_adapter.py unwrap` to remove only transport nulls and validate the restored result against the original Runtime Schema before `accept-code`.

One mutable worktree has one active code task. Backend and frontend may run in parallel only when they use separate Sessions and separate worktrees.

The implementation Agent returns a `code-task-result` and declares the entire Git changeset. `accept-code` independently compares it with Git, rejects writes outside the allowlist or into protected paths, executes every command, rechecks that verification did not mutate source, and writes a source manifest, an execution receipt, immutable command logs, and the normal Unit/Gate evidence.

Command or content-Gate failure enters bounded `CODE_REPAIR`. Path-policy, identity, base-commit, contract, request-hash, or source-mutation violations are hard `BLOCKED`. Engineering failures cannot be converted to semantic `PASS_WITH_DEBT`.

Assembly revalidates receipt hashes, command logs, the live Git changeset, and every changed source hash. A post-Gate edit therefore prevents delivery and Handoff creation.

## Example

```json
{
  "schema_version": 1,
  "stage": "spring-cloud-code",
  "executor_mode": "EXTERNAL_TOOL_AGENT_RUNTIME_VERIFIED",
  "project_root": "/absolute/path/to/backend-worktree",
  "base_commit": "0123456789abcdef0123456789abcdef01234567",
  "require_clean_worktree": true,
  "network_policy": "PROJECT_DEFAULT",
  "allowed_write_roots": ["service-a", "database/migrations"],
  "protected_paths": [".git", "Skills", "contracts/approved"],
  "commands": [
    {"command_id": "CMD-BUILD", "kind": "BUILD", "argv": ["./mvnw", "-q", "-DskipTests", "package"], "cwd": ".", "timeout_seconds": 1200},
    {"command_id": "CMD-TEST", "kind": "TEST", "argv": ["./mvnw", "-q", "test"], "cwd": ".", "timeout_seconds": 1200},
    {"command_id": "CMD-STATIC", "kind": "STATIC", "argv": ["./mvnw", "-q", "verify", "-DskipTests"], "cwd": ".", "timeout_seconds": 1200},
    {"command_id": "CMD-SECURITY", "kind": "SECURITY", "argv": ["./scripts/security-check"], "cwd": ".", "timeout_seconds": 1200},
    {"command_id": "CMD-MIGRATION", "kind": "MIGRATION", "argv": ["./scripts/validate-migrations"], "cwd": ".", "timeout_seconds": 1200}
  ]
}
```

Commands are project-specific and must be approved before Session creation. Do not copy placeholder commands into production.
