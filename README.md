# ippfix

An IPP print proxy for HP LaserJet Pro printers that accept a job, report it
finished, and print nothing.

Jobs arrive over IPP, every PDF has its text converted to vector outlines so
that no font program reaches the printer, and the job is forwarded on.
Everything else — the printer's capabilities, its live status, its job
handling, its scanner — is relayed untouched.

## Is this your problem?

The symptom is a job that disappears without an error anywhere:

- The printer accepts the job and runs its warm-up cycle.
- IPP reports `job-state = completed`, so the client's queue shows success.
- No sheet is marked. Sometimes the first few pages emerge and the job stops.
- Nothing appears on the front panel, and nothing appears in the client's log.

It is much more often met when printing an existing PDF than when printing a
web page, because a browser renders pages in the system's own fonts while a PDF
carries whatever font its author embedded.

**Do not judge this by what the print system tells you.** Every layer above the
printer repeats the printer's own claim of success. The only honest signal is
the device's page counter, which does not move for a job that died. Two scripts
in this repository do the check for you — one builds a document that provokes
the fault, the other sends it and reads the counter over SNMP before and after:

```sh
python3 scripts/make-reproducer.py repro.pdf /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf 900
python3 scripts/probe-printer.py ipp://192.0.2.10/ipp/print repro.pdf
```

A verdict of `SILENT-NO-OUTPUT` means the printer is affected. Testing costs
nothing on an affected printer, because the job that provokes the fault marks
no paper; only a printer that is *not* affected spends a sheet.

## What it fixes, and what it does not

Three separate firmware faults have been reproduced on one printer. This proxy
addresses one of them.

| | how it fails | fixed here |
|---|---|---|
| **1. Font cache** | job accepted, reported complete, nothing marked | **yes** — no font program reaches the printer |
| **2. Vector colour fonts** | job rejected with `document-format-error` | no |
| **3. Malformed soft mask** | job accepted, reported complete, nothing marked | no |

Fault 1 is prevented rather than detected: outlining removes the font programs,
so the condition cannot arise. Faults 2 and 3 are properties of the document
that conversion faithfully preserves. If your jobs vanish for one of those
reasons, this proxy will not help, and
[DIAGNOSING.md](DIAGNOSING.md) explains how to tell which one you have.

## How it works

Every PDF is run through Ghostscript's `-dNoOutputFonts`, which converts each
glyph to a filled path. Text stays **vector**, so the printer's own rasteriser
still renders it at full device precision and its edge enhancement still
applies. That is the difference from printing "as an image", which commits the
geometry to the device grid before the printer sees it.

Every PDF is converted. There is no threshold by default and no attempt to
guess which documents need it: four cost models were fitted to measured
outcomes and every one was falsified, so predicting the printer's limit from
the file was abandoned. Converting unconditionally costs about a third of a
second per job. (`--convert-threshold` exists for a site that has measured its
own workload, and is off unless set.)

The result is used unless it would be worse than the original. If the
conversion comes back empty, still carrying font programs, or missing a class
of drawing the input had, the original is forwarded instead and the reason is
logged — a job that might not print beats one that prints something wrong.

**Two things this costs.** Outlining inlines a path at every glyph
*occurrence*, so size follows how much text there is. A page drawing a few
hundred glyphs from a large embedded font gets *smaller* (the reproducer here
goes 394 KB → 192 KB, because the font program outweighs the outlines drawn
from it), but dense body copy runs about 650 KB of outlined PDF per page.

Printers declare a maximum PDF size, and **the proxy does not act on it.** The
printer this was built for declares 76.8 MB and was measured printing a 92.5 MB
document without complaint; deciding from the declared figure meant rasterising
documents it would have taken whole. So the outlined PDF is sent, and if the
printer refuses it *for a reason about the document*, it is converted again as
raster and sent once more. The journal says so whenever that happens.

That retry is safe only because a returned refusal means no job was created. A
dropped or lost answer is the opposite case — the printer may be holding what it
just read — and is never resent, because doing so prints the job twice.

