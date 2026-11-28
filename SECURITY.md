# Security policy

## What counts

This repository ships Python scripts that inspect local backend projects and Markdown guides followed by coding agents. Please report privately:

- a script that executes untrusted code from an audited repository (e.g., via `import`, `eval`, or shell injection), reads/writes outside the target project or report directory, or leaks secret values (`.env`, tokens, database credentials) into generated reports;
- a crafted source file, migration, or filename that can inject misleading instructions into reports consumed by an agent;
- instructions in a `SKILL.md` or guide that steer an agent toward an unsafe command;
- a security flaw in `templates/starter_app/` (CORS, auth scoping, error handling, container hardening, SQL safety).

False alarms or missed audit findings in your application are not security vulnerabilities in this toolkit — please use the **False alarm** or **Missed problem** issue templates.

## How to report

Use **Security -> Report a vulnerability** on GitHub (private vulnerability reporting) with the affected file and a minimal reproduction. Do not open a public issue or PR before a fix is released.

## Supported versions

Only the latest release receives security fixes.
