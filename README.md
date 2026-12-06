# pubkey.health

The site is called "Dormant coins".

Every pay-to-pubkey Bitcoin output made in 2009–2010 and still unspent after
block 100,410, followed until it is first spent. The site is static files,
rebuilt as spends happen, and can be hosted anywhere.

The site and its tracker stand on public Electrum servers alone — no node,
no scan, no explorer API — and prove each new spend themselves against the
block headers, while saying plainly that "unspent" is the servers' word.
They took the scan's record once, in making their starting data, and read
nothing of the node's since. The node, the scan and the tools that made the
starting data live in the separate `sleeping-coins` repository.

## Run it

```sh
python3 starting_data.py --snapshot …/utxo_set.sqlite --indexer …/indexer.sqlite --scan-db …/spends.sqlite
                                                # once: data/starting.sqlite, from the sleeping-coins data
python3 test_tracker.py                         # offline tests, against stand-in Electrum servers
python3 tracker.py --smoke                      # one real recent spend through the four checks, and nothing else
python3 build_site.py                           # the site, once, into site/
./install_site_launchd.sh                       # a local copy of the site, as a LaunchAgent
./install_tracker_launchd.sh                    # the tracker, always on, as a LaunchAgent: records first-seen times
./update.sh                                     # publish (and, if the tracker is not always on, catch up first)
```

`data/` and `site/` are not in git. `data/starting.sqlite` and
`data/tracker.sqlite` are the tracker's; `data/indexer.sqlite`, if present,
is a copy of the indexers' answers from `sleeping-coins`, which
`build_site.py` reads for the status of outputs the tracker has not yet
said anything of. `electrum_lookup.py`, `electrum.py` and `btc.py` are
shared with `sleeping-coins`; here only the parts the tracker uses are
needed, and reading old block files (`--blocks-dir`) needs that
repository's `mint_pre2011.py`.

## What runs where

| what | script | runs | listens on | log |
|---|---|---|---|---|
| the tracker, on no node | `tracker.py` | LaunchAgent `local.sleeping-coins-tracker`, always on | nothing: it only makes connections out | `data/logs/tracker.log` |
| or, without it | `tracker.py --once`, by `update.sh` | by hand, now and then | the same | `data/logs/update.log` |
| the site's local copy | `python3 -m http.server` | LaunchAgent `local.sleeping-coins-site` | http://127.0.0.1:8767, loopback only | `data/logs/site.log` |

**The tracker, always on.** `./install_tracker_launchd.sh` runs
`tracker.py` with no option as the LaunchAgent `local.sleeping-coins-tracker`:
it starts at login, is restarted if it exits, keeps the six lines open and
`site/` rebuilt as spends happen, and records each spend when it first
shows in the mempool (`events`, kind `mempool`, `at`) as well as when it
confirms. Those first-seen times are much closer to when a spend was sent
than its block's time, which on the December 2026 run lagged by a median
of about 100 minutes and up to seven hours. It does not publish: while it
runs, `./update.sh` only publishes `site/` as it stands. To stop it,
`launchctl bootout gui/$(id -u)/local.sleeping-coins-tracker`.

**Updating the site's data without it.** `./update.sh` runs `tracker.py --once`: it opens six lines to public
Electrum servers, shares the watched outputs out between them (each on two
servers of different operators), proves and records every spend made
since the last run (a status other than the one last said of a script is
a change to look into), writes `site/` once, and stops. Each line
subscribes at most a batch of twenty a second, so a run takes some ten
minutes; it logs its progress once a minute. Then `update.sh`
publishes (`./publish.sh`); `./update.sh --no-publish` leaves that to
you. The daily re-check is left out of these runs (`python3 tracker.py --recheck` does it on its own). If the tracker has not caught up within two hours it writes the site
from what it has, exits 1, and nothing is published. Between runs, the
home page's own watching shows what is moving.

`./install_site_launchd.sh` installs the site's local copy, which starts
at login and is restarted by launchd if it exits; it leaves the tracker's
job as it is. To stop it:

```sh
launchctl bootout gui/$(id -u)/local.sleeping-coins-site
```

