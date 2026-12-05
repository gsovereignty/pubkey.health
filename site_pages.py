"""The pages of the site, written out as static HTML.

Everything a page shows is handed to it here and written into it: nothing
is fetched when it is opened, and nothing needs a backend. The home page
is the list of first spends, one to a line; the mockup's "Year panels" and
"Creation to spend" designs are pages of their own beside it; the figures
are worked out in build_site.py.
"""
import html
import json
import time

EXPLORER = "https://mempool.space/tx/"
YEAR = 31_557_600                       # as the mockup reckons a year: 365.25 days
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

SHELL = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><link rel="icon" href="data:,"><link rel="stylesheet" href="{css}">{extra_head}</head>
<body><div class="sc">{header}<div class="wrap">{body}</div></div>
<script src="{site_js}"></script><script src="{visit_js}"></script><script src="{troll_js}"></script>{scripts}{tail}</body></html>
"""


def day(seconds):
    """3 Jan 2009"""
    d = time.gmtime(seconds)
    return f"{d.tm_mday} {MONTHS[d.tm_mon - 1]} {d.tm_year}"


def moment(seconds):
    """3 Jan 2009, 18:15 UTC"""
    d = time.gmtime(seconds)
    return f"{d.tm_mday} {MONTHS[d.tm_mon - 1]} {d.tm_year}, {d.tm_hour:02d}:{d.tm_min:02d} UTC"


def years_between(earlier, later):
    return (later - earlier) / YEAR

VERSION = {}            # each asset's short hash, set by build_site before the pages are written: {name: hash}


def asset(base, name):
    """An asset's address, with its hash in it: a changed file has a new address, so no browser keeps showing the old one from its cache."""
    return f"{base}assets/{name}" + (f"?v={VERSION[name]}" if name in VERSION else "")


def page(title, base, current, chip, body, data=None, script=None, tail="", bare=False):
    """One page around its `body`: the header and navigation every page has, and its figures written into the page itself.

    `base` is the path back to the site's root: nothing for the pages at it, `../` for an output's.
    `tail` is what comes last of all, after the page can be seen: large, and not needed to draw it.
    `bare` leaves out the header and its menus (the home page).
    """
    nav = "".join(f'<a{" aria-current=\"page\"" if name == current else ""} href="{base}{target}">{name}</a>'
                  for name, target in (("Spends", "index.html"), ("Charts", "years.html"), ("Creation to spend", "flow.html"),
                                       ("Outputs", "outputs.html"), ("About", "about.html")))
    header = (f'<header><div class="brand"><a href="{base}index.html">Dormant coins</a>'
              '<small>every pay-to-pubkey output of 2009–2010 still unspent after block 100,410</small></div>'
              f'<nav>{nav}</nav>' + (f'<span class="chip">{html.escape(chip)}</span>' if chip else "") + '</header>')
    header = "" if bare else header
    embed = "" if data is None else '<script type="application/json" id="data">' + json.dumps(data, separators=(",", ":")) + "</script>"
    scripts = "".join(f'<script src="{asset(base, name)}"></script>' for name in script.split()) if script else ""
    return SHELL.format(title=html.escape(title), css=asset(base, "site.css"), site_js=asset(base, "site.js"), visit_js=asset(base, "visit.js"), troll_js=asset(base, "trollbox.js"),
                        extra_head=embed, header=header, body=body, scripts=scripts, tail=tail)


