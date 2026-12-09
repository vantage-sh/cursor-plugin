# Vantage Cursor Plugin

A [Cursor](https://cursor.com) plugin that connects to [Vantage](https://vantage.sh), a cloud cost management platform that helps teams understand and optimize their infrastructure spending. You can install the plugin directly from the [Cursor Marketplace](https://cursor.com/marketplace/vantage).

## Overview

This plugin gives your AI assistant direct access to your Vantage workspace through the [Vantage MCP server](https://docs.vantage.sh/vantage_mcp). With it, you can ask your assistant to query costs across cloud providers, create and manage Cost Reports, set up budgets and alerts, review savings recommendations, and explore resource-level cost data, all without leaving your editor.

## Installation

1. Open Cursor settings.
2. Select **Plugins**.
3. Click **Browse Marketplace**.
4. Search for "Vantage".
5. Click **Add to Cursor**.

## Tokenomics

The plugin can send Cursor agent usage to [Vantage Tokenomics](https://docs.vantage.sh/vantage_tokenomics), which attributes token spend to the person, the purpose, and the work that shipped. Telemetry stays off until a Vantage telemetry token is configured. Cursor records one usage event per local agent reply with token counts. Turn boundaries, Git reflog entries, and commit observations provide attribution. Usage includes model settings, Git identity, repository, and available pull request and ticket details. Prompt and response text stay in Cursor.

Cursor and Codex share the personal token at `~/.vantage/credentials.json` (override with `VANTAGE_CREDENTIALS_FILE`). Cursor validates the account and token kind. A personal token takes precedence for the same ingest endpoint and account. A managed organization token takes precedence across accounts. The Vantage MCP uses its own sign-in.

At session start, Cursor fetches structured classifier rules and the account’s commit-message policy with the active ingest token. It supplies the rules inline and sends classifier tags as `vntg.tag.*`. Commit observations include the full message, ticket identifiers, or neither, according to the account policy.

Each endpoint and account has a private Cursor SQLite outbox under `~/.local/state/vantage/cursor` (or `XDG_STATE_HOME` / Windows `LOCALAPPDATA`). Subsequent hooks retry pending records with their original IDs. Run the setup skill with `--status` to see delivery status and queue counts. Before uninstalling, run `--remove` to attempt a final delivery, delete Cursor state, and revoke the shared personal token. This also affects Codex sign-in. Administrators manage organization tokens separately.

## Development

Run the tests with `bin/test`.

## Support

- **Vantage Documentation:** https://docs.vantage.sh
- **MCP Documentation:** https://docs.vantage.sh/vantage_mcp
- **Report Issues:** Contact Vantage support at [support@vantage.sh](mailto:support@vantage.sh)