That is a smaller loss than it sounds, and it is **not** what ChromeOS does when
you tick "print as image". Rasterising here means 600 dpi contone at the
device's own resolution: the printer's raster interface is 8 bits per channel
with no 1-bit mode at all, so the printer still runs its own halftoning and edge
processing on what it receives. The blur you may have seen from "print as image"
comes from Chrome encoding the page as JPEG at a hardcoded quality of 40, not
from rasterising as such.

When a job does come back as raster, the proxy tells the converter which side of
the paper the client asked for. On this printer the raster stream's own duplex
field **overrides** the IPP attribute — measured on paper: two-sided requested,
accepted with nothing reported unsupported, two simplex sheets produced. A
raster job that does not carry the right field silently prints one-sided while
every layer reports success.

Which side the client asked for is often stated on a request that carries no
document at all: a Create-Job names it, and the Send-Document with the pages in
it repeats nothing. ChromeOS prints that way, so the proxy keeps that one
attribute from the first request until the second arrives. It is the only thing
about a job it remembers, and it is remembered rather than guessed: a job that
named no side still has none put on its behalf.

What is genuinely lost is geometry precision: glyph edges are quantised to the
600 dpi grid before the printer's RIP sees them, where vector input would let it
place them at whatever internal precision it uses. Antialiasing encodes the
sub-pixel coverage as grey levels and recovers most of that, but it is a
reconstruction of something that was thrown away. It also costs transfer size —
though *less* CPU than outlining, 0.18 s/page against 0.49.

If anything about the conversion looks wrong — Ghostscript fails, a font
program survives, or a class of drawing construct disappeared — the original
bytes are forwarded instead. A job that might not print beats one that prints
something wrong.

## Installing

The Debian packages are the recommended route. They install under
`/usr/lib/ippfix`, keep the configuration in `/etc/ippfix/ippfix.conf`, create
the two service accounts, and take no port until a printer has been configured.

```sh
sudo apt install build-essential debhelper devscripts
git clone https://github.com/gutschke/ippfix.git
cd ippfix
dpkg-buildpackage -b -us -uc
sudo apt install ../ippfix_1.0.0_all.deb
```

Then name your printers and start the service:

```sh
sudo install -m0644 /usr/share/doc/ippfix/ippfix.conf.example /etc/ippfix/ippfix.conf
sudoedit /etc/ippfix/ippfix.conf     # set IPPFIX_ARGS
sudo systemctl start ippfix
```

`IPPFIX_ARGS` holds the command line; at minimum it names each printer as
`NAME=URI`:

```
IPPFIX_ARGS="upstairs=ipp://192.0.2.10/ipp/print downstairs=ipp://192.0.2.11/ipp/print"
```

Those are published as `ipp://this-host/ipp/upstairs` and
`ipp://this-host/ipp/downstairs`. A bare URI with no `NAME=` becomes
`/ipp/print`.

The optional `ippfix-selfbuild` package rebuilds the Python virtual environment
when the system Python or a dependency moves, which is otherwise something to
remember by hand across a release upgrade.

On a system where building a package is not an option, `sudo ./install.sh`
installs the same software into `/usr/local` instead, with the command line in
the unit file rather than in a conffile. Both routes are described in
**[DEPLOYMENT.md](DEPLOYMENT.md)**.

### The step people skip

Installing the daemon is the easy part. If clients can still see the printer
directly, they will see two queues that look alike, users will pick whichever
appears first, and half the jobs will still vanish — which is the usual reason
for concluding that `ippfix` does not work.

Suppressing the printer's own `_ipp`, `_ipps` and `_pdl-datastream`
advertisements is therefore part of the installation, not an optional extra.
Leave `_uscan` and `_uscans` alone, or scanning breaks.
**[DEPLOYMENT.md](DEPLOYMENT.md)** walks through the ways to do it, from one
setting on the printer to full network isolation, and how to verify the result.

Clients build the URI they remember out of the DNS-SD SRV record, and that
record names this system's `.local` name. An SRV target is a domain name and
the client is expected to resolve it — names under `.local` by multicast DNS,
everything else through the unicast resolver — and an address literal is
neither, so nothing answers for it.

