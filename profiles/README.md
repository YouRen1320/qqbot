# Custom profiles

Copy the bundled profile before customizing it:

```bash
cp -R ../src/qqbot_app/profiles/default ./mybot
```

Then set `QQBOT_PROFILE_DIR=/app/profiles/mybot` in `.env` when using Docker Compose.

Profiles are public configuration. Never store credentials, QQ IDs, cookies, private logs, or personal deployment details here.

## Files

- `profile.toml` controls display names, aliases, self-reference terms, help text, welcome messages, scheduled messages, and passive trigger probabilities (`0` to `1`). Scheduled keys use recurring `MM-DD` or one-off `YYYY-MM-DD` dates.
- `personality.txt` is the base system persona. It should define behavior, not authorization.
- `agent_tools_hint.txt` guides tool selection. Python handlers remain the authority for identity, target, rate, and role checks.
- `self_portrait_prompt.txt` describes an original visual identity for self-image generation.

For a local checkout, a relative path such as `QQBOT_PROFILE_DIR=./profiles/mybot` works from the repository root. Keep the Compose path `/app/profiles/mybot` when running in Docker.

After editing a Profile, run the application startup test or at minimum:

```bash
uv run python -c "from qqbot_app.profile_loader import PROFILE; print(PROFILE.display_name)"
```
