# Security policy

## Scope

CASCADE is designed to run locally on `127.0.0.1:8765`. Do not expose it through port forwarding, a public reverse proxy, or an untrusted shared machine.

CASCADE does not require exchange API keys and does not place trades. Runtime databases, credentials, AI review packages, local configuration, and model files are excluded from Git.

## Sensitive configuration

- Never commit `config.toml`, `.env` files, Telegram credentials, FRED keys, database files, or Hermes output packages.
- The Hermes command executes a local program. Configure only an installation and command you trust.
- News RSS input is restricted to public HTTPS destinations to reduce server-side request forgery risk.
- Treat all AI output and external market/news data as untrusted research input.

## Reporting

Please use GitHub's private vulnerability-reporting feature when it is available for this repository. Do not include real credentials, wallet information, private databases, or personally identifying trading records in a public issue.

## Supported version

Security fixes apply to the latest commit on the default branch.
