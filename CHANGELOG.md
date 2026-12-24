# Changelog

All notable changes to Kesa. Versions follow [semantic versioning](https://semver.org/);
while Kesa is in alpha (0.x), any release may change how things work.

## 0.1.4 (alpha) – 2026-12-24

- **A payee's server is asked at the address it gave, whole.** To get an invoice, Kesa
  asks the address the payee's server names (its "callback"), with the amount added. Some
  servers put who is being paid, or a token, in that address after a `?`
  (`…/cb?user=alice`). Kesa dropped that part and asked `…/cb?amount=…`. Such a payee's row
  usually failed; a server that answers for a default account when the name is missing
  could have had Kesa pay that account instead, for the right amount. Kesa now keeps the
  address as given and adds to it, as the standard (LUD-06) says. An address with nothing
  after a `?` is asked exactly as before.
- **A run file changed by a spreadsheet no longer hides its run.** A run's results file in
  `runs` is how Kesa knows who that run paid. Opened in a spreadsheet and saved with `;`
  between columns (what Excel writes in many regions), with each line as one cell, or as
  another kind of text, it no longer read as a results file, and Kesa took it for a run
  that had paid nobody: a new payout to the same people was sent with no warning, paying
  again the ones that run had already paid. Review, Send and `kesa pay` now refuse while
  such a file (or an empty one) is in `runs`, and name it: restore it from a backup, or
  move it out once you know who it paid. (Resuming such a run was already refused.) For a
  copy to open in a spreadsheet, use the report's download, never the file in `runs`.

## 0.1.3 (alpha) – 2026-12-18

- **A run stops when the wallet stops answering.** One payment with an unknown outcome
  (a slow route to one person) still never stops a run. But a wallet that went silent part
  way turned every remaining row into a held payment; the ones its check can't find later
  need **Give up** or a 30-day wait. Now two payments in a row with no answer stop the
  run: the rows after them stay unsent, and **Resume this run** sends them once the wallet
  answers again. The report says why it stopped.
- **A Blink send needs its wallet ID.** If your settings file was missing or couldn't be
  read (a typo, or a sync app holding it), the app still offered Send and built the send
  without a wallet ID. It now says to connect your wallet again, and sends nothing.
- **Blink pays from, and looks up, only the wallet you connected.** If the saved wallet ID
  wasn't in Blink's answer (a key from another Blink account, or a mistyped ID), Kesa
  quietly used the account's BTC wallet instead: the wrong balance passed the checks, and
  that wallet's "no such payment" could release a held payment for resending. A USD
  wallet's ID was also accepted, and its balance in cents read as sats. Now only the
  connected BTC wallet counts; if it isn't there, nothing is sent and nothing held is
  released.
- **A new payout with someone an unfinished run still owes, or holds, is refused.** A run
  that stopped part way (the wallet ran out of balance, say) still owes the people it
  didn't pay; the way to pay them is **Resume this run**, or moving their rows out with
  **Fix failed rows**. If they were put in a new payout
  instead, Review only noted it and the payout was sent; resuming the old run later paid
  them a second time, with no warning. A held payment (outcome unknown) could lead to the
  same: it ends up paid, or failed and then paid again by a resume. Review, Send and
  `kesa pay` now refuse such a payout while that run still owes or holds them, and say
  how to settle that run first. The in-app Help already said Kesa refuses this.
- **A resume that would pay someone twice is refused.** If an earlier version let you pay
  someone in a new payout while an unfinished run still owed them, resuming that run now
  stops and names them: move their rows out of it with **Fix failed rows**, then resume
  the rest.
- **Give up works on a row you marked "It didn't go out".** Such a row can't be moved
  out, so when its resume was refused (above) it had no way out. Give up never sends it,
  so it can't pay anyone twice: on the report, or `kesa resolve <file> <row> given-up`.
- **A payment with a status this version doesn't know** (a hand-edited results file, or
  one from a newer Kesa) is named as such, with what to do: update Kesa, or correct the
  file.
- **Fix failed rows also moves rows a run never reached.** A run you stopped (or one halted
  by an unexpected error) leaves rows unsent. These can now be moved to a new payout too,
  so a stopped run with the wrong amounts no longer has to be resumed as it is.

## 0.1.2 (alpha) – 2026-12-02

- **Remove this wallet.** Settings can now delete the saved wallet connection from this
  computer (beside **Connect a different wallet**), and so can `kesa key remove`. Both ask
  for the password. On Windows, both refuse while any copy of Kesa you're running is
  sending a payout; on macOS and Linux, Settings refuses while its own payout is sending.
  It isn't a revoke: the connection keeps working until you revoke it in your wallet.