def spends(data, rows, watch=""):
    """The home page: every first spend, one to a line, the latest first.

    `rows` is build_site.spend_list, as JSON, written last of all with what
    the page watches on its own (build_site.watchlist): spends.js draws the
    lines, and live.js adds what it finds. `rows` holds spends in a block only:
    spends in the mempool come from the servers the page watches, and go in a
    box of their own above the list, hidden while there are none.
    """
    tip = (f'<span class="tip" data-built="{data["tip"]}">[ TIP {data["tip"]:,} ]</span>'      # live.js makes it LIVE, SYNCING or OFFLINE
           if data.get("tip") else "")
    follow = ('<details class="follow"><summary>[ FOLLOW ME ]</summary><div class="menu">'
              '<a href="https://x.com/gsovereigntyg" target="_blank" rel="noopener">Twitter · @gsovereigntyg</a>'
              '<a href="https://primal.net/gsovereignty" target="_blank" rel="noopener">Nostr · gsovereignty</a></div></details>')
    safe = ('<details class="follow safe"><summary>[ AM I SAFE? ]</summary><div class="panel">'
            '<p><b>Why it matters:</b> coins are protected by a secret key. Each secret key has a public key that goes with it. '
            'Today nobody can work out the secret key from the public key, but a big enough quantum computer one day might. '
            'Any coins whose public key is out in the open would be the first to go.</p>'
            '<p><b>At risk:</b> coins on an address you have already sent from, because sending shows the public key to everyone. '
            'Very old coins, like every one on this page, are at risk too: they were paid straight to a public key.</p>'
            '<p><b>Safe for now:</b> an address that has received coins but never sent any. It only shows a scrambled fingerprint of the key, not the key itself.</p>'
            '<p><b>What to do:</b> use a new address every time you get paid, and once you have sent from an address, stop using it.</p>'
            '</div></details>')
    words = "s@15171031~$ tail -f /var/log/utxo/spends.log | utxo-filter --since genesis --until 2011-01-01 --script p2pk".split()
    command = " ".join(f'<span class="w">{html.escape(word)}</span>' for word in words)   # each word whole: a phone breaks the line only between them
    body = f"""<div class="head"><h1 class="hero"><span class="line">&gt; GENESIS-ERA COINS <br class="two"><span class="two">&gt; </span>ARE MOVING TO SAFETY<span class="cursor">_</span></span></h1><div class="shell top"><span class="right">{tip}{safe}{follow}</span></div></div>
<div class="shell cmd"><span>{command}</span>{tip.replace('class="tip"', 'class="tip phone"')}</div>
<section class="moved" id="moved" aria-labelledby="moved-title"><div class="mhead"><span id="moved-title">// Dormant pre-2011 P2PK UTXOs moved in the last 12 months</span><b id="moved-total">— BTC</b><small id="moved-count">&nbsp;</small></div><div class="mchart" id="mchart" aria-hidden="true"></div><div class="sr"><table id="mtable"></table></div></section>
<section class="pending" id="pending" hidden><h2>Mempool</h2><ul class="spends" id="unconfirmed"></ul></section>
<ul class="spends" id="spends"></ul>
<div class="more" id="more"></div>
<p class="watching" id="watching" hidden></p>
<a class="totop" id="totop" href="#" aria-label="Back to top" hidden><span class="word">[ </span>↑<span class="word"> TOP ]</span></a>"""
    tail = f'<script type="application/json" id="lines">{rows}</script><script>window.sleepingLines && sleepingLines()</script>'
    if watch:
        tail += f'<script type="application/octet-stream" id="watch">{watch}</script>'
    return page("Dormant coins", "", "Spends", "", body, data, "spends.js live.js", tail, bare=True)


def years(data):
    """The charts of the mockup's "Year panels" design."""
    body = """<div class="stats" id="stats"></div>
<section>
  <h2><span>First spends by year<small>each year on its own scale</small></span>
    <div class="seg" role="group" aria-label="Measure"><button type="button" data-mode="n" aria-pressed="true">Outputs</button><button type="button" data-mode="btc" aria-pressed="false">BTC</button></div>
  </h2>
  <div class="years" id="years"></div>
</section>
<section>
  <h2><span>How long they slept<small>years from creation to first spend; for the never spent, age on {asof}</small></span></h2>
  <div class="chart" id="sleep"></div>
  <p class="legend"><i class="sw spent"></i>spent after N years<i class="sw never"></i>never spent, N years old</p>
</section>
<div class="cols">
  <section>
    <h2><span>Latest first spends<small>in a block</small></span></h2>
    <ul class="feed" id="latest"></ul>
  </section>
  <section>
    <h2><span>Largest never spent<small>of {never}</small></span></h2>
    <ul class="feed" id="never"></ul>
  </section>
</div>
<p class="note warn" id="flagged" hidden></p>
<footer>{footer}</footer>""".format(asof=day(data["asof"]["at"]), never=f"{data['totals']['unspent']:,}", footer=data["footer"])
    return page("Charts · Dormant coins", "", "Charts", data["chip"], body, data, "home.js")


