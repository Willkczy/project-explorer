# Security policy

## Reporting a vulnerability

Please report security problems privately, through **Report a vulnerability** on this repository's Security tab (GitHub private vulnerability reporting). Do not open a public issue for them.

Include what you can of:

- the version or commit,
- how the project was served (`serve`, `serve --local` or the stdio server directly) and the policy fields involved,
- the steps that show the problem, using a synthetic repository where possible.

You should get a first reply within a week.

## What counts

The project's purpose is to share only what a policy allows, with only the users you list, and to do nothing but read. Reports that break one of these are in scope, for example:

- reading a file, a file name or Git history that the policy or the global rules close,
- reading outside the repository and its mounted worktrees,
- calling a tool on an OAuth-protected server without a valid token for an allowed user,
- making the server write, execute or connect to something.

[docs/security.md](docs/security.md) describes the design and its stated limits. The limits listed there, such as a host that modifies files during a read, or secrets in formats the scan does not recognise, are known and are not vulnerabilities by themselves.

## Supported versions

Fixes are made on the latest release.
