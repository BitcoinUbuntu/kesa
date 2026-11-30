# Contributing to Kesa

Thanks for your interest. Kesa is an early alpha that moves real money, so changes are
made carefully. Bug reports and ideas are as valuable as code.

## Reporting a bug or asking for something

Open an issue with the **Bug report** or **Feature request** form. For a bug, say what you
did, what you expected and what happened, plus your Kesa version (top right of the app,
or `kesa --version`) and your system.

**Never post your API key, your NWC connection string, your wallet ID, your results files
or real payment amounts in an issue.** Replace them with made-up values.

**Security problems go to [SECURITY.md](SECURITY.md), not to a public issue.**

## Working on the code

You need Python 3.11 or newer.

```bash
git clone https://github.com/BitcoinUbuntu/kesa
cd kesa
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m pytest -q
```

The test suite runs fully offline, with a fake wallet and a fake network: no test needs a
wallet or moves money. It takes a few minutes.

To try the app from your checkout, run `kesa serve` in a folder of its own and open the
link it prints. For any real test, use a separate wallet holding only a few sats (or an NWC
connection with a small budget).

## The rules every change keeps

These are what make Kesa safe to point at a wallet. A change that weakens one of them
won't be merged.

- **Payments only go from the user's wallet to the recipients they chose.** Kesa never
  receives funds. The only power it holds is the user's API key, which
  can spend: keep it encrypted, unlocked for one send at a time, and never logged.
- **Nothing is sent without an explicit confirm** (and, in the app, the password).
- **An unknown outcome is never resent automatically.** Only a definite failure is.
- **Every payment is recorded before its money moves**, so a crash can never lead to a
  silent second payment.
- **The API key is only ever read from the encrypted key file** and only sent to the
  backend's own host. No secret is ever logged or shown.

## Pull requests

- Keep a pull request to one change, with tests. A fix comes with a test that fails
  without it.
- Anything on the money path (sending, resuming, held rows, the results file, the key)
  needs a clear explanation of why it can't pay anyone twice.
- Keep the app's wording short and plain.
- Run the whole test suite before you open the pull request; the workflows run it again
  on Windows, macOS and Linux.

By contributing, you agree that your contribution is licensed under the
[MIT licence](LICENSE).
