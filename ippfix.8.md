# ippfix(8) - IPP proxy that repairs print jobs for printers with a limited font cache

1.0, August 2026

<a name="synopsis"></a>

# Synopsis

```
ippfix [-a|--advertise ADDRESS] [--advertise-hostname NAME] [--also-advertise ADDRESS] [--alert-mail ADDRESS] [--alert-max-attachment MB] [--no-page-counter] [--no-snmp-relay] [--snmp-allow CIDR] [--alert-max-per-hour N] [--alert-timeout SEC] [--archive DIR] [--archive-max N] [--archive-max-bytes MB] [--cert FILE] [--converter PATH] [--key FILE] [--list [URL]] [--max-connections N] [--idle-timeout SECONDS] [--require-tls] [--convert-threshold N] [--max-pdf-bytes MB] [--all-formats] [--fail-closed] [--no-ipv6] [--no-advertise] [--no-convert] [-p|--port PORT] [--timeout SECONDS] [-v|--verbose] [NAME=]URI...
```

<a name="description"></a>

# Description

**ippfix**
accepts print jobs over IPP, rewrites each PDF so that it contains no embedded
font programs, and forwards it to a real printer. Everything else is relayed
untouched.

It exists because HP LaserJet Pro printers run a combined PostScript/PDF
interpreter with a fixed per-page budget for embedded fonts and the glyphs
drawn from them. Exceeding that budget aborts the interpreter: the printer
warms up, reports the job `completed`, and marks nothing. Sometimes the first
few pages emerge and the job then stops. No error reaches the client and none
is shown on the panel. Where the device records it at all, its event log
reports an assertion failure in `fontcache.c`.