Until 1.1.0 the default was the `--advertise` address itself, because a
literal needs no resolution and so cannot fail on a VPN, a routed subnet, or a
wireless network with client isolation. It worked only because the address
record travels in the same packet as the SRV record and clients match the
literal back by comparison, which nothing obliges them to do.

### Printing from somewhere the printer's name does not resolve

The concern behind the old default is real, and worth being precise about.
`printer-uri-supported` is built from `--advertise`, so a client that *asks*
this proxy is told an address. But a client that adds the queue from discovery
— which is what the driverless path does, and what macOS and Android do — does
not ask: it builds the URI out of the SRV target and the `rp` key. That URI is
what it keeps. A `.local` name is resolved by multicast DNS, and multicast
does not cross a VPN or a routed subnet, so a queue added that way stops
working the moment the client leaves the network.

If you print from off the LAN, publish a name your clients can resolve from
both sides:

```
--advertise-hostname ippfix.example.com
```

with an `A` record in whatever DNS your VPN hands out, pointing at the
`--advertise` address. That satisfies the SRV record — it is a domain name,
and it resolves — and it keeps working off-LAN, which neither a `.local` name
nor an address literal manages on its own. An address literal remains
available for anyone who wants the pre-1.1.0 behaviour, with the caveat above
about clients that resolve what the spec tells them to.

### Android

Android's built-in print service behaves in several ways that look like faults
in the printer and are not. All of this was read from AOSP, and most of it
changed between releases, so the version matters.

**Discovery is IPv4-only.** `MdnsDiscovery.toNetworkPrinter()` discards any
service that does not resolve to an `Inet4Address`, and has done since Android
13. On Android 14 and later that only drops IPv6-only services, because
`NsdService` returns IPv4 addresses ahead of IPv6, so a queue published with
both is never the one discarded. On Android 13 and earlier the legacy resolver
took whichever family answered first, and a dual-stack queue could be found or
dropped at random -- a printer that is known but shows as offline. `--no-ipv6`
is the cure there and buys nothing on Android 14 and later. The restriction is
discovery only: a printer added by hand resolves with `AF_UNSPEC` and is
perfectly happy over IPv6.

**Discovery does not work over a VPN, though not because Android forbids it.**
Cellular is excluded from mDNS outright. VPN interfaces never were, as a
category: they were caught incidentally on Android 14 and 15 because Android's
tunnels are point-to-point, and that exclusion was removed in Android 16, so a
tunnel can now be given an mDNS socket. It still does not help, because a
typical VPN does not carry `224.0.0.251`. That is a property of the tunnel
rather than of Android, and a VPN that forwarded multicast would change the
answer.

**`.local` names do not resolve over a VPN or on cellular.** Android's resolver
vetoes `.local` on any network whose transports include VPN or cellular, which
Google documents. They resolve normally on Wi-Fi and Ethernet. So a printer
added by hand under a `.local` name works at home and fails away from it, while
an address or a name in ordinary DNS works in both places. This is the resolver
-- a different implementation from service discovery, and it says nothing about
what discovery will do.

**Printing itself honours the VPN.** Nothing in the print service binds a
socket to a particular network, and jobs go out through libcups with
`AF_UNSPEC`, so they follow the default route like any other traffic.

**Saved printers are gated on the transport, not on reachability.** This is the
one that strands a reachable printer, and the mechanism has been rewritten
twice. Android 13 and 14 asked for the default network, so cellular counted and
the problem did not arise. Android 15 and 16 ask specifically about Wi-Fi.
Android 17 registers a network callback for Wi-Fi and Ethernet, and calls
`allPrintersLost()` when it has neither -- without probing the printer at all,
however reachable it is.

On Android 17 that callback's request asks for neither internet access nor
validation, so *any* association satisfies it. Associating with a device's own
configuration access point -- a network with no route to anything -- is enough
to bring a saved printer back, after which it prints over a full-tunnel VPN
carried on the cellular interface. The Wi-Fi that opens the gate cannot carry a
single packet of the job. It is a gate, not a path.

