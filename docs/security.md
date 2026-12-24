# How Kesa protects your key and your money

Kesa sends real money from your own wallet, so it is built to be cautious. This page says
what it does to protect you, and what it can't. To report a vulnerability, see
[SECURITY.md](../SECURITY.md).

## Your money

- **Payments go straight from your wallet.** Every payment goes from your wallet to the
  recipient. Kesa runs on your computer, with no account or cloud service of its own to
  receive anything. Whether the funds are custodial depends on the wallet you connect: a
  Blink account is (Blink holds the funds in it); an Alby Hub is your own node.
- **Its key can spend, so treat it like a spending key.** Kesa holds your Blink API key
  or your NWC connection string (encrypted, below). While it is unlocked for a send, Kesa
  can pay from your wallet up to the limits or budget set on it. Set them (spending limits
  on a Blink key; a budget on an NWC connection) and keep the payout wallet funded to
  roughly the batch: that caps what a bug, a compromised computer or a leaked key could
  spend.
- **Nothing is sent by default.** A payout is a dry run until you confirm it: in the app,
  a tick and your password on Review; on the command line, `kesa pay … --confirm`.
- **The balance is checked first.** A run won't start if the balance can't be read, or is
  below the payout total plus a fee buffer.
- **No payment sent twice.** Each payout keeps a results file that records every row before
  its payment is sent. When the outcome of a payment is unknown (a timeout, a dropped
  connection), the row is held: Kesa never sends it again by itself. You check your
  wallet and say what happened, or Kesa asks your wallet about that exact payment. A resumed
  payout skips rows already paid or held. The app and the command line share these
  files when they use the same settings file, and a lock stops two runs of the same
  payout at once. The files are that record: don't edit, move or delete them, and don't
  open them with a spreadsheet (for a copy, use the report's download).

## Your data

Kesa collects nothing: no accounts, no analytics, no tracking, no update check, and nothing
sent to the people who make it. Settings, the encrypted key, payouts and payment records stay
on your computer. The only network calls are to your wallet (Blink's API, or for NWC the
relay your connection string names: your balance and your payments) and to each recipient's
Lightning address server (to get an invoice; it learns the amount and, if it accepts one, the
memo). An NWC relay sees when requests pass between Kesa and your wallet, but not what they
say. Those are Kesa's own calls. The Windows desktop app shows its pages in Microsoft Edge
WebView2, a part of Windows that may contact Microsoft by itself; `kesa serve` in your own
browser doesn't use it.

## Your API key

- **Stored encrypted only.** `kesa key set` or the app's Settings encrypts your Blink
  API key under a password you choose (12 characters or more) and saves it as
  `kesa.key.enc`. The key is derived from your password with argon2id (64 MiB memory,
  3 passes, a random salt) and encrypted with Fernet (AES-128-CBC with an HMAC). The
  password is never stored.
- **Unlocked only when you type the password, for that step.** Sending unlocks the key in
  memory for that run. "Check with your wallet" on a held row unlocks it to look the
  payment up (read-only). "It didn't go out", "Give up on it", replacing or removing the
  saved wallet and changing the password check the password by unlocking it, then drop it
  at once. A
  wrong password stops each of these before any connection to the wallet is made.
- **Never read from anywhere else.** Kesa does not read a key from its settings file
  (`kesa.toml`) or from an environment variable. A settings file with an `api_key` line
  is refused, so a key left in plain text gets noticed.
- **Only ever sent to Blink.** Kesa sends the key only to `https://api.blink.sv`. A
  settings file that points somewhere else is refused.
- **The key file is yours only.** It is written with owner-only permissions (on Windows,
  a best-effort access-list change).
- **One key file, on this computer.** Every command and the app use the same file:
  `KESA_KEY_FILE`, else `key_file` in `kesa.toml`, else `kesa.key.enc` beside it. A
  `key_file` naming another computer (`\\server\share`, `//server`) is refused, so a
  `kesa.toml` you were sent can't make Kesa reach out to another machine. Not covered: a
  mapped network drive letter, or a link that points to one.
- **Use a limited key.** Give the key only Read and Write, set spending limits in Blink,
  and keep only about one payout's worth in the wallet. You can revoke a key in the Blink
  dashboard at any time, even right after each payout.

## Your NWC connection

- **What the connection string can do.** It holds a secret that signs requests to your
  wallet. Anyone who has it can do whatever the connection allows (for Kesa: pay
  invoices, read the balance, look up payments) until you delete it in your wallet.
  **Set a budget** on it: the wallet refuses any payment over the budget, whatever asks
  for it. When the wallet reports what is left of the budget (`get_budget`: Alby Hub
  does, Coinos doesn't), Kesa also counts it in its balance check; otherwise the wallet's
  own refusal is what stops a payment over it (tested with Coinos: "budget used up",
  nothing sent).
- **Stored like a Blink key.** Encrypted under your password in `kesa.key.enc` (the file
  says which wallet it is for, inside the encryption), never read from `kesa.toml` or the
  environment. A settings file holding a connection string is refused, and an NWC send
  refuses while an environment variable holds one.
- **It never leaves your computer.** Kesa signs each request (BIP-340) and encrypts it
  for your wallet (NIP-44 v2; the older NIP-04 only when the wallet's own signed
  announcement offers nothing newer, or the wallet itself answers that it can't read
  NIP-44, never because no answer came), then passes it through the relay
  named in the connection string. The relay can see that requests pass, and can drop,
  delay or replay them; it can't read them or forge an answer.
- **Only the relay in the string.** Kesa connects to that relay and nothing else, over
  `wss://` only, with the same TLS rules as every other connection. A relay on your own
  network is allowed when your connection string names it (a self-hosted Alby Hub may):
  its certificate must still be valid for its name.
- **Paid means proven.** A payment counts as paid only when the wallet's signed answer
  carries the invoice's preimage. Each payment is requested once, with a one-minute
  expiry, and never again by itself.
- **A refusal is checked, not trusted.** A relay can hand the wallet the same request
  twice, so one copy may be refused (its budget spent by the other) while the other
  pays. After a refusal (not enough balance, budget used up, not allowed), Kesa keeps
  listening for a few seconds, then asks the wallet about that payment: only "no record
  of it" counts as not sent. Then nothing more is sent in that run (the rest would be
  refused too). "Slow down" makes Kesa wait before the next request instead.
- **Anything unclear is held** (no answer, a dropped relay, an unclear answer), after
  Kesa asks the wallet about that exact payment. A wallet's "failed" is final only once
  the invoice has expired and a day has passed since the send: a wallet may say "failed"
  while the payment is still on its way. The day is Kesa's own margin; the expiry is
  the payee's choice, so it can't be the margin on its own.
- **Only the wallet that sent it can say it didn't.** Each attempt records which wallet
  made it, and through which NWC connection (a short hash, not a key). After you switch
  wallets or connections, the new one's "no such payment" about an old attempt is never
  taken as "not sent". An NWC wallet's "no record" is never proof on its own either: some
  can't look up payments they made, and some record a payment only once it completes.
- **Your word, once it's safe.** When the wallet can't settle a held row (it can't be
  asked, another wallet or connection sent it, it's an NWC wallet with no record of it, or
  an older results file has no payment hash to look it up by), your password-confirmed
  "It didn't go out" decides, but only 30 days after the send started. An expired invoice
  isn't enough: a payment already on its way can still complete after its invoice
  expires, and a Lightning payment can take up to about 30 days to finish or fail for
  good. Before then the row stays held, and you mark it again after the time it shows.
  Blink's own "no record" is its complete list of the wallet's sends, so it is trusted at
  once.
- **What your wallet shows always wins.** If the wallet you're connected to shows this
  very payment (still pending, paid without proof, another amount), the row is held
  whatever you answer, whichever wallet or connection it is: settle it in your wallet
  first. If it can't be asked properly (an error, no answer), the row is held until it
  can.
- **A row you marked is resent only by resuming its payout.** "Fix failed rows" moves
  only rows that definitely failed, never one you marked "It didn't go out": resuming
  its own payout is what checks it with the wallet first. Once that check clears it, a
  failed address lookup skips it like any other row, and then it can be moved.
- **Old invoices aren't paid again.** If a payee's server hands out an invoice already
  sent for an earlier payout, Kesa doesn't send it.
- **Clocks must agree.** Kesa refuses to send while this computer's clock is more than
  30 seconds from the wallet's, so a request can't expire on arrival or linger.

## The app

The app is a small web server on your own computer, reached at `127.0.0.1` only, never
from the network.

- **Only you can use it.** Any program or user on the same computer can reach
  `127.0.0.1`, so each launch makes a secret: the desktop app opens with it, and `kesa
  serve` prints a link that carries it. A visit with the link sets a cookie no page
  script can read and no other site can send; the link works until the app is closed.
  Without the secret, every page and action is refused.
- **Password guessing is slow and capped.** One attempt at a time, a pause after each
  wrong password, and after 10 wrong in a row the app refuses until it is restarted.
- **Every change needs a secret token.** Each page carries a random token that every
  action must send back, so another website can't act on the app (CSRF).
- **Host, Origin and fetch-site checks.** Requests that don't come from the app itself
  are refused, including ones another website starts in the background, which stops
  DNS-rebinding attacks and pages that try to disturb a payout.
- **No scripts from anywhere else.** A strict Content-Security-Policy allows only the
  app's own scripts, and values from your CSV files are always escaped, so a crafted file
  can't run code.
- **One route can send money.** Only the confirmed send on Review can move money. Every
  other network call is read-only (the balance check, address checks, asking your wallet
  about a held payment).
- **The desktop app** shows the same pages in its own window (Microsoft Edge WebView2,
  private mode), so browser extensions can't see what you type. In a normal browser
  (`kesa serve`), extensions can read the page: use a profile without extensions, or a
  private window.

## Payees' servers

Every payment starts with a request to the recipient's Lightning address server, and
anyone can run one, so Kesa treats them as hostile:

- **Exactly the amount asked.** An invoice for any other amount, or none, is never paid.
- **Only invoices Kesa can read.** An invoice that isn't well formed, or doesn't carry
  exactly one payment hash and at most one expiry, is never paid: without its hash a held
  payment couldn't be looked up in your wallet, nor a reused invoice caught, and with two
  expiries your wallet and Kesa could each read a different one.
- **Public servers only, over https.** Kesa connects only to a public address, and to the
  very address it checked, so a server can't steer it into your own network. Plain http
  is refused on every hop.
- **Small, quick answers only.** At most 512 KB (counted after unpacking a compressed
  answer), at most 20 seconds for each answer, redirects, name lookups and connecting
  included (at most 4 of a server's addresses are tried). An odd answer fails that one
  payment.
- **Their text is cleaned.** Error messages from a server or a relay are stripped of
  control characters and of anything that can't be written as text, and shortened, before
  they reach the results file, the app or the terminal.
- **Files you're sent are checked.** Hidden characters, look-alike letters in addresses,
  and names, memos or ids a spreadsheet would run as a formula are refused when a CSV is
  opened.

Nothing in the environment steers Kesa's connections either: proxy settings, certificate
overrides and TLS key logging are all ignored.

## Known limits

- **Your computer must be trusted.** Python can't wipe a key from memory, so while a send
  runs the key is in memory and could end up in swap or a crash dump. Malware on your
  computer could read it, or your password as you type it.
- **A copied key file can be attacked offline.** Anyone with a copy of `kesa.key.enc` can
  try passwords at their own pace. A strong, unique password and the argon2id cost are the
  defences. Keep the file private and use a limited key. Changing the password doesn't
  protect an older copy (a backup, a synced folder): it still opens with the old password.
  If a copy may have leaked, revoke the key or connection in your wallet.
- **No password recovery.** Lose the password and you lose access to the saved key. Delete
  `kesa.key.enc` and connect again with a key or connection string from your wallet.
  Replacing or removing a saved wallet in Settings needs its current password (so someone
  using your open app can't swap or wipe it), which is why a forgotten password means
  deleting the file by hand.
- **Removing a wallet doesn't revoke it.** **Remove this wallet** (or `kesa key remove`)
  deletes `kesa.key.enc` from this computer. The key or connection keeps working until you
  revoke it in your wallet, and any other copy of the file still opens with its password.
  The file is deleted the usual way, not wiped: it was only ever stored encrypted.
- **Not yet independently audited.** Kesa's own tests and reviews cover these rules, but
  no outside security firm or cryptographer has reviewed it yet. It is alpha software:
  start small.
- **In a normal browser, the app's secret is shared with other local servers.** Browsers
  send a 127.0.0.1 cookie to every port on 127.0.0.1. If the browser you use for `kesa
  serve` also opens a page from another server on your computer (run by another program or
  user), that server could learn the secret and use the app (it would still need your
  password to send). Use the desktop app, or a private window used only for Kesa and
  closed afterwards.
- **A browser may offer to save your password.** Decline it: a saved password unlocks the
  key for anyone who can use that browser profile. The desktop app saves nothing.
- **Routing fees aren't capped per payment.** Kesa keeps a fee buffer and records each
  payment's fee, but relies on the wallet's own limit for any single payment's fee.
- **NWC wallets differ.** Kesa follows NIP-47, but each wallet implements it its own
  way: how it answers a payment that times out, whether it records failed payments, and
  whether it can look payments up. Without a lookup, an unclear NWC payment always waits
  for you to check your wallet. Try a new wallet with small amounts first.
- **A relay can keep a wallet on NIP-04.** A wallet that offers only NIP-04 (Minibits)
  can't read a NIP-44 request, so Kesa uses NIP-04 when the wallet's signed
  announcement offers only that. A relay can't forge that announcement, but it can hand
  over an older one from the same wallet: if the wallet has since added NIP-44, that
  connection then uses NIP-04. Answers still can't be forged or read by the relay (each
  is signed, tied to its request, and a payment counts only with its preimage); what
  NIP-04 shows the relay is the length of each message, more exactly than NIP-44 does.
- **A reused invoice paid outside Kesa.** Kesa refuses an invoice already sent in any
  earlier payout. One the wallet paid some other way, if a payee's server hands it out
  again, would make that row look paid with nothing new sent (it underpays, never pays
  twice).
- **Refusals that wait for you.** A "budget used up" or "not enough balance" refusal
  counts as not sent only when the wallet has shown its lookup sees payments it made (a
  payment from this run or an earlier one). For a new wallet's very first payment it is
  held for you to check. That check proves the wallet can see payments that finished,
  not ones still on their way: a wallet that records a payment only when it completes,
  and doesn't skip a request the relay hands it twice, could still have a slow payment
  marked not sent. Every link in that chain has to happen at once.
- **A wallet's own "failed" is trusted after a day.** When the wallet that made a
  payment says it failed, Kesa resends once the invoice has expired and a day has passed
  since the send (plus 2 minutes), not after 30 days. The payee sets the invoice's
  expiry, and can hold a payment on its way for longer than a day if it chooses to: a
  wallet that says "failed" while the payment is in fact still on its way could then
  still lead to a second payment. Only a definite "failed" from the same wallet is
  trusted this way.
- **Giving up on a row is your call, and it can pay twice.** A held row Kesa can't settle
  (no send time on record, a wallet that keeps answering with an error, one you can't
  wait 30 days for) can be given up: **Give up on it**, with a tick and your password.
  Kesa never sends it from that payout and keeps its record. Once that payout has
  nothing else to finish, a new payout to that person is no longer refused; Review warns
  instead. If that payment did go through, paying the person again pays them twice.
  Giving up can't be undone. A payment your wallet still shows as pending
  is best settled in the wallet first.
- **The Windows installer isn't code-signed yet.** Check its SHA-256 against
  `SHA256SUMS.txt` on the release page, or its build attestation with
  `gh attestation verify <file> --repo BitcoinUbuntu/kesa`.