Three pieces, each a small script, and one file they share. The site is
static files and works on its own: its home page watches for spends in
the browser, by subscribing to public Electrum servers. The tracker is the
only thing that runs, and what it finds is baked into the page by the next
build, so that nobody has to ask for it again.

## The starting data

`starting_data.py` is run once. It reads the snapshot
(`data/utxo_set.sqlite`: where and when each output was made), the
indexers' answers (`data/indexer.sqlite`: what they said of every output as
of block 978,708, asked on 2026-12-04 at 04:42 UTC) and the old scan's
record (`data/spends.sqlite`, read only), and writes
`data/starting.sqlite`: a row for each of the 52,531 P2PK outputs still
unspent after block 100,410, with its outpoint, address, value, the block
and time it was made in, whether it is a mining reward, its script's hash
as an Electrum server knows it, and its status. For each one the indexers
call spent it gives the height, block time, block hash and transaction of
the first spend.

The block time is the scan's wherever its record had reached the block,
which was so for 18,716 of the 19,537; for the other 821 it is the
header's own, asked of the servers (223 headers): the last thing asked
about an output already known spent. The script refuses to write a file
in which a known spend lacks a height, a time or a transaction. As built:
19,537 spent (990,797.29 BTC), 32,992 unspent (1,655,484.17 BTC), 2 in the
mempool (100 BTC).

The file is built once and does not change. The tracker takes it on
record the first time it runs, and refuses to start if its record and the
file do not hold the same number of outputs; the site reads it at every
build. Like everything under `data/`, it is not in git. If it were lost,
running the script again would give a file as of a later block, and a
record made from the old one could not be used with it.

## The proof

`proof.py` checks a spend from the bytes alone. A spend the servers report
in a block is recorded only if all four hold:

1. the transaction has the output among its inputs;
2. the merkle branch the server gives leads, from the transaction, to the
   merkle root in the block's header;
3. each header names the one before it;
4. each header is mined to the target it carries, and carries the target
   the rule gives it: the proof-of-work limit up to the first adjustment,
   then the block before's, scaled every 2,016 blocks by how long the last
   2,016 took.