def flow(data):
    body = """<div class="stats" id="stats"></div>
<section>
  <h2><span>When they were made, when they first moved<small>a circle for each month of creation and year of first spend; size is outputs</small></span></h2>
  <div class="chart" id="grid"></div>
</section>
<section class="detail" id="detail" aria-live="polite"></section>
<section>
  <h2><span>Latest first spends<small>in a block</small></span></h2>
  <ul class="feed" id="latest"></ul>
</section>
<footer>{footer}</footer>""".format(footer=data["footer"])
    return page("Creation to spend · Dormant coins", "", "Creation to spend", data["chip"], body, data, "flow.js")


def outputs(data):
    body = """<h1>Outputs</h1>
<p class="counts" id="counts"></p>
<div class="controls">
  <input id="go" type="search" placeholder="An address, or how it begins" aria-label="Find an address" autocomplete="off" spellcheck="false">
  <label>Made in <select id="made"><option value="all">2009 or 2010</option><option value="2009">2009</option><option value="2010">2010</option></select></label>
  <label>State <select id="state"><option value="all">any</option><option value="spent">spent</option><option value="unspent">never spent</option><option value="flagged">flagged</option></select></label>
</div>
<div class="twrap"><table class="tbl"><thead><tr><th>Address</th><th class="r">BTC</th><th>Made in</th><th>First spent in</th></tr></thead><tbody id="rows"></tbody></table></div>
<button class="more" id="more" type="button" hidden>More</button>
<footer>{footer}</footer>""".format(footer=data["footer"])
    return page("Outputs · Dormant coins", "", "Outputs", data["chip"], body, data, "outputs.js")


