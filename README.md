# Apple Pickup Monitor

Check nearby US Apple Stores for a specific iPhone configuration, AirPods, or another product with pickup availability. Watch multiple variants together and get a Slack or email alert when a store has stock.

Requires Python 3.9 or newer. It uses the standard library.

## Try one check

From the repository directory, run this sample search for AirPods Pro 3 in New York.

```sh
python3 stock_monitor.py --zip 10001 \
  --product https://www.apple.com/shop/buy-airpods/airpods-pro-3
```

Each row shows the store ID, name, distance, pickup status, Apple's message, and product. The default mode checks once, prints results, and exits. Exit code 0 means the search succeeded, even if every store is out of stock. Code 1 means at least one result could not be verified. Code 2 indicates invalid command-line arguments.

Replace the ZIP and product with yours. For an iPhone, select the exact size, storage, finish, and carrier option on the US store. Copy the variant's product URL without tracking parameters. If the page lists multiple variants or lacks a usable SKU, supply the Apple part number printed on the product packaging or order details, including the suffix such as `LL/A`.

## Watch for restocks

This example checks one part at two stores every two minutes. Use IDs from your own search. Omit `--stores` to watch every store Apple returns. Press Ctrl+C to stop.

```sh
python3 stock_monitor.py --zip 10001 --product MFHP4LL/A \
  --stores R250,R415 --interval 120 --log-only
```

Repeat `--product` for each additional URL or part number. The monitor resolves product pages at startup and batches the parts into one pickup request per check. A URL must identify one variant. When Apple supplies a pickup title, the monitor checks it against the page title from the product metadata. A direct part number selects that exact SKU.

## Save settings

Copy `.env.example` to `.env` beside the script. Fill in the ZIP and products. Then run `python3 stock_monitor.py --log-only` to watch locally. Use `--env-file path/to/profile.env` to select a different file. Command-line options take precedence over environment variables, which take precedence over the file.

| Option | Setting | Value |
| --- | --- | --- |
| `--zip` | `PICKUP_ZIP` | Required five-digit US ZIP, including leading zeros |
| `--product` | `PICKUP_PRODUCTS` | Required. Repeat the flag or use a comma-separated list in the file |
| `--stores` | `PICKUP_STORES` | Optional comma-separated store IDs |
| `--interval` | `PICKUP_INTERVAL` | 30–3600 seconds, default 60 |
| `--data-dir` | `PICKUP_DATA_DIR` | Defaults to `.pickup` beside the script. Relative paths start in the working directory |

Settings files use one `KEY=value` per line. Lines starting with `#` are comments. The script reads values literally and accepts matching outer quotes.

## Send alerts

Choose one delivery mode per run. Test commands send a labeled message and exit. They work without a ZIP or product.

**Slack.** Create an [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/) for the destination channel and put its URL in `SLACK_WEBHOOK_URL`.

```sh
python3 stock_monitor.py --test-slack
python3 stock_monitor.py --slack
```

**Email.** Set `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, and `ALERT_TO`. Use an app password if your provider requires one. Port 465 uses TLS and port 587 uses STARTTLS. Set `SMTP_FROM` if the sender address differs from the login.

```sh
python3 stock_monitor.py --test-email
python3 stock_monitor.py --email
```

The first check alerts for stores that already have stock. After that, each store must report the part unavailable or ineligible before another availability alert fires. Missing stores and failed checks preserve the previous state. A delivery failure leaves the alert pending while stock lasts. An interrupted delivery can produce a duplicate.

## Local data and troubleshooting

- Apple receives the search ZIP and part numbers. Alerts include the product link, store names, IDs, distances, pickup messages, and time. Keep settings, screenshots, and logs private. Git ignores `.env`, `*.env`, and the default data directory.
- Continuous runs keep a rotating log of about 1 MiB plus three backups. Slack and email save separate alert histories by ZIP, part, and store. Local-only alerts use memory. Use separate data directories for simultaneous runs or different recipients.
- If a selected store disappears from the response, run a one-time search without the filter and check the IDs. Apple controls which stores appear.
- The monitor adds up to two seconds of jitter between checks. After failures it increases the delay up to 15 minutes, honors longer configured intervals, and respects server retry instructions.
- Keep the process running on an awake computer for continuous checks. This independent tool uses Apple's undocumented US pickup endpoint, which can change or limit requests. Confirm pickup with Apple before traveling.

Run `python3 stock_monitor.py --help` for all options and `python3 -m unittest -v` for the offline tests.