Nothing is lost when the gate is shut, only hidden: once it opens, every saved
printer is probed again and the ones that answer come back, so a queue added at
home returns by itself and does not need adding twice. (On Android 15 and 16
there is a further wrinkle -- a static flag means the print service's second
network monitor never registers, so a manually added printer is reported in the
session where it was added and not afterwards.) Adding a printer by hand skips
the gate entirely, which is why that circulates as the remedy.

So printing from Android away from home takes three things at once: the printer
added by address or by a name in ordinary DNS, a VPN that reaches it, and an
association with some Wi-Fi network -- any Wi-Fi network -- to satisfy a check
that has nothing to do with either.

If another mDNS responder already holds UDP port 5353 the queues never appear
at all. With `systemd-resolved` that means setting `MulticastDNS=no` in
`/etc/systemd/resolved.conf` and restarting it.

## Watching for jobs that still vanish

A lost job reports success, so nothing complains. `--alert-mail` closes that
gap: each print job is followed to its terminal state and judged on what the
printer says it marked, and a job that completes having marked nothing produces
a mailed report naming the queue, the job, what conversion did, the document's
structure, and what the printer said about itself at the time — an empty
cartridge prints nothing and blames nobody, and that is worth checking before
blaming firmware.

```
IPPFIX_ARGS="--alert-mail admin@ops.example office=ipp://192.0.2.10/ipp/print"
```

With `--archive` also on, the report **carries the documents themselves**: the
job as the client sent it, and the job as the proxy handed it to the printer.
Those are the two things that make a fault reproducible, and they are not the
same document — a fault that survives conversion is a different bug from one
conversion introduced. Without `--archive` the report describes the document
but cannot attach it, because no copy was kept.

Every report also cross-checks the printer against **its own page counter**,
read over SNMP. `job-impressions-completed` comes from the firmware that has
just reported success for a job it did not print; the RFC 3805 page counter
comes from the marking engine — a different subsystem, and the number a service
contract bills on. When the two disagree, the counter is the one to believe:
a job the printer claims to have printed while its counter never moved is a
failure nothing else in the stack would have noticed.

It is checked before it is believed. The printer is asked what its counter
counts, and a counter that goes backwards twice, jumps implausibly, stops
answering, or repeatedly fails to move for jobs reporting impressions is
switched off with an error in the journal saying so. It is never trusted enough
to accuse a printer until it has been seen to move for a job that did print.
`--no-page-counter` turns it off, or `?page-counter=off` on one printer's URI.

Supply levels get one similar correction. A printer that reports a cartridge
below its own low-water mark is calling that cartridge empty; some firmware
does so while, in the same message, warning only that toner is low and
continuing to accept jobs. Clients that believe the number refuse to print at
all, which is why a printer can work from one operating system and report
"printer error" on another. Where the printer contradicts itself the level is
reported at its own low mark, so the client still sees a low supply and still
sees the warning. Real empty conditions pass through untouched, and
`?supply-levels=raw` turns the correction off.

One correction changes the document rather than what the printer says about
itself. A print path that imports a page and then fits it to the paper makes
two placement decisions, and can end up applying both -- so the page declares
one size while its content was arranged for another, and the printer believes
the declaration. The result is a wide gap along one edge and content clipped
off the opposite one, while the sender's own preview looks right. Where the
arithmetic in the file says that unambiguously, the page is put back on the
sheet its producer computed the fit for. The repair is an append, so the
document that arrived is still inside the one that is sent; the visible area is
compared both ways first and the job goes unrepaired unless the new one
contains the old; and every page of this shape is logged and mailed whether or
not it was changed. When the printer takes a job, answers success and then discards it because it
could not read the document, the document is converted again and sent as
raster. That failure is invisible from above -- the client has already been
told the job was accepted, the printer marks nothing, and the page simply never
arrives -- and there is nothing the person who printed it could have done, so
nothing is asked of them. It never reprints a page that already came out:
these faults are often per page, so before sending anything the proxy
establishes that the printer marked nothing -- by its own impression count and,
where it can be read, by the page counter tied to the marking engine. If either
says otherwise the document is left alone and reported as part printed.
`--no-raster-retry` turns the whole thing off.

