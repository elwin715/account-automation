# WDB Account Automation

Python bot system that automates daily financial-reporting for a portfolio of
gaming/betting brands: logs into each brand's back-office (BO), downloads
reports, uploads the data into Google Sheets, validates balances/expenses, and
alerts the team on Telegram — all driven by checkboxes in a shared master
Google Sheet.

📖 **Full documentation:** [`WDB Account Automation - Handover Guide.pdf`](<WDB Account Automation - Handover Guide.pdf>)
— architecture, configuration reference, workflow diagrams, troubleshooting,
and maintenance procedures. This README only covers quick setup.

## Workflows

| Workflow | Bots | Launcher | What it does |
|---|---|---|---|
| Daily | Bots 1–4 | `run_bot_1..4.bat` | Downloads Bank Report + Transaction List, uploads to sheets, validates balances |
| Expenses | Bot 5 | `run_bot_5.bat` | Downloads multi-currency Expenses Report, uploads and validates |
| Closing | dedicated account | `run - Closing.bat` | Month-end: reads a separate CLOSING sheet, runs bank/transaction tasks over a date range, then exits |

See the flowchart images (`Workflow 1/2/3 - *.png`) or PDF §1.5 for a
visual walkthrough of each.

## Requirements

- Windows, Python 3.9+ (developed/tested on 3.12/3.13)
- Google service-account JSON key(s) with access to your Sheets
- A Telegram bot + group for alerts

## Setup

1. **Install dependencies**
   ```
   pip install -r requirements.txt
   ```

2. **Configure credentials** — open `config.py` and replace every
   `REPLACE_WITH_...` placeholder with your own values:
   - BO login credentials + OTP URL (`SYSTEMS_CONFIG`, `BOT_ACCOUNTS`, `CLOSING_BOT_ACCOUNT`)
   - Google service-account JSON file paths (`GOOGLE_SERVICE_ACCOUNTS`, `CLOSING_SERVICE_ACCOUNTS`)
   - Google Sheet IDs (`MASTER_CONFIG_SHEET_ID`, `CLOSING_SHEET_ID`)
   - Telegram bot token / chat ID / topic ID

   Full field-by-field reference: PDF §3.

3. **Share your Google Sheets** (master, closing, and every per-brand sheet)
   with your service-account email addresses.

4. **Populate the master sheet** — brand mapping rows and BOT STATUS bot
   assignments (PDF §4).

> Logs and reports resolve automatically relative to wherever this folder is
> placed — no path editing required. Override with the `PROJECT_ROOT` /
> `LOGS_DIR` environment variables only if you need them elsewhere.

## Running

| Launcher | Command | Use |
|---|---|---|
| `run.bat` | `python bot_launcher.py` | **Recommended** — reads BOT STATUS and launches all bots |
| `run_bot_1.bat` ... `_5.bat` | `python main.py --workflow daily\|expenses --bot-number N` | Launch a single bot manually |
| `run - Closing.bat` | `python closing_workflow.py` | Run month-end closing once |

Each daily/expenses bot runs continuously, polling the master sheet about
every 5 minutes. Leave the launcher windows open.

## Day-to-day operation

No code changes needed for routine use — operators just tick the checkboxes
in the master sheet for the brands/days to process. Running bots pick them up
automatically and colour the cells to report status:

- **Yellow** — processing
- **Cleared + record ticked** — success
- **Red** — failed (check the Telegram alert / logs under `Logs/`)

## Project structure

```
bot_launcher.py            Master orchestrator - launches all bots
main.py                     Bot worker: daily / expenses workflows
closing_workflow.py         Month-end closing job
download_report.py         BO login, OTP, report download
google_sheets.py            Low-level Google Sheets helpers
google_sheets_uploader.py   Upload orchestration + Telegram + dashboard
expenses_validator.py       Expenses validation rules
service_account_manager.py  Service-account rotation / failover
config.py                   All configuration & credentials
logger.py                   Logging setup
src/                        OTP helper + generated protobuf code
requirements.txt            Python dependencies
run*.bat                    Launchers
```

## Security

- Never commit or share `config.py` or service-account JSON files once
  filled in — they contain live secrets.
- Use your **own** accounts throughout; do not reuse credentials from a
  previous handover.
- Rotate BO passwords, 2FA secrets, the Telegram token, and Google keys
  periodically (see PDF §11).
