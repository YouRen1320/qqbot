# Security policy

## Reporting a vulnerability

Use the repository's private GitHub Security Advisory flow. Do not open a public issue containing tokens, private logs, exploit details, QQ account data, or group content.

## Supported versions

Until a stable release exists, only the latest tagged alpha release is supported.

## Operator responsibilities

- Rotate every credential before first public deployment.
- Use dedicated, least-privilege provider keys and spending limits.
- Keep `.env`, OneBot/NapCat state, cookies, databases, logs, and backups out of Git and container registries.
- Match the OneBot access token on both ends.
- Restrict the HTTP/WebSocket listener to a trusted network.
- Review moderation and group-management policies before enabling them.

## Group-management tools

`FEATURE_GROUP_TOOLS` enables the Agent path, but state-changing member requests remain denied unless `ALLOW_MEMBER_GROUP_TOOLS=true`. The latter exists for compatibility and is not recommended.

Model prompts are not authorization. Every new mutating tool must implement Python-level identity, target, rate, and role checks plus an audit record.
Existing mutating Agent tools also require explicit action intent and an @ mention or numeric target grounded in the current request; historical context alone cannot select a target.

`FEATURE_MESSAGE_REACTIONS` uses a NapCat-specific extension and is disabled for the base OneBot deployment. `FEATURE_TEXT_MODERATION` enables an opinionated bundled policy and can cause destructive group actions; review its vocabulary and thresholds before enabling it.

## Self-maintenance

Self-maintenance is experimental because it can transmit logs, chat history, and code to a model, then rewrite source files. It is disabled by default and requires:

1. an explicit feature flag;
2. an administrator-only private command;
3. a generated plan that passes path and syntax validation;
4. explicit confirmation;
5. a writable source mount.

Automatic commits and pushes are separate host-side opt-ins. Keep protected branches and mandatory CI reviews enabled even when using this feature.
The application and host watchdog share the same single-level path allowlist. Failed batches retain or archive recovery metadata rather than guessing backup mappings.

## Release checks

Before publishing a release:

- run the test and lint suite;
- scan the working tree and full Git history for secrets;
- inspect `docker history` and the image filesystem;
- verify `.env`, runtime data, and custom profiles are absent;
- review dependency and image advisories;
- test the documented clean-clone startup path.