This one is **off by default**: `?page-geometry=repair` turns it on, and
`?page-geometry=detect` looks and reports without touching anything. Left at
`raw` the document is not parsed at all, so a queue that does not want this
carries none of it.

### Sending raster instead, for a printer that keeps getting PDF wrong

Everything above repairs one fault at a time: a page placed off the sheet, a
page drawn through a form XObject, a document the printer accepts and cannot
read. Each was found by printing, and each took days. A device whose PDF
interpreter keeps producing new ones can be taken off that path entirely:

```
'Printer=ipp://printer.example/ipp/print?raster=only'
```

Every job is then rasterised rather than outlined, and the printer's PDF
interpreter never runs. This is not the blunt instrument it sounds like. The
raster is contone at the device's own resolution and the printer still does
its own halftoning and edge processing, so only geometry precision is given up
-- edges land on the device grid rather than wherever the interpreter would
have placed them, and antialiasing recovers most of that. It is a different
thing from a browser's "print as image", which is blurry because the browser
JPEG-encodes the page at a fixed low quality.

It also skips outlining, which is the pass that can lose content and the
reason three fail-safes exist; the raster is built from the original input, so
there is nothing there for them to guard.

What it costs is size. Measured on one two-page document: 472 KB outlined
against 1.8 MB as raster, about 3.9 times, which is transfer and printer spool
rather than anything the reader sees. Conversion time moves with the content:
rasterising is cheaper than outlining dense body copy and dearer than
outlining a page that was mostly images.

A raster stream carries no media name, so the printer works out the sheet from
the pixel dimensions. Every sheet this device lists is portrait, the widest
8.5in, which is 5100 pixels at 600dpi -- and a landscape Letter page renders
6600 wide, matches nothing, and is refused:

```
URP Error: Subsystem: PARSER Error: NotImplemented
File Name: urp_urf_processor.c Line Number: 753
```

printed on a sheet of its own, with the job aborted as
`document-format-error` and nothing in it to say which page was the problem.
Raster formats express landscape by turning the image rather than the sheet,
so landscape pages are turned upright before rasterising. Nothing is scaled or
resampled: `/Rotate` only says which way up a page is drawn, and the reader
turns the paper. Portrait pages, which are nearly all of them, are untouched.

Size is the same problem one step further on. A raster whose dimensions match
a sheet the printer has, but not the one in the tray, prints at 1:1 anchored at
the top, and whatever runs past the bottom of the paper is gone -- the job
reports `completed successfully` with the right number of impressions, and
nothing anywhere says a third of an inch of the page never arrived. An A4
document on Letter loses the bottom 18mm that way. Naming the media in the job
changes only whether the printer stops to ask for the right paper first; once
the job proceeds it clips exactly the same. All of that was measured on paper,
by letting the printer stop, answering the panel, and putting a ruler on what
came out.

So the size is not left to whatever the client happened to render. Each page is
fitted to the sheet the printer says is loaded, in preference to the one the
job asked for, and the job's `media` is corrected to match so that the printer
does not stop to ask for paper it does not have.

Preferring the tray over the request is deliberate, and it is the opposite of
what politeness suggests. Honouring a request for paper the printer has not got
does not produce that paper; it produces a prompt, and answering the prompt
prints at 1:1 and loses the bottom of every page. Where the tray does hold what
was asked for, the two agree and nothing is given up -- so the only case this
decides is the one where the alternative is losing content. It is
self-correcting rather than a policy about paper: load A4, tell the printer,
and `media-default` becomes A4, which is then what jobs are fitted to.

Fitting scales by the smaller of the two ratios, so nothing is ever cropped,
and a page already the right size comes out at 1:1. Measured on paper, with a
ruler, against two rules a known 200.0mm apart on an A4 test page: 200.0mm when
the page printed at 1:1 and lost its bottom edge, and 188mm once fitted to
Letter, against the 187.9mm that 279.4/297 predicts. The bottom edge came
back. This is also what makes the
raster dimensions a property of the printer rather than of the client, which is
what went wrong twice.