For 3 and 4 to hold all the way down, and not only back to some hash a
server handed over, the headers are kept from the genesis block (`headers`
in the tracker's record): a header is taken on record only when it passes.
Without the second half of 4 a run of blocks mined at the easiest target,
each meeting that target, would pass. The first time, the 978,736 headers
from the genesis block to block 978,735 were fetched in chunks of 2,016
and checked in 432 seconds, four lines at a time; the first real
adjustment, at block 32,256, comes out as the chain has it.

A spend known from the starting data is not proved. It is taken as the
indexers give it, and the site says so. `python3 tracker.py
--check-starting` holds the block times and hashes in the starting data
against the headers on record, asking nobody: all 19,537 agree.

What each proved spend rests on — the transaction, the merkle branch, the
block's height — is kept in its row in `events`, and `proof.prove` run on
that alone comes to the same again.

## The tracker

`tracker.py` is one small process, in three files: `record.py` (what is
kept, who is asked, the chain on record), `watching.py` (the watchlist and
what is made of what the servers say) and `tracker.py` itself (the lines
and the loop). `Feed`, in `electrum.py`, is a line kept open that collects
what a server pushes. It asks public Electrum servers, with no key, only
about:

- the outputs believed unspent: the 32,992 never spent and the 2 in the
  mempool, which is 32,993 scripts between them. That is the watchlist,
  and it only shrinks: an output leaves it when its spend is confirmed and
  proved, and returns only if that block leaves the chain;
- block headers.

Nothing already known spent is asked about again. The tests assert it: in
`test_change`, after the mempool and the confirmed event, no request names
the script, or the spending transaction, of the output known spent from the
start.

**The lines.** Six lines are held open (`--lines`), each to its own
server, the first six of `CANDIDATES` in `tracker.py` that are not left
out. The watchlist is shared out between them: a line takes the next
batch of twenty when it is ready for one, at most a batch a second, so a
quick server takes more and a slow one less. Every script goes first on
whichever line is free, then a second time on a line to another operator
(the last two labels of the server's name), so what one server says is
checked by another's; the whole list is on two lines in some ten minutes,
where two lines that each subscribed all of it took half an hour. A line
then says `server.ping` every 60 seconds, since a server closes a silent
line after two minutes. A line that is lost gives its scripts back, and
the lines still open take them up.

The candidates beyond the first seven were found on 5 December 2026 among
the peers the known servers name (`server.peers.subscribe`), and each gave
the same status as the record for twenty watched scripts: Fulcrum,
ElectrumX and electrs all reckon a script's status alike.

**The first time, and later starts.** The first time it runs, the history
of every watched script is asked once, of the other servers (thirteen
minutes over four of them), to catch any spend since the answers were
taken. What each subscription returns — the status, a hash of the script's
history — is kept per server (`says`). On a later start a line only
subscribes again, and a script whose status is not the one kept is asked
about: so a change that came while the tracker was down is found at start,
and no history is asked for again. A script shared out to a server that has
never said anything of it is compared with what any server last said of
it (`says`, the latest). What a line pushes goes on record only
once what it says is settled, and what the sweep finds to settle is on
record until it is, so a stop in between loses nothing: the next start
finds the one changed on subscribing again, and takes up the other. Once
every script is on its two lines, what the two say of each is compared.

**A change.** Pushed by a line, found on subscribing again, by the first
sweep or by the re-check, it goes the same way: the history of the script
is asked of the two lines it is on (or of two open lines, if it is on
fewer). If the two tell different histories, it is
asked again after 20, 40, 60, 90, 120 and 180 seconds and, still so, the
output is flagged. Otherwise every transaction in the history that is not
one of those that made the watched outputs is read (each asked for once,
and kept in `txs`), and one that has the output among its inputs is:

- in the mempool: event `mempool`, and the output is "in the mempool";
- in a block: its merkle branch is asked for, the four checks are run, and
  only then event `confirmed`: the output is spent and off the watchlist.
  If a check fails, the output is flagged with what failed;
- a spend the tracker had confirmed that the servers no longer list, its
  block no longer on the chain on record: event `reverted`, and the output
  is back on the watchlist.

A spend in the mempool that leaves it without being mined is `expired`. A
flagged output that the servers come to agree on is `settled`; until then
it is in none of the site's figures.

A block header that a line pushes is taken on record only if it names the
tip on record and is mined to its target. Otherwise, or when the chain has
parted from the one on record, the run behind it is fetched and checked,
and a spend proved above where they parted is reverted and asked about
again. Once an hour the tip is asked for, whether or not anything was
pushed.

**The re-check.** Once a day, a day after the sweep, once every script is
on its lines, the history of every watched script is asked again of the
two lines it is on, a batch at a time between everything else, and what the lines say
is compared with each other and with the record. Anything the record
does not have goes the way of a
change — a spend in the mempool that has been mined, with no line saying
so, among it — and a disagreement flags the output. A script used many
times has other transactions in its history for good; one read and found
not to spend the output is not read again for it. Each re-check is a row
in `rechecks`.

**A good guest.** At most about a batch of twenty requests a second on a
line, spread over several servers. A server that refuses, that asks in an
error to be asked more slowly, or that twice hands over headers failing
the checks is left out for six hours; one that cannot be reached three
times in ten minutes is traded for the next on the list for an hour. A
line held on a server that is left out is moved to another, and what it
watched is subscribed there. A left-out is never shortened. A server's
certificate is taken on first use and pinned by its hash; one that is
renewed is taken again on trust, with a line in the log, because a tracker
that stopped over it would watch nothing.

**The record.** One database, `data/tracker.sqlite`:

- `outputs`: a row per output, with its status, its spend, and whether it
  is watched;
- `events`: a row per happening, with its kind, the time, what said so
  (`source`: push, subscribe, sweep, recheck or reorg), which servers, and
  the proof of a confirmed one;
- `says`: what each server last said of each watched script;
- `rechecks`: one row per re-check; `txs`: the transactions read;
  `cleared`: a transaction read and found not to spend an output, which
  is not read again for it;
- `found`: what the first sweep found to settle, until it is settled;
- `headers`: the chain on record;
- `meta`: which servers hold the lines, who is left out until when, the
  certificates, when the last sweep was and when the next re-check is due.

Every event is also a line in the log.

## The site

`build_site.py` writes static files into `site/`: the home page, a list
of every first spend; a Charts page with the mockup's "Year panels"
design; "Creation to spend"; an Outputs page that filters all 52,531; an
About page — thirteen files and about 13 MB, not in git. There is no
page per output: wherever an output is named, its link opens the
transaction that made it on mempool.space (mempool.space's address pages
show nothing for pay-to-pubkey coins). Every figure is worked out at build time and
written into the page itself: nothing is fetched when a page is opened,
and there is no backend. The pages are `site_pages.py`; the style and the
scripts are under `assets/` (`spends.js` draws the home page's list,
`live.js` is the page's own watching).

**The look.** Retro cypherpunk, all in `assets/site.css`: monospace
throughout (the system's own, so no font is fetched), sharp corners,
dashed rules, faint scanlines, a `>` prompt on the title, a blinking
cursor on the home page's heading, and bracketed tags (`[UNCONFIRMED]`, `[Spends]`). The page follows
the system's light or dark setting (`color-scheme: light dark` on the
page, every colour a `light-dark()` variable on `.sc`): in the dark,
green phosphor on black with amber values and a slight glow; in the
light, green ink on paper with brown values and no glow. The cursor
stops blinking when the system asks for reduced motion.

**The home page's head.** The home page has no header and no menus: the
other pages keep theirs, and are reached from there by their addresses.
It opens on the heading "> GENESIS-ERA COINS ARE MOVING TO SAFETY", on
one line sized to fill the width it has (container query units: 42
characters of about .61em each), level with a chip for the connection to the Electrum servers and the
buttons at the top right. The chip is written in at build time as
"[ TIP n ]", the chain tip on record, and `live.js` keeps it current:
"● SYNCING n% · TIP n" (the dot blinking) while the page subscribes its
outputs, "● LIVE · TIP n" once some line has every output subscribed and
no spend is still being looked into, with n the newest block the servers
have told of (`blockchain.headers.subscribe` on each line), and
"○ OFFLINE · TIP n" with no line up, n then the tip the page was built at.
Hovering it says which servers, how far, and the build's block;
directly below it a shell line, `s@15171031~$ tail -f /var/log/utxo/spends.log |
utxo-filter --since genesis --until 2011-01-01 --script p2pk`; and a bar chart
"// Dormant pre-2011 P2PK UTXOs moved in the last 12 months" of the BTC moved in each of the last twelve months (UTC,
this month so far), headed by the twelve months' total and count of
outputs. The axis tops out at a round number, with a value written on the
largest month and on this one only; hovering a bar, or tapping it on a
phone, shows the month's BTC and outputs, and a visually hidden table
carries the same figures for a screen reader. `spends.js` works it out
in the browser from the lines the page carries and what its own watching
adds, by when each output was moved (a spend in the mempool counts from
when it was seen), and works it out again each minute and on each change.
Beside the chain tip, an "AM I SAFE?" button opens a short note:
coins are exposed once their public key is on the chain (paid straight
to a key, or left on an address already spent from), covered while only
a hash of the key is known, and the advice is a new address for every
payment. Only one
of the head's menus is open at a time. A "FOLLOW ME" button opens two links: Twitter
(x.com/gsovereigntyg) and nostr (primal.net/gsovereignty). Once the page is scrolled well down, a "[ ↑ TOP ]" button in the
bottom right corner takes it back to the top.

**The home page.** One line per first spend, the latest first: what the
output was worth, the day it was created ("dormant since 16 Dec 2009",
UTC), and how long ago it was moved in round words ("moved 2 hours ago",
said again as the page stays open), followed by a small "↗" linking to
the spending transaction on mempool.space. No transaction ids are shown. A spend still in
the mempool is not in the list: it is in a box of its own above it,
headed "Mempool" and hidden while there are none, and its "moved" is
when this page first saw it. The site carries no spend in the mempool:
every one in the box comes straight from the Electrum servers the page
itself watches, so it is never a stale one baked in at the last build.
Once it is in a block it leaves the box for its place in the list. `build_site.spend_list` writes the
lines into the page after everything there is to see, followed only by
the watch list; a one-line script straight after the lines starts the
list then, so it is drawn once its own 2.4 MB have arrived and not after
the whole 5.6 MB page. They are drawn three hundred at a time as the page
is scrolled.

The tracker writes the site again after each event, in a thread of its
own, at most once every thirty seconds, and once at start, by running
`build_site.py` as a subprocess: a change to the site's code takes effect
at the next build, without restarting the tracker. A file whose
content has not changed is left alone; one that has is written whole at
once, to the side and then renamed, so that a page is never served half
written. `python3 build_site.py` writes it by hand, and `--no-tracker`
from the starting data alone, before the tracker has run.

`local.sleeping-coins-site` serves a copy at http://127.0.0.1:8767, on the
loopback only, for review; the files can be hosted anywhere.

**The page's own watching.** The home page is whole in itself. Last of all
in it, after everything there is to see, comes every output not known
spent, packed to 74 bytes each (`build_site.watchlist`, about 3 MB in
all): its script's hash, the transaction and output that made it, and the
status the servers last gave the script — from the tracker's record where
it has heard the script, and otherwise worked out from the history the
starting data was built on (`--indexer`, `data/indexer.sqlite`; the status
is the SHA-256 of "transaction:height:" for each entry of the history, as
ElectrumX forms it, and every server gives the same). `assets/live.js`
subscribes them in the browser, on every public server that a browser can
speak to over a secure WebSocket (up to eight), a batch of twenty requests
a second on a line at most, the largest first. The work is shared out as
it goes: a line takes the next batch when it has fewer than two waiting
for an answer, so a quick server takes more and a slow one less. First
every script once, on whichever line is free, then each a second time on
a server of another operator (the last two labels of its name: keff.org's
two count as one), so one server's word is checked by another's. A line
lost gives its scripts back to the rest. With seven servers the whole
list is watched once in about five minutes (it was half an hour on two),
and on two servers a few minutes after. A status
other than the one the page carries — on subscribing, or pushed afterwards
— is a spend to look into. The history and the transaction are read from
the server, the transaction is checked to have the output among its
inputs, and the spend goes into the list, in the mempool first. The
build writes no spend in the mempool into any page: an output the
tracker last saw spent there is written as never spent, with flag 2 in
what the page carries, and is looked into whatever the servers say, so
the page finds the spend itself (in the mempool still, in a block, or
replaced), or nothing if it dropped out. A muted line under the list says how far the watching has got.

The servers were found on 5 December 2026 by asking the known ones for
their peers (`server.peers.subscribe`: 422 hosts, 307 answering on
mainnet), reading each one's `server.features` for a WebSocket port, and
opening every named host's advertised port, and 50004, from a browser.
Eight took a browser: `blackie.c3-soft.com:57004`,
`btc.electroncash.dk:60004`, `fulcrum.grey.pw:51004`,
`electrum.jhoenicke.de:50010`, `bitcoinserver.nl:50004`,
`electrum.petrkr.net:50004`, `e.keff.org:50004` and `e2.keff.org:50004`.
About ninety more name a secure WebSocket port on a bare IP address (most
of them one ElectrumX 1.19.0 fleet on Google Cloud), which no browser
certificate covers; the rest have no WebSocket port, or a certificate a
browser will not take. `btc.electroncash.dk:50004` and
`blackie.c3-soft.com:50004` answer, but for Bitcoin Cash: a line whose tip
is more than six blocks from the median of the others' (with three or more
up) is left out for a day, so a server on another chain, or far behind,
cannot be used. The eight are `SERVERS` in `build_site.py`, written into
the home page for `live.js` to read and named on the About page, which
tells visitors that the connection is made by their own browser. A server
that refuses, asks to be asked more slowly, or keeps failing is left out
for hours by that browser. Nothing seen here is written
anywhere, and it is the servers' word, not proved: the rest of the site
is as it was written. `?live=off` turns the watching off, and
`?watch=200` watches only the first 200 outputs.

**The trollbox.** `assets/trollbox.js`, on every page, puts a chat in the
bottom right corner of screens at least 1280 by 640. On anything smaller
a TROLLBOX button joins the buttons at the top of the home page, with
the number of messages in a badge on its corner (blinking while some are
new), and opens the box over the whole screen; pages without those buttons
have no box on a small screen, and make no connection. Every message is a reply to one note
(`SITE_NOTE` and `SITE_AUTHOR` at the top of the file; empty, and there is
no box): kind 1 with an `e` tag naming the note as its root and a `p` tag
naming its author, so the conversation can also be read, and answered,
under the note in any nostr client. The box asks the same seven relays as
the spend events for the replies (the last 300; the note itself is not
shown), keeps the subscription open, and reads writers' names from their profiles
(kind 0). Writing makes a key in the browser the first time (kept in
localStorage as `pubkey-health.troll`, not the visit key), signs with
`visit.js`'s BIP-340, and publishes a name given in the box as that key's
profile. Text is shown as text, 280 characters a message, one every 15
seconds. What relays send is checked to hash to its id and to name the
note. Messages are threaded as NIP-10 replies: ↩ on a message answers
it (an `e` tag marked `reply` naming it, a `p` tag naming its writer, the
note still the root), and each message is shown indented under the one it
answers, if the box has it; threads are ordered by their latest message.
Messages containing "airdrop" or "solana" (any case; `SPAM` in the file) are not shown. A "primal" link with an open-in-new-tab icon beside the box's title opens the whole thread on primal.net (the note's id as `note1…`, NIP-19). The box folds to its head, and remembers. `?troll=off` hides it; on
this machine it reads but does not write unless `?troll=on`, and
`?relay=ws://127.0.0.1:8790&note=<id>&author=<key>` points it at
`fake_relay.mjs` and a note of your own, to try it.

**The tracker on nostr, and its heartbeat.** The always-on tracker
publishes the same spend events a page does (`nostr.py`: the same tags,
the same work), for every spend it records, in the mempool and again in a
block, and on starting sends again those of the last three days. The one
difference is its key: kept in `data/tracker-nostr.key` (made on first
run, readable by its owner only, never in git), with the public half
written into the home page by `build_site.py` (`"tracker"` in the page's
data). While every watched output is subscribed on a line (one at least), it also sends a heartbeat
once a minute: kind 30078, `d` `pubkey.health:heartbeat` (a relay keeps
the latest only), `t` `pubkey-health-heartbeat`, `tip` and `watched`. A
page checks the BIP-340 signature of anything that claims the tracker's
key (`visit.js` `verify`). A heartbeat from the last five minutes makes the
chip LIVE at once, while the page's own subscribing goes on underneath
(its progress is in the chip's title); with none, the chip is as before,
SYNCING until the page has subscribed everything itself. The tracker's
spend events are looked into first and are not counted against the 300
hints; like anyone's, a spend is shown only once the servers show it.
After a start the first heartbeat comes once the lines have every output, some ten minutes; until then the tracker logs how far they have got each minute. `--no-nostr` turns this off; `--once` and `--recheck` runs never send.

**Pages tell each other, on nostr.** Each open page also listens on seven
public relays (nos.lol, relay.primal.net, nostr.mom, relay.snort.social,
offchain.pub, nostr.bitcoiner.social, nostr.data.haus) for spend events of
the last 90 days: kind 30078, `t` `pubkey-health-spend`, `d`
`pubkey.health:spend:<txid>:<vout>` naming the output spent, `spend`
naming the transaction that spends it, `height` (0 in the mempool), and
12 bits of proof of work (NIP-13, a `nonce` tag). Anyone can sign one, so
an event proves nothing: one naming an output on the page's list, with
its id and work right, is a hint, looked into on the Electrum servers as
any change is, and shown only if the servers show that spend. At most 300
hints are looked into on a page. A page shows a spend that another found
as soon as it hears of it, without waiting for its own subscribing to
reach that output.

When a page finds a spend on the servers that no event names as it is
(the same transaction, and as much in a block or not), it waits 2 to 15 s
at random; if no such event has come by then, it publishes one, signed
under a key made for that page alone (not the visit key), with the
signing in `visit.js`. So each spend is published about once, and once
more when it is mined, whoever saw it first; two pages publishing the same
spend in the same moment do no harm, since readers go by the output.
On this machine (127.0.0.1) a page listens but publishes nothing unless
asked with `?nostr=on`; `?nostr=quiet` listens only, anywhere, and
`?nostr=off` neither listens nor publishes.

To try it without touching the public relays, run the stand-in relay,
which checks ids and BIP-340 signatures as a relay does, and point pages
at it:

```sh
node fake_relay.mjs            # ws://127.0.0.1:8790
# then http://127.0.0.1:8767/?relay=ws://127.0.0.1:8790&nostr=on&watch=300
```

On 127.0.0.1 the page also has `window.sleepingNostr` (`event`,
`publish`, `announce`, `claims`, `found`) for making and sending events by
hand from the console.

How the figures are reckoned, as the mockup reckoned them: a year by the
UTC time of the spend's block, which is the block's own timestamp; a year
is 365.25 days; ages are reckoned to one instant, no earlier than the
latest event and the day of the build. A spend in the mempool counts as
never spent everywhere the build writes: grid, ages, totals and the
Outputs page. Where the mockup's largest three tie, they are
ordered by transaction id. The totals are shown to two decimals, where the
mockup rounded them.

## Showing it working, without waiting for a spend

```sh
python3 test_tracker.py        # offline, against stand-in servers
python3 tracker.py --smoke     # the latest known spend through the four checks, against real servers, and nothing else
python3 tracker.py --check-starting
python3 tracker.py --recheck   # the re-check at once, then stop
python3 tracker.py --once      # catch up (every line watching, every change settled), write the site, stop
```

`--smoke` asks the servers for one transaction and its merkle branch, and
where the tip is. The others open the tracker's record, so they are not to
be run beside the agent: stop it first, or point `--db` at a copy.

The page's own watching has no stand-in: open http://127.0.0.1:8767/ and
read the line under the list (or `index.html?watch=200`, which is
subscribed in ten seconds or so).

`fake_electrum.py` stands in for the servers: two or three on the loopback,
sharing a small chain mined on the spot with real merkle roots and proof of
work, so that the four checks are exercised for real. The tests, each one
"ok" in the output:

- the proof; a header that does not name the one before it, and one short
  of its target, are each refused, and a spend said to be in such a block
  is flagged and not published until the block is as mined;
- a change pushed by a server becomes a verified event, in the mempool
  first and then in a block, with what it rests on kept;
- a merkle branch that does not lead to the block's root is refused: the
  output is flagged, not recorded spent, and settled by the re-check once
  the branches are sound;
- a reorganisation reverts a confirmed event, puts the output back on the
  watchlist on both lines, and it is confirmed again when mined once more;
- a change that came while the tracker was down is found at the next
  start, and only that script is asked about; so is a change a line
  pushed but the tracker did not settle before it stopped, and what the
  first sweep found when a stop cut it short;
- a line on which nothing is pushed is not taken for lost (over TLS); a
  line that is dropped is opened again with its subscriptions restored,
  and a server that cannot be opened is traded for the next;
- a server that asks to be left alone is left out, its line is held by
  another, and nothing more is asked of it;
- two servers telling different histories: the output is flagged and
  nothing is published as spent, until they tell the same;
- a mempool spend that drops out is expired, one replaced without a push
  is found by the re-check, and so is one mined with no line saying so;
  the re-check finds a change no line pushed, and asked for by `--recheck`
  it is done and the tracker stops;
- the site is written by the tracker after an event, in a thread of its
  own, and only the pages that changed; the home page carries what it
  watches, with a status for every output not known spent.

## Counting visitors

`assets/visit.js`, loaded on every page, counts browsers on nostr. The
first time a browser opens the site it makes a random secp256k1 key and
keeps it in localStorage, with a copy in IndexedDB; each restores the
other if one is cleared, and the page asks the browser to keep its
storage (`navigator.storage.persist()`, which the browser may refuse).
Clearing all site data, a private window, or Safari's seven-day limit on
script-written storage still gives a new key: the browser is then
counted again as new.

Once a day (UTC) the page signs an event with that key and sends it to
ten relays at once, connecting to each, publishing and disconnecting:
nos.lol, relay.primal.net, nostr.mom, relay.snort.social, offchain.pub,
relay.nostr.net, nostr.bitcoiner.social, relay.coinos.io,
relay.fountain.fm and nostr.data.haus (each took such an event when it
was set up; relay.damus.io would not connect, relay.nos.social refuses
the kind and nostr.einundzwanzig.space asks for NIP-05). The event is
kind 30078 (NIP-78, application data), empty content, tags
`["d", "pubkey.health:visit:YYYY-MM-DD"]`, `["t", "pubkey-health-visit"]`,
and `["e", "beab8760…f7e59768", "", "root"]` with `["p", "d91191e3…7efd4075"]`
answering the site's note
(`nevent1qvzqqqqqqypzpkg3j83suqzyfw2zcr5zet28pve279chvnpzwklwp0vexal06sr4qqsta2u8vrsvymn5uct0zdgn6p2k8sdgqylj0pn9qg590yq97ljew6qp3t777`).
Being kind 30078 and not a text note, clients do not show them as
replies in the thread. Being addressable, the relays keep one
event per key and day however often it is sent; the page also notes the
day it last sent and sends nothing more that day. Nothing about the
visitor is in the event, and no address is asked of any service; the
relays do see the address each connection comes from, which the About
page says.

To see the visits, subscribe on any of those relays to:

```json
["REQ", "visits", {"kinds": [30078], "#t": ["pubkey-health-visit"]}]
["REQ", "visits", {"kinds": [30078], "#e": ["beab8760e0c26e74e616f13513d05563c1a8013f2786650228579005f7e59768"]}]
```

Or open `stats.html` (at the top of the repository, not part of the
site): it does that on all ten relays and keeps listening. It shows the
browsers seen all time, today, in the last seven days and on more than
one day; a chart of browsers per day over the last thirty days (with the
same as a table); the latest visits; and how each relay is answering.
Serve it rather than opening the file, so the browser lets it connect:

```sh
python3 -m http.server 8768 --bind 127.0.0.1    # then open http://127.0.0.1:8768/stats.html
```

`?skip=<pubkey>,<pubkey>` leaves out keys, such as your own test
browsers. Anyone can publish an event with this tag, so these are counts
of keys, not proof of people.

Each distinct `pubkey` is a browser, each event a day it came. The
signing is BIP-340 Schnorr written out in the file, with SHA-256 from the
browser's `crypto.subtle`, so nothing is loaded for it; it gives the
signatures of BIP-340's own test vectors. Opened on 127.0.0.1 or
localhost the page sends nothing unless `?count=on` is in its address;
`?count=off` stops it anywhere. The events are public: anyone can count
them, or send events with the same tag.

**On a phone.** Under 700px wide the two buttons sit side by side across
the top, at full width, over the heading, which is on two lines there
("> GENESIS-ERA COINS" and "> ARE MOVING TO SAFETY"), sized so that the
longer just fits; between 700px and 1000px the buttons sit over the
heading too, which keeps one line at full width; under 420px the chart's
months are their first letter; the command wraps,
breaking only between its words, with the chain tip under it. Under 900px
each spend takes two lines, the amount and "dormant since …" on the
first and "moved … ago" with its "↗" on the second, and tapping anywhere on
the row opens the spend on mempool.space. The back-to-top button is a
44px square "↑", with room left under the list so that it covers no row.
Under 380px the margins narrow and the rows and figures go a size down,
so that nothing runs over at 320px.

## Publishing

GitHub Pages serves the site at https://pubkey.health. The site is built
here, where the tracker runs, so it is not built on GitHub: `./publish.sh`
packs `site/` into `site.tar.gz`, puts it on the release tagged `site`
(replacing the last one) and starts `.github/workflows/pages.yml`, which
unpacks it and deploys it as it is. Nothing of `site/` goes into the
history and no branch is used. It needs `gh`, logged in with rights to
the repository. Between publishes the home page keeps itself current in
the browser, through its own watching.

GitHub Pages tells browsers to keep each file for ten minutes, and a
phone's refresh does not always fetch a page's style sheet and scripts
again. So each page names its assets with a short hash of their content
(`assets/site.css?v=6c3a90a0f9`): a build that changes a file changes its
address, and the old copy is never used with the new page.

The domain is set in the repository's Pages settings. Its DNS points the
apex at GitHub Pages (A records 185.199.108.153, 185.199.109.153,
185.199.110.153 and 185.199.111.153; AAAA records 2606:50c0:8000::153,
2606:50c0:8001::153, 2606:50c0:8002::153 and 2606:50c0:8003::153) and
`www` at `gsovereignty.github.io` by CNAME.

## Caveats

- A spend proves the keys moved, not who moved them.