def about(data):
    tracker = data["tracker"]
    if not tracker["chain_tip"]:
        since = "The tracker is not running: nothing has been watched since."
    elif tracker["events"]:
        since = (f"Since then the tracker has recorded {tracker['events']:,} events, {tracker['confirmed']:,} of them confirmed first spends, "
                 f"and has checked the block headers from the genesis block to block {tracker['chain_tip']:,}.")
    else:
        since = (f"No spend has been recorded since. The tracker has checked the block headers from the genesis block to block "
                 f"{tracker['chain_tip']:,} and is watching.")
    names = [url[6:] for url in data["servers"]]          # host:port of who the open page may talk to
    every = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)
    body = f"""<h1>About</h1>
<div class="prose">
<p>Every pay-to-pubkey output made in a block up to 100,409 — the last block stamped 2010 — and still unspent after block 100,410, followed until it is first spent. There are {data['totals']['outputs']:,} of them, {data['totals']['btc']:,} BTC. {data['totals']['rewards']:,} are mining rewards.</p>

<h2>Where the figures come from</h2>
<p>The starting point is what public Electrum indexers said of every output as of block {data['asof']['block']:,} ({day(data['asof']['at'])}): {data['totals']['spent_at_start']:,} spent, {data['totals']['never_at_start']:,} never spent and {data['totals']['pending_at_start']} in the mempool. That was asked once, written into one file, and none of the outputs already known spent has been asked about since.</p>
<p>{since}</p>

<h2>What is proved, and what is whose word</h2>
<ul>
<li><b>A spend the tracker records is proved.</b> Before it is written into the site, this site's own code confirms four things: the transaction has the output among its inputs; the merkle branch places the transaction in its block; each block header names the one before it; and each header meets its own difficulty target, carrying the target the rule gives it. The headers are checked from the genesis block up, so this holds all the way down and not only back to some hash a server handed over. What each confirmed spend rests on — the transaction, the branch, the header — is kept with its record.</li>
<li><b>A spend known from the starting point is taken as the indexers gave it.</b> It is not proved here; where a full node had seen it, that is noted in the starting data.</li>
<li><b>"Never spent" is the indexers' word.</b> Without a full node there is no proof of it: the tracker watches each output on two servers run by different people, and an output they disagree on is flagged rather than written in as settled, but no proof of "unspent" exists here.</li>
<li><b>A spend the open page has just found is one server's word.</b> It is checked to have the output among its inputs and shown at once; the tracker's checks and the next build come after.</li>
<li><b>A spend in the mempool</b> is one server's word until it is in a block, and may be replaced or drop out.</li>
</ul>

<h2>How it is watched</h2>
<p><b>By the page you are reading, in your browser.</b> The list of spends is one static file with every output not known spent written into it. While it is open, it subscribes to all of them on the public Electrum servers a browser can reach, over an encrypted connection, sharing them out so that a quicker server takes more: each output first on one server, then on a second run by someone else, about twenty requests a second at most on each, and when a server says an output's script has changed it reads the transaction and checks that it spends the output. <b>The connection is made by your browser, from your address: the people who run those servers can see that this page was opened from it.</b> At present they are {every}; a server that refuses, or asks to be asked more slowly, is left alone by that browser for hours. Nothing else is loaded from anywhere, and the only other things sent are the visit count below and, on a wide screen, the trollbox's: it reads the replies to the site's note from a few public nostr relays, and sends only what you write in it, signed with a key made in your browser for that alone: the page sets no cookie, and keeps in your browser's own storage only which servers are to be left alone and the key the count is signed with. What it finds is not written anywhere: it is asked for anew each time the page is opened, until the tracker has written it into the page. To open the page with none of this, add <code>?live=off</code> to its address.</p>
<p><b>By a small tracker, so that the same spend is not asked for by every visitor.</b> It opens lines to six public Electrum servers, shares every output believed unspent out between them, and subscribes each on two servers run by different people. When a server reports a change, the tracker reads the transaction and the block and checks them itself; it records a spend in the mempool first and then in a block, reverts it if it leaves the chain, and marks it expired if it leaves the mempool without being mined. Once a day it asks every watched output's history again from its two servers and compares them. What it finds is written into the page by the next build. It is a good guest: at most about one batch of requests a second on a line, and a server that refuses or asks to be asked more slowly is left alone for hours.</p>

<h2>Counting visitors</h2>
<p>The first time a browser opens the site, the page makes it a random nostr key and keeps it in that browser's own storage. Once a day it signs an empty event with that key (kind 30078, tagged <code>pubkey-health-visit</code> and with the day, and answering the site's own nostr note) and sends it to ten public nostr relays, among them nos.lol, relay.primal.net and nostr.mom, connecting to each, publishing and disconnecting. Each distinct key is a browser, and each event a day it came. The event carries nothing about you: no address, no page, no words, and the key is used for nothing else. <b>The relays, like the Electrum servers, see the address the connection comes from</b>, and the events are public: anyone can count them. To open the site without it, add <code>?count=off</code> to its address.</p>

<h2>Caveats</h2>
<ul>
<li>"2009–2010" is about when an output was made, not how long it slept: an output made in December 2010 and spent in March 2011 counts too.</li>
<li>A spend proves the keys moved, not who moved them.</li>
<li>A year is reckoned as 365.25 days; dates are UTC, by each block's own timestamp.</li>
</ul>

<h2>Running it</h2>
<p>The site is static files, rebuilt as spends happen; it can be hosted anywhere. The code, the starting data and the tracker are described in the repository's README, with what runs where and how to stop it.</p>
</div>
<footer>{data['footer']}</footer>"""
    return page("About · Dormant coins", "", "About", data["chip"], body)


def outputs(data):
    body = """<h1>Outputs</h1>
<p class="counts" id="counts"></p>
<div class="controls">
  <input id="go" type="search" placeholder="An address, or how it begins" aria-label="Find an address" autocomplete="off" spellcheck="false">
  <label>Made in <select id="made"><option value="all">2009 or 2010</option><option value="2009">2009</option><option value="2010">2010</option></select></label>
  <label>State <select id="state"><option value="all">any</option><option value="spent">spent</option><option value="unspent">never spent</option><option value="flagged">flagged</option></select></label>
</div>
<div class="twrap"><table class="tbl"><thead><tr><th>Address</th><th class="r">BTC</th><th>Made in</th><th>First spent in</th></tr></thead><tbody id="rows"></tbody></table></div>
<button class="more" id="more" type="button" hidden>More</button>
<footer>{footer}</footer>""".format(footer=data["footer"])
    return page("Outputs · Dormant coins", "", "Outputs", data["chip"], body, data, "outputs.js")


