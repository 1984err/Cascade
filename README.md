# CASCADE

CASCADE is a local ETH volatility research platform. It forward-tests layered entries and approximately 5% recovery exits against fixed ladders, scheduled DCA, buy-and-hold, cash, contextual entries, and matched random controls.

CASCADE is **research software, not a validated trading system**. It does not connect to an exchange account or place orders.

## What it does

- Collects ETH spot and derivatives context from Binance, Bybit, and OKX.
- Adds optional FRED macro data and a user-selected cryptocurrency RSS feed.
- Tracks simulated $2,000 portfolios with a conservative 0.20% total round-trip cost.
- Measures terminal equity, drawdown, capital at risk, capital lock, open inventory, and completed 5% cycles.
- Uses non-overlapping common market blocks so one rebound is not counted as many independent successes.
- Runs usage-capped Hermes audits that criticize the thesis, controls, metrics, and research design.

The original Research 2.0 policy table remains diagnostic. Audit 3.0 is the controlled evidence layer used for future comparisons.

## Requirements

- Windows 10/11 for the included `.bat` launchers, or any OS capable of running Python manually
- Python 3.11 or newer
- Internet access to the configured public market-data services

## Install and run

```powershell
git clone https://github.com/1984err/Cascade.git
cd Cascade
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item config.example.toml config.toml
python -m cascade.web
```

On Windows, after installing dependencies, you can instead double-click `START_CASCADE.bat`. Open `http://127.0.0.1:8765` if the browser does not open automatically. Keep the terminal window running; use `STOP_CASCADE.bat` to stop the local service.

CASCADE binds only to `127.0.0.1`. It is not intended to be exposed to a LAN or the public internet.

## Reading the dashboard

The primary research section is **Corrected evidence — Audit 3.0 common-block comparison**.

- **Completed independent blocks** is the amount of usable comparative evidence.
- **Average net return** compares final marked-to-market value from the same $2,000 commitment.
- **Average terminal equity** includes all open inventory at the common block endpoint.
- **Average max DD** measures the worst marked-to-market decline.
- **Average peak risk** shows how much capital the policy needed.
- **Ledger difference** must remain zero; otherwise the accounting result is invalid.

The contextual policy must repeatedly beat the mechanics-matched plain ladder and random-control ensemble before CASCADE can claim that market context adds value.

## Hermes setup

Hermes is optional. Without it, market collection and deterministic research continue normally.

CASCADE currently targets the [Hermes Agent](https://github.com/NousResearch/hermes-agent) command-line interface. It launches the configured command locally and appends:

```text
--query <JSON research packet>
```

The command must return a JSON object in its standard output. CASCADE limits entry reviews to one call per unique fixed-2% research rung and two per day. Broader critic audits run once initially and then only after ten materially new independent episodes, with a maximum of one audit per day. Hermes cannot edit code, place trades, change policies, or access exchange credentials through CASCADE.

### Example: installed Hermes command

First verify Hermes independently:

```powershell
hermes --query "Return only JSON: {\"status\":\"ok\"}"
```

Then set `config.toml`:

```toml
[hermes]
command = "hermes --max_turns 1 --quiet"
```

If Hermes is installed from source on Windows, use its virtual-environment Python and `cli.py`. TOML literal strings avoid escaping Windows backslashes:

```toml
[hermes]
command = '''"C:\path\to\hermes-agent\venv\Scripts\python.exe" "C:\path\to\hermes-agent\cli.py" --max_turns 1 --quiet'''
```

You may also paste the same command into **Connections → Macro, news & Hermes** in the dashboard. Only configure a Hermes installation you trust: this is a local executable command, not a remote API field.

The integration is not advertised as universal. Another local AI CLI may work only if it accepts the same `--query` argument and returns compatible JSON.

## Optional data sources

FRED works without a key through its public CSV endpoint. A key can be saved in the dashboard or supplied through `FRED_API_KEY`.

News input must be a public HTTPS RSS URL. Local, private-network, credential-bearing, and reserved-address URLs are rejected.

Telegram code remains in the project for controlled experiments, but research mode does not expose automatic trade execution. Never commit bot tokens or chat IDs.

## Local data and secrets

Runtime state is stored under `data/` and is excluded from Git, including market databases, portfolio lots, saved credentials, Hermes review packages, and model artifacts.

`config.toml`, `.env` files, virtual environments, caches, and compiled Python files are also excluded. `config.example.toml` contains placeholders only.

The dashboard sends security headers, rejects cross-origin API mutations, limits request size, and accepts API requests only through its local hostnames. These controls do not make it safe to expose the server publicly.

## Research limitations

- Audit 3.0 needs multiple completed blocks and regimes before results are meaningful.
- The 0.20% total round-trip assumption is intentionally conservative for the intended Arbitrum workflow.
- Common 72-hour blocks provide fair portfolio comparisons but do not replace longer-lived entry-cohort and regime analysis.
- Public exchange feeds can disconnect or contain gaps; CASCADE reports per-source health and does not reconstruct missing live microstructure as forward evidence.
- Historical or simulated profitability does not establish future performance.

## Tests

```powershell
python -m unittest discover -s tests -v
```

## Security

See [SECURITY.md](SECURITY.md) before reporting a vulnerability or exposing the dashboard beyond localhost.