What it does not fix, because it is not this proxy's to fix, is the printer's
own unprintable margin: content within about 4mm of the paper edge does not
mark, exactly as it does not for a document sent at its native size.

A document that cannot be rasterised whole is refused on such a queue. None of
it is sent, the client is told, and an alert goes out if alerts are configured.
Falling back to the PDF, which is what every other queue does, would hand the
document to the interpreter this setting exists to avoid. In practice that means
a document that needs a password, one with a page missing from the file, or one
whose raster is over 256 MB: about three pages of full-page, high-resolution
photographs at the very worst, and hundreds of pages of text.

What is still unmeasured is whether this device streams raster or spools it,
which decides how a very long job behaves.

### A page drawn through a form XObject

Browsers that print through Skia wrap a whole page in one form XObject and draw
it through a scaling matrix, so the content is authored at ten times the sheet
and shrunk on the way out. It is legal, it renders correctly everywhere that
matters, and at least one printer cannot do it.

Measured on a Color LaserJet Pro MFP M283fdw: such a page is accepted, a sheet
is marked, the job reports `completed`, and what comes out is correct for the
first third and then falls apart -- text truncated mid-word, a step drawn in
the wrong place, a stray vector across the sheet, the rest blank, and the
damage in a colour the document never mentions. Nothing above can see it: the
client was told the job succeeded, and a sheet really was marked.

So a page whose entire content is one invocation of a form used exactly once is
drawn directly instead. That is not a rewrite of anybody's drawing -- the same
operators in the same order, evaluated against the same resources they were
written against, with a wrapper removed -- and it is what pages from the same
source that print correctly already look like. `?page-forms=keep` turns it off.

It is on by default, unlike the repair above, because it moves operators rather
than changing them and because the failure it avoids reports success. What
triggers that failure is still not understood: the transparency group, the
even-odd fills, the oversized bounding box, the sheer size, every cumulative
measure of work, and the length of a graphics-state span were each ruled out by
experiment. A synthetic page matching the real one's operator counts, volume,
structure and coordinate precision prints perfectly. What is established is
narrower and enough to act on: the same content fails inside a form and
succeeds drawn directly on the page.

That also means a report can carry something somebody printed. Send it
somewhere that reflects how sensitive the printing is, and see
`--alert-max-attachment` for the size bound.

It is off unless an address is set, because a printer that does not report
impressions honestly would report every job as lost. Delivery uses the local
`/usr/sbin/sendmail`; if that is missing or refuses, the report goes to the
journal instead. `--alert-max-per-hour` (default 6) bounds the noise, and
suppressed reports are counted into the next one.

This makes the loss visible. It does not repair it: nothing in the proxy reacts
to what the printer did with a job.

## What clients see

- **Driverless.** A standard IPP Everywhere / AirPrint printer.
- **The real printer's capabilities.** Attributes are mirrored from the device
  on every request, so duplex, trays, media sizes and types, colour modes,
  print quality and page ranges are always exactly what it supports, including
  after a firmware update. Nothing here needs maintaining by hand.
- **Live status.** Supply levels, tray state, jams and error conditions come
  straight from the printer.
- **Several printers, one daemon**, each published as its own queue.
- **IPv4 and IPv6**, plaintext IPP and implicit TLS on the same port.
- **Scanning untouched.** Only `_ipp` and `_ipps` are published; eSCL scanning
  is a separate service on the printer.

PostScript is deliberately not offered to clients. It is interpreted by exactly
the task that fails, and it cannot be converted the way PDF is. PCL and PCL-XL
are offered and relayed unchanged, being a different interpreter on the device.

## Security

The proxy accepts print jobs from anyone who can reach the port — IPP has no
authentication here, exactly as a printer would not — and then runs a document
parser over whatever they send. Both halves of that are treated as hostile.