def about(data):
    tracker = data["tracker"]
    if not tracker["chain_tip"]:
        since = "The tracker is not running: nothing has been watched since."
    elif tracker["events"]:
        since = (f"Since then the tracker has recorded {tracker['events']:,} events, {tracker['confirmed']:,} of them confirmed first spends, "
                 f"and has checked the block headers from the genesis block to block {tracker['chain_tip']:,}.")
    else:
        since = (f"No spend has been recorded since. The tracker has checked the block headers from the genesis block to block "
                 f"{tracker['chain_tip']:,} and is watching.")
    names = [url[6:] for url in data["servers"]]          # host:port of who the open page may talk to
    every = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)
    body = f"""<h1>About</h1>
<div class="prose">
<p>Every pay-to-pubkey output made in a block up to 100,409 — the last block stamped 2010 — and still unspent after block 100,410, followed until it is first spent. There are {data['totals']['outputs']:,} of them, {data['totals']['btc']:,} BTC. {data['totals']['rewards']:,} are mining rewards.</p>

<h2>Where the figures come from</h2>
<p>The starting point is what public Electrum indexers said of every output as of block {data['asof']['block']:,} ({day(data['asof']['at'])}): {data['totals']['spent_at_start']:,} spent, {data['totals']['never_at_start']:,} never spent and {data['totals']['pending_at_start']} in the mempool. That was asked once, written into one file, and none of the outputs already known spent has been asked about since.</p>
<p>{since}</p>

<h2>What is proved, and what is whose word</h2>
<ul>
<li><b>A spend the tracker records is proved.</b> Before it is written into the site, this site's own code confirms four things: the transaction has the output among its inputs; the merkle branch places the transaction in its block; each block header names the one before it; and each header meets its own difficulty target, carrying the target the rule gives it. The headers are checked from the genesis block up, so this holds all the way down and not only back to some hash a server handed over. What each confirmed spend rests on — the transaction, the branch, the header — is kept with its record.</li>
<li><b>A spend known from the starting point is taken as the indexers gave it.</b> It is not proved here; where a full node had seen it, that is noted in the starting data.</li>
<li><b>"Never spent" is the indexers' word.</b> Without a full node there is no proof of it: the tracker watches each output on two servers run by different people, and an output they disagree on is flagged rather than written in as settled, but no proof of "unspent" exists here.</li>
<li><b>A spend the open page has just found is one server's word.</b> It is checked to have the output among its inputs and shown at once; the tracker's checks and the next build come after.</li>
<li><b>A spend in the mempool</b> is one server's word until it is in a block, and may be replaced or drop out.</li>
</ul>

<h2>How it is watched</h2>
<p><b>By the page you are reading, in your browser.</b> The list of spends is one static file with every output not known spent written into it. While it is open, it subscribes to all of them on the public Electrum servers a browser can reach, over an encrypted connection, sharing them out so that a quicker server takes more: each output first on one server, then on a second run by someone else, about twenty requests a second at most on each, and when a server says an output's script has changed it reads the transaction and checks that it spends the output. <b>The connection is made by your browser, from your address: the people who run those servers can see that this page was opened from it.</b> At present they are {every}; a server that refuses, or asks to be asked more slowly, is left alone by that browser for hours. Nothing else is loaded from anywhere, and the only other things sent are the visit count below and, on a wide screen, the trollbox's: it reads the replies to the site's note from a few public nostr relays, and sends only what you write in it, signed with a key made in your browser for that alone: the page sets no cookie, and keeps in your browser's own storage only which servers are to be left alone and the key the count is signed with. What it finds is not written anywhere: it is asked for anew each time the page is opened, until the tracker has written it into the page. To open the page with none of this, add <code>?live=off</code> to its address.</p>
<p><b>By a small tracker, so that the same spend is not asked for by every visitor.</b> It opens lines to six public Electrum servers, shares every output believed unspent out between them, and subscribes each on two servers run by different people. When a server reports a change, the tracker reads the transaction and the block and checks them itself; it records a spend in the mempool first and then in a block, reverts it if it leaves the chain, and marks it expired if it leaves the mempool without being mined. Once a day it asks every watched output's history again from its two servers and compares them. What it finds is written into the page by the next build. It is a good guest: at most about one batch of requests a second on a line, and a server that refuses or asks to be asked more slowly is left alone for hours.</p>

<h2>Counting visitors</h2>
<p>The first time a browser opens the site, the page makes it a random nostr key and keeps it in that browser's own storage. Once a day it signs an empty event with that key (kind 30078, tagged <code>pubkey-health-visit</code> and with the day, and answering the site's own nostr note) and sends it to ten public nostr relays, among them nos.lol, relay.primal.net and nostr.mom, connecting to each, publishing and disconnecting. Each distinct key is a browser, and each event a day it came. The event carries nothing about you: no address, no page, no words, and the key is used for nothing else. <b>The relays, like the Electrum servers, see the address the connection comes from</b>, and the events are public: anyone can count them. To open the site without it, add <code>?count=off</code> to its address.</p>

<h2>Caveats</h2>
<ul>
<li>"2009–2010" is about when an output was made, not how long it slept: an output made in December 2010 and spent in March 2011 counts too.</li>
<li>A spend proves the keys moved, not who moved them.</li>
<li>A year is reckoned as 365.25 days; dates are UTC, by each block's own timestamp.</li>
</ul>

<h2>Running it</h2>
<p>The site is static files, rebuilt as spends happen; it can be hosted anywhere. The code, the starting data and the tracker are described in the repository's README, with what runs where and how to stop it.</p>
</div>
<footer>{data['footer']}</footer>"""
    return page("About · Dormant coins", "", "About", data["chip"], body)


