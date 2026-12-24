# Security policy

Kesa sends real money from people's wallets, so security problems matter a great deal.
Thank you for reporting them responsibly.

## Reporting a vulnerability

**Please don't open a public issue for a security problem.** Report it privately through
GitHub instead:

1. Go to the repository's **Security** tab.
2. Click **Report a vulnerability**
   ([direct link](https://github.com/BitcoinUbuntu/kesa/security/advisories/new)).
3. Describe the problem, how to reproduce it, and what an attacker could do with it.

Only the maintainer sees the report. You'll get a reply within a few days. Once a fix is
out, the advisory is published, with credit to you if you'd like it.

Please don't test against wallets or funds that aren't yours, and never include a real
API key, NWC connection string, wallet ID or payment data in a report.

## What counts

Anything that could lead to:

- money sent without the user's confirmation, or a payment sent twice;
- the API key, the NWC connection string or the password leaking (to a log, a file, the
  screen or the network), or a key being sent anywhere but the wallet's own API;
- another website or another program on the computer acting on the local app (`kesa
  serve` or the desktop app);
- a crafted CSV file running code or changing what is paid.

## Supported versions

Kesa is in alpha: only the latest release gets fixes.

## How Kesa protects keys and money

See [docs/security.md](docs/security.md) for the design, and its known limits.