The budget covers both the glyphs drawn and the embedded font programs they
come from, and the two trade against each other, but no rule relating the two
has survived testing. What is established is that the font's hinting is
causally involved — the same 900-glyph page fails with a hinted font and prints
with the hinting bytecode removed — and that it is a property of the font
rather than of the application, which is why printing web pages has been more
reliable than printing PDFs. Four cost models were fitted to measured outcomes
and every one was falsified; see [Calibration](#calibration) below.

The defect appears in firmware builds years apart and is unlikely to be fixed.
Client-side changes affect how often it is reached: Chrome 130 through 144
embedded a separate font program for every *strike* of a typeface, including
one per text colour, which multiplied the cost of an ordinary page. Chrome 145
removed the colour component and normalises text size out of the key, so
current versions embed far fewer font programs than that era did.

**ippfix**
converts glyphs to filled paths using Ghostscript's `-dNoOutputFonts` option.
No font program reaches the printer, which makes the failure structurally
impossible rather than merely less likely. Text remains vector, so the
printer's own rasteriser still renders it at full device precision and its edge
enhancement still applies. Rasterising the page instead would commit its
geometry to the device grid before the printer saw it, forfeit the printer's
halftoning, and inflate a small job into tens of megabytes.

This addresses one fault. Two others have been reproduced on the same device
and are not fixed here: a page of vector colour glyphs is rejected with
`document-format-error`, and a soft mask whose `/BC` backdrop array does not
match the component count of its group's colour space is accepted, reported
complete, and marked nowhere. Both are properties of the document that
conversion preserves faithfully. The distributed `DIAGNOSING.md` records how to
tell them apart.

<a name="arguments"></a>

# Arguments

* `[NAME=]URI`:
  A printer to proxy, given as an `ipp://` or `ipps://` URI. The optional *NAME*
  becomes the queue name, published at `/ipp/NAME`. Without one, the queue is
  named `print`. May be repeated to serve several printers from one daemon.

<a name="options"></a>

# Printer options

Settings that belong to one printer travel as a query string on that printer's
URI, because that is the only place a per-device setting can go without
inventing a way to name the device it applies to:

```
ippfix 'Front Desk=ipp://192.0.2.10/ipp/print?page-counter=off'
```

* `page-counter=on|off`: cross-check this printer against its SNMP page
  counter. Default on.
* `community=NAME`: SNMP community for this printer. Default `public`.
* `snmp-relay=on|off|ADDRESS`: whether the relay speaks for this printer, and
  on which listener. Unset means "if it is the only one".

  With several printers a wildcard listener is not answered at all, and the
  journal says why: SNMP carries nothing that names a printer, so answering
  would mean picking one. Either mark exactly one printer `on`, or give the
  host an address per printer, run a socket unit bound to each
  (`ListenDatagram=198.51.100.11:161`), and name that address here. Listeners
  are matched to printers by the address they bound, not by what the units are
  called.

* `supply-levels=clamped|raw`: whether to correct a printer that reports a
  supply level it would itself call empty while warning only that toner is low.
  Default `clamped`.

  Some firmware reports a cartridge below its own `marker-low-levels` mark --
  which is the printer calling that cartridge empty -- while in the same
  message warning merely of low toner, staying idle and accepting jobs. A
  client that reads the reason keeps printing; a client that believes the
  number decides the cartridge is empty and refuses to submit anything at all.
  The same printer then works from one operating system and returns "printer
  error" on another, with no job ever reaching this proxy.

  Where the printer contradicts itself like that, the level is reported at the
  printer's own low mark instead: the client still sees a low supply and still
  sees the warning, and the figure it sees is still the printer's own. Supplies
  the printer does not contradict itself about are untouched, and as soon as it
  reports a supply as genuinely empty its real levels are passed through. Use
  `raw` to see the printer's numbers exactly as it sends them.

* `page-geometry=repair|detect|raw`: what to do about a page whose sender
  placed it off the sheet. Default `raw`, which does not look: the document is
  relayed without being parsed, so a proxy that has not been asked for this
  carries none of its cost and none of its risk. `detect` looks, logs and
  reports, and changes nothing. `repair` acts.

  A print path that imports a page and then fits it to the paper makes two
  placement decisions, and can end up applying both. The page then declares one
  size while its content was arranged for another: the printer believes the
  declaration, and a band down one edge is never printed. Seen from `pdftopdf`,
  which wraps an imported page in a form XObject whose `/BBox` is one of the
  source page's boxes and whose `/Matrix` translates by that box's negated
  corner, and then prepends a fit-to-printable-area transform without resetting
  either.

  Nothing here keys on a producer name; a job carrying this fault names in
  `/Producer` whichever program produced the input, not the one that placed the
  page. What is recognised is arithmetic. A page whose whole content is one form
  drawn once, whose `/Matrix` undoes its own `/BBox`, and whose content opens
  with a clip and a uniform scale, is a page somebody re-placed. It is repaired
  only if pushing the `/BBox` through that scale lands it on that clip -- which
  is the mistake stated as an equation -- and only if the sheet that clip was
  placed on can be recognised, and the page says it is a different size. Every
  page must qualify or none is touched.

  Two placements are recognised. A scale chosen to make the page fit centres
  what it produced, so doubling either margin gives the sheet: both dimensions,
  from the file alone. A scale the sender chose is set into the top left
  instead, flush to the left edge with its top at the top of the sheet, which
  fixes the height and nothing else -- so the width is taken from the sizes the
  printer publishes in `media-supported`, and only where the height picks out
  exactly one of them. Against a list of every paper in the world a page 792pt
  tall could be Letter standing up or Ledger lying down; against one printer's
  own list it is Letter.

  The repair is an append: the document that arrived is still present, byte for
  byte, inside the one that is sent. Before sending, the region of the page that
  reaches paper is computed both ways and the job goes unrepaired unless the new
  one contains the old and is larger. Whether repaired or not, a page of this
  shape is logged and, with `--alert-mail`, reported -- including the near
  misses, because a shape nobody has seen yet is the thing worth having a copy
  of.

  The fault this repairs is fixed upstream as of Chromium M153, and the filter
  that read the stale box was replaced independently in libcupsfilters 2.2.0. A
  client carrying neither leaves nothing to find: the wrapper's `/Matrix`
  becomes the identity and none of this matches, whatever the option says. It
  is off by default because a correction nobody needs should cost nothing, not
  because it expires -- the shape it recognises is an interoperation hazard
  between a stage that fits and a stage that wraps, and those two stages are
  not unique to one client.

An unrecognised option is an error rather than something ignored.

# Options

* `-a`, `--advertise` *ADDRESS*:
  Address that clients should use to reach this server. Autodetected by default,
  which is wrong on hosts with several addresses.

* `--advertise-hostname` *NAME*:
  Host name to publish in the DNS-SD SRV record. Clients build the URI they
  remember out of this name, so it is used every time they print, not only
  while they are discovering the printer.

  The default is this system's `.local` name. An SRV target is a domain name,
  and the client is expected to resolve it: names under `.local` go to
  multicast DNS and everything else to the unicast resolver. An address
  literal is neither, so asking a resolver for `192.0.2.10.` returns nothing.

  Until 1.1.0 the default was the `--advertise` address itself, on the
  argument that a literal needs no resolution and so cannot fail on a VPN, a
  routed subnet, or a wireless network with client isolation. That worked only
  because the address record travels as an additional in the same packet as
  the SRV record, so clients cache it under the literal and match it back by
  comparison. Nothing obliges them to, and it matters more now that macOS
  takes the driverless path, where the SRV target is resolved and the queue
  built from it. The durability the old default reached for is unaffected:
  every URI this proxy hands out is still built from `--advertise`, so the
  address, not this name, is what a client is told to print to.

  If clients print from off the LAN, publish a name they can resolve from both
  sides -- `--advertise-hostname ippfix.example.com`, with an `A` record in
  whatever DNS the VPN hands out. `printer-uri-supported` names the
  `--advertise` address, but a client that adds the queue from discovery never
  asks for it: it builds the URI from the SRV target and the `rp` key, and
  keeps that. A `.local` name is resolved by multicast DNS, which does not
  cross a VPN or a routed subnet, so a queue added that way stops working when
  the client leaves the network. A unicast name satisfies both.

  Give a name to publish that instead -- including an address literal, for
  anyone who wants the old behaviour back. `auto` still means this system's
  `.local` name. An IPv6 literal is a poor choice: clients paste the name
  straight into `ipp://HOST:PORT/...`, where a bare IPv6 address needs square
  brackets they do not add. AAAA records are published either way; this
  setting only decides which name clients are handed.

* `--also-advertise` *ADDRESS*:
  Additional address to publish in the DNS-SD records; may be repeated. By
  default the stable, globally scoped IPv6 addresses of the same interface as
  `--advertise` are published alongside it, so dual-stack clients are offered
  IPv6 without extra configuration.

  Only that interface's addresses are used. On a multi-homed host, publishing
  every address the machine happens to have invites clients to try one they
  cannot route to, which appears as a long stall rather than a clear failure.
  Privacy, deprecated and tentative addresses are excluded because they rotate
  or are not valid for new connections, and link-local addresses are excluded
  because they need a scope identifier a DNS-SD record cannot carry.

* `--no-ipv6`:
  Publish only the IPv4 address, for networks where IPv6 exists but is not
  routable.

  Also worth reaching for when an Android 13 or older client sees the queue
  intermittently. Android's built-in print service discards any discovered
  printer that does not resolve to an IPv4 address --
  `MdnsDiscovery.toNetworkPrinter()` in `com.android.bips` checks
  `instanceof Inet4Address` -- and the legacy resolver on those releases took
  whichever family answered first, so a queue published with both A and AAAA
  records could be discovered or discarded at random, which looks like a
  printer that is known but offline. Android 14 and later order IPv4 ahead of
  IPv6 when resolving a service, so a dual-stack queue is no longer at risk and
  this option buys nothing for them.

* `--alert-mail` *ADDRESS*:
  Send mail to *ADDRESS* when a job does not print. Off unless set.

  The failures this proxy exists for are silent: the printer accepts the job,
  reports it completed, and marks nothing, so every layer above it repeats that
  success and nobody finds out. When this is set, each print job is followed to
  its terminal state and judged on what the printer says it marked rather than
  on whether the request succeeded. IPP reports this itself — a job that
  completes having marked nothing gives `job-impressions-completed` of zero —
  so no other protocol is needed.

  The report names the queue, the job, what conversion did, the sequence of
  states the printer went through, and the document's structure: producer,
  embedded font programs, shading and pattern types, transparency groups, soft
  masks and a digest. It contains no text and no images from the document; the
  aim is to make a fault reproducible, not to copy what somebody printed.

  This is off by default because a printer that does not report impressions
  honestly would report every job as lost. Delivery uses `/usr/sbin/sendmail`,
  so a local mail transport agent is required; if it is missing or refuses, the
  report is written to the log instead of being lost. Following a job happens
  after the client has been answered, so it never delays one.

* `--alert-max-attachment` *MB*:
  Attach at most *MB* megabytes of documents to a report, default 8.

  A report carries the two documents that matter, and they are not the same
  one: the job as the client sent it, which requires `--archive`, and the job
  as this proxy handed it to the printer. A fault that survives conversion is a
  different bug from one conversion introduced, and only having both tells them
  apart. Attachments are sent as they are so they can be fed straight to the
  tools this page names; a document that would not otherwise fit is compressed,
  and one that still does not fit is named but not attached. `0` attaches
  nothing, which leaves the report itself -- states, timings and structure --
  intact.

  Note what this means: a report can carry a document somebody printed. That is
  the point of it, but it is also mail. Send it somewhere that reflects how
  sensitive the printing is.

* `--alert-max-per-hour` *N*:
  Send at most *N* alerts an hour, default 6. Suppressed ones are logged, and
  the count is carried into the next message, so a flood is reported as a flood
  instead of becoming one.

* `--alert-timeout` *SEC*:
  Give up following a job after *SEC* seconds, default 600. A job still
  unfinished then is reported as such.

* `--no-page-counter`:
  Do not read the printer's page counter over SNMP when judging a job.

  `job-impressions-completed` comes from the same firmware that has just
  reported success for a job it did not print. The RFC 3805 page counter
  (`prtMarkerLifeCount`) comes from the marking engine. When the two disagree,
  the page counter is the one to believe, and a job the printer claims to have
  printed while its own counter did not move is a failure nothing else here
  would have noticed.

  It is used by default and checked before it is believed: the printer is asked
  what its counter counts (`prtMarkerCounterUnit`), and anything but
  impressions or sheets switches the signal off. After that it is judged on
  behaviour — backwards twice, an implausible jump during one job, silence, or
  three failures to move for a job reporting impressions — and switched off
  with an error saying so, including that earlier reports relying on it were
  probably wrong. It never raises an alert of its own until it has been seen to
  move for a job that did print.

  A forward jump is deliberately *not* treated as suspicion. This proxy is not
  the only way to reach a printer, and copies, received faxes and internal
  pages all advance the counter; only a jump too large to be paper counts, and
  then as evidence about the OID rather than about the job.

* `--no-snmp-relay`:
  Do not answer SNMP on the printer's behalf. The relay serves `GET` and
  `GETNEXT` inside the system group, the host-resources device and printer
  tables, and the Printer MIB. It refuses `GETBULK` (max-repetitions is what
  turns a small request into a large reply), `SET` (the Printer MIB has
  writable objects including a reset), SNMPv3, and anything outside those
  subtrees. A `GETNEXT` that walks off the end of a subtree is not answered.
  Rate limited per source and overall; over the limit nothing is sent, because
  answering is the amplification.

  Its socket ships disabled. Enabling it the first time needs this order,
  because a socket unit cannot hand its descriptor to a service that is already
  running:

  ```
  systemctl enable ippfix-snmp.socket
  systemctl stop ippfix
  systemctl start ippfix-snmp.socket
  systemctl start ippfix
  ```

  The relay speaks for one printer; with several, mark one `?snmp-relay=on`.

* `--snmp-allow` *CIDR*:
  Answer SNMP only from this network; repeatable. Default is any source,
  subject to the rate limit.

* `--archive` *DIR*:
  Diagnostic only. Keep a copy of every job exactly as it arrived, before
  conversion, together with a short text file recording the queue, job name,
  document format and what conversion did.

  This writes the documents users print to disk. It is off by default. The
  directory is created mode 0700 and the files 0600, owned by the service
  account, but anyone who can read them can read everything printed while it
  was enabled. It exists because the failure this proxy works around is silent
  and depends on document content, so without the document that provoked it
  there is almost nothing to go on. Enable it while chasing a specific problem,
  and turn it off again afterwards.

* `--archive-max` *N*:
  Keep at most *N* archived jobs, deleting the oldest first. Default 100. Keeps
  the directory a size somebody can read; what keeps it safe is
  `--archive-max-age` and `--archive-max-bytes`.

* `--archive-max-age` *DAYS*:
  Discard an archived job once it is this old. Default 30. 0 disables it.

  The bound to lean on. What makes an archive of other people's documents safe
  is that it empties itself whether or not anybody remembers it -- a copy
  should stop existing because time passed, not because enough other people
  printed to push it out. It is the only one of the three that holds while
  nothing is happening, and a month is long enough to look into something that
  surfaces weeks later. Applied at startup and hourly thereafter, as well as
  whenever a job is archived.

* `--cert` *FILE*:
  TLS certificate. Default `/etc/ippfix/ippfix.crt`.

* `--converter` *PATH*:
  Helper that rewrites a PDF read on standard input and writes the result to
  standard output. Defaults to `defont` alongside the program, so it is correct
  whichever way this was installed.

* `--key` *FILE*:
  TLS private key. Default `/etc/ippfix/ippfix.key`.

* `--list` [*URL*]:
  Print the queues a running instance serves, then stop. Intended for
  configuring clients by address rather than by discovery: mDNS is not available
  everywhere, and some sites prefer printers pinned by address so that discovery
  cannot silently point users somewhere else. Defaults to the instance on this
  host. The same listing is served as JSON at `/queues.json` and as a table at
  the daemon's HTTP root.

* `--max-connections` *N*:
  Refuse connections beyond *N* concurrent ones. Default 64. Without a bound,
  connections that open and then say nothing accumulate until the service hits
  its task limit, after which it can accept nothing further until restarted.

* `--idle-timeout` *SECONDS*:
  Drop a connection that stops speaking for this long. Default 30. Applies to
  every stage of a request, so a client cannot hold a thread by sending a
  partial header and waiting.

* `--require-tls`:
  Refuse plaintext IPP and accept only implicit TLS. Off by default, because
  clients that discover a printer over DNS-SD commonly choose plaintext and
  would otherwise simply fail to print.

* `--convert-threshold` *N*:
  Leave a job untouched when its estimated font cost is at or below *N*.
  Default 0, which converts every PDF: the test is skipped entirely rather than
  compared against zero.

  Outlining is not free — it replaces every drawn glyph with an inline path,
  which costs about a third of a second and roughly doubles the size of a real
  job — so skipping it for documents that certainly do not need it would be
  worth having. The obstacle is that no estimate has been shown to predict the
  printer's behaviour; see [Calibration](#calibration) below. Set this only if
  you have measured your own workload, and treat it as an optimisation rather
  than as a safety margin. A file whose cost cannot be determined is always
  converted, never assumed cheap.

* `--max-pdf-bytes` *MB*:
  Have the converter rasterise an outlined PDF larger than this rather than send
  it. Default 0, meaning do not pre-empt: send it and let the printer answer for
  itself.

  The proxy used to decide from the printer's own `pdf-k-octets-supported`,
  which turned out to be a number the device does not enforce — an M283fdw
  declares 76.8 MB and printed 92.5 MB. Deciding from it meant rasterising
  documents the printer would have taken whole.

  What a printer refuses is now discovered by offering it the document. A job
  refused for a reason about the *document* is converted again as raster and
  sent once more; a refusal means no job was created, which is what makes that
  safe. A dropped answer is never resent — the printer may be holding what it
  just read.


* `--all-formats`:
  Offer clients every document format the printer supports, including
  PostScript.

  PostScript is withheld by default. It is interpreted by exactly the task that
  fails on these devices, and it cannot be converted the way PDF is: handing
  PostScript to Ghostscript means running its PostScript interpreter, which this
  program is careful never to do. Offering it would advertise a repaired queue
  that silently is not one. PCL and PCL-XL are offered either way — they are a
  separate interpreter on the device, and are relayed unchanged.

* `--fail-closed`:
  Reject a PDF that cannot be converted, instead of forwarding it unchanged. By
  default a conversion failure relays the original, on the grounds that a job
  which might not print beats one that prints wrongly. That is the safe choice
  for printing and the unsafe one for the guarantee this proxy exists to give,
  because whoever sends the document also decides whether conversion fails.
  This option inverts that trade.

* `--archive-max-bytes` *MB*:
  Total size cap for the archive, in megabytes. Default 512. The backstop, for
  when something has gone wrong that neither age nor count describes -- a burst
  of very large jobs, a clock that jumped. A count alone is not a bound when
  the documents are chosen by whoever is printing.

Each queue is also published under the DNS-SD subtype
`_universal._sub._ipp._tcp` (and `_universal._sub._ipps._tcp`), a single extra
pointer record whose target is the queue itself. macOS reads it, together with
the `URF` key in the TXT record, to decide that a queue can be printed to
without a driver; without it the queue is given a generic driver that does not
know the device has colour or duplex, and that the user cannot override. It
needs no configuration. Should a future release of the `zeroconf` package stop
building that record as this depends on, the fact is logged and the queues are
published without it rather than not at all.

Each queue may also carry `?page-forms=`*unwrap*|*keep*. A page whose entire
content is one invocation of a form XObject used exactly once is, by default,
drawn directly instead: the same operators in the same order, against the same
resources, with the wrapper removed. Some printers render such a page correctly
for a third of a sheet and then corrupt the rest while reporting success. Set
`keep` to leave the document alone.

Each queue may also carry `?raster=`*auto*|*only*. The default, *auto*, offers
the printer an outlined PDF and falls back to raster only if the printer
refuses it. *only* rasterises every job up front, so the printer's PDF
interpreter never runs -- for a device whose interpreter has proved unreliable
enough that not exercising it is worth the transfer size, which runs about four
times that of outlined output. The raster is contone at the device's own
resolution, so the printer still performs its own halftoning and edge
processing; only geometry precision is given up.

A raster stream carries no media name, so the printer infers the sheet from the
pixel dimensions. Landscape pages are turned upright before rasterising,
because every sheet this device lists is portrait and a landscape page matches
none of them; raster formats express landscape by turning the image rather than
the sheet. Pages are then fitted to the sheet the job asked for, or to the one
the printer says is loaded -- a raster the printer accepts but that does not
match the loaded paper prints at 1:1 and silently loses whatever runs past the
bottom. Fitting never crops: a page already the right size comes out at 1:1.

The sheet that is loaded is preferred to the one the job asked for, and the
job's media is corrected to match: honouring a request for paper the printer
has not got produces a prompt, and answering it loses the bottom of every page.
Load other paper and tell the printer, and that becomes what jobs are fitted to.


* `--no-advertise`:
  Do not publish the queues over DNS-SD. Useful when discovery is handled
  elsewhere. This also suppresses the AirPrint subtype described below.

* `--no-raster-retry`:
  Do not send a document again as raster when the printer takes the job,
  reports it accepted, and then discards it for a format it cannot read.

  That is a different failure from a refusal at submission time, where the
  printer answers an error, no job exists, and the retry happens inside the
  client's own request. Here the printer answers success, the client is told
  its job is on its way, and only afterwards does the job reach `job-state 8`
  with `document-format-error` -- having marked nothing. Nobody downstream
  finds out, and the page never arrives.

  So the document is converted again and sent as raster, quietly. Whoever
  printed it is not asked anything, because there is nothing they could do; the
  page either arrives or it does not, and a raster of it is a page. This is
  what RFC 8011 and the IPP maintainers recommend for the case.

  It never reprints a page that already came out. Faults of this kind are often
  per page: a printer can render fourteen pages, meet something it cannot read
  on the fifteenth and abandon the job with fourteen sheets already in the
  tray. Before sending anything the proxy establishes that nothing was marked
  -- the printer's own impression count must be zero, and where the page
  counter tied to the marking engine can be read at both ends of the job, it
  must not have moved. If either says otherwise the document is left alone and,
  with `--alert-mail`, reported as part printed.

* `--no-convert`:
  Relay jobs untouched. Intended for comparison against a converting instance,
  to confirm that conversion is what makes the difference.

* `-p`, `--port` *PORT*:
  Port to listen on. Default 631. Under the supplied units systemd binds that
  port and passes the descriptor, so no capability is needed; started by hand it
  requires `CAP_NET_BIND_SERVICE` or an adjusted
  `net.ipv4.ip_unprivileged_port_start`.

* `--timeout` *SECONDS*:
  Time allowed for each conversion and each request to the printer. Default 300.

* `-v`, `--verbose`:
  Log protocol detail.

<a name="conversion"></a>

# Conversion

A job passes through up to three stages, stopping at the first that suffices.

* **Relayed untouched**:
  The document is not a PDF, conversion failed, the converted form still
  contained a font program, or the conversion lost a whole class of drawing
  construct and was therefore discarded. A non-zero `--convert-threshold` also
  lands a cheap job here, but that is off by default.

* **Text outlined**:
  Glyphs become filled paths, so no font program reaches the printer. Text stays
  vector, so the printer's own rasteriser still renders it at full device
  precision.

* **Rasterised**:
  Only when the outlined form would exceed what the printer will accept as a
  PDF. These devices advertise `pdf-k-octets-supported` of 0-75000, and
  outlining inlines an outline at every glyph occurrence, so a long document can
  pass that. The page is then sent as 600 dpi contone URF. Fidelity is lower,
  because the geometry is committed to the device grid before the printer sees
  it, but the printer still applies its own halftoning and edge enhancement, and
  the job prints rather than being rejected. The job's document format is
  updated to match.

Which raster format, colour space, resolution and PDF size limit apply is read
from the printer's own attributes and travels with each document, because the
converter has no network and cannot ask. The environment variables
`MAX_PDF_BYTES` (default: no limit, so a document is never rasterised on size
alone), `RASTER_DPI` (600) and `RASTER_COLORSPACE`
(19 for sRGB; 18 for 8-bit grey, which halves the size and avoids
composite-black fringing on text) supply the defaults used when `defont` is run
by hand, without that header.

The raster tier is chosen from the printer's own answer, not from a size guessed
in advance. A job the printer **refuses** for a reason about the document is
converted again as raster and sent once more — safe only because a refusal means
no job was created. A job the printer **accepts and does not print** is a
different matter entirely: it is reported, by the page-counter cross-check, and
never retried. Nothing can react to a failure that reports success, because
there is nothing to react to.

<a name="calibration"></a>

# Calibration

**By default every PDF is converted, because predicting which ones need it did
not work.** Four models were fitted to measured outcomes and each was
falsified: the glyph count a font declares — a font declaring 65535 glyphs
while drawing 27 printed perfectly — the glyphs a page draws — 1264 printed
where 700 failed — the size of the embedded font program, and the outline
complexity of the glyphs actually used, where 519 glyphs in 47 kB failed and
519 glyphs in 50 kB printed. Whatever the firmware counts is not visible in the
document.

Converting unconditionally costs roughly a third of a second and about double
the file size on a real job, which is a better trade than a prediction that has
been wrong repeatedly. A cost estimate is still computed and written to the log
for diagnosis.

`--convert-threshold` can skip conversion for jobs scoring at or below a given
value, for a site that has measured its own workload and wants the
optimisation. It is off by default and nothing depends on the estimate being
accurate.

To investigate a printer directly, note that a job which exceeds its limit
marks no paper, so only the passing probes cost anything. The device's own page
counter is the reliable signal, because an affected printer reports the job
completed either way. The Printer MIB (RFC 3805) exposes it on any network
printer:

```
snmpget -v2c -c public PRINTER 1.3.6.1.2.1.43.10.2.1.4.1.1
```

<a name="behaviour"></a>

# Behaviour

Both plaintext IPP and implicit TLS are accepted on the same port, and both IPv4
and IPv6 are served.

Printer attributes are mirrored from the real device on every request. Only
identity and URIs are rewritten — the queue name, its UUID, the URIs clients
should use, and the locations of the printer's icons and localised strings,
which are re-served by this daemon because clients may have no route to the
printer's own web server. Capabilities and status pass through unchanged, so
duplex, trays, media, colour modes and live supply and error state are always
correct without configuration.

Documents that are not PDF are relayed untouched, as are PDFs whose conversion
fails or leaves any font program behind. A job that might not print is
preferable to one that prints something wrong.

Jobs are forwarded one at a time, because affected printers report
`multiple-document-jobs-supported` as false and mishandle a second job arriving
mid-transfer.

<a name="files"></a>

# Files

Two layouts are supported. The packages install under `/usr/lib/ippfix`, with
the command line in a conffile; `install.sh` installs under
`/usr/local/lib/ippfix` instead, with the command line in the unit.

* `/etc/ippfix/ippfix.conf`:
  Packaged installations only. Read by the unit as an environment file;
  `IPPFIX_ARGS` holds the whole command line. The units are conditional on this
  file existing, so nothing runs and no port is taken until it does. An example
  is installed as `/usr/share/doc/ippfix/ippfix.conf.example`.

* `/etc/systemd/system/ippfix.service`:
  `install.sh` installations only: the service unit, symlinked from the
  installation directory. Edit `ExecStart` to configure the printers.

* `/usr/lib/ippfix/defont`:
  PDF conversion helper, run as its own confined service. May be run by hand for diagnosis; `defont --selfcheck` reports whether the
installed Ghostscript preserves function-based shadings. See `DIAGNOSING.md`.

* `/etc/ippfix/ippfix.crt`, `/etc/ippfix/ippfix.key`:
  Self-signed TLS credentials, generated on first start if absent.

* `/var/lib/ippfix/archive`:
  Default location for `--archive`. Aged out after seven days by a `tmpfiles.d`
  rule.

* `/usr/share/ippfix/scripts/`:
  Diagnostic tools, packaged installations only: `probe-printer.py`,
  `make-reproducer.py`, `make-html-reproducer.py`, `check-softmask.py` and
  `fidelity-check.py`.

<a name="examples"></a>

# Examples

Serve one printer:

```
ippfix ipp://printer.example/ipp/print
```

Serve two, under explicit names:

```
ippfix upstairs=ipp://printer1.example/ipp/print \
       downstairs=ipp://printer2.example/ipp/print
```

Run a second, non-converting instance for comparison:

```
ippfix --port 6310 --no-advertise --no-convert \
       ipp://printer.example/ipp/print
```

<a name="diagnostics"></a>

# Diagnostics

Each job is logged with its queue, operation, and the result of conversion:

```
upstairs   Print-Job   HTTP 200  [outlined 393836 -> 76789 bytes in 0.2s (font cost 465)]
```

`relayed` indicates the job was passed through unchanged, with the reason in
brackets. The font cost is recorded for diagnosis; nothing is decided by it
unless `--convert-threshold` is set.

Because an affected printer reports success whether or not it printed, the
reliable check is the device's own total impression count, which does not
advance for a job that died. `--alert-mail` performs that check on every job by
following it to its terminal state. To do it by hand, read the RFC 3805 counter
over SNMP before and after; on HP devices that counter and the interpreter's
assertion log are also readable over HTTP from
`/DevMgmt/ProductUsageDyn.xml` and `/DevMgmt/ProductLogsDyn.xml`, which are
vendor paths this program neither uses nor depends on.

<a name="notes"></a>

# Notes

If clients can also reach the printers directly, they will see both those and
the proxy queues, and users will choose arbitrarily between them. Suppress the
printers' own `_ipp`, `_ipps` and `_pdl-datastream` advertisements, but leave
`_uscan` and `_uscans` alone or scanning will stop working.

Only one mDNS responder may hold UDP port 5353. With `systemd-resolved`
present, set `MulticastDNS=no` in `/etc/systemd/resolved.conf` and restart it,
or run with `--no-advertise`.

<a name="see-also"></a>

# See Also

gs(1), cups(1), snmpget(1), systemd.service(5)

The distributed documentation: `README.md` for what the fault looks like and
how to install, `DEPLOYMENT.md` for making clients use the proxy,
`DIAGNOSING.md` for the three known firmware faults and how to reproduce them,
`INTERNALS.md` for the code, and `OPEN-QUESTIONS.md` for what is unsolved.
Packaged installations keep these in `/usr/share/doc/ippfix/`.

<a name="license"></a>

# License

MIT.