def output_page(address, rows, as_of, chip, footer):
    """The page of one address, which holds one output or two."""
    sections = []
    for r in sorted(rows, key=lambda r: r["vout"]):
        made = (f'<dt>Made</dt><dd>in block {r["created_height"]:,} on {moment(r["created_time"])}, as output {r["vout"]} of '
                f'<a href="{EXPLORER}{r["txid"]}">{r["txid"]}</a>{" — a mining reward" if r["coinbase"] else ""}</dd>')
        if r["status"] == "spent":
            badge = '<span class="status spent">spent</span>'
            how = {"event": "proved by this site's own code against the block headers",
                   "header": "as the indexers tell it; the block's time is its header's",
                   "scan": "as the indexers tell it; a full node had seen the block"}.get(r["time_from"], "as the indexers tell it")
            spent = (f'<dt>First spent</dt><dd>in block {r["spend_height"]:,} on {moment(r["spend_time"])} by '
                     f'<a href="{EXPLORER}{r["spend_txid"]}">{r["spend_txid"]}</a>, after {years_between(r["created_time"], r["spend_time"]):.1f} years '
                     f'— {how}</dd>')
        elif r["status"] == "unspent":
            badge = '<span class="status never">never spent</span>'
            spent = (f'<dt>First spent</dt><dd>never: {years_between(r["created_time"], as_of):.1f} years old on {day(as_of)}. '
                     'That is the indexers\' word — without a full node there is no proof of it — and it is watched for a change.</dd>')
        elif r["status"] == "mempool":
            badge = '<span class="status mempool">in the mempool</span>'
            spent = (f'<dt>First spent</dt><dd>not yet in a block: a spend by <a href="{EXPLORER}{r["spend_txid"]}">{r["spend_txid"]}</a> '
                     'is in the mempool. It may be mined, replaced or drop out.</dd>')
        else:
            badge = '<span class="status flagged">flagged</span>'
            spent = (f'<dt>First spent</dt><dd>unsettled: {html.escape(r.get("note") or "the servers disagree, or what they say does not hold")}. '
                     'Nothing is published as settled for this output until they agree.</dd>')
        sections.append(f'<section class="output"><div class="line"><b>{r["value"] / 1e8:,.2f} BTC</b>{badge}</div><dl>{made}{spent}</dl></section>')
    body = (f'<p class="crumb"><a href="../index.html">Spends</a> › <a href="../outputs.html">Outputs</a></p>'
            f'<h1><span class="mono">{address}</span></h1>' + "".join(sections)
            + '<p class="note">Transactions open on mempool.space. Block times are their headers\' own, in UTC.</p>'
            f'<footer>{footer}</footer>')
    return page(f"{address} · Dormant coins", "../", "Outputs", chip, body)