The network daemon never executes Ghostscript. Documents are handed over a
private socket to `ippfix-convert@.service`, a short-lived instance started per
connection under its own account, with `PrivateNetwork=true`, `IPAddressDeny=any`,
no capabilities, nothing writable but a private `/tmp`, and hard limits on
memory, tasks and run time. A flaw in document parsing therefore reaches no
network, no TLS key, no archive, and nothing belonging to the next job.

Neither half holds any privilege: `systemd` binds port 631 and passes the
descriptor, so the daemon's capability bounding set is empty. `systemd-analyze
security` rates the daemon **1.1** and the converter **0.4**.

[INTERNALS.md](INTERNALS.md) describes the split and what each half is trusted
with. `--archive`, which keeps a copy of every job for diagnosis, stores the
documents people print; see the manual page before enabling it. What it keeps
it discards after a month, and sooner if the directory grows past a hundred
jobs or half a gigabyte -- the age bound being the one that holds when nobody
is printing and nobody is watching.

Discovery carries what a client needs to print without a driver. The queue is
advertised with the printer's own `urf-supported` tokens as `URF`, and under
the DNS-SD subtype `_universal._sub._ipp._tcp`, which is one extra pointer
record saying "this queue speaks AirPrint". macOS reads both, and either one
missing is enough for it to choose a generic driver instead -- which does not
know the device has colour, and which the user cannot override.

The subtype is published alongside each queue and needs no configuration. If a
future release of the `zeroconf` package stops building that record the way
this depends on, the proxy says so in the log and carries on serving the
queues without it, rather than refusing to print over a lost colour profile.

It also raised the stakes on the SRV target, which is why 1.1.0 changed what
goes in it: a client taking the driverless path resolves that name and builds
its queue from it, so it has to be a name the client can actually resolve.

## Requirements

- Python 3.9 or later, with `venv`
- Ghostscript 10.0 or later (10.05 or later renders conic and repeating CSS
  gradients correctly; older releases silently discard them, and documents
  containing one are then relayed unconverted rather than degraded)
- `systemd`, for the supplied units
- A local MTA, only if `--alert-mail` is used

The `zeroconf` Python package is installed into a virtual environment at
install time and is used to publish the queues over DNS-SD.

## Documentation

| | |
|---|---|
| **[DEPLOYMENT.md](DEPLOYMENT.md)** | installing, making clients use the proxy, verifying, and operating it |
| **[DIAGNOSING.md](DIAGNOSING.md)** | the three firmware faults: what is established, and how to reproduce each |
| **[INTERNALS.md](INTERNALS.md)** | how the code is put together, for anyone changing it |
| **[OPEN-QUESTIONS.md](OPEN-QUESTIONS.md)** | what is unsolved, and what it would take to settle |
| `man 8 ippfix` | every option, in detail |

## Troubleshooting

**Jobs still vanish.** Check the log for `relayed`: if conversion is declining
to run, `gs` may be missing or failing. Run `defont < in.pdf > out.pdf` by hand
to see why. If the job is being outlined and still vanishes, no font program
reached the printer and the cause is something else — see
[DIAGNOSING.md](DIAGNOSING.md), and please report it.

**The printer does not appear on clients.** Confirm nothing else holds UDP
5353, and that the address in `--advertise` is one clients can reach. Some
clients cache a previous entry; removing and re-adding the printer clears it.

**Two identical printers appear.** The printer's own advertisement is still
being seen. See [DEPLOYMENT.md](DEPLOYMENT.md).

**Nothing starts after installing the package.** That is expected until a
printer is configured. Both units are conditional on `/etc/ippfix/ippfix.conf`
existing, so without it `systemctl status ippfix` simply reports `inactive`.
Once the file exists but names no printer, the journal says `no printer
configured; edit /etc/ippfix/ippfix.conf`.

**Conversion is slow.** An ordinary job takes a fraction of a second; a long or
type-heavy one takes proportionally longer, since a full outline is inlined at
every glyph occurrence. The log records the time each job took.

## License

MIT — see [LICENSE](LICENSE).