- **One key file for everything.** The app, `kesa key rotate` and `kesa resolve` now use the
  key file a send unlocks (`KESA_KEY_FILE`, else `key_file` in `kesa.toml`, else
  `kesa.key.enc` beside it). Before, they always used the one beside `kesa.toml`, so with a
  `key_file` setting, Settings' **Change the password** and **Remove this wallet** acted on
  a different file. The app now follows `KESA_KEY_FILE` too, and `kesa key rotate` and
  `kesa resolve` refuse (unless given `--key-file`) while `kesa.toml` can't be read. A
  relative `key_file` is now read from `kesa.toml`'s folder, not the current one, and one
  naming another computer (`\\server\share\...`) is refused. If you once used
  `kesa key set --key-file`, the app now uses that file: Settings shows its path.
- **NWC: a relay that stalls once no longer fails the payment.** When a new connection to
  the wallet's relay stalled or dropped before the payment request went out ("The relay
  took too long to answer. Nothing was sent."), the row failed. Kesa now tries once more
  on another new connection, only before the request is sent and only while there's time
  for the wallet to accept it. A relay that refuses outright isn't asked again. Nothing
  can be sent twice: the retry happens before anything is sent.
- **The wait between payments counts down.** The live report showed "Waiting 40 s…" for
  the whole wait, so it looked stuck. The seconds now count down in the report's header
  and on the row.
- **Check addresses counts up.** On Review, the button now shows how far the check has got
  ("Checking 37 of 210…"), so a big batch no longer looks stuck. After the check, the
  page keeps Review's own address: Reload shows Review as it was before the check, and
  Back goes to the page before Review. A check that fails says so and isn't repeated by
  itself.

## 0.1.1 (alpha) – 2026-12-01

- **NWC: a payment after a long wait no longer fails.** On a run with a wait between
  payments, the wallet's relay could close the connection while Kesa sat idle, and the
  next payment failed with "The relay closed the connection. Nothing was sent." Kesa now
  replaces a connection that has been idle, and retries once on a fresh one, before it
  sends. Nothing was ever sent twice: a payment that failed this way never went out.

## 0.1.0 (alpha) – 2026-11-30

The first public release.

- **Batch Lightning payouts from your own wallet.** A list of recipients in, each paid
  individually from your wallet to any Lightning address (LUD-16), custodial or
  self-custodial.
- **Two kinds of wallet.** Any wallet that offers Nostr Wallet Connect (NIP-47), with a
  connection string, or Blink, with an API key. Tested with small real-sats runs on Blink,
  and on Coinos, Primal and Minibits over NWC. Over NWC a payment counts as paid only with
  the wallet's proof (the invoice's preimage).
- **The app** (`kesa serve`, in your browser on your own computer): connect a wallet;
  build a payout by setting amounts or splitting a pot evenly or by shares; import a CSV;
  review and send with a tick and your password; follow it in a report that updates as
  it goes; stop after the payment in progress and resume later. Drafts, a Runs page,
  **Fix failed rows**, **Pay these people again**, and in-app docs.
- **The Windows desktop app**: the same app in its own window, with an installer (per
  user, no admin) that also puts the `kesa` command on your PATH. Not code-signed yet.
- **The command line**: `kesa pay` (dry run by default, `--confirm` to send), `kesa split`,
  `kesa key set` / `kesa key rotate`, `kesa resolve`, `kesa serve`, `kesa app`. Ctrl-C
  stops a send after the payment in progress; a second Ctrl-C quits at once.
- **No payment sent twice.** Every payment is recorded before it is sent. An unknown
  outcome is held and never resent automatically: Kesa asks your wallet about that exact
  payment, or waits for your answer once it is safe to give. A wallet's definite "failed"
  counts once the invoice has expired and a day has passed; your "It didn't go out", when
  the wallet can't confirm it, counts 30 days after the send. A held row can be given up.
  An invoice already sent is never paid again, and a lock stops two runs of one payout.
- **Your key encrypted at rest** (argon2id + Fernet) under a password: a Blink API key or
  an NWC connection string, read from nowhere else. A Blink key is only ever sent to
  Blink's API; an NWC connection string never leaves your computer. Change the password
  in Settings or with `kesa key rotate`.
- **Balance check** before sending, with a fee buffer (10 sats per payment plus 1% of the
  total by default). With NWC, the connection's budget counts too when the wallet
  reports it. Fees show as your wallet reports them, "–" when it reports none.
- **Kind to providers.** Each address is looked up just before its payment; an optional
  wait between payments; a recipient's provider that refuses 3 invoices in a row isn't
  asked again that run; a run stops when the wallet refuses for balance, limits or the
  key. The README's "Big payouts" section explains providers' limits.
- **Payees' servers treated as hostile**: exactly the amount asked, public https servers
  only, small answers within 20 seconds, and their text cleaned before it is shown.
- **Awake while sending.** A live run asks the computer not to sleep (Windows; macOS with
  `caffeinate`; Linux with `systemd-inhibit`). The screen may still turn off.
