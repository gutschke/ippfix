#!/usr/bin/env python3
"""ippfix: an IPP proxy that repairs print jobs for HP LaserJet Pro printers.

The problem
-----------
HP LaserJet Pro printers run a combined PostScript/PDF interpreter with a
fixed per-page budget for embedded fonts and glyphs. Exceed it and the
interpreter aborts: the engine has already warmed up, the job reports
``completed`` over IPP, and nothing is marked. No error reaches the client and
none appears on the panel. Where a device records it at all, it shows up in
``/DevMgmt/ProductLogsDyn.xml`` as::

    ASSERT FAILED
    Task: POSTSCRIPT
    File: fontcache.c  Line: 2494

What makes a page too expensive is not reliably predictable from outside.
Four models were fitted and each falsified by measurement: the glyph count a
font declares (a font declaring 65535 while drawing 27 printed), the glyphs a
page draws (1264 printed where 700 failed), the size of the embedded font
program, and the outline complexity of the glyphs used (519 glyphs in 47 kB
failed where 519 in 50 kB printed). Whatever the firmware counts is not
apparent in the file.

So this proxy does not try to predict. It converts every PDF, which removes
every font program and therefore the whole failure mode, at a cost of about a
third of a second and roughly double the file size on a real job. A cost
estimate is still computed and logged, because it is useful when investigating,
and --convert-threshold can act on it for a site that has measured its own
workload -- but nothing depends on it being right.

The defect has been present across firmware builds years apart, so waiting for
a fix is not a strategy. Client-side changes affect how often it is reached:
Chrome 130 through 144 emitted a separate embedded font program per *strike* of
a typeface, including one per text colour, which multiplied the cost of an
ordinary page considerably. Chrome 145 removed the colour component and
normalises text size out of the key, so current versions embed far fewer font
programs than that era did.

What this does
--------------
Jobs are converted so that no font program reaches the printer at all: text
becomes vector outlines. That removes the dependency rather than trying to stay
under a limit which cannot be measured from outside. Text stays vector, so the
printer's own rasteriser still renders it at full device precision and edge
enhancement still applies -- unlike rasterising the page, which commits its
geometry to the device grid before the printer ever sees it, and which also
inflates a small job into tens of megabytes.

Everything else is a faithful relay. Printer capabilities and status are
mirrored from the real device on every request, so duplex, trays, media sizes,
colour modes and live supply and error state are always exactly right and
there is nothing to maintain by hand as firmware changes.
"""
import argparse
import email.message
import email.utils
import gzip
import hashlib
import ipaddress
import http.client
import json
import logging
import os
import re
import socket
import socketserver
import ssl
import signal
import struct
import subprocess
import sys
import zlib
import threading
import time
import urllib.parse
import urllib.request
import uuid

import ippcodec as ipp
import snmpmini as snmp

log = logging.getLogger('ippfix')

OP_PRINT_JOB = 0x0002
OP_CREATE_JOB = 0x0005
OP_SEND_DOCUMENT = 0x0006
OP_NAMES = {0x0002: 'Print-Job', 0x0004: 'Validate-Job', 0x0005: 'Create-Job',
            0x0006: 'Send-Document', 0x0008: 'Cancel-Job',
            0x0009: 'Get-Job-Attributes', 0x000A: 'Get-Jobs',
            0x000B: 'Get-Printer-Attributes', 0x000D: 'Resume-Printer',
            0x003B: 'Close-Job', 0x003C: 'Identify-Printer'}

DEFAULT_QUEUE = 'print'

# Only these are relayed. The printer may sit on a segment that clients cannot
# reach, which makes this proxy the sole path to it; forwarding whatever
# arrives would hand every LAN host administrative operations such as
# Set-Printer-Attributes, Purge-Jobs, or Print-URI with a URL of their
# choosing. A print client needs none of those.
ALLOWED_OPS = frozenset({
    0x0002,   # Print-Job
    0x0004,   # Validate-Job
    0x0005,   # Create-Job
    0x0006,   # Send-Document
    0x0008,   # Cancel-Job
    0x0009,   # Get-Job-Attributes
    0x000A,   # Get-Jobs
    0x000B,   # Get-Printer-Attributes
    0x003B,   # Close-Job
    0x003C,   # Identify-Printer
})

# Attributes naming a resource the printer would fetch itself. Never relayed:
# they turn the printer into a fetcher for whoever sent the job.
FORBIDDEN_ATTRS = ('document-uri', 'job-uri', 'job-authorization-uri',
                   'notify-recipient-uri', 'job-mandatory-attributes')

# Formats a client may be offered. PDF is converted; raster and JPEG carry no
# font programs at all; octet-stream is sniffed and handled as whatever it turns
# out to be. PCL and PCL-XL are relayed untouched and are listed deliberately:
# the fault is in the device's PostScript task, which also interprets PDF, while
# PCL is a separate interpreter -- so PCL is if anything a safer choice here,
# and withholding it would remove a working path for no reason.
#
# application/postscript is the one omission. It is handled by exactly the
# interpreter that crashes, and it cannot be converted the way PDF is: feeding
# PostScript to Ghostscript means running its PostScript interpreter, which is
# where the sandbox-escape history lives and which normalise_pdf() exists to
# avoid. Offering it would advertise a fixed queue that silently is not one.
SAFE_FORMATS = ('application/pdf', 'image/urf', 'application/PCLm',
                'image/pwg-raster', 'image/jpeg', 'application/octet-stream',
                'application/vnd.hp-PCL', 'application/vnd.hp-PCLXL',
                'application/vnd.hp-PCLXL'.lower())

# Raster formats worth falling back to, best first. Chosen from what the
# printer says it accepts, never assumed.
RASTER_PREFERENCE = ('image/urf', 'application/PCLm', 'image/pwg-raster')

# The three values `sides` may take on the way to the converter. The client's
# own word is passed through and nothing is ever invented, but it is checked
# against this list first: the value is written into a line the converter parses
# as whitespace-separated fields, so a value carrying a space would let whoever
# sent the job add a field of their own -- a device= naming a Ghostscript device
# with a history of defeating -dSAFER, say. A value that is not one of these is
# dropped and the converter keeps its default, which is what happened before
# this field existed at all.
SIDES_VALUES = ('one-sided', 'two-sided-long-edge', 'two-sided-short-edge')

# The IPP statuses that justify converting again as raster and resending.
#
# Every one of them says the same two things: the printer created no job, and
# the document it was handed is the reason. That is what makes a resend safe --
# there is nothing to double, because nothing was accepted. It is also why this
# list may only ever grow from a status with those two properties. A lost or
# dropped answer has neither: the printer may well be holding the job, and
# sending it again prints it twice.
#
#   0x0408 client-error-request-entity-too-large
#       The document is larger than the printer will take. RFC 8011 8.1.3 has
#       the Printer reject the request, so no Job object exists. This is the
#       measured case: the device declares pdf-k-octets-supported 0..75000 and
#       does not enforce it, so the size at which it will actually answer this
#       cannot be predicted and must be discovered by asking.
#   0x0411 client-error-document-format-error
#       The format was accepted but the bytes could not be parsed. Again no job
#       is created, and the fault is in the document, so handing over the same
#       document again would earn the same answer -- while a raster of it does
#       not go near the interpreter that objected.
#   0x040A client-error-document-format-not-supported
#       The printer will not take this format at all. It is only ever answered
#       about the document just offered, and it is answered before a job is
#       created. Raster is the one other thing this proxy can produce, so it is
#       worth exactly one attempt.
#
# Deliberately absent: everything that describes the printer's state rather than
# the document -- 0x0505 temporary-error, 0x0506 not-accepting-jobs, 0x0507
# busy, 0x0509 multiple-document-jobs-not-supported, 0x050B too-many-jobs.
# Rasterising answers none of them, and several are transient, so a resend would
# be a second attempt at the same job rather than a different one.
RETRY_AS_RASTER = {
    0x0408: 'client-error-request-entity-too-large',
    0x040A: 'client-error-document-format-not-supported',
    0x0411: 'client-error-document-format-error',
}

# Ghostscript device per raster format, and the cupsColorSpace numbers behind
# the names printers use in urf-supported. Nothing here is assumed of a
# printer: the choice is made from what it actually advertises.
RASTER_DEVICE = {'image/urf': 'appleraster',
                 'application/PCLm': 'pclm',
                 'image/pwg-raster': 'pwgraster'}
URF_COLORSPACE = {'SRGB24': 19, 'ADOBERGB24': 20, 'DEVRGB24': 1,
                  'W8': 18, 'DEVW8': 0}
# Colour first where the printer has colour, grey otherwise. Grey also halves
# the size and avoids composite-black fringing on text.
COLOUR_ORDER = ('SRGB24', 'ADOBERGB24', 'DEVRGB24')
GREY_ORDER = ('W8', 'DEVW8')

MAX_BODY = 64 * 1024 * 1024        # a print job larger than this is not real
MAX_PAGES_INSPECTED = 2000         # beyond this, decline to estimate

# Cost of a page = glyphs drawn + (embedded font bytes / FONT_BYTE_UNIT).
#
# Derived by fitting every measured outcome, not assumed. What a font DECLARES
# turns out to be irrelevant: a font declaring 65535 glyphs while drawing 27
# printed without trouble, which falsified an earlier model built on that
# number. Drawn glyphs dominate, and the font program itself carries a cost
# too -- two large fonts fail at 300 drawn glyphs where one small font survives
# 523.
#
# Against the thirteen jobs it was fitted to, this separated cleanly: everything
# scoring 562 or less printed, everything scoring 586 or more did not. It did
# not survive contact with real browser output -- a page drawing 1264 glyphs
# printed where one drawing 700 failed -- so the score is kept for diagnosis
# and nothing is decided by it unless --convert-threshold is set explicitly.
FONT_BYTE_UNIT = 4096
MAX_HEADERS = 100
MAX_KEEPALIVE = 100

# The DNS-SD subtype that means "this queue speaks AirPrint". macOS decides
# from this one extra pointer record whether to build a driverless queue or
# fall back to a generic driver, which loses colour and duplex and cannot be
# overridden by the user. Prefixed onto a service type: the subtype of
# _ipp._tcp.local. is _universal._sub._ipp._tcp.local.
AIRPRINT_SUBTYPE_PREFIX = '_universal._sub.'


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
def slugify(name):
    """Turn a display name into something short and safe to type in a URL.

    Users see the display name in their printer list; they type the slug. So
    "Apartment Color Printer" is shown as written and addressed as
    /ipp/apartment-color-printer.
    """
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    return slug or 'printer'


class Queue:
    """One proxied printer.

    `name` is what people see; `slug` is what they type. Keeping them separate
    means a queue can be called "Multifunction Laserjet" without putting spaces
    or capitals into an address anyone has to read aloud.
    """

    # Settings that belong to one printer rather than to the daemon travel in
    # the printer's own URI, because that is the only place a per-device
    # setting can be written without inventing a way to say which device a
    # flag applies to. Unknown keys are an error: a mistyped option that is
    # silently ignored is how a printer ends up not doing what its
    # configuration says it does.
    URI_OPTIONS = ('page-counter', 'community', 'snmp-relay',
                   'supply-levels', 'page-geometry', 'page-forms', 'raster')

    def __init__(self, name, uri):
        parts = urllib.parse.urlsplit(uri)
        if parts.scheme not in ('ipp', 'ipps'):
            raise ValueError(f'{name}: expected an ipp:// or ipps:// URI')
        options = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        for key in options:
            if key not in self.URI_OPTIONS:
                raise ValueError(
                    f'{name}: unknown option {key!r} in the printer URI; '
                    f'known options are {", ".join(self.URI_OPTIONS)}')
        self.community = options.get('community', ['public'])[0]
        want = options.get('page-counter', ['on'])[0].lower()
        if want not in ('on', 'off'):
            raise ValueError(f'{name}: page-counter must be on or off, '
                             f'not {want!r}')
        self.want_page_counter = want == 'on'
        # None means "unset", which is not the same as "off": with a single
        # printer an unset relay is served, and with several the administrator
        # has to say which one, because SNMP carries nothing that names a
        # printer. An address says which listener speaks for this printer,
        # which is the only way to serve several of them at once -- one
        # address each, one socket each.
        # Whether to correct a printer that reports a supply level it would
        # itself call empty while warning only that toner is low. See
        # clamp_supply_levels(). "raw" passes the printer's numbers through
        # untouched, for anyone who would rather see the device lie plainly.
        levels = options.get('supply-levels', ['clamped'])[0].lower()
        if levels not in ('clamped', 'raw'):
            raise ValueError(f'{name}: supply-levels must be clamped or raw, '
                             f'not {levels!r}')
        self.clamp_supplies = levels == 'clamped'
        # What to do about a page whose sender placed it off the sheet. See
        # repair_placement().
        #
        # "raw" is the default and does not look: the document is relayed
        # without being parsed at all, so a proxy that has not been asked for
        # this carries none of its cost and none of its risk. "detect" looks
        # and reports and changes nothing, which is how to find out whether a
        # queue sees the fault before deciding to act on it. "repair" acts.
        geometry = options.get('page-geometry', ['raw'])[0].lower()
        if geometry not in ('repair', 'detect', 'raw'):
            raise ValueError(f'{name}: page-geometry must be repair, detect '
                             f'or raw, not {geometry!r}')
        self.page_geometry = geometry
        # What to do about a page drawn entirely through one form XObject. See
        # unwrap_page_forms().
        #
        # "unwrap" is the default, unlike page-geometry above, because this
        # moves operators rather than rewriting them: the same drawing, in the
        # same order, against the same resources, with a wrapper removed. The
        # failure it avoids is a printer that marks a sheet, garbles most of
        # it, and reports success, which nothing else here can see.
        forms = options.get('page-forms', ['unwrap'])[0].lower()
        if forms not in ('unwrap', 'keep'):
            raise ValueError(f'{name}: page-forms must be unwrap or keep, '
                             f'not {forms!r}')
        self.page_forms = forms
        # Whether to send this printer raster instead of an outlined PDF.
        #
        # "auto" is the default and the behaviour this proxy was built on: the
        # document is outlined and offered whole, and raster is reached for
        # only when the printer refuses it. "only" rasterises every job up
        # front, for a device whose PDF interpreter has proved unreliable
        # enough that not exercising it at all is worth the transfer size.
        #
        # It is a queue setting rather than a global one because it describes
        # a printer, not a policy: the faults that motivate it are specific to
        # a model and a firmware.
        raster = options.get('raster', ['auto'])[0].lower()
        if raster not in ('auto', 'only'):
            raise ValueError(f'{name}: raster must be auto or only, '
                             f'not {raster!r}')
        self.always_raster = raster == 'only'
        relay = options.get('snmp-relay', [None])[0]
        if relay is None:
            self.snmp_relay = None
        elif relay.lower() in ('on', 'off'):
            self.snmp_relay = relay.lower() == 'on'
        else:
            try:
                self.snmp_relay = str(ipaddress.ip_address(relay))
            except ValueError:
                raise ValueError(
                    f'{name}: snmp-relay must be on, off, or an address to '
                    f'listen on, not {relay!r}') from None
        self.name = name
        self.slug = slugify(name)
        self.tls = parts.scheme == 'ipps'
        self.host = parts.hostname
        self.port = parts.port or 631
        self.path = parts.path or '/ipp/print'
        self.preferred = None        # address that last connected
        self.supply_note = None      # last supply correction logged, if any
        # Affected printers report multiple-document-jobs-supported=false, so
        # jobs are serialised -- but per printer, not globally, and only around
        # the upstream exchange. Conversion happens outside the lock so one
        # expensive document cannot stall every other queue.
        self.lock = threading.Lock()
        # The `sides` a Create-Job asked for, kept until the Send-Document
        # that carries its pages turns up. See remember_sides() for why this
        # is the one thing about a job worth remembering.
        self.sides_lock = threading.Lock()
        self.sides_by_job = {}
        self.raster_format = None      # learned from the printer, see below
        self.raster_device = None
        self.raster_colorspace = None
        self.raster_dpi = None
        # What the printer says it will take, for the log only. Measured not to
        # be enforced: see learn().
        self.declared_pdf_bytes = None
        # What the printer says about itself, for the DNS-SD record. None is
        # "the printer has not said", which is not the same as False and is
        # advertised as neither: see discovery_txt().
        self.formats = []              # document-format-supported, verbatim
        self.media = []                # sizes in points, from media-supported
        self.media_default = None      # the sheet the printer says is loaded
        self.media_default_name = None # and its PWG name, to write back
        self.urf = []                  # urf-supported, verbatim, for discovery
        self.colour = None
        self.duplex = None
        self.learned = False
        self.learn_failed_at = None    # monotonic time of the last failure
        self.pages = None              # PageCounter, once Config has built it
        self._warned_formats = False
        if not self.host:
            raise ValueError(f'{name}: no host in {uri!r}')

    # How many jobs' sides to keep. The affected printers report
    # multiple-document-jobs-supported=false and are driven one job at a time,
    # so one would almost always do; a handful costs nothing and survives a
    # client that creates several jobs before sending any of their documents.
    SIDES_REMEMBERED = 8

    def remember_sides(self, job_id, sides):
        """Note what job `job_id` asked for, between its two requests.

        This proxy holds no per-job state, deliberately, and this is the
        single exception. The reason is that a raster stream carries its own
        duplex field and that field overrides the IPP `sides` attribute beside
        it -- measured on paper -- so a raster has to be made duplex at the
        moment it is made, and the request that says so is not the request
        that carries the document. A client using Create-Job names its sides
        there; the Send-Document that follows carries the pages and repeats
        nothing. Without this, every such job rasterises one-sided whatever it
        asked for, and reports success.

        Nothing is invented and nothing is substituted: the client's own word
        is kept verbatim and handed back only to the job that asked for it.
        """
        with self.sides_lock:
            self.sides_by_job[job_id] = sides
            # Oldest first, since a dict keeps insertion order. A job whose
            # document never arrives is forgotten by being pushed out rather
            # than by any timer, so nothing here has to be swept.
            while len(self.sides_by_job) > self.SIDES_REMEMBERED:
                del self.sides_by_job[next(iter(self.sides_by_job))]

    def recall_sides(self, job_id):
        """What job `job_id` asked for on its Create-Job, if anything.

        The entry is left in place rather than taken out. A job may be sent as
        several documents in principle, and a second one arriving to find the
        answer already consumed would come out one-sided -- the very fault
        this exists to fix. The bound above is what limits the table instead.
        """
        with self.sides_lock:
            return self.sides_by_job.get(job_id)

    def learn(self, timeout=20, retry_after=60):
        """Ask the printer what it can actually take, once.

        Everything the raster fallback needs varies by model: which raster
        format, which colour space (a monochrome device offers no colour one)
        and which resolution. Guessing any of them produces a job the printer
        rejects, which is the failure this proxy exists to remove.

        How large a PDF the printer will accept is read too, and then used for
        nothing but the log. Measured on an M283fdw: it declares
        pdf-k-octets-supported 0..75000, a 76.8 MB working limit, and printed a
        92.5 MB PDF without complaint. A declared cap that the device does not
        enforce cannot be used to decide anything -- deciding from it means
        rasterising documents the printer would have taken whole. What the
        printer will refuse is now discovered by offering it the document; see
        RETRY_AS_RASTER.
        """
        if self.learned:
            return
        # A printer that was down when this daemon started must not stay
        # degraded for the daemon's lifetime: marking the attempt done before
        # making it meant one unlucky boot disabled the raster fallback until
        # the next restart. Only success is final. Failure is retried, but not
        # before retry_after has passed, so an unreachable printer costs one
        # stalled request per minute rather than one per job.
        now = time.monotonic()
        if self.learn_failed_at is not None \
                and now - self.learn_failed_at < retry_after:
            return
        try:
            request = ipp.new_request(0x000B, 1, self.upstream_uri())
            request.operation().replace(
                'requested-attributes', ipp.TAG_KEYWORD,
                ['document-format-supported', 'urf-supported',
                 'printer-resolution-supported', 'pdf-k-octets-supported',
                 'color-supported', 'sides-supported',
                 'media-supported', 'media-default',
                 'pwg-raster-document-resolution-supported'])
            status, raw = upstream_ipp(self, ipp.serialize(request), timeout)
            if status != 200:
                raise OSError(f'HTTP {status}')
            group = ipp.parse(raw).group(ipp.PRINTER_ATTRS)
            if group is None:
                raise ValueError('no printer attributes')
        except Exception as exc:
            self.learn_failed_at = now
            log.warning('%s: could not read capabilities (%s); the raster '
                        'fallback is unavailable until the printer answers',
                        self.name, exc)
            return
        self.learned = True
        self.learn_failed_at = None

        formats = [f.decode('utf-8', 'replace')
                   for f in (group.get('document-format-supported') or [])]
        self.formats = formats

        # The sizes this device will actually take, from the PWG names it
        # publishes, which carry their own dimensions. Used to recognise the
        # sheet a misplaced page was fitted to -- see repair_placement(). A
        # list of every paper in the world would make that recognition
        # ambiguous where this printer's own list does not: a page 792pt tall
        # is Letter here, because nothing this device accepts is 792pt wide.
        self.media = [size for size in
                      (media_size(m.decode('utf-8', 'replace'))
                       for m in (group.get('media-supported') or []))
                      if size is not None]
        # The sheet the printer says is loaded. A raster carries no media
        # name, so this is the only thing that says how big the paper is when
        # the job does not say.
        default = (group.get('media-default') or [None])[0]
        self.media_default_name = (default.decode('utf-8', 'replace')
                                   if default else None)
        self.media_default = (media_size(self.media_default_name)
                              if default else None)
        for candidate in RASTER_PREFERENCE:
            if candidate in formats:
                self.raster_format = candidate
                self.raster_device = RASTER_DEVICE[candidate]
                break

        urf = [f.decode('utf-8', 'replace')
               for f in (group.get('urf-supported') or [])]
        # Kept, not just used. These tokens are what a client reads to decide
        # this is a printer it can drive without a driver -- see
        # discovery_txt(). Until now they were consumed for the raster
        # fallback and dropped, so discovery never mentioned them and macOS,
        # finding no URF key, offered a generic PCL driver for a colour
        # laser.
        self.urf = urf
        colour = group.get('color-supported')
        has_colour = bool(colour and colour[0] not in (b'\x00', b''))
        # Kept apart from has_colour on purpose. Deciding a colour space needs
        # an answer either way, and grey is the safe one to assume; saying so
        # in a DNS-SD record does not, and a printer that never mentioned
        # colour has not said it is monochrome.
        if colour:
            self.colour = has_colour
        sides = [s.decode('utf-8', 'replace')
                 for s in (group.get('sides-supported') or [])]
        if sides:
            self.duplex = any(s.startswith('two-sided') for s in sides)
        order = (COLOUR_ORDER + GREY_ORDER) if has_colour else GREY_ORDER
        for name in order:
            if name in urf:
                self.raster_colorspace = URF_COLORSPACE[name]
                self.raster_colorname = name
                break
        if self.raster_colorspace is None and self.raster_format:
            # No usable token; grey is the safest thing any printer renders.
            self.raster_colorspace = URF_COLORSPACE['W8']
            self.raster_colorname = 'W8 (assumed)'

        for token in urf:                       # e.g. RS600 or RS300-600
            if token.startswith('RS'):
                try:
                    self.raster_dpi = max(int(x) for x in
                                          token[2:].split('-') if x.isdigit())
                except ValueError:
                    pass
                break
        if not self.raster_dpi:
            res = group.get('printer-resolution-supported')
            if res and len(res[0]) >= 9:
                self.raster_dpi = struct.unpack_from('>i', res[0], 0)[0]
        self.raster_dpi = self.raster_dpi or 600

        koctets = group.get('pdf-k-octets-supported')
        if koctets and len(koctets[0]) == 8:
            upper = struct.unpack_from('>ii', koctets[0], 0)[1]
            if upper > 0:
                self.declared_pdf_bytes = upper * 1024

        if self.raster_format:
            log.info('%s: raster fallback %s, %s, %d dpi', self.name,
                     self.raster_format, getattr(self, 'raster_colorname', '?'),
                     self.raster_dpi)
        else:
            log.warning('%s: printer accepts no raster format we can produce; '
                        'oversized jobs will be sent as PDF and may be '
                        'rejected', self.name)
        if self.declared_pdf_bytes:
            # Advisory, and said so in the journal, because a reader who takes
            # this number for a limit will misread every later line about a
            # job that was larger and printed anyway.
            log.info('%s: printer declares PDF up to %.0f MB; treated as '
                     'advisory, since the device this was built for does not '
                     'enforce its own', self.name,
                     self.declared_pdf_bytes / 1e6)

    def note_formats(self, offered, kept):
        """Remember which raster format this printer will actually take.

        Never assumed: a monochrome or older device may support none of them,
        in which case there is no raster tier for it and that has to be known
        rather than discovered when a job fails.
        """
        if not self._warned_formats:
            self._warned_formats = True
            dropped = [f for f in offered if f not in kept]
            if dropped:
                log.info('%s: not offering %s to clients (handled by the same '
                         'interpreter that fails, and cannot be converted '
                         'safely)', self.name, ', '.join(dropped))

    @property
    def local_path(self):
        return f'/ipp/{self.slug}'

    def upstream_uri(self):
        host = f'[{self.host}]' if ':' in self.host else self.host
        port = '' if self.port == 631 else f':{self.port}'
        return f'ipp://{host}{port}{self.path}'

    def __str__(self):
        return (f'{self.name} -> {"ipps" if self.tls else "ipp"}://'
                f'{self.host}:{self.port}{self.path}')


class Config:
    def __init__(self, args, queues):
        self.port = args.port
        self.queues = {q.local_path: q for q in queues}
        for q in queues:
            q.pages = PageCounter(
                q, community=q.community,
                enabled=q.want_page_counter and not args.no_page_counter)
        self.no_snmp_relay = args.no_snmp_relay
        self.snmp_allow = []
        for cidr in args.snmp_allow or ():
            self.snmp_allow.append(ipaddress.ip_network(cidr, strict=False))
        self.advertise = args.advertise or local_ip()
        if args.also_advertise:
            self.extra_addresses = args.also_advertise
        elif args.no_ipv6:
            self.extra_addresses = []
        else:
            # Only this interface's addresses: see interface_of().
            self.extra_addresses = global_ipv6(interface_of(self.advertise))
        self.advertise_hostname = args.advertise_hostname
        self.cert = args.cert
        self.key = args.key
        self.convert = not args.no_convert
        self.converter = args.converter
        # unix:/path means the separately confined conversion service.
        self.converter_socket = (args.converter[len('unix:'):]
                                 if args.converter.startswith('unix:') else None)
        self.timeout = args.timeout
        self.archive = args.archive
        self.raster_retry = not args.no_raster_retry
        # Following jobs to see whether they printed. Off unless an address is
        # given: on a printer that does not report impressions honestly this
        # would report every job as lost.
        self.alert_timeout = args.alert_timeout
        self.alert_max_attachment = args.alert_max_attachment * 1024 * 1024
        self.alert_max_watchers = 32
        self.watching = 0
        self.watch_lock = threading.Lock()
        self.alerter = (Alerter(args.alert_mail, args.alert_max_per_hour,
                                spool=args.alert_spool)
                        if args.alert_mail else None)
        self.archive_max = args.archive_max
        self.max_connections = args.max_connections
        self.idle_timeout = args.idle_timeout
        self.require_tls = args.require_tls
        self.fail_closed = args.fail_closed
        self.archive_max_bytes = args.archive_max_bytes * 1024 * 1024
        self.archive_max_age = max(0.0, args.archive_max_age) * 86400
        self.convert_threshold = args.convert_threshold
        self.restrict_formats = not args.all_formats
        # Not a prediction of what the printer will take -- nothing here
        # predicts that any more. It is the size above which the converter is
        # asked to rasterise on its own, which is a last resort for a document
        # this proxy could not hand over whole whatever the printer thinks. 0,
        # the default, means "do not pre-empt": offer the printer the outlined
        # PDF and let it answer for itself. See converter_header().
        self.max_pdf_bytes = args.max_pdf_bytes * 1024 * 1024

    def base_http(self):
        """Where this server re-serves the printer's icons and strings.

        https when plaintext is refused: with --require-tls the daemon answers
        nothing on http, so an http URI here points at a door that does not
        open, and the client silently shows no icon rather than reporting an
        error anybody would see.
        """
        host = (f'[{self.advertise}]' if ':' in self.advertise
                else self.advertise)
        scheme = 'https' if self.require_tls else 'http'
        return f'{scheme}://{host}:{self.port}'

    def dnssd_hostname(self):
        """The name to put in the SRV record clients build their URI from.

        This system's .local name. An SRV target is a domain name (RFC 2782),
        and a client is expected to resolve it; RFC 6762 3 sends anything
        under .local to multicast DNS and everything else to the unicast
        resolver. An address literal is neither -- ask a resolver for
        "192.0.2.10." and nothing comes back, because no such name exists.

        This used to default to the --advertise address, on the argument that
        a literal needs no resolution and so cannot fail on a VPN, a routed
        subnet, or a wireless network with client isolation. The reasoning was
        sound; the mechanism was not. It worked only because the address
        record travels as an additional in the same packet as the SRV
        (RFC 6763 12.2), so clients cache it under that literal string and
        match it back by comparison. Nothing obliges them to, and a client
        that does what the spec says instead gets a name that does not
        resolve. Publishing something that works only because implementations
        paper over it is not a durability argument, it is a bet.

        The durability the old default reached for is real, and it is already
        served where it belongs: every URI this proxy hands out is built from
        --advertise, so the address, not this name, is what a client is told
        to print to.

        --advertise-hostname overrides it, an address literal included, for
        anyone who wants the old behaviour. An IPv6 literal remains a poor
        choice: clients paste the SRV target straight into
        ipp://HOST:PORT/..., where a bare v6 address needs square brackets
        they do not add. AAAA records are published either way; this only
        decides which name clients are handed.
        """
        name = self.advertise_hostname
        if not name or name == 'auto':
            name = socket.gethostname() + '.local'
        return name if name.endswith('.') else name + '.'

    def published_addresses(self):
        """Addresses to put in the DNS-SD records.

        The URIs name a single host, but the records can carry several, so
        dual-stack clients are offered IPv6 as well without extra
        configuration.
        """
        addrs = [self.advertise]
        if not self.extra_addresses:
            return addrs
        return addrs + [a for a in self.extra_addresses if a not in addrs]

    def our_uri(self, queue, scheme='ipp'):
        """The address a user types. Kept as short as correctness allows.

        631 is the default for both ipp and ipps, so naming it adds nothing but
        four characters to read out loud.
        """
        host = f'[{self.advertise}]' if ':' in self.advertise else self.advertise
        port = '' if self.port == 631 else f':{self.port}'
        return f'{scheme}://{host}{port}{queue.local_path}'

    def our_uuid(self, queue):
        """Stable, and deliberately different from the printer's own: a client
        that sees one printer-uuid on two queues collapses them into one."""
        seed = f'ippfix:{self.advertise}:{queue.slug}:{queue.host}'
        h = hashlib.sha1(seed.encode()).digest()
        return 'urn:uuid:' + str(uuid.UUID(bytes=h[:16]))


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('192.0.2.1', 1))       # TEST-NET-1; no packet is sent
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        s.close()


# /proc/net/if_inet6 flag bits we must not publish.
IFA_F_SECONDARY = 0x01      # also IFA_F_TEMPORARY: privacy address, rotates
IFA_F_DEPRECATED = 0x20     # still valid for existing flows, not for new ones
IFA_F_TENTATIVE = 0x40      # duplicate address detection has not finished


def interface_of(address):
    """Name of the interface holding an IPv4 address, or None.

    Used to keep the published address set to a single interface. On a
    multi-homed host, publishing every address the machine happens to have
    invites clients to try one they cannot route to, which shows up as a long
    stall rather than a clear failure.
    """
    import fcntl
    try:
        for _idx, name in socket.if_nameindex():
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                packed = fcntl.ioctl(s.fileno(), 0x8915,   # SIOCGIFADDR
                                     struct.pack('256s', name[:15].encode()))
                if socket.inet_ntoa(packed[20:24]) == address:
                    return name
            except OSError:
                continue
            finally:
                s.close()
    except (OSError, ImportError):
        pass
    return None


def global_ipv6(device=None):
    """Stable, globally scoped IPv6 addresses, optionally on one interface.

    Published alongside the IPv4 address so dual-stack clients can reach the
    queues over either family. Deliberately excluded:

      * link-local, which needs a scope id that a DNS-SD record cannot carry;
      * tentative and deprecated addresses, which are not usable for new
        connections;
      * privacy/temporary addresses, which rotate, so a client that caches one
        finds the queue unreachable days later.
    """
    out = []
    try:
        with open('/proc/net/if_inet6', encoding='ascii') as handle:
            for line in handle:
                parts = line.split()
                if len(parts) < 6:
                    continue
                raw, _idx, _plen, scope, flags, dev = parts[:6]
                if scope != '00' or dev == 'lo':          # 00 == global
                    continue
                if device is not None and dev != device:
                    continue
                bits = int(flags, 16)
                if bits & (IFA_F_SECONDARY | IFA_F_DEPRECATED | IFA_F_TENTATIVE):
                    continue
                out.append(socket.inet_ntop(socket.AF_INET6, bytes.fromhex(raw)))
    except OSError:
        return []
    return out


# ---------------------------------------------------------------------------
# document conversion
# ---------------------------------------------------------------------------
def _object_index(data):
    """Byte offset of every ``N 0 obj`` in the file.

    Deliberately simple. A file using cross-reference or object streams will
    not index fully, and the caller then gets None and converts -- which is the
    right answer, because an estimate we cannot make is not an estimate we
    should trust.
    """
    index = {}
    for m in re.finditer(rb'(?:^|[\r\n>\s])(\d+)\s+(\d+)\s+obj\b', data):
        index[int(m.group(1))] = m.end()
    return index


def _resolve(data, index, ref, depth=0):
    """Body of an indirect object, following one reference at a time."""
    if depth > 8:
        return b''
    m = re.match(rb'\s*(\d+)\s+\d+\s+R\b', ref)
    if not m:
        return ref
    start = index.get(int(m.group(1)))
    if start is None:
        return b''
    end = data.find(b'endobj', start)
    return _resolve(data, index, data[start:end if end > 0 else start + 4096],
                    depth + 1)


def _font_program_size(data, index, font_body):
    """Size in bytes of the font program behind a /Font object, or 0.

    Not the declared glyph count. A font declaring 65535 glyphs while drawing
    27 printed without trouble, so what a font DECLARES turns out not to matter;
    what it costs is the program itself plus the glyphs actually rendered.
    """
    body = font_body
    m = re.search(rb'/DescendantFonts\s*\[?\s*(\d+\s+\d+\s+R)', body)
    if m:
        body = _resolve(data, index, m.group(1))
    m = re.search(rb'/FontDescriptor\s+(\d+\s+\d+\s+R)', body)
    if not m:
        return 0
    descriptor = _resolve(data, index, m.group(1))
    m = re.search(rb'/FontFile2\s+(\d+)\s+0\s+R', descriptor)
    if not m:
        return 0
    start = index.get(int(m.group(1)))
    if start is None:
        return 0
    head_end = data.find(b'stream', start)
    if head_end < 0:
        return 0
    head = data[start:head_end]
    body_start = head_end + len(b'stream')
    while data[body_start:body_start + 1] in (b'\r', b'\n'):
        body_start += 1
    body_end = data.find(b'endstream', body_start)
    raw = data[body_start:body_end]
    if b'/FlateDecode' in head:
        raw = _inflate(raw)
    return len(raw)


MAX_INFLATE = 32 * 1024 * 1024      # enough for any real content stream
MAX_XOBJECT_DEPTH = 8               # form XObjects nest; cycles must not loop


def _inflate(raw):
    """Decompress, refusing to be a decompression bomb."""
    obj = zlib.decompressobj()
    out = obj.decompress(raw, MAX_INFLATE)
    if obj.unconsumed_tail:
        raise ValueError('stream expands beyond the inspection limit')
    return out


def _balanced_dict(data, start):
    """The << ... >> beginning at `start`, respecting nesting.

    A non-greedy regex stops at the first '>>', which is wrong the moment a
    dictionary contains another -- and resource dictionaries always do.
    """
    if data[start:start + 2] != b'<<':
        return b''
    depth, i = 0, start
    while i < len(data) - 1:
        pair = data[i:i + 2]
        if pair == b'<<':
            depth += 1
            i += 2
            continue
        if pair == b'>>':
            depth -= 1
            i += 2
            if depth == 0:
                return data[start:i]
            continue
        i += 1
    return b''


def _sub_dict(data, index, body, key):
    """Value of `key` in `body`, whether written inline or as a reference."""
    m = re.search(rb'/' + key + rb'\s*', body)
    if not m:
        return b''
    rest = body[m.end():]
    if rest[:2] == b'<<':
        return _balanced_dict(body, m.end())
    rm = re.match(rb'(\d+)\s+\d+\s+R', rest)
    if not rm:
        return b''
    resolved = _resolve(data, index, rm.group(0))
    start = resolved.find(b'<<')
    return _balanced_dict(resolved, start) if start >= 0 else resolved


class Unreadable(Exception):
    """A stream we could not inspect. Never treat that as "contains nothing"."""


def _stream_payload(data, index, ref):
    start = index.get(ref)
    if start is None:
        raise Unreadable('content stream not found')
    head_end = data.find(b'stream', start)
    if head_end < 0:
        raise Unreadable('content stream has no body')
    head = data[start:head_end]
    body_start = head_end + len(b'stream')
    while data[body_start:body_start + 1] in (b'\r', b'\n'):
        body_start += 1
    body_end = data.find(b'endstream', body_start)
    raw = data[body_start:body_end]
    if b'/FlateDecode' in head:
        try:
            raw = _inflate(raw)
        except (zlib.error, ValueError) as exc:
            # Could be corruption, could be a decompression bomb. Either way we
            # have not seen this page's glyphs and must not pretend otherwise.
            raise Unreadable(f'content stream: {exc}')
    return raw


def _walk_resources(data, index, resources, cache, seen, seen_fonts,
                    depth=0):
    """Fonts declared and glyphs drawn by a resource dictionary.

    Follows form XObjects. This is not a nicety: a PDF printed through a
    viewer typically arrives with the whole page wrapped in one, so the page's
    own resources name no fonts at all and everything that matters lives one
    level down. Missing that scores such a job as free, which is exactly
    backwards -- those are the jobs that fail.
    """
    font_bytes = 0
    drawn = set()
    if depth > MAX_XOBJECT_DEPTH:
        raise Unreadable('form XObjects nested too deeply')

    fonts = _sub_dict(data, index, resources, b'Font')
    for rm in re.finditer(rb'/[^\s/<>\[\]]+\s+(\d+)\s+\d+\s+R', fonts):
        num = int(rm.group(1))
        if num in seen_fonts:
            continue
        seen_fonts.add(num)
        if num not in cache:
            cache[num] = _font_program_size(data, index,
                                            _resolve(data, index, b'%d 0 R' % num))
        font_bytes += cache[num]

    xobjects = _sub_dict(data, index, resources, b'XObject')
    for rm in re.finditer(rb'/[^\s/<>\[\]]+\s+(\d+)\s+\d+\s+R', xobjects):
        num = int(rm.group(1))
        if num in seen:
            continue
        seen.add(num)
        body = _resolve(data, index, b'%d 0 R' % num)
        if b'/Subtype' in body and b'/Form' not in body:
            continue                       # an image carries no fonts
        drawn |= _glyphs_in(_stream_payload(data, index, num))
        inner = _sub_dict(data, index, body, b'Resources')
        if inner:
            sub_bytes, sub_drawn = _walk_resources(data, index, inner, cache,
                                                   seen, seen_fonts, depth + 1)
            font_bytes += sub_bytes
            drawn |= sub_drawn
    return font_bytes, drawn


def _glyphs_in(blob):
    """Distinct glyphs a content stream draws."""
    drawn = set()
    for hm in re.finditer(rb'<([0-9A-Fa-f]{4,})>', blob):
        h = hm.group(1)
        if len(h) % 4 == 0:
            for i in range(0, len(h), 4):
                drawn.add(h[i:i + 4])
    # Simple fonts show text as bytes rather than glyph ids. Counting distinct
    # bytes is coarse, but stops such a page being scored as drawing nothing.
    for sm in re.finditer(rb'\((?:\\.|[^\\()])*\)\s*Tj', blob):
        drawn.update(bytes([b]) for b in sm.group(0))
    return drawn


def estimate_font_cost(data):
    """Estimate the worst page's cost to the printer's font cache.

    The budget is measured PER PAGE, so the estimate is too. Summing a whole
    document over-states long ones badly, and over-stating is not harmless: it
    sends jobs down the conversion path, which inflates them, which is how a
    long document ends up too large for the printer to accept at all.

    Both terms are readable without rendering: how large each font program
    reachable from the page is, and how many distinct glyphs are drawn. What a
    font DECLARES is deliberately not counted; that model was falsified. Fitted
    against measured outcomes on a Color LaserJet Pro MFP M283fdw, where real
    browser jobs scored 434 to 471 and everything at 586 or above failed -- but
    later measurements falsified this model too, so the number is a diagnostic
    rather than a decision. See DIAGNOSING.md.

    Returns None when the file cannot be read confidently. The caller must
    treat that as "convert", never as "safe".
    """
    try:
        index = _object_index(data)
        if not index:
            return None

        pages = [m.start() for m in re.finditer(rb'/Type\s*/Page[^s]', data)]
        if not pages:
            return None
        if len(pages) > MAX_PAGES_INSPECTED:
            return None

        cache = {}
        worst = 0
        for pos in pages:
            obj_start = data.rfind(b'obj', 0, pos)
            end = data.find(b'endobj', pos)
            page = data[obj_start:end if end > 0 else pos + 8192]

            dict_start = page.find(b'<<')
            page_dict = (_balanced_dict(page, dict_start) if dict_start >= 0
                         else page)
            resources = _sub_dict(data, index, page_dict, b'Resources')

            seen, seen_fonts = set(), set()
            font_bytes, drawn = _walk_resources(data, index, resources, cache,
                                                seen, seen_fonts)

            refs = []
            cm = re.search(rb'/Contents\s+(?:(\d+)\s+\d+\s+R|\[([^\]]*)\])',
                           page_dict)
            if cm:
                refs = ([int(cm.group(1))] if cm.group(1) else
                        [int(x) for x in re.findall(rb'(\d+)\s+\d+\s+R',
                                                    cm.group(2) or b'')])
            if not refs:
                raise Unreadable('page contents not resolvable')
            for ref in refs:
                drawn |= _glyphs_in(_stream_payload(data, index, ref))

            worst = max(worst, len(drawn) + font_bytes // FONT_BYTE_UNIT)

        return worst
    except Unreadable as exc:
        log.debug('cannot estimate font cost (%s); will convert', exc)
        return None
    except Exception:
        return None


def sniff_format(data):
    """Identify what the converter handed back.

    Conversion normally returns a PDF, but a document whose outlined form would
    be too large for the printer to accept comes back as raster instead. The
    job's document-format has to follow, or the printer is told to read a
    bitmap as a PDF.
    """
    if data[:5] == b'%PDF-':
        return 'application/pdf'
    if data[:7] == b'UNIRAST':
        return 'image/urf'
    if data[:4] in (b'RaS2', b'RaS3'):
        return 'image/pwg-raster'
    if data[:4] == b'PCLm':
        return 'application/PCLm'
    return None


def normalise_pdf(data):
    """Return the document positioned so Ghostscript must read it as PDF.

    Ghostscript decides which language to interpret by looking for %PDF- at the
    start of a *line* near the beginning of the file, and treats anything else
    as PostScript. A file beginning "%!PS" with a %PDF- line later on, or one
    with %PDF- appearing mid-line, therefore looks like a PDF to a naive check
    while making gs run its full PostScript interpreter -- which is where the
    historical -dSAFER escapes live. For real PDF, gs 10.x uses a hardened C
    interpreter instead.

    So the choice of interpreter must not be left to the sender. Returning the
    data trimmed to start exactly at %PDF- forces the PDF path; returning None
    means this is not a PDF we should hand to gs at all, and the caller relays
    it untouched.
    """
    if data[:2] == b'%!':                       # declares itself PostScript
        return None
    window = data[:1024]
    i = window.find(b'%PDF-')
    while i >= 0:
        if i == 0 or window[i - 1] in (0x0a, 0x0d):
            return data[i:] if i else data
        i = window.find(b'%PDF-', i + 1)
    return None


def looks_like_pdf(data):
    return normalise_pdf(data) is not None


# ---------------------------------------------------------------------------
# Page placement
#
# A print path that imports a page and then fits it to the paper has to make
# two decisions -- where the imported page's own origin is, and where the fit
# puts it on the sheet -- and it is possible to make both and apply both. When
# that happens the document says two incompatible things about itself, and the
# printer believes the wrong one: content lands off the sheet, and a band down
# one edge is never printed at all.
#
# This has been seen from cups-filters' pdftopdf, which wraps an imported page
# in a form XObject using qpdf's idiom -- /BBox is one of the source page's
# boxes and /Matrix translates by that box's negated lower-left -- and then
# prepends a fit-to-printable-area transform to the form's content without
# resetting either. Nothing here keys on that, or on any producer string: the
# captured jobs carry /Producer (PDFium) because pdftopdf preserved the Info
# dictionary of its own input, so the producer names a program that had nothing
# to do with the geometry. The signature that matters is arithmetic.
# ---------------------------------------------------------------------------

# How close two placements have to be before they are called the same.
#
# The miss is not noise: it is the gap between two of the source page's own
# boxes, because the wrapper is built from one and the fit computed from the
# other. That gap is a property of the document. In the body of one book it is
# 0.55pt; in its front matter, where the trim sits differently inside the crop,
# it is 2.9pt. Files that merely resemble this shape miss by 6pt and upwards.
# So the threshold sits above what a page's own boxes differ by and below what
# a different placement costs -- and every other condition still has to hold.
PLACEMENT_TOLERANCE = 4.0
# Where a value is meant to be the same number written twice, it is.
EXACT_TOLERANCE = 0.01
# A job with more pages than this is not inspected. The check is cheap, but a
# document is attacker-supplied and a bound that exists is worth more than one
# that is argued to be unnecessary.
MAX_PLACEMENT_PAGES = 512

# Sheets recognised when neither the job ticket nor the printer has said what
# paper is in use. Written as the PWG names, which carry their own dimensions,
# so that there is one place in this file where a paper size is a number and
# it is media_size(). Both orientations are matched.
STANDARD_SHEETS = (
    'na_letter_8.5x11in', 'na_legal_8.5x14in', 'na_executive_7.25x10.5in',
    'iso_a4_210x297mm', 'iso_a5_148x210mm', 'iso_a3_297x420mm',
    'na_ledger_11x17in',
)

_TOKEN = re.compile(rb"""
      (?P<comment>%[^\r\n]*)
    | (?P<name>/[^\s/\[\]<>(){}%]*)
    | (?P<number>[-+]?(?:\d+\.\d*|\.\d+|\d+))
    | (?P<other>[\[\]<>(){}]|[^\s/\[\]<>(){}%]+)
""", re.X)


class NotPlaced(Exception):
    """This document is not the shape the repair knows how to reason about."""


def _tokens(blob, limit=None):
    """Operands and operators, in order. Comments are not tokens.

    Stops at the first delimiter that starts something this cannot read -- a
    string, a dictionary, an inline image. Every use here is a fixed opening
    sequence of operators, so meeting one of those means the answer is "no"
    rather than "look harder".
    """
    out = []
    for m in _TOKEN.finditer(blob):
        kind = m.lastgroup
        if kind == 'comment':
            continue
        text = m.group()
        if kind == 'other' and text in (b'[', b']', b'<', b'>', b'(', b')',
                                        b'{', b'}'):
            break
        out.append((kind, text))
        if limit is not None and len(out) >= limit:
            break
    return out


def _numbers(text):
    """Every number in a PDF array, in order. Returns None if any is not one."""
    body = text.strip()
    if body[:1] == b'[':
        body = body[1:-1] if body[-1:] == b']' else body[1:]
    out = []
    for word in body.split():
        try:
            out.append(float(word))
        except ValueError:
            return None
    return out


def _box(nums):
    """A rectangle as (x0, y0, x1, y1), normalised.

    7.9.5 allows any two diagonally opposite corners, so the numbers as written
    are not necessarily lower-left first, and arithmetic that assumes they are
    is arithmetic on a rectangle the file does not contain.
    """
    if not nums or len(nums) != 4:
        return None
    x0, y0, x1, y1 = nums
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _rect(x, y, w, h):
    """The `re` operator's rectangle. Negative width and height are legal."""
    return (min(x, x + w), min(y, y + h), max(x, x + w), max(y, y + h))


def _size(box):
    return (box[2] - box[0], box[3] - box[1])


def _near(a, b, tol):
    return abs(a - b) <= tol


def _boxes_near(a, b, tol):
    return all(_near(p, q, tol) for p, q in zip(a, b))


def _intersect(a, b):
    out = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return out if out[2] > out[0] and out[3] > out[1] else None


def _contains(outer, inner, tol=EXACT_TOLERANCE):
    return (inner[0] >= outer[0] - tol and inner[1] >= outer[1] - tol
            and inner[2] <= outer[2] + tol and inner[3] <= outer[3] + tol)


def _area(box):
    return (box[2] - box[0]) * (box[3] - box[1]) if box else 0.0


# Attributes a page inherits from its ancestors in the page tree
# (7.7.3, inheritance of page attributes).
# Reading MediaBox off the page object alone is wrong whenever it was written
# once on the /Pages node, which is the common way to write it.
_INHERITABLE = (b'Resources', b'MediaBox', b'CropBox', b'Rotate')


def _raw_value(body, key):
    """The bytes of `key`'s value in a dictionary, whatever kind it is."""
    m = re.search(rb'/' + key + rb'(?![A-Za-z0-9])\s*', body)
    if not m:
        return None
    rest = body[m.end():]
    if rest[:1] == b'[':
        depth, i = 0, 0
        while i < len(rest):
            if rest[i:i + 1] == b'[':
                depth += 1
            elif rest[i:i + 1] == b']':
                depth -= 1
                if depth == 0:
                    return rest[:i + 1]
            i += 1
        return None
    if rest[:2] == b'<<':
        return _balanced_dict(rest, 0) or None
    m = re.match(rb'\d+\s+\d+\s+R\b|/[^\s/\[\]<>(){}%]*|[-+]?[\d.]+|\w+', rest)
    return m.group() if m else None


def _pages(data, index):
    """Every page object, in document order, with inherited attributes.

    Yields (objnum, body, inherited) where `inherited` holds the attributes an
    ancestor supplied. Raises NotPlaced rather than guessing at anything it
    cannot follow.
    """
    root = None
    for num, start in index.items():
        end = data.find(b'endobj', start)
        body = data[start:end if end > 0 else start + 4096]
        if re.search(rb'/Type\s*/Catalog\b', body):
            root = _raw_value(body, b'Pages')
            break
    if root is None:
        raise NotPlaced('no catalogue')
    out = []

    def walk(ref, inherited, depth):
        if depth > 32 or len(out) > MAX_PLACEMENT_PAGES:
            raise NotPlaced('page tree too deep or too large')
        m = re.match(rb'(\d+)\s+\d+\s+R\b', ref.strip())
        if not m:
            raise NotPlaced('page tree holds something that is not a reference')
        num = int(m.group(1))
        start = index.get(num)
        if start is None:
            raise NotPlaced(f'object {num} is not in the file')
        end = data.find(b'endobj', start)
        body = data[start:end if end > 0 else start + 4096]
        here = dict(inherited)
        for key in _INHERITABLE:
            value = _raw_value(body, key)
            if value is not None:
                here[key] = value
        if re.search(rb'/Type\s*/Pages\b', body):
            kids = _raw_value(body, b'Kids')
            if kids is None:
                raise NotPlaced('a /Pages node with no /Kids')
            for kid in re.findall(rb'\d+\s+\d+\s+R', kids):
                walk(kid, here, depth + 1)
            return
        if not re.search(rb'/Type\s*/Page(?![a-zA-Z])', body):
            raise NotPlaced('page tree holds something that is not a page')
        out.append((num, body, here))

    walk(root, {}, 0)
    if not out:
        raise NotPlaced('no pages')
    return out


def _single_form_invocation(data, index, body, inherited):
    """The one form a page draws and nothing else, or None.

    The page's whole content has to be `q q [identity cm] /X Do Q Q`. Anything
    else -- a leading `0.1 w`, a watermark drawn afterwards, a second `Do` --
    means the page is not simply somebody else's page re-placed, and the
    reasoning below does not apply to it. A translation in that `cm` is
    refused too: it is a placement decision this cannot see the intent of, and
    the repair would silently drop it.
    """
    contents = _raw_value(body, b'Contents')
    if contents is None:
        return None
    refs = [int(n) for n in re.findall(rb'(\d+)\s+\d+\s+R', contents)]
    if len(refs) != 1:
        return None                      # an array of streams: not this shape
    try:
        stream = _stream_payload(data, index, refs[0])
    except Unreadable:
        return None
    want = [b'q', b'q', b'/X', b'Do', b'Q', b'Q']
    got = _tokens(stream, limit=16)
    words = [t for _, t in got]
    if words[:2] != [b'q', b'q']:
        return None
    rest = words[2:]
    if rest[:7] == [b'1', b'0', b'0', b'1', b'0', b'0', b'cm']:
        rest = rest[7:]
    if len(rest) != 4 or rest[1] != b'Do' or rest[2:] != [b'Q', b'Q']:
        return None
    if not rest[0].startswith(b'/'):
        return None
    name = rest[0]
    resources = inherited.get(b'Resources')
    if resources is None:
        return None
    if resources.strip().endswith(b'R'):
        resources = _resolve(data, index, resources)
        start = resources.find(b'<<')
        resources = _balanced_dict(resources, start) if start >= 0 else b''
    xobjects = _sub_dict(data, index, resources, b'XObject')
    if not xobjects:
        return None
    entries = re.findall(rb'(/[^\s/\[\]<>(){}%]+)\s+(\d+)\s+\d+\s+R', xobjects)
    if len(entries) != 1 or entries[0][0] != name:
        return None
    return int(entries[0][1])


def _leading_fit(stream):
    """The clip rectangle and uniform scale a fit-to-paper transform opens with.

    Returns (clip, scale, tx, ty). The clip is only established by the painting
    operator that follows `W`/`W*` (8.5.4), so that operator has to be there.
    """
    words = [t for _, t in _tokens(stream, limit=28)]
    # Any number of saves may come first. `q` pushes the graphics state and
    # moves nothing, and a page the client had rotated in the viewer arrives
    # with two of them rather than one -- which is not a reason to leave the
    # job alone.
    while words[:1] == [b'q']:
        words = words[1:]
    try:
        x, y, w, h = (float(v) for v in words[0:4])
    except (ValueError, IndexError):
        return None
    words = [b'q'] + words          # the reader below counts from the save
    if words[5:6] not in ([b're'],):
        return None
    if words[6:7] not in ([b'W'], [b'W*']):
        return None
    if words[7:8] != [b'n']:
        return None
    try:
        a, b, c, d, tx, ty = (float(v) for v in words[8:14])
    except (ValueError, IndexError):
        return None
    if words[14:15] != [b'cm']:
        return None
    # Uniform, positive, no rotation or skew. A flip or a rotation is a
    # placement this does not know how to undo, so it is not one to touch.
    if b != 0 or c != 0 or a <= 0 or not _near(a, d, 1e-9):
        return None
    return _rect(x, y, w, h), a, tx, ty


_MEDIA_NAME = re.compile(r'_([0-9.]+)x([0-9.]+)(in|mm)$')


def media_size(name):
    """A PWG 5101.1 self-describing media name as (width, height) in points.

    The name carries its own dimensions, so no table of paper sizes has to be
    right for this to work -- `na_letter_8.5x11in` and `iso_a4_210x297mm` say
    what they are. Ranges such as `custom_min_3x5in` parse too and are the
    caller's to ignore.
    """
    m = _MEDIA_NAME.search(name)
    if not m:
        return None
    try:
        w, h = float(m.group(1)), float(m.group(2))
    except ValueError:
        return None
    per = 72.0 if m.group(3) == 'in' else 72.0 / 25.4
    return (w * per, h * per) if w > 0 and h > 0 else None


def ticket_sheet(msg):
    """The sheet the client asked for, in points, or None if it did not say.

    `media` is a PWG 5101.1 self-describing name and carries its own
    dimensions, so no table of paper sizes has to be right for this to work.
    `media-col` carries them as hundredths of a millimetre.
    """
    for group in msg.groups:
        col = group.get('media-col') or []
        want = {}
        for i, item in enumerate(col):
            if item in (b'x-dimension', b'y-dimension') and i + 1 < len(col):
                value = col[i + 1]
                if isinstance(value, bytes) and len(value) == 4:
                    want[item] = int.from_bytes(value, 'big', signed=True)
        if len(want) == 2:
            x, y = want[b'x-dimension'], want[b'y-dimension']
            if x > 0 and y > 0:
                return (x * 72.0 / 2540.0, y * 72.0 / 2540.0)
    for group in msg.groups:
        for value in (group.get('media') or []):
            size = media_size(value.decode('utf-8', 'replace')
                              if isinstance(value, bytes) else str(value))
            if size is not None:
                return size
    return None


def _candidates(wanted, sheets):
    """Every sheet worth considering, in both orientations.

    The printer's own `media-supported` where it has been read, because that
    is the set of sizes paper can actually arrive in here -- and a smaller set
    is a set with fewer ways to be ambiguous. A page 792pt tall is Letter on
    this device because nothing it accepts is 792pt wide; against a list of
    every paper in the world it could as easily be Ledger turned sideways.
    """
    if wanted is not None:
        base = [wanted]
    elif sheets:
        base = list(sheets)
    else:
        base = [size for size in (media_size(n) for n in STANDARD_SHEETS)
                if size is not None]
    out = []
    for w, h in base:
        out.append((w, h))
        if not _near(w, h, EXACT_TOLERANCE):
            out.append((h, w))
    return out


def _sheet_by_height(top, wanted, sheets):
    """The one sheet that tall, or None if none is -- or if several are.

    Less is known here than when a rectangle is centred: a top-left placement
    fixes where the top edge falls and says nothing about the width. So the
    width is only believed when the height picks it out on its own.
    """
    found = [(w, h) for w, h in _candidates(wanted, sheets)
             if _near(h, top, PLACEMENT_TOLERANCE)]
    if not found:
        return None
    if any(not _near(w, found[0][0], PLACEMENT_TOLERANCE) for w, _ in found):
        return None                    # more than one width is that tall
    return found[0]


def _implied_sheet(clip, wanted, sheets):
    """The sheet a fit rectangle was computed for, or None and why not.

    Two placements have been measured off the wire, and they say different
    amounts. Where the scale was chosen to make the page fit, what it produced
    is centred, and doubling either margin gives the sheet -- both dimensions,
    from the file alone. Where the sender chose the scale instead, the result
    is placed at the top left: flush to the left edge with its top at the top
    of the sheet, overflowing or falling short as the scale dictates. That
    fixes the height and nothing else, so the width has to be recognised.

    Measured at three sizes, the top edge is the sheet's height exactly: 792
    on Letter, 841 on A4, 1008 on Legal.
    """
    width, height = clip[2] - clip[0], clip[3] - clip[1]
    if clip[0] >= -EXACT_TOLERANCE and clip[1] >= -EXACT_TOLERANCE:
        centred = _matched_sheet((2 * clip[0] + width, 2 * clip[1] + height),
                                 wanted, sheets)
        if centred is not None:
            return centred, 'centred on'
    if _near(clip[0], 0, EXACT_TOLERANCE):
        corner = _sheet_by_height(clip[3], wanted, sheets)
        if corner is not None:
            return corner, 'set into the top left of'
    return None, (f'the fit rectangle {width:.1f}x{height:.1f}pt at '
                  f'({clip[0]:.1f}, {clip[1]:.1f}) is not centred on, or set '
                  f'into the corner of, any sheet this printer takes')


def _matched_sheet(sheet, wanted, sheets):
    """The real sheet a derived one is, or None if it is not one.

    The derived numbers come from doubling a margin, so they carry whatever
    rounding the producer wrote; A4 arrives as 595x841 rather than
    595.276x841.89. What goes back into the file is the size paper actually
    comes in, not the arithmetic that recognised it.

    `wanted` is None whenever the job did not say, which is the ordinary case
    rather than an edge one: a client that opens with Create-Job states its
    media there, and the Send-Document carrying the pages repeats nothing --
    all four jobs captured off the wire were like that. This proxy holds no
    per-job state to remember it with, so on that path a sheet is believed only
    if it is a size paper comes in.
    """
    for w, h in _candidates(wanted, sheets):
        if (_near(sheet[0], w, PLACEMENT_TOLERANCE)
                and _near(sheet[1], h, PLACEMENT_TOLERANCE)):
            return (w, h)
    return None


def _page_plan(data, index, num, body, inherited, wanted, used_forms, sheets):
    """What to rewrite on one page, or a reason not to.

    Returns (plan, None) or (None, reason). `plan` carries every number the
    repair and the check afterwards need, so neither has to parse anything a
    second time and reach a different answer.
    """
    # The shape first, and quietly. Every guard below this reports itself,
    # because past this point the page IS somebody else's page re-placed and a
    # near miss is evidence worth keeping; a page that was never that shape is
    # simply an ordinary page and saying so about each one would bury the
    # reports that matter.
    form_num = _single_form_invocation(data, index, body, inherited)
    if form_num is None:
        return None, None               # not this shape at all: stay quiet
    if form_num in used_forms:
        return None, 'the same form is drawn by more than one page'
    start = index.get(form_num)
    if start is None:
        return None, 'the form is not in the file'
    end = data.find(b'endobj', start)
    form = data[start:end if end > 0 else start + 4096]
    if not re.search(rb'/Subtype\s*/Form\b', form):
        return None, None
    bbox = _box(_numbers(_raw_value(form, b'BBox') or b''))
    matrix = _numbers(_raw_value(form, b'Matrix') or b'')
    if bbox is None or matrix is None or len(matrix) != 6:
        return None, None
    a, b, c, d, mx, my = matrix
    if (a, b, c, d) != (1.0, 0.0, 0.0, 1.0):
        return None, None               # not a pure translation
    if _near(mx, 0, EXACT_TOLERANCE) and _near(my, 0, EXACT_TOLERANCE):
        return None, None               # nothing was normalised away
    # The import idiom: /Matrix undoes /BBox's own origin. From here on the
    # page is one somebody else's page re-placed, and a report is owed whether
    # or not it turns out to be repairable.
    if not (_near(mx, -bbox[0], EXACT_TOLERANCE)
            and _near(my, -bbox[1], EXACT_TOLERANCE)):
        return None, None

    rotate = inherited.get(b'Rotate')
    if rotate is not None and rotate.strip() != b'0':
        # Rotation is applied to the whole composed page, so a repair that set
        # the page to the sheet would deliver the sheet turned on its side.
        return None, 'the page is rotated'
    if _raw_value(body, b'UserUnit') is not None:
        return None, 'the page sets /UserUnit'
    annots = _raw_value(body, b'Annots')
    if annots is not None and annots.strip() not in (b'[]', b'[ ]'):
        # /Rect is in default user space and does not follow the content, so
        # moving the content under an annotation misregisters it (12.5.2).
        return None, 'the page carries annotations'
    media = _box(_numbers(inherited.get(b'MediaBox') or b''))
    if media is None or _size(media)[0] <= 0 or _size(media)[1] <= 0:
        return None, 'no usable /MediaBox'
    crop_box = _box(_numbers(inherited.get(b'CropBox') or b''))
    if crop_box is not None and not _boxes_near(crop_box, media,
                                                EXACT_TOLERANCE):
        # CropBox is what clips (14.11.2, page boundaries). One that differs
        # from MediaBox is a second placement decision, and undoing only the
        # ones understood here would leave the page clipped by the one that
        # is not.
        return None, 'the page has a /CropBox of its own'

    try:
        stream = _stream_payload(data, index, form_num)
    except Unreadable:
        return None, 'the form content could not be read'
    fit = _leading_fit(stream)
    if fit is None:
        return None, 'the form does not open with a fit transform'
    clip, scale, tx, ty = fit

    # The discriminator. If /BBox is in the space the content was in BEFORE the
    # fit, then pushing it through the fit lands it on the fit's own clip --
    # which is exactly the mistake, stated as an equation. A file whose /BBox
    # is in the space it claims to be in misses this by tens to hundreds of
    # points.
    imaged = (scale * bbox[0] + tx, scale * bbox[1] + ty,
              scale * bbox[2] + tx, scale * bbox[3] + ty)
    error = max(abs(p - q) for p, q in zip(imaged, clip))
    if error > PLACEMENT_TOLERANCE:
        return None, (f'the form /BBox is in its own space '
                      f'(off by {error:.1f}pt)')
    if not _boxes_near(_size(media) + _size(media), _size(bbox) + _size(bbox),
                       EXACT_TOLERANCE):
        return None, 'the page is not the size of the form /BBox'
    # Where a fit is centred it is centred in the printable area, strictly,
    # not on the sheet -- the same thing only while the hardware margins are
    # symmetric. They are on the printer this was measured against, which
    # advertises the same 4.23mm on all four edges; on a printer with a deeper
    # bottom margin, as many inkjets have, neither placement is recognised and
    # the job is left alone. That is a job not repaired rather than a job
    # repaired wrongly, so it stays this way until there is such a printer
    # here to measure.
    sheet, how = _implied_sheet(clip, wanted, sheets)
    if sheet is None:
        return None, how
    if _boxes_near(_size(media) + _size(media), sheet + sheet,
                   PLACEMENT_TOLERANCE):
        return None, None               # already the right size: nothing wrong
    return {'page': num, 'form': form_num, 'media': media, 'crop': crop_box,
            'bbox': bbox, 'matrix': (mx, my), 'clip': clip, 'scale': scale,
            'sheet': sheet, 'error': error, 'how': how}, None


def plan_placement(data, msg, sheets=()):
    """Every page that needs re-placing, or why none does.

    Returns (plans, notes). `notes` holds a line for each page that was the
    import idiom and was still not repaired -- the near misses are the evidence
    worth having, so they are reported rather than dropped.
    """
    # Where the file's last cross-reference section is a stream rather than a
    # table, the objects it indexes may be inside an object stream, which is
    # not byte-addressable -- the rewrite could not reach them and would
    # silently do nothing. Asked precisely, by looking at what `startxref`
    # points at, rather than by scanning the whole file for the bytes
    # "/Type /ObjStm": those turn up inside compressed streams by chance, and
    # declining a file for a coincidence is a repair not made for no reason.
    last = re.search(rb'startxref\s+(\d+)\s*%%EOF\s*$', data)
    if not last:
        raise NotPlaced('no startxref at the end of the file')
    if data[int(last.group(1)):int(last.group(1)) + 4] != b'xref':
        raise NotPlaced('the file uses a cross-reference stream')
    index = _object_index(data)
    if not index:
        raise NotPlaced('no objects could be indexed')
    wanted = ticket_sheet(msg) if msg is not None else None
    pages = _pages(data, index)
    plans, notes, used = [], [], set()
    for num, body, inherited in pages:
        plan, why = _page_plan(data, index, num, body, inherited, wanted, used,
                               sheets)
        if plan is not None:
            used.add(plan['form'])
            plans.append(plan)
        elif why:
            notes.append(f'page object {num}: {why}')
    if not plans:
        return [], notes
    if len(plans) != len(pages):
        # All or nothing. A file where only some pages match is a file this
        # does not understand, and half a repair is the worst of both.
        notes.append(f'{len(plans)} of {len(pages)} pages matched; '
                     f'a mixed document is left alone')
        return [], notes
    sheets = {(round(p['sheet'][0], 1), round(p['sheet'][1], 1)) for p in plans}
    if len(sheets) != 1:
        notes.append('the pages imply different sheets')
        return [], notes
    return plans, notes


def _trailer(data):
    i = data.rfind(b'trailer')
    if i < 0:
        raise NotPlaced('no trailer: not a plain cross-reference file')
    j = data.find(b'<<', i)
    out = _balanced_dict(data, j) if j >= 0 else b''
    if not out:
        raise NotPlaced('unterminated trailer')
    return out


def _incremental_update(data, replacements):
    """Append new copies of whole objects, leaving every original byte alone.

    An object is the smallest thing a cross-reference table can address, so a
    replacement is the whole object; and appending means the file we hand on
    still contains, byte for byte, the file we were given.
    """
    old = _trailer(data)
    m = re.search(rb'startxref\s+(\d+)\s*%%EOF\s*$', data)
    if not m:
        raise NotPlaced('no startxref at the end of the file')
    root = _raw_value(old, b'Root')
    size = _raw_value(old, b'Size')
    if root is None or size is None:
        raise NotPlaced('the trailer names no /Root or /Size')
    out = bytearray(data)
    if not out.endswith(b'\n'):
        out += b'\n'
    offsets = {}
    for num in sorted(replacements):
        offsets[num] = len(out)
        out += b'%d 0 obj\n' % num + replacements[num].strip() + b'\nendobj\n'
    at = len(out)
    out += b'xref\n'
    nums = sorted(offsets)
    runs, run = [], [nums[0]]
    for n in nums[1:]:
        if n == run[-1] + 1:
            run.append(n)
        else:
            runs.append(run)
            run = [n]
    runs.append(run)
    for run in runs:
        out += b'%d %d\n' % (run[0], len(run))
        for n in run:
            out += b'%010d 00000 n \n' % offsets[n]
    parts = [b'/Size ' + size, b'/Root ' + root, b'/Prev %d' % int(m.group(1))]
    for key in (b'Info', b'ID', b'Encrypt'):
        value = _raw_value(old, key)
        if value is not None:
            parts.append(b'/' + key + b' ' + value)
    out += (b'trailer\n<< ' + b' '.join(parts) + b' >>\nstartxref\n%d\n%%%%EOF\n'
            % at)
    return bytes(out)


def _fmt(value):
    """A number written the way PDF wants it: no exponent, no trailing zeros."""
    text = f'{value:.5f}'.rstrip('0').rstrip('.')
    return (text or '0').encode()


def _write_box(body, key, box, add_if_missing):
    """Set one rectangle in a dictionary body, adding the key if asked."""
    written = (b'/' + key + b' [ ' + b' '.join(_fmt(v) for v in box) + b' ]')
    m = re.search(rb'/' + key + rb'(?![A-Za-z0-9])\s*\[[^\]]*\]', body)
    if m:
        return body[:m.start()] + written + body[m.end():]
    if not add_if_missing:
        return body
    at = body.find(b'<<')
    if at < 0:
        raise NotPlaced(f'no dictionary to write /{key.decode()} into')
    return body[:at + 2] + b' ' + written + body[at + 2:]


def _visible(bbox, clip, page, offset):
    """The part of the form's own space that reaches paper.

    Everything that decides this is a rectangle: the form's /BBox and the clip
    the content opens with, both in form space, and the page box, which is in
    user space and so arrives here shifted by the form's /Matrix. Intersecting
    them is exact, which is worth more than sampling it with a renderer -- and
    this daemon has no renderer to sample it with, conversion being another
    unit's job entirely.
    """
    shifted = (page[0] - offset[0], page[1] - offset[1],
               page[2] - offset[0], page[3] - offset[1])
    both = _intersect(bbox, clip)
    return _intersect(both, shifted) if both else None


def repair_placement(data, msg, sheets=()):
    """Put every re-placed page back where its own producer meant to put it.

    Returns (document, note, notes). `document` is the original unless every
    check below passed, because a job that prints the old way beats one that
    prints a new way nobody has looked at.
    """
    plans, notes = plan_placement(data, msg, sheets)
    if not plans:
        return data, None, notes
    sheet = plans[0]['sheet']
    box = (0.0, 0.0, sheet[0], sheet[1])
    replacements, index = {}, _object_index(data)
    for plan in plans:
        start = index[plan['page']]
        end = data.find(b'endobj', start)
        body = data[start:end]
        body = _write_box(body, b'MediaBox', box, add_if_missing=True)
        if plan['crop'] is not None:
            body = _write_box(body, b'CropBox', box, add_if_missing=False)
        replacements[plan['page']] = body
        start = index[plan['form']]
        end = data.find(b'endobj', start)
        form = data[start:end]
        # /BBox becomes the producer's own clip rather than the whole sheet.
        # The two render identically, because the clip is inside the sheet --
        # but this way nothing the form can paint escapes the region its
        # producer already chose, whatever the rest of the stream does with
        # q and Q. The no-reveal property stops being an argument about the
        # content and becomes a property of the file.
        form = _write_box(form, b'BBox', plan['clip'], add_if_missing=False)
        # Any residue between /Matrix and /BBox's corner was a placement
        # somebody meant; it is kept rather than rounded away.
        residual = (plan['matrix'][0] + plan['bbox'][0],
                    plan['matrix'][1] + plan['bbox'][1])
        written = (b'/Matrix [ 1 0 0 1 ' + _fmt(residual[0]) + b' '
                   + _fmt(residual[1]) + b' ]')
        m = re.search(rb'/Matrix(?![A-Za-z0-9])\s*\[[^\]]*\]', form)
        if not m:
            raise NotPlaced('the form lost its /Matrix')
        replacements[plan['form']] = form[:m.start()] + written + form[m.end():]
        plan['residual'] = residual

    out = _incremental_update(data, replacements)

    # Everything from here is the check that this did not make the job worse.
    # It runs on the bytes about to be sent, not on the intention behind them.
    if not out.startswith(data):
        return data, None, notes + ['the rewrite did not leave the original '
                                    'bytes intact']
    for plan in plans:
        before = _visible(plan['bbox'], plan['clip'], plan['media'],
                          plan['matrix'])
        after = _visible(plan['clip'], plan['clip'], box, plan['residual'])
        if after is None:
            return data, None, notes + ['the repaired page would show nothing']
        if before is not None and not _contains(after, before):
            return data, None, notes + ['the repaired page would lose part of '
                                        'what prints today']
        if _area(after) <= _area(before) + 1.0:
            return data, None, notes + ['the repair would recover nothing']
        if not _contains(box, plan['clip']):
            return data, None, notes + ['the repaired content would still run '
                                        'off the sheet']
    try:
        again, _ = plan_placement(out, msg, sheets)
    except NotPlaced as exc:
        return data, None, notes + [f'the repaired document no longer parses '
                                    f'({exc})']
    if again:
        return data, None, notes + ['the repair did not settle']

    first = plans[0]
    note = (f'{len(plans)} page(s) placed off the sheet by their own producer; '
            f'page box {_size(first["media"])[0]:.0f}x'
            f'{_size(first["media"])[1]:.0f}pt restored to the '
            f'{sheet[0]:.0f}x{sheet[1]:.0f}pt sheet its content was '
            f'{first["how"]}, moving it {abs(first["matrix"][0]):.0f}pt right '
            f'and {abs(first["matrix"][1]):.0f}pt up (/BBox off by '
            f'{first["error"]:.2f}pt)')
    return out, note, notes


def report_placement(cfg, queue, msg, data, fmt, note, notes, would=None):
    """Mail what was found, whether or not anything was changed.

    A document that reaches this code at all is one whose producer made two
    placement decisions and applied both. That is rare enough to be worth a
    message every time -- both when it was repaired, so the repair can be
    checked against the sheet that comes out, and when it was not, because a
    near miss is a sample of a shape nobody has seen yet.
    """
    if not cfg.alerter:
        return
    name = queue.name if queue else 'a queue'
    group = msg.operation() if msg is not None else None
    job = (group.get_str('job-name') if group else None) or '(unnamed)'
    lines = [f'A job on {name} was placed on the sheet by its sender in a way',
             'that needed looking at.',
             '',
             f'  job          {job}',
             f'  format       {fmt or "unknown"}',
             f'  bytes        {len(data)}',
             f'  media asked  {ticket_sheet(msg) or "not stated by the client"}',
             '']
    if note:
        lines += ['  REPAIRED', f'    {note}', '',
                  '  The page went to the printer re-placed. Compare the sheet',
                  '  with what the client previewed: they should now agree. If',
                  '  they do not, set page-geometry=raw on the printer URI and',
                  '  keep the attached document.']
    elif would:
        lines += ['  WOULD BE REPAIRED', f'    {would}', '',
                  '  Nothing was changed: this printer is set to',
                  '  page-geometry=detect, which looks and reports and leaves',
                  '  the document alone. Set page-geometry=repair to act on',
                  '  it.']
    else:
        lines += ['  LEFT ALONE',
                  '    The document has the shape a misplaced page has, and',
                  '    one of the checks said no. It went to the printer',
                  '    exactly as it arrived.']
    for line in notes:
        lines.append(f'    - {line}')
    lines += ['', 'What this is:', '',
              '  A print path that imports a page and then fits it to the',
              '  paper can end up applying both placements at once. The page',
              '  then declares one size while its content was arranged for',
              '  another, and the printer believes the declaration.',
              '  See ippfix(8), page-geometry, and DIAGNOSING.md.', '']
    lines += ['The document itself:', '']
    try:
        lines += ['  ' + line for line in describe_document(data, fmt)]
    except Exception:                        # a report must not fail on this
        lines += ['  (could not be described)']
    parts = []
    if cfg.archive:
        parts.append((f'{queue.slug if queue else "job"}-placement.pdf',
                      'application/pdf', data))
    else:
        lines += ['', '  --archive is off, so the document could not be',
                  '  attached. Turning it on keeps the next one.']
    verdict = 'repaired' if note else ('detected' if would else 'left alone')
    cfg.alerter.send(f'ippfix: page placement {verdict} on {name}',
                     '\n'.join(lines) + '\n', parts)


def place_pages(cfg, queue, msg, data, fmt):
    """Put a misplaced page back, or hand the document on untouched.

    Returns (document, note). The note is None whenever nothing was changed,
    which is every job but the rare one -- and the rare one is reported.
    """
    if queue is not None and queue.page_geometry == 'raw':
        return data, None
    payload = normalise_pdf(data)
    if payload is None:
        return data, None
    try:
        out, note, notes = repair_placement(payload, msg,
                                            queue.media if queue else ())
    except NotPlaced:
        # Not a file this can reason about -- an object-stream PDF, or one with
        # no plain trailer. Silent on purpose: that describes a great many
        # ordinary documents, and a report about each would bury the ones that
        # mean something.
        return data, None
    except Exception:
        # The document came from somebody else. A bug in reading it must cost
        # the job nothing.
        log.exception('page placement could not be checked; job relayed as is')
        return data, None
    if note is None and not notes:
        return data, None
    watching = queue is not None and queue.page_geometry == 'detect'
    name = queue.name if queue else 'job'
    if note:
        log.info('%s: %s%s', name, 'would be repaired, but page-geometry is '
                 'detect: ' if watching else '', note)
    for line in notes:
        log.info('%s: page placement left alone: %s', name, line)
    report_placement(cfg, queue, msg, data, fmt,
                     None if watching else note, notes,
                     would=note if watching else None)
    return (out, note) if note and not watching else (data, None)


# ---------------------------------------------------------------------------
# Page forms
#
# A browser that prints through Skia wraps a whole page in one form XObject
# and draws it through a scaling matrix -- typically /BBox [0 0 6120 7920]
# invoked as "q 0.1 0 0 0.1 0 0 cm /R12 Do Q", so the content is authored at
# ten times the sheet and shrunk on the way out. It is legal, it renders
# correctly everywhere that matters, and at least one printer cannot do it.
#
# Measured on a Color LaserJet Pro MFP M283fdw: such a page is accepted, a
# sheet is marked, job-state comes back completed, and what comes out is
# correct for the first third and then falls apart -- text truncated
# mid-string, content drawn in the wrong place, a stray vector across the
# sheet, the remainder blank, and the damage in a colour the document never
# mentions. The same bytes produced black damage on one run and blue on
# another, so the colour is uninitialised state rather than a misparse.
#
# It is not volume: a job from the same source with 1.5 MB content streams per
# page, half again as many fills and three times the curves, prints perfectly.
# It is not the transparency group the form carries, and it is not the
# even-odd fills: removing each in turn changed nothing. Unwrapping the form
# fixes it completely, which is also the shape of every page from that source
# that printed.
#
# So this undoes the wrapper. It is not a rewrite of anybody's content: the
# operators are the same operators in the same order, moved from a form into
# the page that invoked it once and did nothing else, and evaluated against
# the same resources they were written against. Nothing in the existing
# defences catches the failure it avoids -- the size guard is off unless a
# device is measured to enforce a limit, the raster retry waits for a rejection
# that never comes, and the page-counter check asks whether a sheet was marked,
# which it was.


def _form_stream(data, index, ref):
    """The decoded bytes of the stream object `ref` names, or None."""
    m = re.match(rb'\s*(\d+)\s+\d+\s+R\b', ref or b'')
    if not m:
        return None, None
    num = int(m.group(1))
    start = index.get(num)
    if start is None:
        return None, None
    head_end = data.find(b'stream', start)
    obj_end = data.find(b'endobj', start)
    if head_end < 0 or (0 <= obj_end < head_end):
        return None, num
    head = data[start:head_end]
    body = head_end + len(b'stream')
    while data[body:body + 1] in (b'\r', b'\n'):
        body += 1
    raw = data[body:data.find(b'endstream', body)]
    try:
        return (_inflate(raw) if b'/FlateDecode' in head else raw), num
    except Exception:
        return None, num


# A page whose entire content is one scaled form invocation, and nothing else.
_ONLY_A_FORM = re.compile(
    rb'\A\s*(?:q\s+)?'
    rb'(?:(?P<cm>[-\d.]+(?:\s+[-\d.]+){5})\s+cm\s+)?'
    rb'/(?P<name>[A-Za-z0-9#_.\-]+)\s+Do\s*'
    rb'(?:Q\s*)?\Z')


def unwrap_page_forms(data):
    """Draw each page's content directly rather than through a form XObject.

    Returns (document, note). The note is None when nothing was changed, which
    is almost every document.
    """
    index = _object_index(data)
    if not index:
        raise NotPlaced('no plain objects to index')
    replacements = {}
    unwrapped = 0
    for num, body, inherited in _pages(data, index):
        content, content_num = _form_stream(
            data, index, _raw_value(body, b'Contents'))
        if content is None or content_num is None:
            continue
        shape = _ONLY_A_FORM.match(content)
        if not shape:
            continue
        resources = _raw_value(body, b'Resources') or inherited.get(b'Resources')
        if resources is None:
            continue
        resources = _resolve(data, index, resources)
        xobjects = _raw_value(resources, b'XObject')
        if xobjects is None:
            continue
        xobjects = _resolve(data, index, xobjects)
        want = b'/' + shape.group('name')
        m = re.search(re.escape(want) + rb'(?![A-Za-z0-9])\s*(\d+\s+\d+\s+R)',
                      xobjects)
        if not m:
            continue
        form_ref = m.group(1)
        form_num = int(form_ref.split()[0])
        start = index.get(form_num)
        if start is None:
            continue
        head = data[start:data.find(b'stream', start)]
        if not re.search(rb'/Subtype\s*/Form\b', head):
            continue
        # One page, one use. A form drawn more than once is shared, and
        # inlining it would duplicate it rather than simplify it.
        if len(re.findall(rb'(?<![\d])' + str(form_num).encode() + rb'\s+0\s+R\b',
                          data)) != 1:
            continue
        form_content, _ = _form_stream(data, index, form_ref)
        if form_content is None:
            continue
        # The content is evaluated against the form's own resources, because
        # that is what it was written against. The page's resources described
        # nothing but the form itself.
        form_resources = _raw_value(head, b'Resources')
        if form_resources is None:
            form_resources = _raw_value(resources, b'XObject') and None
        if form_resources is None:
            continue
        matrix = _raw_value(head, b'Matrix')
        if matrix is not None and not re.fullmatch(
                rb'\[\s*1\s+0\s+0\s+1\s+0\s+0\s*\]', matrix.strip()):
            continue                     # a form matrix we would have to fold in
        cm = shape.group('cm')
        inlined = b'q\n'
        if cm:
            inlined += cm + b' cm\n'
        inlined += form_content
        if not inlined.endswith(b'\n'):
            inlined += b'\n'
        inlined += b'Q\n'
        packed = zlib.compress(inlined, 9)
        replacements[content_num] = (
            b'<</Filter/FlateDecode/Length %d>>\nstream\n' % len(packed)
            + packed + b'\nendstream')
        page = re.sub(rb'/Resources\s*' + re.escape(resources),
                      b'/Resources ' + form_resources, body, count=1)
        if page == body:
            page = re.sub(rb'/Resources\s*\d+\s+\d+\s+R',
                          b'/Resources ' + form_resources, body, count=1)
        if page == body:
            continue
        replacements[num] = page
        unwrapped += 1
    if not unwrapped:
        return data, None
    sheets = 'page' if unwrapped == 1 else 'pages'
    return (_incremental_update(data, replacements),
            f'{unwrapped} {sheets} drawn directly instead of through a '
            f'full-page form XObject, which this printer renders only partly')


def flatten_page_forms(cfg, queue, data):
    """Unwrap page forms, or hand the document on untouched."""
    if queue is not None and queue.page_forms == 'keep':
        return data, None
    payload = normalise_pdf(data)
    if payload is None:
        return data, None
    try:
        out, note = unwrap_page_forms(payload)
    except NotPlaced:
        return data, None
    except Exception:
        # The document came from somebody else. A bug in reading it must cost
        # the job nothing.
        log.exception('page forms could not be checked; job relayed as is')
        return data, None
    if note is None:
        return data, None
    log.info('%s: %s', queue.name if queue else 'job', note)
    return out, note


def archive_document(cfg, queue, job_name, fmt, data, note):
    """Keep a copy of a job as it arrived, for diagnosing a failure.

    This writes users' documents to disk, so it is off by default and the
    directory is created private to the service account. It exists because
    the failure being worked around is silent and content-dependent: without
    the document that provoked it there is very little to go on.

    Turn it off again once the question is answered.

    Returns the path written, so that a job which then fails to print can be
    reported with the document that provoked it attached.
    """
    if not cfg.archive:
        return None
    try:
        os.makedirs(cfg.archive, mode=0o700, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        safe = re.sub(r'[^A-Za-z0-9._-]', '_', (job_name or 'job'))[:48]
        ext = 'pdf' if looks_like_pdf(data) else 'bin'
        base = os.path.join(cfg.archive, f'{stamp}-{queue.name}-{safe}')
        path = f'{base}.{ext}'
        n = 1
        while os.path.exists(path):
            path = f'{base}.{n}.{ext}'
            n += 1
        os.chmod(cfg.archive, 0o700)      # exist_ok= does not fix an old mode
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        fd = os.open(f'{path}.txt', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as handle:
            # job-name is attacker controlled; repr() keeps a newline in it
            # from forging further lines in this file.
            handle.write(f'queue: {queue.name}\nprinter: {queue.host}\n'
                         f'job-name: {job_name!r}\ndocument-format: {fmt!r}\n'
                         f'bytes: {len(data)}\nconversion: {note}\n')
        prune_archive(cfg)
        log.debug('archived %s', path)
        return path
    except OSError as exc:
        log.warning('could not archive job: %s', exc)
        return None


def prune_archive(cfg):
    """Keep the archive bounded so a forgotten flag cannot fill the disk.

    Three bounds, and they are not interchangeable.

    **Age is the everyday one.** What makes an archive safe is that it empties
    itself whether or not anybody remembers it: a copy of somebody's document
    should stop existing because time passed, not because enough other people
    printed to push it out. It is the bound that holds when nothing happens.

    **Count keeps the directory a manageable size**, which matters for reading
    it rather than for safety.

    **Total size is the backstop**, for when something has gone wrong that the
    other two do not describe -- a burst of very large jobs, a clock that
    jumped. A hundred files of unbounded size is not a bound.

    Oldest first in every case, and the sidecar goes with the document.
    """
    def drop(path):
        for victim in (path, path + '.txt'):
            try:
                os.remove(victim)
            except OSError:
                pass

    try:
        entries = [os.path.join(cfg.archive, name)
                   for name in os.listdir(cfg.archive)
                   if not name.endswith('.txt')]
        entries.sort(key=os.path.getmtime)

        if cfg.archive_max_age:
            stale = time.time() - cfg.archive_max_age
            keep = []
            for path in entries:
                try:
                    old_enough = os.path.getmtime(path) < stale
                except OSError:
                    continue
                if old_enough:
                    drop(path)
                else:
                    keep.append(path)
            entries = keep

        for path in entries[:max(0, len(entries) - cfg.archive_max)]:
            drop(path)
        entries = entries[max(0, len(entries) - cfg.archive_max):]

        total = 0
        for path in reversed(entries):          # newest first
            try:
                total += os.path.getsize(path)
            except OSError:
                continue
            if total > cfg.archive_max_bytes:
                drop(path)
    except OSError:
        pass


def sweep_archive(cfg, every=3600):
    """Apply the archive's bounds on a clock, not only when a job arrives.

    Pruning on write alone means a proxy nobody prints to keeps whatever it
    last collected for as long as it runs -- which is exactly the case an age
    limit exists for. A directory listing an hour costs nothing.
    """
    def run():
        while True:
            time.sleep(every)
            try:
                prune_archive(cfg)
            except Exception as exc:            # a sweep must not end the run
                log.error('while pruning the archive: %s', exc)

    threading.Thread(target=run, daemon=True, name='archive-sweep').start()


MAX_CONVERTED = 256 * 1024 * 1024   # outlining inflates; bound it anyway


# ---------------------------------------------------------------------------
# Watching what the printer actually did with a job.
#
# The failures this proxy exists for are silent: the printer accepts the job,
# reports it completed, and marks nothing. Everything above it repeats that
# success, so nobody finds out. Outlining prevents one such fault, but not the
# others -- and a fault that reports success is invisible to a fallback that
# triggers on rejection.
#
# So the job is followed to its terminal state and judged on what the printer
# says it marked, not on whether the request succeeded. IPP reports this
# itself: a job that completes having marked nothing gives
# job-impressions-completed = 0, which is exactly what a lost job looks like.
# No SNMP and no extra protocol is needed.
#
# This is off unless an address is configured, because on a printer that does
# not report impressions honestly it would cry wolf on every job.
# ---------------------------------------------------------------------------

ALERT_TERMINAL = {7: 'canceled', 8: 'aborted', 9: 'completed'}


class Alerter:
    """Rate-limited delivery of 'that job did not print' reports."""

    def __init__(self, address, max_per_hour, sender=None, spool=None):
        host = socket.getfqdn()
        self.address = address if '@' in address else f'{address}@{host}'
        self.max_per_hour = max_per_hour
        self.spool = spool
        # From: is the recipient. An address that was configured to receive
        # these is known to route and known to be deliverable, which is more
        # than can be said for ippfix@ plus whatever this host calls itself --
        # a name that is frequently internal, and which turns a bounce or a
        # reply into a second thing that goes missing silently.
        self.sender = sender or self.address
        self.sent = []                      # monotonic timestamps
        self.suppressed = 0
        self.lock = threading.Lock()

    def _allow(self):
        """How many were suppressed before this one, or None to stay silent."""
        now = time.monotonic()
        with self.lock:
            self.sent = [t for t in self.sent if now - t < 3600]
            if len(self.sent) >= self.max_per_hour:
                self.suppressed += 1
                return None
            self.sent.append(now)
            held, self.suppressed = self.suppressed, 0
        # Returned rather than stashed on self: several watcher threads can be
        # in here at once, and a count attached to the wrong message is a number
        # somebody would believe.
        return held

    def send(self, subject, body, attachments=()):
        held = self._allow()
        if held is None:
            log.warning('alert suppressed (%d in the last hour already): %s',
                        self.max_per_hour, subject)
            return
        if held:
            body += (f'\n{held} further alert(s) were suppressed by the rate '
                     f'limit before this one. Raise --alert-max-per-hour, or '
                     f'treat the rate itself as the finding.\n')
        host = socket.getfqdn()
        to = self.address
        message = email.message.EmailMessage()
        message['From'] = f'ippfix <{self.sender}>'
        message['To'] = to
        message['Subject'] = subject
        message['Date'] = email.utils.formatdate(localtime=True)
        message['Message-ID'] = email.utils.make_msgid(domain=host)
        message['Auto-Submitted'] = 'auto-generated'
        message.set_content(body)
        for name, mimetype, payload in attachments:
            maintype, _, subtype = mimetype.partition('/')
            message.add_attachment(payload, maintype=maintype,
                                   subtype=subtype or 'octet-stream',
                                   filename=name)
        raw = message.as_bytes()

        # Handing the message to a spool directory rather than to sendmail(1).
        # This daemon is the most exposed thing here, and delivery needs the
        # mail group -- which would also grant it the mail system's credential
        # file. A separate unit picks messages up, exactly as document
        # conversion is a separate unit for the same reason.
        if self.spool:
            try:
                os.makedirs(self.spool, mode=0o700, exist_ok=True)
                path = os.path.join(
                    self.spool, f'{int(time.time())}-{os.getpid()}-{id(raw):x}.mail')
                fd = os.open(path + '.part',
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(raw)
                os.rename(path + '.part', path)   # appears complete or not at all
                log.info('alert queued for %s: %s', to, subject)
                return
            except OSError as exc:
                log.error('could not queue the alert (%s)', exc)

        # No spool: running by hand, or an install that has no helper. Try to
        # deliver directly, which works wherever this is not confined.
        try:
            proc = subprocess.run(
                ['/usr/sbin/sendmail', '-f', self.sender, '-t', '-i'],
                input=raw, capture_output=True, timeout=60)
            if proc.returncode == 0:
                log.info('alert sent to %s: %s', to, subject)
                return
            log.error('sendmail refused the alert (%s); logging it instead',
                      proc.stderr.decode('utf-8', 'replace').strip()[:200])
        except (OSError, subprocess.SubprocessError) as exc:
            log.error('could not send the alert (%s); logging it instead', exc)
        # Losing the report is worse than the noise of printing it.
        for line in body.splitlines():
            log.error('  %s', line)


def describe_document(data, fmt):
    """Structural facts about a document, for a report.

    Deliberately no text and no images: this goes in an email, and the point is
    to make a fault reproducible, not to copy what somebody printed.

    `fmt` is what the client called it, which is not necessarily what these
    bytes are: a job the converter rasterised is handed over as raster while
    the client's own request still says application/pdf. The bytes decide, and
    `fmt` is the fallback for bytes nothing recognises -- a report that called
    a raster stream a PDF sent the next person looking for a PDF fault that
    was never there.
    """
    actual = sniff_format(data) or fmt
    out = [f'format: {actual}'
           + ('' if actual == fmt or not fmt else f' (client said {fmt})'),
           f'size: {len(data):,} bytes',
           # The first half of the digest, said to be the first half. It was
           # labelled sha256 while being 32 characters long, which is the
           # length of an MD5 and reads as one.
           f'sha256 (first 32 of 64): '
           f'{hashlib.sha256(data).hexdigest()[:32]}']
    if not data.startswith(b'%PDF-'):
        return out
    out.append(f'pdf version: {data[:8].decode("latin1", "replace")}')
    blobs = [data]
    for m in re.finditer(rb'/Type\s*/ObjStm.*?stream\r?\n', data, re.S):
        e = data.find(b'endstream', m.end())
        if e < 0:
            continue
        try:
            blobs.append(zlib.decompress(data[m.end():e].rstrip(b'\r\n')))
        except Exception:
            pass
    joined = b'\n'.join(blobs)

    prod = re.search(rb'/Producer\s*\(([^)]{0,120})\)', joined)
    if prod:
        out.append('producer: '
                   + prod.group(1).decode('latin1', 'replace'))
    fonts = {}
    for tag in (b'FontFile', b'FontFile2', b'FontFile3'):
        n = len(re.findall(b'/' + tag + rb'[^\d]', joined))
        if n:
            fonts[tag.decode()] = n
    out.append('embedded font programs: '
               + (', '.join(f'{k}={v}' for k, v in fonts.items()) or 'none'))
    for label, pat in (('shading types', rb'/ShadingType\s*(\d+)'),
                       ('pattern types', rb'/PatternType\s*(\d+)'),
                       ('function types', rb'/FunctionType\s*(\d+)')):
        found = sorted({int(x) for x in re.findall(pat, joined)})
        if found:
            out.append(f'{label}: {found}')
    for label, pat in (('transparency groups', rb'/S\s*/Transparency'),
                       ('soft masks', rb'/SMask\s*<<'),
                       ('images', rb'/Subtype\s*/Image')):
        n = len(re.findall(pat, joined))
        if n:
            out.append(f'{label}: {n}')
    return out


# RFC 8011 printer-state. Three numbers nobody remembers, in a report meant to
# be read once, quickly, by somebody who has just been told printing is broken.
PRINTER_STATES = {3: 'idle', 4: 'processing', 5: 'stopped'}

PRINTER_FACTS = (
    'printer-make-and-model', 'printer-firmware-string-version',
    'printer-state', 'printer-state-reasons', 'printer-state-message',
    'printer-up-time', 'printer-alert', 'printer-alert-description',
    'marker-names', 'marker-levels', 'marker-types',
)


def clamp_supply_levels(group):
    """Stop a printer that says "almost empty" from also saying "empty".

    A supply level below the printer's own `marker-low-levels` mark is the
    printer calling that cartridge empty. Some firmware reports exactly that
    while, in the same message, warning only of *low* toner, staying idle and
    continuing to accept jobs. The M283fdw this proxy was built for has read 0%
    on all three colour supplies for months while printing perfectly well.

    That contradiction is not academic. A client that reads the reason keeps
    working; a client that believes the number decides three cartridges are
    empty and refuses to submit anything at all. It is why the same printer
    prints from ChromeOS and returns "printer error" on Android, with the
    proxy never seeing so much as a Validate-Job.

    So where the printer contradicts itself, believe the half it is acting on.
    A level it would call empty is reported as the lowest level it would not,
    which is its own low-water mark. Nothing here is invented: the client still
    sees a low supply, still sees the warning, and the number it sees is still
    the printer's. The moment the printer says a supply is genuinely empty it
    has stopped contradicting itself, and the real levels go through untouched.

    Returns a description of what was corrected, or None if nothing was.
    """
    levels = group.get('marker-levels')
    lows = group.get('marker-low-levels')
    if not levels or not lows or len(levels) != len(lows):
        return None
    # An explicit empty condition is the printer agreeing with its own gauge.
    # Believe it. RFC 8011 spells these `...-empty-warning`/`-error`, so the
    # stem is what matters, not the severity.
    reasons = [r.decode('utf-8', 'replace').lower()
               for r in (group.get('printer-state-reasons') or [])]
    if any('empty' in r for r in reasons):
        return None
    try:
        have = [int.from_bytes(v, 'big', signed=True) for v in levels]
        marks = [int.from_bytes(v, 'big', signed=True) for v in lows]
    except (TypeError, ValueError):
        return None
    names = [n.decode('utf-8', 'replace')
             for n in (group.get('marker-names') or [])]

    fixed, corrected = [], []
    for i, (level, mark) in enumerate(zip(have, marks)):
        # A negative level is "unknown" (RFC 8011 uses -1, -2 and -3). A
        # printer admitting it does not know is not contradicting itself, and
        # a mark outside 1..100 is not a threshold worth trusting either.
        if 0 <= level < mark <= 100:
            fixed.append(mark)
            corrected.append(names[i] if i < len(names) else f'supply {i + 1}')
        else:
            fixed.append(level)
    if not corrected:
        return None
    group.replace('marker-levels', ipp.TAG_INTEGER, [ipp.i32(v) for v in fixed])
    return (f"{', '.join(corrected)} reported below the printer's own low mark "
            f"while it warns only of low toner; reported at that mark instead, "
            f"so clients do not read the supply as empty")


def printer_snapshot(queue, timeout=20):
    """What the printer says about itself, right after a job went wrong.

    Worth having in the report because several of these are alternative
    explanations for a page that came out blank -- a cartridge at zero prints
    nothing and blames nobody -- and because firmware version is the first
    thing anyone asks when a fault is model specific.
    """
    try:
        req = ipp.new_request(0x000B, 3, queue.upstream_uri())
        req.operation().replace('requested-attributes', ipp.TAG_KEYWORD,
                                list(PRINTER_FACTS))
        status, raw = upstream_ipp(queue, ipp.serialize(req), timeout)
        if status != 200:
            raise OSError(f'HTTP {status}')
        group = ipp.parse(raw).group(ipp.PRINTER_ATTRS)
        if group is None:
            raise ValueError('no printer attributes')
    except Exception as exc:
        return [f'(the printer did not answer: {exc})']

    out = []
    for name in PRINTER_FACTS:
        values = group.get(name)
        if not values:
            continue
        shown = []
        for v in values:
            if len(v) == 4 and name.endswith(('-state', '-levels', '-time')):
                n = struct.unpack('>i', v)[0]
                shown.append(f'{n} ({PRINTER_STATES[n]})'
                             if name == 'printer-state' and n in PRINTER_STATES
                             else str(n))
            else:
                # Collapse whitespace. Printers put newlines in status strings
                # -- an HP M430 answers its console text as "Bereitschafts-\n
                # modus ein" -- and this goes into a mailed report where a line
                # break would forge a line of it.
                shown.append(' '.join(
                    v.decode('utf-8', 'replace').replace('\x00', '').split()
                )[:120])
        text = ', '.join(x for x in shown if x)
        if text:
            out.append(f'{name}: {text}')
    return out or ['(the printer answered, but said nothing useful)']


def gather_evidence(cfg, archived, data, note, budget):
    """Attach what somebody would need to reproduce this, within a size limit.

    Two documents matter and they are not the same one: what the client sent,
    and what this proxy handed the printer. A fault that survives conversion is
    a different bug from one that conversion introduced, and only having both
    tells them apart. The original is only available when --archive is on;
    without it the report can describe the document but not hand it over.

    Attachments go out raw so they can be fed straight back to the tools the
    report names. Compression is a fallback used to make something fit, not a
    default: a gzipped PDF is one more step between a report and an answer.
    """
    def attach(name, payload):
        nonlocal budget
        if len(payload) <= budget:
            budget -= len(payload)
            kind = 'application/pdf' if payload.startswith(b'%PDF-') \
                else 'application/octet-stream'
            return (name, kind, payload), f'{name} ({len(payload):,} bytes)'
        squeezed = gzip.compress(payload, 6)
        if len(squeezed) <= budget:
            budget -= len(squeezed)
            return ((name + '.gz', 'application/gzip', squeezed),
                    f'{name}.gz ({len(squeezed):,} bytes, '
                    f'{len(payload):,} uncompressed)')
        return None, (f'{name} NOT attached: {len(payload):,} bytes exceeds '
                      f'--alert-max-attachment')

    original = None
    if archived:
        try:
            with open(archived, 'rb') as fh:
                original = fh.read()
        except OSError as exc:
            log.warning('could not read %s back for the report: %s',
                        archived, exc)

    stem = os.path.basename(archived) if archived else 'document'
    stem = re.sub(r'\.(pdf|bin)$', '', stem)
    parts, lines = [], []
    if original is None:
        lines.append('  nothing from the client: '
                     + ('--archive is off, so the document as it arrived was '
                        'not kept' if not cfg.archive else
                        'the archived copy could not be read back'))
    elif original == data:
        part, said = attach(f'{stem}.pdf' if original.startswith(b'%PDF-')
                            else f'{stem}.bin', original)
        lines.append('  ' + said + '  -- sent to the printer unchanged')
        if part:
            parts.append(part)
    else:
        part, said = attach(f'{stem}-as-sent-by-client.pdf'
                            if original.startswith(b'%PDF-')
                            else f'{stem}-as-sent-by-client.bin', original)
        lines.append('  ' + said + '  -- what the client sent')
        if part:
            parts.append(part)

    if original is None or original != data:
        ext = 'pdf' if data.startswith(b'%PDF-') else 'bin'
        part, said = attach(f'{stem}-as-given-to-printer.{ext}', data)
        lines.append('  ' + said + '  -- what this proxy handed the printer'
                     + (f' ({note})' if note else ''))
        if part:
            parts.append(part)
    return parts, lines


# ---------------------------------------------------------------------------
# The printer's own page counter.
#
# job-impressions-completed comes from the same firmware that just claimed to
# have printed a job it did not print. The RFC 3805 page counter comes from the
# marking engine, which is a different subsystem and much harder to lie with:
# it is the number the meter reads and the number a service contract bills on.
# When the two disagree, the page counter is the one to believe.
#
# It is not free of doubt either. Some printers do not answer SNMP; some answer
# this OID with something else entirely; some reset it when a cartridge is
# replaced. So it is checked before it is trusted, and it is checked again on
# every job -- see PageCounter, which can revoke its own trust.
# ---------------------------------------------------------------------------
OID_PAGE_COUNT = '1.3.6.1.2.1.43.10.2.1.4.1.1'      # prtMarkerLifeCount
OID_COUNTER_UNIT = '1.3.6.1.2.1.43.10.2.1.3.1.1'    # prtMarkerCounterUnit

# prtMarkerCounterUnit, RFC 3805. Only two of the legal values describe
# something comparable with job-impressions-completed. The rest -- characters,
# lines, micrometres, feet -- are correct answers to this OID and useless ones
# here, and asking is much better than assuming: the printer says outright
# whether its counter can be read as a page count.
COUNTER_UNITS = {7: 'impressions', 8: 'sheets'}

COUNTER32 = 1 << 32
# A single job that moves the counter by more than this is not counting pages.
# Real jobs are bounded by the paper in the tray; a byte counter, a timer or an
# uptime is not. Deliberately generous: a busy shared printer can advance a
# long way between two readings through nobody's fault, because this proxy is
# not the only way to print. That is why a large jump is treated as evidence
# about the OID rather than about the job.
MAX_PLAUSIBLE_JUMP = 20000
# One job whose impressions never reached the page counter is the finding this
# signal exists to surface. Three of them means the instrument is broken, not
# the printer.
FROZEN_LIMIT = 3
# Consecutive unanswered reads before giving up on a printer that answered once.
MISS_LIMIT = 3
# Let the engine finish marking before reading the counter again. A job reaches
# job-state=completed slightly before the last sheet is counted.
SETTLE = 8


# ---------------------------------------------------------------------------
# Relaying SNMP to the printer.
#
# The printer often sits where clients cannot reach it -- that is why this
# proxy exists -- which also puts its status information out of reach. The
# supply levels and state that a print client actually uses already travel over
# IPP and are relayed with everything else; this covers the rest, for a person
# with snmpget who wants the page counter or the console text.
#
# What it will not do is the point of it:
#
#   * GET and GETNEXT only. GETBULK is refused, because max-repetitions is the
#     knob that turns a small request into a large reply, and that is what
#     makes an open SNMP responder useful for reflection. GET and GETNEXT
#     answer one varbind each, so the reply is about the size of the request.
#   * SET is refused. The Printer MIB has writable objects, including a reset.
#   * Only inside a small list of subtrees, checked on the way out as well as
#     on the way in: a GETNEXT at the end of a subtree walks into the next one,
#     and the answer is dropped rather than relayed.
#   * Rate limited per source and overall, and over the limit it answers
#     nothing at all. Answering is the amplification; refusing costs a packet.
#
# None of that defends against somebody on the path, and none of it needs to:
# a printer that answers SNMP on a LAN is already in that position. What this
# does avoid is putting the printer in front of a *wider* audience than the
# administrator chose, which is the one thing the proxy changes.
# ---------------------------------------------------------------------------
RELAY_SUBTREES = (
    '1.3.6.1.2.1.1.',          # system: sysDescr, sysName, sysUpTime
    '1.3.6.1.2.1.25.3.2.',     # hrDeviceTable
    '1.3.6.1.2.1.25.3.5.',     # hrPrinterTable: status and detected errors
    '1.3.6.1.2.1.43.',         # the Printer MIB, RFC 3805
)
RELAY_PDUS = (snmp.GET, snmp.GETNEXT)
RELAY_MAX_VARBINDS = 8         # snmpget takes several; nothing legitimate needs more
RELAY_TIMEOUT = 2              # the forward blocks this loop; keep it short


def client_ip(peer):
    """The source address of a datagram, as somebody would write it.

    A dual-stack socket reports an IPv4 peer as ::ffff:10.0.0.1, which is the
    same host by a name that does not match an IPv4 network in --snmp-allow and
    does not match what an administrator typed. Unmap it once, here, so both
    the filter and the log see the address the operator is thinking of.
    """
    ip = peer[0]
    try:
        # Only IPv6Address carries ipv4_mapped; an address that is already v4
        # has nothing to unmap.
        mapped = getattr(ipaddress.ip_address(ip), 'ipv4_mapped', None)
    except ValueError:
        return ip
    return str(mapped) if mapped else ip


def in_allowlist(oid):
    return any(oid.startswith(t) or oid == t.rstrip('.')
               for t in RELAY_SUBTREES)


class TokenBucket:
    """Rate limit with a burst allowance, in the smallest form that works."""

    def __init__(self, rate, burst):
        self.rate = float(rate)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.when = time.monotonic()

    def take(self):
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.when) * self.rate)
        self.when = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class SnmpRelay:
    """A read-only SNMP window onto one printer."""

    PER_SOURCE_RATE, PER_SOURCE_BURST = 5, 10
    OVERALL_RATE, OVERALL_BURST = 20, 40
    MAX_SOURCES = 512          # bounded: one packet per spoofed source otherwise
    SOURCE_IDLE = 300

    def __init__(self, queue, allow=()):
        self.queue = queue
        self.allow = list(allow)
        self.overall = TokenBucket(self.OVERALL_RATE, self.OVERALL_BURST)
        self.sources = {}
        self.lock = threading.Lock()
        self.refused = 0
        self.relayed = 0

    def permitted_source(self, ip):
        if not self.allow:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.allow)

    def allowed_rate(self, ip):
        """Both buckets, and neither is allowed to grow without bound."""
        with self.lock:
            if not self.overall.take():
                return False
            now = time.monotonic()
            if len(self.sources) > self.MAX_SOURCES:
                for key, (bucket, seen) in list(self.sources.items()):
                    if now - seen > self.SOURCE_IDLE:
                        del self.sources[key]
                if len(self.sources) > self.MAX_SOURCES:
                    # Still full: somebody is walking source addresses. Serve
                    # only the sources already known rather than evicting one
                    # of them to make room for the flood.
                    if ip not in self.sources:
                        return False
            bucket, _seen = self.sources.get(
                ip, (TokenBucket(self.PER_SOURCE_RATE, self.PER_SOURCE_BURST), 0))
            self.sources[ip] = (bucket, now)
            return bucket.take()

    def acceptable(self, msg):
        """Whether this request may be put to the printer at all."""
        if msg.version not in (snmp.V1, snmp.V2C):
            return 'version %s' % msg.version
        if msg.pdu_type not in RELAY_PDUS:
            return snmp.PDU_NAMES.get(msg.pdu_type, hex(msg.pdu_type))
        if not msg.varbinds or len(msg.varbinds) > RELAY_MAX_VARBINDS:
            return '%d varbinds' % len(msg.varbinds)
        for oid in msg.oids:
            if not in_allowlist(oid):
                return 'oid %s' % oid
        return None

    def forward(self, packet):
        """Put the client's datagram to the printer, verbatim.

        Verbatim on purpose. Re-encoding would mean writing an encoder whose
        bugs are reachable from the network, to gain nothing: the bytes are
        already a valid request for exactly what was asked, and the policy
        decision was made from the parse, not from the re-encoding.
        """
        sock = socket.socket(socket.AF_INET6 if ':' in self.queue.host
                             else socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(RELAY_TIMEOUT)
        try:
            sock.connect((self.queue.host, 161))
            sock.send(packet)
            return sock.recv(snmp.MAX_DATAGRAM)
        except OSError:
            return None
        finally:
            sock.close()

    def handle(self, packet, peer):
        """One datagram in, at most one datagram out."""
        ip = client_ip(peer)
        if not self.permitted_source(ip):
            return None
        try:
            msg = snmp.parse(packet)
        except snmp.SnmpError as exc:
            log.debug('snmp relay: unparseable request from %s (%s)', ip, exc)
            return None
        refusal = self.acceptable(msg)
        if refusal:
            self.refused += 1
            log.info('snmp relay: refused %s from %s', refusal, ip)
            return None
        if not self.allowed_rate(ip):
            self.refused += 1
            return None

        reply = self.forward(packet)
        if reply is None:
            return None
        try:
            parsed = snmp.parse(reply)
        except snmp.SnmpError:
            return None
        if parsed.request_id != msg.request_id:
            return None
        # A GETNEXT at the end of a subtree answers with the next object in the
        # printer's MIB, which is outside what this agreed to serve. Drop it:
        # the walk stops at the boundary, which is what a boundary is for.
        for oid in parsed.oids:
            if not in_allowlist(oid):
                log.debug('snmp relay: not relaying %s, outside the allowlist',
                          oid)
                return None
        self.relayed += 1
        return reply

    def serve(self, sock):
        """Read datagrams until the socket goes away."""
        log.info('snmp relay: answering for %s on behalf of %s',
                 self.queue.name, self.queue.host)
        while True:
            try:
                packet, peer = sock.recvfrom(snmp.MAX_DATAGRAM)
            except OSError as exc:
                log.warning('snmp relay: stopped (%s)', exc)
                return
            try:
                reply = self.handle(packet, peer)
                if reply is not None:
                    sock.sendto(reply, peer)
            except Exception as exc:
                # One bad datagram must never take the relay down with it.
                log.error('snmp relay: while answering %s: %s', peer[0], exc)


WILDCARD_BINDS = ('::', '0.0.0.0', '')


def bound_address(sock):
    """The address a socket is listening on, or None if it is the wildcard.

    This is how a listener is matched to a printer. Asking the socket beats any
    naming convention: whatever the administrator called the unit, the address
    it actually bound is the thing that has to agree with the configuration.
    """
    try:
        addr = sock.getsockname()[0]
    except OSError:
        return None
    if addr in WILDCARD_BINDS:
        return None
    return client_ip((addr,))


def choose_relay_queue(queues, address=None):
    """Which printer a listener speaks for, or None with a reason.

    SNMP carries nothing that names a printer -- no virtual hosts, no
    equivalent of an HTTP Host header -- so one listener can only ever speak
    for one of them, and a monitoring system silently reading the wrong
    printer's page counter is worse than one that reads nothing.

    Which leaves addresses. A host with an alias per printer can run a listener
    per address, and then the address does the naming that the protocol will
    not. That is what `?snmp-relay=ADDRESS` configures, and it is the only way
    to serve several printers at once.
    """
    if address is not None:
        named = [q for q in queues if q.snmp_relay == address]
        if len(named) == 1:
            return named[0], None
        if named:
            return None, (f'{len(named)} printers claim the listener on '
                          f'{address}')
        return None, (f'nothing is listening for a printer on {address}; add '
                      f'"?snmp-relay={address}" to the URI of the printer it '
                      f'should answer for')

    # The wildcard listener. Printers that named an address are served by their
    # own listener and must not also be served by this one.
    unbound = [q for q in queues if not isinstance(q.snmp_relay, str)]
    marked = [q for q in unbound if q.snmp_relay is True]
    if len(marked) > 1:
        return None, 'several printers are marked "?snmp-relay=on"'
    if marked:
        return marked[0], None
    eligible = [q for q in unbound if q.snmp_relay is None]
    if len(eligible) == 1:
        return eligible[0], None
    if not eligible:
        return None, 'no printer is left for it'
    return None, (f'{len(eligible)} printers share this listener and SNMP '
                  f'cannot say which one a request is for. Mark one with '
                  f'"?snmp-relay=on", or give each its own address with '
                  f'"?snmp-relay=ADDRESS" and a socket unit bound to it')


def start_snmp_relays(cfg, socks):
    """Serve SNMP on each listener systemd passed, for the printer it names."""
    if not socks:
        return []
    if cfg.no_snmp_relay:
        log.info('snmp relay: disabled by --no-snmp-relay; the %d socket(s) '
                 'systemd passed will not be answered', len(socks))
        return []
    queues = list(cfg.queues.values())
    started = []
    for sock in socks:
        address = bound_address(sock)
        where = address or 'every address'
        queue, why = choose_relay_queue(queues, address)
        if queue is None:
            # Loud: the socket is open, so somebody meant this to work, and a
            # relay that is listening but answering nothing looks identical
            # from outside to one that is simply slow.
            log.error('snmp relay: NOT answering on %s -- %s', where, why)
            continue
        # A printer that does not answer SNMP has nothing to relay, and
        # standing up a responder for it would add a reflector to the network
        # in exchange for errors.
        if snmp.get(queue.host, OID_PAGE_COUNT, queue.community,
                    timeout=3) is None:
            log.info('snmp relay: not answering on %s -- %s does not answer '
                     'SNMP itself', where, queue.name)
            continue
        relay = SnmpRelay(queue, cfg.snmp_allow)
        threading.Thread(target=relay.serve, args=(sock,), daemon=True,
                         name=f'snmp-relay-{queue.slug}').start()
        started.append(relay)

    # A printer configured for an address nobody is listening on is a setting
    # that looks applied and is not.
    listening = {bound_address(s) for s in socks}
    for queue in queues:
        if isinstance(queue.snmp_relay, str) and queue.snmp_relay not in listening:
            log.error('snmp relay: %s expects a listener on %s and none was '
                      'passed. Add a socket unit with '
                      '"ListenDatagram=%s:161".',
                      queue.name, queue.snmp_relay, queue.snmp_relay)
    return started


def plural(n, word):
    return f'{n} {word}' if n == 1 else f'{n} {word}s'


class PageCounter:
    """The page counter for one printer, and a running opinion of it.

    Two levels of confidence, because they carry different consequences:

      trusted -- the printer answers, and says its counter counts impressions
                 or sheets. Enough to print the numbers in a report.
      proven  -- the counter has been seen to move in step with a job that
                 printed. Enough to let it contradict the printer's own job
                 accounting and raise an alert of its own.

    Nothing is persisted. Trust is established from what the printer states
    about itself, which is available immediately and does not need a history,
    and is revoked from behaviour, which does. That way this is useful on the
    first job after a restart without keeping a state file to go stale.
    """

    def __init__(self, queue, community='public', enabled=True):
        self.queue = queue
        self.community = community
        self.enabled = enabled
        self.unit = None
        self.probed = False
        self.moved = False           # seen to advance in step with a job
        self.misses = 0
        self.frozen = 0
        self.backwards = 0
        self.reason = None           # why it was switched off, if it was
        self.lock = threading.Lock()

    # -- state ------------------------------------------------------------
    @property
    def trusted(self):
        return self.enabled and self.probed and self.unit in COUNTER_UNITS

    @property
    def proven(self):
        return self.trusted and self.moved

    def disable(self, reason):
        """Stop using the counter, and say so where somebody will see it.

        Loudly, and once. A signal that silently degrades to nothing is worse
        than one that was never there: reports keep arriving, one of their
        arguments quietly stops meaning anything, and nobody knows which.
        """
        if not self.enabled:
            return
        self.enabled = False
        self.reason = reason
        log.error('%s: DISABLING the SNMP page-counter cross-check -- %s. '
                  'Reports will no longer corroborate impressions against the '
                  'printer\'s own counter. Silence this with '
                  '"?page-counter=off" on the printer URI once you have '
                  'decided it is expected.', self.queue.name, reason)

    # -- reading ----------------------------------------------------------
    def read(self, timeout=5):
        if not self.enabled:
            return None
        return snmp.get(self.queue.host, OID_PAGE_COUNT, self.community,
                        timeout=timeout)

    def probe(self, timeout=5):
        """Ask once whether this printer has a counter worth reading."""
        with self.lock:
            if self.probed or not self.enabled:
                return
            value = self.read(timeout)
            if value is None:
                self.enabled = False
                self.reason = 'the printer does not answer SNMP'
                log.info('%s: no SNMP page counter (%s); reports will rely on '
                         'the printer\'s own job accounting alone',
                         self.queue.name, self.reason)
                return
            if not isinstance(value, int):
                self.probed = True
                self.disable(f'the page-counter OID returned {value!r}, '
                             f'which is not a number')
                return
            unit = snmp.get(self.queue.host, OID_COUNTER_UNIT, self.community,
                            timeout=timeout)
            self.unit = unit if isinstance(unit, int) else None
            self.probed = True
            if self.unit not in COUNTER_UNITS:
                self.disable(f'the printer counts in units {self.unit!r}, '
                             f'which cannot be compared with impressions')
                return
            log.info('%s: SNMP page counter at %d %s', self.queue.name,
                     value, COUNTER_UNITS[self.unit])

    # -- judging ----------------------------------------------------------
    def delta(self, before, after):
        """How far the counter moved, or None if the move makes no sense."""
        if before is None or after is None:
            return None
        step = after - before
        if step >= 0:
            return step
        # Counter32 wrapping is legitimate and looks like a huge drop. A small
        # drop is not a wrap: it is a reset, which some printers do when a
        # cartridge is replaced, and which invalidates this reading but not
        # necessarily the counter.
        if before > COUNTER32 - MAX_PLAUSIBLE_JUMP:
            return step + COUNTER32
        return None

    def assess(self, before, after, impressions):
        """Judge one finished job, and the counter along with it.

        Called for every job that is followed, not only for failing ones: the
        counter can only earn or lose trust from jobs that worked.

        Returns (lines, contradicted) -- report text, and whether the counter
        says this job did not print despite the printer saying it did.
        """
        with self.lock:
            return self._assess(before, after, impressions)

    def _assess(self, before, after, impressions):
        # Snapshot before anything below can revoke it. Otherwise a job that
        # both contradicts the counter and exhausts its credibility reports
        # "not yet corroborated" about a counter that was corroborated right
        # up until this line.
        was_proven = self.proven
        if not self.enabled:
            why = self.reason or 'switched off'
            return [f'page counter: not used ({why})'], False
        if before is None or after is None:
            self.misses += 1
            if self.misses >= MISS_LIMIT:
                self.disable('the printer stopped answering SNMP')
            return ['page counter: could not be read for this job'], False
        self.misses = 0

        moved = self.delta(before, after)
        if moved is None:
            self.backwards += 1
            if self.backwards >= 2:
                self.disable(f'the counter went backwards more than once '
                             f'({before} then {after})')
            else:
                log.warning('%s: the page counter went backwards, %d then %d. '
                            'A cartridge change or a service reset does this; '
                            'once is not enough to stop believing it.',
                            self.queue.name, before, after)
            return [f'page counter: {before} then {after} -- went backwards, '
                    f'so this job cannot be judged by it'], False

        if moved > MAX_PLAUSIBLE_JUMP:
            self.disable(f'the counter jumped by {moved:,} during one job, '
                         f'which is not a page count')
            return [f'page counter: jumped {moved:,} ({before} to {after})'],\
                False

        unit = COUNTER_UNITS.get(self.unit, 'units')
        line = f'page counter: {before} to {after} ({moved:+d} {unit})'
        contradicted = False
        if impressions:
            if moved:
                self.moved = True       # the instrument works; now it counts
                self.frozen = 0
            else:
                self.frozen += 1
                if was_proven:
                    contradicted = True
                    line += (f'  -- the job reported {plural(impressions, "impression")}'
                             ' and the counter did not move at all')
                if self.frozen >= FROZEN_LIMIT:
                    # Having decided the instrument is broken, do not also act
                    # on its last reading.
                    contradicted = False
                    self.disable(
                        f'{self.frozen} jobs reported impressions without '
                        f'moving the counter, so it is not tracking this '
                        f'printer\'s output. ANY EARLIER REPORT THAT BLAMED '
                        f'THIS COUNTER WAS PROBABLY WRONG')
        elif moved:
            line += '  -- something was marked, though not necessarily this job'
        else:
            line += '  -- nothing was marked, by the printer\'s own count'
        if not was_proven:
            line += ('\n  (not yet corroborated: the counter has not been seen '
                     'to move for a job that printed)')
        return [line], contradicted


# Reasons a printer gives when it took a job and then threw it away because
# it could not read the document. RFC 8011 spells the first two; the third is
# what a device says when it recognised the format and would not take it.
#
# This is not the same failure as a refusal at submission time. There the
# printer answers an error and no job exists, which is what
# rasterise_after_refusal() handles inside the client's own request. Here the
# printer answers success, tells the client its job was accepted, and only then
# discards it -- so by the time anyone finds out, the client has been told the
# job is on its way and nothing more will be sent on its behalf unless this
# proxy sends it.
FORMAT_REFUSED = ('document-format-error', 'document-unprintable-error',
                  'unsupported-document-format')


def already_marked(impressions, before, after):
    """What shows the printer already put something in the tray, or None.

    Asked before a document is sent again, because these faults are often per
    page: a printer can render fourteen pages, meet something it cannot read on
    the fifteenth, and abandon the job with fourteen sheets already in the
    tray. Sending the whole document again would reprint those fourteen, and
    this proxy exists to stop paper being wasted rather than to waste it
    politely.

    Two witnesses, and either is enough to stop. The printer's own impression
    count, which can be optimistic but is not going to invent pages it never
    marked. And the page counter tied to the marking engine, which this file
    trusts over anything the printer says about itself -- consulted only when
    it could be read at both ends, since one missing reading proves nothing.
    """
    if impressions:
        return f'it reports {impressions} impression(s) already marked'
    if before is not None and after is not None and after != before:
        return f'its page counter moved by {after - before}'
    return None


def resend_as_raster(cfg, queue, fmt, data, sides, media=None):
    """Send a document again as raster, after the printer discarded it.

    The user cannot act on this and should not have to: the page they asked
    for either arrives or it does not, and a raster of it is a page. So this
    happens quietly, and what is worth saying about it goes to the log rather
    than to them.

    Returns a note describing what was sent, or None if nothing could be.

    Whether anything was marked before the job was abandoned is the caller's
    to establish, and it does -- see watch_job(). This function sends the whole
    document, so calling it after a partial print would reprint the part that
    worked. The IPP authors recommend the retry itself: "handle the
    document-unprintable-error case and retry as raster if the PDF fails".
    """
    if not cfg.raster_retry or not cfg.convert or not queue.raster_format:
        return None
    if not looks_like_pdf(data):
        return None                # already raster: the same bytes, the same answer
    try:
        payload, note = convert(cfg, data, fmt, queue, sides=sides,
                                media=media, force_raster=True)
    except ConversionFailed as exc:
        log.warning('%s: the printer could not read the document and it could '
                    'not be rasterised either (%s)', queue.name, exc)
        return None
    produced = sniff_format(payload)
    if payload is data or produced in (None, fmt, 'application/pdf'):
        log.warning('%s: the printer could not read the document and the '
                    'converter had no raster to offer instead', queue.name)
        return None

    request = ipp.new_request(0x0002, 1, queue.upstream_uri())
    group = request.operation()
    group.replace('document-format', ipp.TAG_MIMETYPE, [produced.encode()])
    group.replace('job-name', ipp.TAG_NAME, [b'resent as raster'])
    request.data = payload
    serialised = ipp.serialize_parts(request)
    if not queue.lock.acquire(timeout=cfg.timeout):
        log.warning('%s: could not resend as raster; the queue stayed busy',
                    queue.name)
        return None
    try:
        status, raw = upstream_ipp(queue, serialised, cfg.timeout)
    except UPSTREAM_ERRORS as exc:
        log.warning('%s: could not resend as raster (%s)', queue.name, exc)
        return None
    finally:
        queue.lock.release()
    if status != 200:
        log.warning('%s: the printer refused the raster as well (HTTP %s)',
                    queue.name, status)
        return None
    try:
        code = ipp.parse(raw).code
    except Exception:
        code = None
    if code is not None and code >= 0x0100:
        log.warning('%s: the printer refused the raster as well '
                    '(IPP 0x%04x)', queue.name, code)
        return None
    log.info('%s: the printer could not read the document, so it was sent '
             'again as %s -- the aborted job marked nothing, so this is the '
             'first sheet and not a second copy (%s)',
             queue.name, produced, note)
    return f'resent as {produced}'


def watch_job(cfg, queue, job_id, jobname, fmt, data, note,
              archived=None, sides=None, media=None):
    """Follow one job to its end, put right what can be, and report the rest."""
    # Read the page counter before following the job. This happens just after
    # the client was answered, so the printer may in principle have started
    # marking already -- but the failure this matters most for marks nothing at
    # all, and no race can turn "never moved" into "moved".
    queue.pages.probe()
    before = queue.pages.read()

    deadline = time.monotonic() + cfg.alert_timeout
    state = impressions = None
    reasons = ''
    history = []
    while time.monotonic() < deadline:
        time.sleep(5)
        try:
            req = ipp.new_request(0x0009, 2, queue.upstream_uri())
            g = req.operation()
            g.items.append((ipp.TAG_INTEGER, b'job-id', ipp.i32(job_id)))
            for want in (b'job-state', b'job-state-reasons',
                         b'job-impressions-completed'):
                g.items.append((ipp.TAG_KEYWORD, b'requested-attributes', want))
            _st, raw = upstream_ipp(queue, ipp.serialize(req), 30)
            reply = ipp.parse(raw)
        except Exception:
            continue
        new_state = new_imp = None
        new_reasons = []
        for gr in reply.groups:
            v = gr.get('job-state')
            if v:
                new_state = struct.unpack('>i', v[0])[0] if len(v[0]) == 4 else v[0]
            v = gr.get('job-impressions-completed')
            if v:
                new_imp = struct.unpack('>i', v[0])[0] if len(v[0]) == 4 else v[0]
            v = gr.get('job-state-reasons')
            if v:
                new_reasons = [x.decode('utf-8', 'replace') if isinstance(x, bytes)
                               else str(x) for x in v]
        # Keep what was learned. A reply that carries no job attributes -- the
        # printer has forgotten the job, or answered something unhelpful --
        # used to reset all three, so a job watched processing for ten minutes
        # was reported as NO ANSWER because the last poll before the deadline
        # came back empty. Only a genuine answer may change the verdict.
        if new_state is None and new_imp is None and not new_reasons:
            continue
        entry = (ALERT_TERMINAL.get(new_state, new_state), new_imp,
                 ','.join(new_reasons))
        if not history or history[-1] != entry:
            history.append(entry)
        if new_state is not None:
            state = new_state
        if new_imp is not None:
            impressions = new_imp
        if new_reasons:
            reasons = ','.join(new_reasons)
        if new_state in ALERT_TERMINAL:
            break

    if queue.pages.enabled and before is not None:
        time.sleep(SETTLE)          # the last sheet is counted after the job
    after = queue.pages.read()
    page_lines, contradicted = queue.pages.assess(before, after, impressions)

    # A document the printer could not read is the one failure here that can
    # still be put right. Do that first, so what is reported below describes
    # what finally happened rather than the half of it that went wrong.
    #
    # But only when nothing was marked, and that has to be established rather
    # than assumed. These faults are often per page: a printer can render
    # fourteen pages, meet something it cannot read on the fifteenth, and
    # abandon the job -- having already put fourteen sheets in the tray.
    # Sending the whole document again would then reprint those fourteen, and
    # this proxy exists to stop paper being wasted, not to waste it politely.
    # The one job seen doing this failed on its first page, which is exactly
    # the case that makes the danger invisible.
    #
    # So: the printer's own impression count must be zero, and where a page
    # counter can be read -- the number tied to the marking engine, and the
    # one this file trusts over anything the printer says about itself -- it
    # must not have moved either.
    recovered = None
    if state == 8 and any(r.strip() in FORMAT_REFUSED
                          for r in reasons.split(',')):
        marked = already_marked(impressions, before, after)
        if marked:
            log.warning('%s: the printer could not read the document, but %s; '
                        'not sending it again, because the pages that did '
                        'print would print a second time', queue.name, marked)
        else:
            recovered = resend_as_raster(cfg, queue, fmt, data, sides,
                                         media=media)

    # Judge. Only complain about things that are actually wrong: a job that
    # completed having marked pages is the ordinary case and says nothing --
    # unless the counter that is tied to the marking engine says otherwise,
    # which is the one case where the job accounting alone would have missed
    # the failure entirely.
    if state == 9 and impressions and not contradicted:
        return
    if not cfg.alerter:
        # Nobody asked to be told. Anything that could be put right already has
        # been, above, and a line in the journal is what remains.
        if recovered:
            return
        log.warning('%s: job %s ended state=%s impressions=%s reasons=%s',
                    queue.name, job_id, state, impressions, reasons or 'none')
        return
    if contradicted:
        verdict = 'COUNTED BUT NOT PRINTED'
        detail = (f'the printer reported the job completed and claimed '
                  f'{impressions} impressions, but its own page counter did '
                  f'not move. Those two numbers come from different parts of '
                  f'the printer, and the page counter is the one tied to the '
                  f'marking engine -- so the job most likely did not print. '
                  f'Nothing above this proxy would ever have noticed.')
    elif state is None:
        verdict = 'NO ANSWER'
        detail = (f'the printer stopped answering questions about this job '
                  f'within {cfg.alert_timeout}s')
    elif state == 9 and not impressions:
        verdict = 'LOST SILENTLY'
        detail = ('the printer reported the job completed successfully and '
                  'marked no impressions at all. This is the failure this '
                  'proxy exists for, and it means something got through it.')
    elif state == 8 and already_marked(impressions, before, after):
        verdict = 'PART PRINTED'
        detail = (f'the printer could not read the document and abandoned the '
                  f'job, but not before marking something: it reports '
                  f'{impressions or 0} impression(s). Faults of this kind are '
                  f'often per page, so some of the document is in the tray and '
                  f'the rest is not. It was NOT sent again -- doing so would '
                  f'reprint the pages that worked. Reprint what is missing by '
                  f'hand, or send it as an image.')
    elif state == 8 and recovered:
        verdict = 'REPRINTED'
        detail = (f'the printer took the job, could not read the document and '
                  f'discarded it without marking anything, so it was converted '
                  f'again and {recovered}. The page should have come out. '
                  f'Nothing was asked of whoever printed it, because there is '
                  f'nothing they could have done -- this report exists so that '
                  f'the document can be looked at, not so that anyone acts.')
    elif state == 8:
        verdict = 'REJECTED'
        detail = ('the printer aborted the job. Unlike a silent loss the '
                  'client was told, so the user may already know.')
    elif state == 7:
        verdict = 'CANCELED'
        detail = 'the job was canceled. This may simply have been the user.'
    else:
        verdict = 'DID NOT FINISH'
        detail = (f'the job never reached a terminal state within '
                  f'{cfg.alert_timeout}s')

    lines = [detail, '',
             f'queue:        {queue.name}',
             f'printer:      {queue.upstream_uri()}',
             f'job id:       {job_id}',
             f'job name:     {jobname or "(none)"}',
             f'conversion:   {note or "relayed unconverted"}',
             f'final state:  {ALERT_TERMINAL.get(state, state)}'
             + (f' ({reasons})' if reasons else ''),
             f'impressions:  {impressions}']
    lines += [f'{x}' for x in page_lines]
    lines += ['', 'What the printer said, in order:']
    lines += [f'  {st} impressions={im} reasons={rs or "none"}'
              for st, im, rs in history]
    lines += ['', 'The document this proxy gave the printer, structurally:']
    lines += [f'  {x}' for x in describe_document(data, fmt)]
    lines += ['', 'The printer, asked just now:']
    lines += [f'  {x}' for x in printer_snapshot(queue)]

    parts, said = gather_evidence(cfg, archived, data, note,
                                  cfg.alert_max_attachment)
    lines += ['', 'Attached:'] + said
    lines += ['', 'To investigate:', '']
    if verdict in ('LOST SILENTLY', 'COUNTED BUT NOT PRINTED'):
        lines += [
            '  A job that the printer says succeeded but did not print is the',
            '  whole point of this proxy, so this is worth chasing.',
            '',
            '  1. Save the attachment. It is the document that provoked this,',
            '     and it is the one thing here that cannot be reconstructed',
            '     afterwards; everything else can be derived from it.',
            '  2. Check it for a malformed soft mask, a known cause that',
            '     conversion cannot repair:',
            '         python3 scripts/check-softmask.py FILE.pdf',
            '  3. Re-send it directly to the printer and through this proxy:',
            '         python3 scripts/probe-printer.py ipp://PRINTER/ipp/print FILE.pdf',
            '     If it fails both ways, conversion is not the answer for it.',
            '  4. See OPEN-QUESTIONS.md for the faults already known.']
        if archived:
            lines += ['',
                      f'  The same copy is on the server at {archived}, next to',
                      '  a .txt file recording the queue, job name and format.']
    else:
        lines += ['  See DIAGNOSING.md, and keep the document if you can.']
    if not cfg.archive:
        lines += ['',
                  '  --archive is off, so the document the client sent could',
                  '  not be attached. Turning it on captures the next one --',
                  '  but it stores what people print, so turn it off again',
                  '  afterwards.']
    cfg.alerter.send(f'ippfix: job {verdict.lower()} on {queue.name}',
                     '\n'.join(lines) + '\n', parts)


def maybe_watch(cfg, queue, reply, msg, fmt, data, note,
                archived=None):
    """Start following a print job, if there is any reason to.

    Two reasons, and either is enough. Alerting wants to know how the job
    ended. And a job the printer discards for a document it cannot read can be
    sent again as raster -- which is worth doing whether or not anybody has
    asked to be told about it, because the alternative is a page that silently
    never arrives.
    """
    can_recover = (cfg.raster_retry and cfg.convert
                   and bool(queue.raster_format))
    if not cfg.alerter and not can_recover:
        return
    job_id = None
    for gr in reply.groups:
        v = gr.get('job-id')
        if v:
            job_id = struct.unpack('>i', v[0])[0] if len(v[0]) == 4 else v[0]
            break
    if not job_id:
        return
    op = msg.operation()
    jobname = op.get_str('job-name') if op else None
    with cfg.watch_lock:
        if cfg.watching >= cfg.alert_max_watchers:
            log.warning('not following job %s: already watching %d',
                        job_id, cfg.watching)
            return
        cfg.watching += 1

    def run():
        try:
            watch_job(cfg, queue, job_id, jobname, fmt, data, note,
                      archived,
                      # Same fallback as the job path: a Send-Document's own
                      # request names no sides, and a resend after silent loss
                      # that forgot them would come back one-sided.
                      sides=(job_sides(msg)
                             or recall_job_sides(queue, msg, quiet=True)),
                      media=job_media(msg))
        except Exception as exc:
            log.error('while following job %s: %s', job_id, exc)
        finally:
            with cfg.watch_lock:
                cfg.watching -= 1

    threading.Thread(target=run, daemon=True,
                     name=f'watch-{job_id}').start()


# What a failure to reach the printer actually looks like. socket errors are
# OSError, but a printer that answers with a malformed HTTP response raises
# http.client.HTTPException instead -- BadStatusLine, IncompleteRead and
# LineTooLong are not OSError subclasses, and letting one of those escape drops
# the client's connection with no explanation at all.
UPSTREAM_ERRORS = (OSError, http.client.HTTPException)


def ipp_error(wfile, msg, code, text):
    """Answer an IPP request with an IPP status.

    The client asked in IPP, so it is told in IPP. Answering an IPP request
    with an HTTP status and a line of English means the print system sees a
    transport failure rather than a printer condition, and reports to the user
    accordingly -- or reports nothing, which is the silence this proxy exists
    to remove. The HTTP layer stays 200: in IPP the status lives in the body.
    """
    reply = ipp.Message(code=code, request_id=getattr(msg, 'request_id', 1))
    reply.groups.append(ipp.Group(ipp.OPERATION_ATTRS, [
        (ipp.TAG_CHARSET, b'attributes-charset', b'utf-8'),
        (ipp.TAG_LANGUAGE, b'attributes-natural-language', b'en-us'),
        (ipp.TAG_TEXT, b'status-message', text),
    ]))
    respond(wfile, '200 OK', 'application/ipp', ipp.serialize(reply))


def cancel_open_job(queue, msg):
    """Close the job a Create-Job opened, when its document will not follow.

    The printer is holding a job that is waiting for pages. It drives one job
    at a time, so until that one is closed or times out it is in the way of
    the next. Only a Send-Document has such a job; a Print-Job that is not
    relayed never created one.

    Nothing is retried. The worst a failure here costs is the wait for the
    printer's own time-out, and the client is told about its document either
    way.
    """
    job_id = job_id_of(msg) if msg.code == OP_SEND_DOCUMENT else None
    if job_id is None:
        return
    request = ipp.new_request(0x0008, 1, queue.upstream_uri())
    group = request.operation()
    group.replace('job-id', ipp.TAG_INTEGER, [ipp.i32(job_id)])
    asked = msg.operation()
    who = asked.get('requesting-user-name') if asked is not None else None
    if who:
        group.replace('requesting-user-name', ipp.TAG_NAME, who[:1])
    if not queue.lock.acquire(timeout=20):
        log.warning('%s: job %d is still open; the queue stayed busy',
                    queue.name, job_id)
        return
    try:
        status, raw = upstream_ipp(queue, ipp.serialize(request), 20)
        code = ipp.parse(raw).code if status == 200 else None
    except Exception as exc:
        log.warning('%s: could not cancel job %d (%s)', queue.name, job_id, exc)
        return
    finally:
        queue.lock.release()
    if code is not None and code < 0x0100:
        log.info('%s: cancelled job %d, which will get no document',
                 queue.name, job_id)
    else:
        log.warning('%s: the printer would not cancel job %d (%s)', queue.name,
                    job_id, f'HTTP {status}' if code is None
                    else f'IPP 0x{code:04x}')


def refuse_job(cfg, wfile, queue, msg, why):
    """Tell a client its document will not be printed, and leave nothing open.

    0x0411 is client-error-document-format-error: the document was understood
    to be of a supported format and could not be processed. It is an IPP answer
    to an IPP request, so a print system reports a failed job rather than a
    broken transport it might keep retrying.
    """
    log.warning('%s: refusing job (%s)', queue.name, why)
    cancel_open_job(queue, msg)
    try:
        ipp_error(wfile, msg, 0x0411,
                  b'the document could not be converted for this printer')
    finally:
        # Whether a client shows a refusal is up to the client.
        if cfg.alerter:
            cfg.alerter.send(
                f'ippfix: job refused on {queue.name}',
                f'A document sent to {queue.name} was not printed.\n\n'
                f'reason: {why}\n\n'
                f'It could not be converted whole, so none of it was sent to '
                f'the printer. What the converter said about it is in the '
                f'journal: journalctl -t defont\n')


def unreachable(wfile, queue, msg, opname, exc):
    """Answer a client when the printer cannot be reached."""
    log.warning('%s: %s failed, printer unreachable (%s)',
                queue.name, opname, exc)
    # 0x0502 is server-error-service-unavailable: the right answer for an
    # upstream that is not there, as distinct from one that refused the job.
    ipp_error(wfile, msg, 0x0502, b'the printer is not responding')


def converter_header(queue, cfg, sides=None, force_raster=False, media=None):
    """Tell the converter what this particular printer will accept.

    The converter runs with no network at all, deliberately, so it cannot ask
    the printer anything. Everything model-specific therefore travels with the
    document: which raster format and colour space to fall back to, at what
    resolution, and how large a PDF to hand over before rasterising instead. A
    converter that receives no header keeps its built-in defaults.

    `sides` is the client's own word, relayed so that the converter can put the
    right duplex byte in a raster stream. Measured on paper: for a URF document
    that byte decides, and the IPP `sides` attribute beside it does not -- a job
    sent as two-sided-long-edge with a stream declaring one-sided came back
    successful, reported two impressions, and produced two simplex sheets. So
    the converter has to be told, and nothing here may invent it: no `sides` in
    the job means no `sides` in the header.

    `force_raster` is how a document the printer has already refused is asked
    for again. It sends `raster=only`, which tells the converter to rasterise
    the input and not to outline it first.

    That is a field of its own rather than `maxpdf=0`, which looks like the
    same request and is not. The converter compares against `maxpdf` only after
    outlining, and only after three fail-safes that each hand back the ORIGINAL
    document and report success -- so a document that lost a shading on the way
    through would come back as the very PDF the printer has just refused, and
    the retry would have nothing to send. Those fail-safes are right for
    outlining, which can lose content; the raster is taken from the original
    input, so there is nothing there for them to protect. A converter too old
    to know the field ignores it and outlines as it always did, which this end
    detects and declines to resend -- see rasterise_after_refusal.
    """
    queue.learn()          # a no-op once it has succeeded; retries if it has not
    if not queue.raster_format:
        # Nothing to ask for: this printer takes no raster format we can make.
        # force_raster cannot be honoured either, and saying both `raster=none`
        # and `raster=only` would be a contradiction rather than a request.
        # rasterise_after_refusal refuses to get here for exactly that reason.
        fields = ['raster=none']
    else:
        fields = [f'device={queue.raster_device}',
                  f'colorspace={queue.raster_colorspace}',
                  f'dpi={queue.raster_dpi}']
        if force_raster:
            fields.append('raster=only')
            # Only on the raster path. The printer's PDF interpreter does its
            # own fitting, and a converter that is not making a raster has
            # nothing to do with a sheet size.
            sheet = raster_sheet(queue, media)
            if sheet:
                fields.append(f'sheet={sheet[0]:g}x{sheet[1]:g}')
    # Asked for every time: see split_length().
    fields.append('length=1')
    # What the printer declares it accepts is not used here; it was measured not
    # to be what the printer enforces (see Queue.learn), so a job is offered
    # whole and rasterised only if the printer actually refuses it -- so no
    # number is sent at all unless an administrator supplied one.
    #
    # This used to send MAX_CONVERTED as "the only honest number left". It was
    # not honest, it was inert: the converter would have rasterised a document
    # whose outlined form passed 256 MB, and raster runs about 3.8 times the
    # size of outlined output, so the result was another 970 MB that this proxy
    # would refuse in turn. A branch that can only fire where its own output is
    # unusable is not a fallback.
    if cfg.max_pdf_bytes:
        fields.append(f'maxpdf={cfg.max_pdf_bytes}')
    if sides is not None:
        if sides in SIDES_VALUES:
            fields.append(f'sides={sides}')
        else:
            # Neither substituted nor guessed at: the converter is simply not
            # told, and keeps whatever it would have done without this field.
            log.info('%s: not relaying sides=%r to the converter; it is not '
                     'one of %s', queue.name, sides[:40],
                     ', '.join(SIDES_VALUES))
    return ('%%ippfix ' + ' '.join(fields) + '\n').encode()


def convert_over_socket(path, data, timeout):
    """Hand the document to the conversion service and read the result back.

    The converter runs as a separate, unprivileged service with no network
    access at all, so a flaw in the document parser cannot reach the network,
    the certificates, or the archive. Each connection is its own short-lived
    instance, so one hostile document cannot affect the next job.
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        # Grown in place. Joining a list of chunks holds the whole result
        # twice, and at the sizes a raster reaches that is what gets this
        # daemon killed, along with every other job it was relaying.
        out = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
            if len(out) > MAX_CONVERTED:
                raise OSError('converted document too large')
        return out
    finally:
        sock.close()


class ConversionFailed(Exception):
    """Raised instead of relaying, where the original must not be sent."""


def _media_group(msg):
    """The group the client put its paper choice in.

    RFC 8011 5.2 puts `media` in the job attributes and that is where every
    conformant client sends it. This printer honours it in the operation
    group as well, which means a client that misplaces it still chooses the
    paper -- and a correction that looked only in the right group would leave
    that job asking for paper the tray has not got, which is how the whole
    page gets lost. Measured, by a test rig of this project's own that made
    exactly that mistake and printed a stopped job to prove it.

    Returns the group holding a choice, else the job attributes, else None.
    """
    for tag in (ipp.JOB_ATTRS, ipp.OPERATION_ATTRS):
        group = msg.group(tag)
        if group is not None and (group.index_of(b'media') >= 0
                                  or group.index_of(b'media-col') >= 0):
            return group
    return msg.group(ipp.JOB_ATTRS)


def align_job_media(queue, msg):
    """Make the job ask for the paper its raster was actually fitted to.

    Fitting alone is not enough. A raster fitted to Letter, sent in a job that
    still says `media=iso_a4_210x297mm`, makes the printer stop and ask for A4
    that is not there -- and the document it is holding would print correctly
    on the Letter already loaded. The request has to be corrected to match the
    paper, or the correction achieves nothing but a prompt.

    Only on the raster path, and only when the two disagree. The PDF path is
    left alone: there the printer does its own fitting and the job's request
    is a request it can act on.

    `media-col` is dropped rather than rewritten. It can carry a size of its
    own, and leaving one behind that disagrees with `media` would put the job
    back where it started; it also carries tray, type and source choices,
    which is why this is not done anywhere else.

    Returns a note for the log, or None if nothing needed changing.
    """
    sheet, name = queue.media_default, queue.media_default_name
    if not sheet or not name:
        return None
    group = _media_group(msg)
    if group is None:
        return None
    asked = group.get_str('media') or None
    col = group.index_of('media-col') >= 0
    if not asked and not col:
        return None                 # nothing was asked for; nothing to correct
    if asked and not col and media_size(asked) == sheet:
        return None                 # already the paper that is loaded
    group.replace('media', ipp.TAG_KEYWORD, [name.encode()])
    if col:
        group.remove('media-col')
    return (f'asked for {name} rather than '
            f'{asked or "the media-col the client sent"}')


def job_media(msg):
    """The media keyword the client asked for, or None if it named none."""
    group = _media_group(msg)
    if group is None:
        return None
    return group.get_str('media') or None


def raster_sheet(queue, media):
    """The sheet, in points, that a raster for this job has to come out as.

    A raster stream carries no media name. The printer reads the sheet off the
    pixel dimensions, and what it does when they match no sheet it has, or a
    sheet other than the one in the tray, was measured rather than assumed:

      * dimensions matching no sheet at all are refused outright, the job
        aborted with document-format-error -- see upright_pages().
      * dimensions matching a sheet it has but not the one loaded print at
        1:1, anchored at the top, and whatever runs past the bottom of the
        paper is gone. The job reports completed successfully and the right
        number of impressions. An A4 raster on Letter loses the bottom 18mm
        and says nothing.
      * naming the media in the job changes only whether the printer stops to
        ask first. Once the job proceeds it clips exactly the same way, which
        was measured by letting it stop, answering the panel, and measuring
        the sheet that came out.

    So the size cannot be left to whatever the client happened to render, and
    the raster is fitted to a sheet instead -- the one the printer says is
    loaded, in preference to the one the job asked for.

    That order is deliberate and it is the opposite of what politeness would
    suggest. Honouring a request for paper the printer does not have does not
    produce that paper: it produces a raster the printer stops to ask about,
    and answering the panel prints it at 1:1 and loses the bottom of every
    page. Fitting to what is actually in the tray prints the whole document
    instead, and asks nobody anything. Where the tray does hold what the job
    asked for the two agree and nothing is given up, so the only case this
    decides is the one where the alternative is losing content.

    It is self-correcting rather than a policy about paper: load A4, tell the
    printer, and `media-default` becomes A4, which is then what jobs are
    fitted to. The job's own choice is still used when the printer has not
    said what it holds.

    Returns (width, height) in points, or None if neither is known -- in which
    case the raster is made at the document's own size, as it was before.
    """
    return queue.media_default or (media_size(media) if media else None)


def _write_int(body, key, value):
    """Set one integer in a dictionary body, adding the key if it is absent."""
    written = b'/' + key + b' ' + str(value).encode()
    m = re.search(rb'/' + key + rb'(?![A-Za-z0-9])\s*-?\d+', body)
    if m:
        return body[:m.start()] + written + body[m.end():]
    at = body.find(b'<<')
    if at < 0:
        raise NotPlaced(f'no dictionary to write /{key.decode()} into')
    return body[:at + 2] + b' ' + written + body[at + 2:]


def upright_pages(data):
    """Turn landscape pages upright, so a raster fits the paper the long way.

    A raster stream carries no media name. The printer infers the sheet from
    the pixel dimensions, so those have to match a sheet it has -- and every
    sheet this device lists is portrait, the widest 8.5in, which is 5100 pixels
    at 600dpi. A landscape Letter page renders 6600 wide, matches nothing, and
    is refused by the raster parser rather than by anything that reports a
    useful error: measured once as

        URP Error: Subsystem: PARSER Error: NotImplemented
        File Name: urp_urf_processor.c Line Number: 753

    printed on a sheet of its own, the job aborted with
    document-format-error and nothing else to say why.

    Raster formats express landscape by turning the image, not by turning the
    sheet, so the fix is /Rotate: the renderer then lays the content across a
    portrait raster and the reader turns the paper. Nothing is scaled, cropped
    or resampled -- /Rotate only says which way up the page is drawn, and the
    same operators paint the same marks.

    This is deliberately not the same thing as place_pages: that repairs a
    producer that put a page in the wrong place, and it can decline. This only
    ever changes which way up a page is drawn, and only when the alternative
    is a page the printer cannot read at all.

    Returns (document, note). The original and None if nothing needed turning,
    or if anything about the document could not be followed -- the raster will
    then be refused as before, which is the outcome without this function and
    is preferable to guessing at a page tree.
    """
    payload = normalise_pdf(data)
    if payload is None:
        return data, None
    try:
        index = _object_index(payload)
        replacements = {}
        for num, body, inherited in _pages(payload, index):
            media = _box(_numbers(inherited.get(b'MediaBox') or b''))
            if media is None:
                # No usable box means no way to tell which way up this is.
                return data, None
            raw = (inherited.get(b'Rotate') or b'0').strip()
            if not re.fullmatch(rb'-?\d+', raw):
                return data, None
            rotate = int(raw)
            if rotate % 90:
                # A page turned by something that is not a right angle is not
                # a case this has been measured against.
                return data, None
            width, height = media[2] - media[0], media[3] - media[1]
            if rotate % 180:
                width, height = height, width
            if width <= height:
                continue
            replacements[num] = _write_int(body, b'Rotate',
                                           (rotate + 90) % 360)
        if not replacements:
            return data, None
        out = _incremental_update(payload, replacements)
        # The turned document has to be as readable as the one that arrived,
        # and hold the same pages. A rewrite that loses a page would print
        # something quietly wrong, which is worse than printing nothing.
        after = _pages(out, _object_index(out))
        if len(after) != len(_pages(payload, index)):
            return data, None
        for _, _, inherited in after:
            media = _box(_numbers(inherited.get(b'MediaBox') or b''))
            raw = (inherited.get(b'Rotate') or b'0').strip()
            if media is None or not re.fullmatch(rb'-?\d+', raw):
                return data, None
            width, height = media[2] - media[0], media[3] - media[1]
            if int(raw) % 180:
                width, height = height, width
            if width > height:
                return data, None
        n = len(replacements)
        return out, (f'turned {n} landscape page{"" if n == 1 else "s"} '
                     f'upright for raster')
    except NotPlaced:
        return data, None


def _failed(cfg, data, why, only_raster=False):
    """Decide what a conversion failure means.

    Relaying the original is the safe choice for printing -- a job that might
    not print beats one that prints something wrong -- but it is the unsafe
    choice for the property this proxy exists to guarantee, since whoever sent
    the document also decides whether conversion fails. --fail-closed inverts
    that trade for sites that would rather lose the job than the guarantee.

    `only_raster` is a queue configured with raster=only, and there relaying is
    never the safe choice. The original is a PDF with its fonts still in it,
    and the queue exists because this printer cannot be trusted with one: it
    accepts the job, reports success, and may mark nothing. A refusal is seen
    by whoever is printing, while they can still do something about it.
    """
    if cfg.fail_closed or only_raster:
        raise ConversionFailed(why)
    return data, f'relayed ({why})'


def split_length(out):
    """Take the converter's own count off the front of what it sent.

    Returns (declared, document); declared is None when it gave none, which is
    what a converter too old to know the field does. Over a socket the end of
    the stream is all there is to see, and it looks the same whether the
    converter finished or was killed half way through writing.
    """
    if not out.startswith(b'%%ippfix-out '):
        return None, out
    end = out.find(b'\n', 0, 200)
    if end < 0:
        return -1, out                      # cut off inside the line itself
    found = re.search(rb' length=(\d+)', out[:end])
    if isinstance(out, bytearray):
        del out[:end + 1]                   # in place, not another copy
    else:
        out = out[end + 1:]
    return (int(found.group(1)) if found else None), out


def convert(cfg, data, fmt, queue=None, sides=None, force_raster=False,
            media=None):
    """Outline the text of a PDF. Anything else is relayed untouched.

    Fails safe: on any doubt the original is forwarded, because a job that
    might not print beats one that prints something wrong.

    `sides` is the client's own value, handed on so the converter can set the
    duplex byte of a raster stream; `force_raster` asks for raster rather than
    an outlined PDF, and is only ever set after a printer has refused the PDF.
    Both travel in the converter's header line -- see converter_header().
    """
    if not cfg.convert or not data:
        return data, 'relayed'
    payload = normalise_pdf(data)
    if payload is None:
        return data, f'relayed ({fmt or "not PDF"})'

    # What a failure hands back is the document as it arrived, not as it looks
    # after being turned upright for a raster that was never made.
    arrived = data
    only_raster = bool(force_raster and queue is not None
                       and queue.always_raster)

    def fail(why):
        return _failed(cfg, arrived, why, only_raster)

    # Only on the raster path, and before anything else looks at the bytes.
    # A landscape page is perfectly good PDF and the printer's PDF interpreter
    # lays it out correctly; it is the raster parser that cannot take one, so
    # turning pages upright where no raster is being made would change a
    # document for no reason.
    turned = None
    if force_raster:
        data, turned = upright_pages(data)
        if turned:
            payload = normalise_pdf(data) or payload

    # Skipping conversion is an optimisation, and it is off by default.
    #
    # Predicting which jobs a printer will refuse turned out to be unreliable.
    # A model fitted to thirteen measured outcomes was falsified twice by real
    # browser output: a font declaring 65535 glyphs printed where the model said
    # it would fail, and a page drawing 1200 glyphs printed where the model said
    # the same. Documents constructed here fail as predicted; documents a
    # browser produces do not follow the same rule, and the difference is not
    # understood.
    #
    # Converting unconditionally costs about a third of a second on a real job
    # and roughly doubles a hundred-kilobyte file, which is not worth trading
    # for a prediction that has been wrong twice. The estimate is still computed
    # and logged, because it is useful for diagnosis, and a site that has
    # measured its own workload can act on it via --convert-threshold.
    cost = estimate_font_cost(payload)
    if cfg.convert_threshold and not only_raster:
        if cost is not None and cost <= cfg.convert_threshold:
            return data, f'relayed (font cost {cost}, under threshold)'

    started = time.time()
    try:
        header = (converter_header(queue, cfg, sides=sides, media=media,
                                   force_raster=force_raster)
                  if queue else b'')
        if cfg.converter_socket:
            out = convert_over_socket(cfg.converter_socket, header + payload,
                                      cfg.timeout)
        else:
            # start_new_session so a timeout can kill the whole group:
            # terminating the helper leaves Ghostscript itself running.
            payload = header + payload
            proc = subprocess.Popen(
                [cfg.converter], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
            try:
                out, err = proc.communicate(payload, timeout=cfg.timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.communicate()
                raise
            if len(out) > MAX_CONVERTED:
                log.error('converted document too large')
                return fail('too large')
            if proc.returncode != 0:
                log.error('converter exited %s: %s', proc.returncode,
                          err[-300:].decode('utf-8', 'replace').strip())
                return fail('converter error')
    except (OSError, socket.timeout, subprocess.TimeoutExpired) as exc:
        log.error('converter failed: %s', exc)
        return fail('converter failed')

    declared, out = split_length(out)
    if declared is not None and declared != len(out):
        log.error('the converter was cut off: %d bytes of %d arrived',
                  len(out), declared)
        return fail('the converter was cut off')
    if not out:
        log.error('converter produced nothing')
        return fail('converter error')
    if b'/FontFile' in out:
        log.warning('font programs survived conversion')
        return fail('fonts survived')
    # The converter was asked for raster and answered with a PDF, which is not
    # what was asked for whatever the reason. A caller that has a PDF refused
    # already looks for this itself; a queue that must never send one cannot
    # leave it to chance.
    if only_raster and sniff_format(out) == 'application/pdf':
        log.error('%s: asked for raster and the converter returned a PDF',
                  queue.name)
        return fail('no raster came back')
    what = 'rasterised' if force_raster else 'outlined'
    note = (f'{what} {len(data)} -> {len(out)} bytes in '
            f'{time.time() - started:.1f}s (font cost {cost})')
    # Say so when a page was turned. A raster the printer accepts and one it
    # refuses differ by nothing an operator can see in the log otherwise.
    return out, (f'{turned}; {note}' if turned else note)


def refused_document(status, raw):
    """Read a reply as "no job was created, and the document is why".

    Returns the printer's own status when it is one of RETRY_AS_RASTER, and
    None for everything else -- including a reply that cannot be parsed at all.
    Silence and nonsense are not evidence that no job exists, and only that
    evidence makes sending the document again safe.
    """
    if status != 200:
        return None
    try:
        code = ipp.parse(raw).code
    except Exception:
        return None
    return code if code in RETRY_AS_RASTER else None


def rasterise_after_refusal(cfg, queue, msg, original, fmt, sides, refusal):
    """Convert again as raster, for a document the printer has just refused.

    Returns (payload, note) to send instead, or (None, None) when there is
    nothing better to offer -- in which case the printer's refusal reaches the
    client exactly as it did before this existed.

    This is the whole reason the proxy no longer guesses at a size limit. The
    printer declares one it does not enforce, so the only reliable way to learn
    that a document is too large is to offer it and be told. That is safe here
    and nowhere else: every status in RETRY_AS_RASTER means no job was created,
    so this cannot be the second copy of anything.
    """
    if not cfg.convert or not queue.raster_format:
        return None, None          # there is nothing else this proxy can make
    if not looks_like_pdf(msg.data):
        # Already raster, or never a PDF to begin with. Offering the same bytes
        # again would earn the same refusal.
        return None, None
    why = RETRY_AS_RASTER[refusal]
    try:
        data, note = convert(cfg, original, fmt, queue, sides=sides,
                             media=job_media(msg), force_raster=True)
    except ConversionFailed as exc:
        log.warning('%s: the printer refused the document (%s) and it could '
                    'not be rasterised (%s)', queue.name, why, exc)
        return None, None
    produced = sniff_format(data)
    if data is original or produced is None or produced == fmt \
            or produced == 'application/pdf':
        log.warning('%s: the printer refused the document (%s) and the '
                    'converter had no raster to offer instead', queue.name, why)
        return None, None
    msg.data = data
    group = msg.operation()
    if group is not None:
        group.replace('document-format', ipp.TAG_MIMETYPE, [produced])
    log.warning('%s: the printer refused the document (%s); converting again '
                'and sending it as %s. The refused attempt created no job, '
                'which is what that status means, so nothing prints twice',
                queue.name, why, produced)
    return ipp.serialize_parts(msg), f'{note}; refused {why}, sent as {produced}'


def job_sides(msg):
    """The `sides` a client asked for, from the job group of its own request.

    That group and no other. The value is relayed verbatim or not at all, so
    there is nowhere else it could honestly come from.
    """
    group = msg.group(ipp.JOB_ATTRS)
    return group.get_str('sides') if group else None


def job_id_of(msg):
    """The job a request names, from `job-id` or else from `job-uri`.

    Both spellings are conformant and clients differ, so neither is assumed.
    Read before the request is rewritten for the upstream, since rewriting is
    what changes the host in a job-uri.
    """
    group = msg.operation()
    if group is None:
        return None
    job_id = group.get_int('job-id')
    if job_id is not None:
        return job_id
    uri = group.get_str('job-uri')
    if not uri:
        return None
    tail = uri.rstrip('/').rsplit('/', 1)[-1]
    # Leading zeros are usual: this printer answers with .../0555.
    return int(tail) if tail.isdigit() else None


def remember_job_sides(queue, msg, raw):
    """Keep a Create-Job's `sides` for the Send-Document that follows it.

    Called with the printer's own answer, because the job-id the client will
    quote is the one the printer assigned -- this proxy does not mint them.
    A Create-Job that named no sides records nothing, so an absent value stays
    absent rather than becoming a remembered default.
    """
    group = msg.group(ipp.JOB_ATTRS)
    sides = group.get_str('sides') if group else None
    if not sides:
        return
    try:
        job_id = job_id_of_reply(ipp.parse(raw))
    except Exception as exc:
        log.warning('%s: could not read the job-id out of the Create-Job '
                    'answer (%s); %s will not reach the converter, so this '
                    'job may print one-sided', queue.name, exc, sides[:40])
        return
    if job_id is None:
        return
    queue.remember_sides(job_id, sides)


def job_id_of_reply(reply):
    """The job-id a printer's answer reports, if it reports one."""
    group = reply.group(ipp.JOB_ATTRS)
    return group.get_int('job-id') if group else None


def recall_job_sides(queue, msg, quiet=False):
    """The sides this job asked for on its Create-Job, for the converter.

    Relayed exactly as the client wrote it; converter_header() is what decides
    whether the word is one it will pass on.

    `quiet` is for the second caller on the same job. The job path and the
    watcher both need the answer, and one job saying the same thing twice in
    the journal reads like two jobs.
    """
    job_id = job_id_of(msg)
    if job_id is None:
        return None
    sides = queue.recall_sides(job_id)
    if sides and not quiet:
        log.info('%s: job %d asked for %s on its Create-Job, which carried no '
                 'document; relaying that with the pages so the raster gets '
                 'the right duplex field', queue.name, job_id, sides[:40])
    return sides


def warn_sides_without_media(queue, msg):
    """Say so when a duplex request is about to be dropped by the printer.

    Measured on an M283fdw: `sides=two-sided-long-edge` sent on its own comes
    back 0x0001 successful-ok-ignored-or-substituted-attributes with `sides`
    among the unsupported attributes, and the job prints one-sided. Adding
    `media=na_letter_8.5x11in` to the same job makes it answer 0x0000 and
    genuinely duplex. The device publishes `job-constraints-supported:
    duplex-unsupported-media` and resolves that constraint by discarding
    `sides` instead of applying `media-default`, which RFC 8011 5.2 requires.

    Nothing is added to the job to paper over it. `media-supported` on this
    device also lists `custom_min_3x5in` and `custom_max_8.5x14in`, which are
    range descriptors and are refused when actually requested -- so the
    advertised list is not a list of things a proxy may pick from. And no value
    is neutral: an absent `media` is a request to auto-select, not a gap, so
    supplying one would choose the user's paper for them. All this does is turn
    a silent surprise into one line in the journal.
    """
    group = msg.group(ipp.JOB_ATTRS)
    if group is None:
        return
    sides = group.get_str('sides')
    if not sides or not sides.startswith('two-sided'):
        return
    # media-col names a size too, so a client that sent one has chosen paper
    # and the printer's constraint has something to resolve against.
    if group.index_of('media') >= 0 or group.index_of('media-col') >= 0:
        return
    log.warning('%s: %s was asked for with no media in the same job. This '
                'printer discards sides rather than applying media-default, '
                'so the job will print one-sided and say it succeeded. No '
                'media is added here: there is no neutral value, and choosing '
                "one picks the user's paper for them", queue.name, sides[:40])


# ---------------------------------------------------------------------------
# upstream
# ---------------------------------------------------------------------------
def connect_upstream(queue, port, tls, timeout):
    """Open a connection to the printer, trying every address it resolves to.

    Python's HTTP client uses only the first address a name resolves to. If a
    printer's name has both A and AAAA records but its network carries only one
    family -- an IPv4-only isolated segment behind a dual-stack LAN being the
    common case -- that first address may be the unusable one, and every job
    stalls until it times out. Trying each in turn removes the failure, and the
    address that worked is remembered so the cost is paid at most once.
    """
    try:
        targets = socket.getaddrinfo(queue.host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OSError(f'cannot resolve {queue.host}: {exc}') from exc

    if queue.preferred:                      # retry what worked last time first
        targets.sort(key=lambda t: t[4][0] != queue.preferred)

    last = None
    for family, _stype, _proto, _canon, sockaddr in targets:
        literal = sockaddr[0]
        header = f'[{literal}]:{port}' if family == socket.AF_INET6 \
            else f'{literal}:{port}'
        try:
            if tls:
                ctx = ssl._create_unverified_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                conn = http.client.HTTPSConnection(literal, port,
                                                   timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(literal, port, timeout=timeout)
            conn.connect()
        except OSError as exc:
            last = exc
            log.debug('%s: %s unreachable (%s)', queue.name, literal, exc)
            continue
        if queue.preferred != literal:
            queue.preferred = literal
            log.debug('%s: using %s', queue.name, literal)
        return conn, header
    raise OSError(f'no reachable address for {queue.host}: {last}')


def upstream_ipp(queue, payload, timeout):
    """Send one request. `payload` is bytes, or the parts of it in order."""
    parts = payload if isinstance(payload, tuple) else (payload,)
    conn, header = connect_upstream(queue, queue.port, queue.tls, timeout)
    try:
        conn.request('POST', queue.path, body=parts,
                     headers={'Content-Type': 'application/ipp',
                              'Content-Length': str(sum(map(len, parts))),
                              'Host': header})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def upstream_http(queue, path, timeout=30):
    conn, header = connect_upstream(queue, 80, False, timeout)
    try:
        conn.request('GET', path, headers={'Host': header})
        resp = conn.getresponse()
        ctype = resp.getheader('Content-Type', 'application/octet-stream')
        return resp.status, ctype, resp.read()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# attribute rewriting
# ---------------------------------------------------------------------------
# Operations where job-uri is how the client names the job it means, rather
# than something the printer would go and fetch. RFC 8011 section 4.3 lets a
# client target a job either by job-uri alone or by (printer-uri, job-id); a
# client that chose the first form used to have its only identifier stripped
# and got back a not-found it could do nothing about.
JOB_TARGETED_OPS = frozenset({
    0x0008,   # Cancel-Job
    0x0009,   # Get-Job-Attributes
})


def rewrite_request(queue, msg):
    """Address the request to the real printer, and strip what must not pass.

    Only the operation is validated elsewhere; here we make sure no attribute
    can point the printer at a resource of the sender's choosing.
    """
    group = msg.operation()
    if group is None:
        return
    for attr in ('printer-uri', 'job-printer-uri'):
        if group.index_of(attr) >= 0:
            group.replace(attr, ipp.TAG_URI, [queue.upstream_uri()])

    # A job-uri that names a job is translated into the (printer-uri, job-id)
    # form rather than relayed. Relaying it would mean handing the printer a URI
    # the sender composed, and rewriting it would mean guessing the printer's
    # own job-uri spelling -- this one zero-pads the id, others do not. The
    # numeric form is the one already known to work, and printer-uri above has
    # already been pointed at the real device.
    if msg.code in JOB_TARGETED_OPS and group.index_of('job-uri') >= 0:
        if group.index_of('job-id') < 0:
            wanted = group.get('job-uri')[0].decode('utf-8', 'replace')
            tail = wanted.rstrip('/').rsplit('/', 1)[-1]
            if tail.isdigit():
                group.replace('job-id', ipp.TAG_INTEGER,
                              [ipp.i32(int(tail))])
            else:
                log.warning('%s: cannot read a job id out of %r; the request '
                            'will not name a job', queue.name, wanted[:120])

    for attr in FORBIDDEN_ATTRS:
        group.remove(attr)


def rewrite_response(cfg, queue, msg):
    """Make the reply describe this server rather than the printer.

    Only identity and URIs are touched. Capabilities and status are left
    exactly as the printer reported them, which is what gives feature parity
    and live status for free.
    """
    base = cfg.base_http()
    for group in msg.groups:
        if group.tag == ipp.PRINTER_ATTRS:
            group.replace('printer-uri-supported', ipp.TAG_URI,
                          [cfg.our_uri(queue, 'ipp'),
                           cfg.our_uri(queue, 'ipps')])
            group.replace('uri-security-supported', ipp.TAG_KEYWORD,
                          ['none', 'tls'])
            group.replace('uri-authentication-supported', ipp.TAG_KEYWORD,
                          ['requesting-user-name', 'requesting-user-name'])
            group.replace('printer-uuid', ipp.TAG_URI, [cfg.our_uuid(queue)])
            # Narrow what clients may choose to what we can actually protect.
            if cfg.restrict_formats:
                offered = [f.decode('utf-8', 'replace')
                           for f in (group.get('document-format-supported') or [])]
                kept = [f for f in offered
                        if f in SAFE_FORMATS or f.lower() in SAFE_FORMATS]
                if kept:
                    group.replace('document-format-supported',
                                  ipp.TAG_MIMETYPE, kept)
                    queue.note_formats(offered, kept)
                default = group.get_str('document-format-default')
                if default and default not in kept and kept:
                    group.replace('document-format-default',
                                  ipp.TAG_MIMETYPE,
                                  ['application/pdf' if 'application/pdf' in kept
                                   else kept[0]])
            # Status is otherwise passed through verbatim; this is the one
            # exception, and only where the printer disagrees with itself.
            if queue.clamp_supplies:
                note = clamp_supply_levels(group)
                if note and note != queue.supply_note:
                    log.info('%s: %s', queue.name, note)
                queue.supply_note = note
            group.replace('printer-name', ipp.TAG_NAME, [queue.name])
            group.replace('printer-dns-sd-name', ipp.TAG_NAME, [queue.name])
            group.replace('printer-more-info', ipp.TAG_URI, [base + '/'])
            # Icons and localised strings live on the printer, which clients
            # may have no route to; re-serve them from this server instead.
            if group.index_of('printer-icons') >= 0:
                group.replace('printer-icons', ipp.TAG_URI,
                              [f'{base}{queue.local_path}/icon-small.png',
                               f'{base}{queue.local_path}/icon-large.png'])
            if group.index_of('printer-strings-uri') >= 0:
                group.replace('printer-strings-uri', ipp.TAG_URI,
                              [f'{base}{queue.local_path}/strings'])
            group.remove('printer-supply-info-uri')
        elif group.tag in (ipp.JOB_ATTRS, ipp.UNSUPPORTED_ATTRS):
            if group.index_of('job-printer-uri') >= 0:
                group.replace('job-printer-uri', ipp.TAG_URI,
                              [cfg.our_uri(queue)])
            if group.index_of('job-uri') >= 0:
                old = group.get('job-uri')[0].decode('utf-8', 'replace')
                job_id = old.rstrip('/').rsplit('/', 1)[-1]
                group.replace('job-uri', ipp.TAG_URI,
                              [f'{cfg.our_uri(queue)}/{job_id}'])


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class BodyTooLarge(Exception):
    """The client's document is larger than this proxy will read.

    Kept apart from BadRequest because the two deserve different answers. A
    malformed request cannot be answered reliably -- the framing is what has
    gone wrong, so there may be no request to reply to. A body that is merely
    too large arrived on a connection that is working perfectly, and closing it
    without a word is the silence this whole program exists to remove: the
    client sees a dropped connection and reports a network problem, when what
    happened is that a limit here was reached.
    """


class BadRequest(Exception):
    pass


def read_headers(rfile):
    """Parse request headers strictly.

    Leniency here is not kindness: a header this parser reads differently from
    an intermediary in front of it is a request-smuggling primitive. Folded
    continuation lines and repeated Content-Length are therefore refused rather
    than guessed at.
    """
    headers = {}
    count = 0
    while True:
        line = rfile.readline(8192)
        if not line:
            raise BadRequest('truncated headers')
        if line in (b'\r\n', b'\n'):
            break
        if len(line) >= 8192:
            raise BadRequest('header too long')
        count += 1
        if count > MAX_HEADERS:
            raise BadRequest('too many headers')
        if line[:1] in (b' ', b'\t'):
            raise BadRequest('obsolete line folding')
        if b':' not in line:
            raise BadRequest('malformed header')
        key, value = line.split(b':', 1)
        name = key.strip().lower().decode('latin-1')
        if name in headers and name in ('content-length', 'transfer-encoding'):
            raise BadRequest(f'duplicate {name}')
        headers[name] = value.strip().decode('latin-1')
    if 'content-length' in headers and 'transfer-encoding' in headers:
        raise BadRequest('both content-length and transfer-encoding')
    return headers


def read_body(rfile, headers):
    if 'chunked' in headers.get('transfer-encoding', '').lower():
        body = bytearray()
        while True:
            line = rfile.readline(8192).strip()
            if not line:
                break
            try:
                size = int(line.split(b';')[0], 16)
            except ValueError:
                raise BadRequest('bad chunk size')
            if size < 0:
                raise BadRequest('negative chunk size')
            if size == 0:
                rfile.readline(8192)
                break
            if len(body) + size > MAX_BODY:
                raise BodyTooLarge('chunked body too large')
            while size > 0:
                chunk = rfile.read(min(size, 65536))
                if not chunk:
                    raise BadRequest('truncated chunk')
                body += chunk
                size -= len(chunk)
            rfile.readline(8192)
        return bytes(body)

    try:
        remaining = int(headers.get('content-length', 0) or 0)
    except ValueError:
        raise BadRequest('bad content-length')
    if remaining < 0:
        raise BadRequest('negative content-length')
    if remaining > MAX_BODY:
        raise BodyTooLarge('body too large')
    body = bytearray()
    while len(body) < remaining:
        chunk = rfile.read(min(remaining - len(body), 65536))
        if not chunk:
            raise BadRequest('truncated body')
        body += chunk
    return bytes(body)


def respond(wfile, status, ctype, body):
    wfile.write(f'HTTP/1.1 {status}\r\n'
                f'Content-Type: {ctype}\r\n'
                f'Content-Length: {len(body)}\r\n'
                f'Connection: keep-alive\r\n\r\n'.encode('latin-1'))
    wfile.write(body)
    wfile.flush()


STATUS_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>ippfix</title></head>
<body>
<h1>ippfix</h1>
<p>IPP proxy. Print jobs have their text converted to vector outlines before
being forwarded, so that no embedded font program reaches the printer.</p>
<h2>Queues</h2>
<p>Add any of these by address if you would rather not rely on discovery.
The same list is available as <a href="/queues.json">/queues.json</a>.</p>
<table border="1" cellpadding="6" cellspacing="0">
<tr><th>Name</th><th>IPP</th><th>IPPS</th><th>Printer</th></tr>
{queues}
</table>
</body></html>
"""


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        cfg = self.server.cfg
        # A connection that never speaks must not hold a thread. Without this
        # a handful of silent connections exhaust the task limit and printing
        # stops until the service is restarted by hand.
        if not self.server.slots.acquire(blocking=False):
            log.warning('connection limit reached; dropping %s',
                        self.client_address[0])
            return
        try:
            self.serve(cfg)
        finally:
            self.server.slots.release()

    def serve(self, cfg):
        sock = self.request
        sock.settimeout(cfg.idle_timeout)
        try:
            first = sock.recv(1, socket.MSG_PEEK)
        except (OSError, socket.timeout):
            return
        if not first:
            return
        if first[0] == 0x16:                       # TLS ClientHello
            try:
                sock = self.server.tls_context.wrap_socket(sock,
                                                           server_side=True)
            except (ssl.SSLError, OSError) as exc:
                # Who, as well as what. A handshake that fails says nothing
                # useful without the address that attempted it: the common
                # cause is a certificate that does not name the address the
                # client was sent to, and knowing which client tried is what
                # turns that from a guess into a check.
                log.debug('TLS handshake with %s failed: %s',
                          self.client_address[0], exc)
                return
        elif cfg.require_tls:
            log.debug('refused plaintext from %s', self.client_address[0])
            return

        rfile = sock.makefile('rb')
        wfile = sock.makefile('wb')
        try:
            served = 0
            while self.one_request(cfg, rfile, wfile):
                served += 1
                if served >= MAX_KEEPALIVE:
                    break
        except BodyTooLarge as exc:
            # Say so, then close. The request cannot be served, but a client
            # that is told 413 reports a document too large for the server;
            # one that is told nothing reports the network.
            log.warning('%s from %s: refusing a document larger than %d bytes',
                        exc, self.client_address[0], MAX_BODY)
            try:
                respond(wfile, '413 Content Too Large', 'text/plain',
                        b'the document is larger than this proxy will relay\n')
            except OSError:
                pass
        except (BadRequest, OSError, ssl.SSLError, socket.timeout) as exc:
            # Not worth a warning -- port scans, health checks and clients that
            # hang up mid-request all land here, and none of them is a fault.
            # But saying nothing at all means a client that connects, is
            # refused, and goes away leaves no trace anywhere in this daemon,
            # which is a bad way to find out why somebody cannot add a printer.
            log.debug('%s from %s: %s', type(exc).__name__,
                      self.client_address[0], exc or '(no detail)')
        finally:
            for handle in (rfile, wfile, sock):
                try:
                    handle.close()
                except OSError:
                    pass

    def one_request(self, cfg, rfile, wfile):
        line = rfile.readline(8192)
        if not line:
            return False
        parts = line.split()
        if len(parts) < 2:
            return False
        method = parts[0].decode('latin-1')
        path = parts[1].decode('latin-1')
        version = parts[2].decode('latin-1') if len(parts) > 2 else 'HTTP/1.0'
        headers = read_headers(rfile)
        # What was actually asked for, before any judgement about whether this
        # proxy will serve it. A client that is turned away at the next line
        # otherwise leaves nothing to say what it wanted.
        log.debug('%s %s %s from %s', method, path, version,
                  self.client_address[0])
        keep = (version.endswith('1.1') and
                'close' not in headers.get('connection', '').lower())

        # CUPS-derived clients send this routinely and stall without it.
        if headers.get('expect', '').lower() == '100-continue':
            wfile.write(b'HTTP/1.1 100 Continue\r\n\r\n')
            wfile.flush()

        body = read_body(rfile, headers)

        if method == 'POST' and 'ipp' in headers.get('content-type', ''):
            self.handle_ipp(cfg, wfile, path, body)
        elif method in ('GET', 'HEAD'):
            self.handle_get(cfg, wfile, path)
        else:
            respond(wfile, '405 Method Not Allowed', 'text/plain',
                    b'method not allowed\n')
            return False
        return keep

    def resolve(self, cfg, path):
        """Map a request path to a queue.

        Deliberately forgiving: /ipp/name and /name both work, case is ignored,
        and a trailing job id is tolerated. These are addresses people type
        from memory or read off a sticker, so the cost of being strict is a
        support call and the cost of being lax is nothing.
        """
        base = '/' + path.lstrip('/').split('?')[0].rstrip('/')
        folded = base.lower()
        for local_path, queue in cfg.queues.items():
            lowered = local_path.lower()
            if folded in (lowered, lowered.replace('/ipp/', '/', 1)):
                return queue
        for local_path, queue in cfg.queues.items():
            lowered = local_path.lower()
            if folded.startswith(lowered + '/') or \
               folded.startswith(lowered.replace('/ipp/', '/', 1) + '/'):
                return queue
        if len(cfg.queues) == 1:
            return next(iter(cfg.queues.values()))
        return None

    def handle_get(self, cfg, wfile, path):
        # Machine-readable queue listing, so a site that prefers to hard-code
        # printers rather than rely on mDNS has somewhere authoritative to look.
        if path.split('?')[0] in ('/queues.json', '/queues'):
            body = json.dumps(
                {'queues': [
                    {'name': q.name,
                     'slug': q.slug,
                     'ipp': cfg.our_uri(q, 'ipp'),
                     'ipps': cfg.our_uri(q, 'ipps'),
                     'resource': q.local_path,
                     'printer': f'{q.host}:{q.port}{q.path}',
                     'uuid': cfg.our_uuid(q)}
                    for q in cfg.queues.values()],
                 'port': cfg.port,
                 'addresses': cfg.published_addresses()},
                indent=2).encode()
            respond(wfile, '200 OK', 'application/json; charset=utf-8', body)
            return

        match = re.match(r'^(/ipp/[^/]+)/(icon-small\.png|icon-large\.png|strings)$',
                         path)
        if match:
            queue = cfg.queues.get(match.group(1))
            if queue is None:
                respond(wfile, '404 Not Found', 'text/plain', b'no such queue\n')
                return
            upstream = {'icon-small.png': '/ipp/images/printer.png',
                        'icon-large.png': '/ipp/images/printer-large.png',
                        'strings': '/ipp/strings/en-us'}[match.group(2)]
            try:
                status, ctype, data = upstream_http(queue, upstream)
                # getheader() preserves folded continuations verbatim, so a
                # hostile printer could otherwise inject header lines here.
                ctype = re.sub(r'[^\x20-\x7e]', ' ', ctype)[:128]
                respond(wfile, '200 OK' if status == 200 else f'{status} Error',
                        ctype, data)
            except OSError:
                respond(wfile, '502 Bad Gateway', 'text/plain',
                        b'printer unreachable\n')
            return

        items = ''.join(
            f'<tr><td>{q.name}</td>'
            f'<td><code>{cfg.our_uri(q, "ipp")}</code></td>'
            f'<td><code>{cfg.our_uri(q, "ipps")}</code></td>'
            f'<td>{q.host}:{q.port}{q.path}</td></tr>'
            for q in cfg.queues.values())
        respond(wfile, '200 OK', 'text/html; charset=utf-8',
                STATUS_PAGE.format(queues=items).encode('utf-8'))

    def handle_ipp(self, cfg, wfile, path, body):
        queue = self.resolve(cfg, path)
        if queue is None:
            respond(wfile, '404 Not Found', 'text/plain', b'no such queue\n')
            return
        try:
            msg = ipp.parse(body)
        except Exception as exc:
            log.warning('unparseable request: %s', exc)
            respond(wfile, '400 Bad Request', 'text/plain', b'bad request\n')
            return

        name = OP_NAMES.get(msg.code, f'0x{msg.code:04x}')
        if msg.code not in ALLOWED_OPS:
            log.warning('refused operation %s from %s', name,
                        self.client_address[0])
            # 0x0501 is server-error-operation-not-supported. The request
            # parsed and was understood; it is this proxy that will not relay
            # it, which is a different thing from a malformed request.
            ipp_error(wfile, msg, 0x0501,
                      b'this operation is not relayed')
            return
        note = ''
        fmt = None
        archived = None

        # Every operation that can carry a client's job attributes, which is
        # not the same set as the ones that carry a document: a Create-Job
        # names the sides and the Send-Document after it carries the pages.
        if msg.code in (OP_PRINT_JOB, OP_CREATE_JOB, OP_SEND_DOCUMENT):
            warn_sides_without_media(queue, msg)

        if msg.code in (OP_PRINT_JOB, OP_SEND_DOCUMENT) and msg.data:
            group = msg.operation()
            fmt = group.get_str('document-format') if group else None
            # What the client asked for, relayed to the converter untouched. A
            # raster stream carries its own duplex byte and that byte is what
            # the printer obeys, so the converter has to be told; see
            # converter_header(). The job goes upstream unchanged either way.
            #
            # A client that uses Create-Job puts its sides there, on the
            # request that carries no document, and the Send-Document that
            # carries the pages repeats nothing -- so this request alone does
            # not say. What the Create-Job asked for was kept when it went
            # past; see Queue.remember_sides(). Measured: ChromeOS prints this
            # way, and before this was carried across, every duplex job from
            # it came back with sheets equal to impressions.
            #
            # The job's own request still wins where it has an answer. This is
            # a fallback for a request that is silent, not an override.
            sides = job_sides(msg)
            if sides is None:
                sides = recall_job_sides(queue, msg)
            # One job at a time: these printers report
            # multiple-document-jobs-supported = false, and a second job
            # arriving mid-transfer confuses them.
            original = msg.data
            # Before conversion, because the converter flattens the form
            # XObject the repair works on: afterwards there is nothing left to
            # put back. The archive still keeps the document as it arrived.
            msg.data, placed = place_pages(cfg, queue, msg, msg.data, fmt)
            submitted = msg.data
            try:
                msg.data, note = convert(cfg, msg.data, fmt, queue,
                                         sides=sides,
                                         media=job_media(msg),
                                         force_raster=queue.always_raster)
                # The raster was fitted to the paper that is loaded, so the
                # job has to ask for that paper. Done after conversion, since
                # what the converter was told is what has to be made true.
                realigned = (align_job_media(queue, msg)
                             if queue.always_raster else None)
                if realigned:
                    note = f'{note}; {realigned}'
                if placed:
                    note = f'{placed}; {note}'
                # Conversion may legitimately change the format: a document
                # the converter would not hand over whole comes back as raster
                # instead. Say so, rather than mislabelling it.
                # After conversion, not before: the wrapper survives
                # outlining, and what the printer chokes on is what we are
                # about to send rather than what arrived.
                msg.data, unwrapped = flatten_page_forms(cfg, queue, msg.data)
                if unwrapped:
                    note = f'{note}; {unwrapped}'
                if msg.data is not submitted:
                    produced = sniff_format(msg.data)
                    if produced and produced != fmt and group is not None:
                        group.replace('document-format', ipp.TAG_MIMETYPE,
                                      [produced])
                        note += f'; sent as {produced}'

            except ConversionFailed as exc:
                refuse_job(cfg, wfile, queue, msg, exc)
                return
            archived = archive_document(
                cfg, queue, group.get_str('job-name') if group else None,
                fmt, original, note)
            rewrite_request(queue, msg)
            payload = ipp.serialize_parts(msg)
            # Two attempts at most, and the second only after an answer that
            # says the printer created no job. The bound is the loop itself:
            # there is no path round it a third time.
            for attempt in (1, 2):
                if not queue.lock.acquire(timeout=cfg.timeout):
                    log.warning('%s: busy, refusing job', queue.name)
                    # 0x0507 is server-error-busy, which a print system
                    # understands as "try again" -- where an HTTP 503 with a
                    # line of English reads as the server being broken.
                    ipp_error(wfile, msg, 0x0507,
                              b'the printer is busy with another job')
                    return
                failure = None
                try:
                    status, raw = upstream_ipp(queue, payload, cfg.timeout)
                except UPSTREAM_ERRORS as exc:
                    failure = exc
                finally:
                    # Release before answering. Writing to a client can block
                    # for as long as that client cares to take, and holding the
                    # queue lock across it would let one slow reader stall
                    # every other job.
                    queue.lock.release()
                if failure is not None:
                    # No answer at all. The printer may be holding the job it
                    # just read, so this is precisely the case that must never
                    # be sent again -- doing so prints it twice.
                    unreachable(wfile, queue, msg, name, failure)
                    return
                refusal = (refused_document(status, raw) if attempt == 1
                           else None)
                if refusal is None:
                    break
                retry, retry_note = rasterise_after_refusal(
                    cfg, queue, msg, original, fmt, sides, refusal)
                if retry is None:
                    break            # nothing better to offer; relay the refusal
                payload, note = retry, retry_note
        else:
            rewrite_request(queue, msg)
            try:
                status, raw = upstream_ipp(queue, ipp.serialize(msg), cfg.timeout)
            except UPSTREAM_ERRORS as exc:
                unreachable(wfile, queue, msg, name, exc)
                return

        try:
            reply = ipp.parse(raw)
            rewrite_response(cfg, queue, reply)
            out = ipp.serialize(reply)
        except Exception as exc:
            # A reply that cannot be parsed cannot be rewritten, and relaying
            # it as it stands hands the client the printer's own address --
            # printer-uri-supported, printer-icons and printer-more-info all
            # name it. A client on the far side of this proxy cannot reach
            # that address; it is the whole reason the proxy exists. So the
            # bytes go on only when they do not name the upstream at all.
            out = raw
            if queue.host.encode() in raw:
                log.error('%s: the reply could not be parsed (%s) and names '
                          'the printer\'s own address, which this client '
                          'cannot reach; refusing it rather than sending the '
                          'client somewhere it cannot go', queue.name, exc)
                ipp_error(wfile, msg, 0x0500,
                          b'the printer\'s answer could not be relayed')
                return
            log.warning('unparseable reply from %s (%s); relaying verbatim, '
                        'having checked it does not name the printer',
                        queue.host, exc)

        # Before answering, not after: the client cannot send the document
        # until it has this reply, so recording it here means the pages can
        # never arrive ahead of the request that described them.
        if msg.code == OP_CREATE_JOB and status == 200:
            remember_job_sides(queue, msg, raw)

        log.info('%-14s %-22s HTTP %s%s', queue.name, name, status,
                 f'  [{note}]' if note else '')
        respond(wfile, '200 OK' if status == 200 else f'{status} Error',
                'application/ipp', out)

        # The client has its answer; now find out whether the printer really
        # prints it. This happens after responding, so following a job never
        # delays one -- and it is not conditional on anybody wanting a report,
        # because a job the printer discards for a document it cannot read gets
        # sent again from in there. maybe_watch() decides whether there is a
        # reason to follow this one.
        if msg.code in (0x0002, 0x0006) and status == 200:
            try:
                maybe_watch(cfg, queue, ipp.parse(raw), msg, fmt,
                            msg.data or b'', note, archived)
            except Exception as exc:
                log.error('could not start following the job: %s', exc)


SD_LISTEN_FDS_START = 3


def inherited_sockets():
    """The listening sockets systemd passed us, by name.

    With socket activation systemd opens the ports itself and hands over the
    descriptors, so the service never needs the privilege to bind a port below
    1024 -- it can run with no capabilities at all. Returns {name: socket};
    empty when started by hand, in which case the caller binds for itself.

    Names come from FileDescriptorName= in each socket unit. There is more than
    one socket now, and taking "the first" would work right up until systemd
    passed them in a different order.
    """
    if os.environ.get('LISTEN_PID') != str(os.getpid()):
        return {}
    try:
        count = int(os.environ.get('LISTEN_FDS', '0'))
    except ValueError:
        return {}
    names = os.environ.get('LISTEN_FDNAMES', '').split(':')
    out = []
    for i in range(count):
        fd = SD_LISTEN_FDS_START + i
        name = names[i] if i < len(names) and names[i] else str(fd)
        sock = socket.socket(fileno=fd)
        sock.setblocking(True)
        os.set_inheritable(fd, False)
        out.append((name, sock))
    for name in ('LISTEN_PID', 'LISTEN_FDS', 'LISTEN_FDNAMES'):
        os.environ.pop(name, None)
    # A list, not a dict: an administrator serving several printers runs one
    # socket unit per address, and nothing stops two of them carrying the same
    # FileDescriptorName. Keyed by name, the second would replace the first and
    # one printer would silently go unanswered.
    return out


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32
    address_family = socket.AF_INET6

    def __init__(self, addr, handler, cfg, listen_fd=None):
        self.cfg = cfg
        self.slots = threading.Semaphore(cfg.max_connections)
        # Built once: a fresh context per connection means a disk read and a
        # key parse for every TCP connect, which is its own amplifier.
        self.tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls_context.load_cert_chain(cfg.cert, cfg.key)
        self._inherited = listen_fd
        if listen_fd is not None:
            self.address_family = listen_fd.family
        super().__init__(addr, handler, bind_and_activate=listen_fd is None)
        if listen_fd is not None:
            self.socket.close()
            self.socket = listen_fd
            self.server_address = listen_fd.getsockname()

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------
# CUPS reads the DNS-SD printer-type as a bitfield, and two of its bits are
# claims about what this device can do rather than about how it is reached:
# 0x8 colour and 0x10 duplex. Both are set only from what the printer said.
# The base keeps 0x4, black and white, which is the one capability no printer
# lacks, alongside the bits that describe the queue itself -- remote, copies,
# a small and a variable media size, and the commands bit.
#
# The value this replaced was the constant 0x809056, which claimed duplex for
# every device while the words beside it claimed colour, and the two disagreed:
# 0x809056 has 0x4 set and 0x8 clear, i.e. monochrome.
PRINTER_TYPE_BASE = 0x809046
PRINTER_TYPE_COLOUR = 0x8
PRINTER_TYPE_DUPLEX = 0x10


def discovery_txt(cfg, queue, scheme):
    """The DNS-SD TXT record for one queue, from what the printer has said.

    Everything about the device itself is derived from Queue.learn(), and a key
    it could not answer for is left out entirely rather than filled in. This is
    the one place a client reads a capability *before* any IPP exchange can
    correct it: a client that finds no `Color` key asks the printer, while one
    told `Color=T` about a monochrome device believes it and offers colour that
    will never arrive. An absent key is a question; a wrong key is an answer.

    The formats are filtered exactly as rewrite_response filters them, because
    discovery and the printer's own attribute list are read by the same client
    and disagreeing would be worse than either answer alone.
    """
    props = {
        'txtvers': '1', 'qtotal': '1',
        'rp': queue.local_path.lstrip('/'),
        'ty': queue.name,
        'note': 'ippfix',
        'adminurl': cfg.base_http() + '/',
        'priority': '10',
        'UUID': cfg.our_uuid(queue).replace('urn:uuid:', ''),
        'TLS': '1.2' if scheme == 'ipps' else '',
    }
    formats = queue.formats
    if cfg.restrict_formats:
        formats = [f for f in formats
                   if f in SAFE_FORMATS or f.lower() in SAFE_FORMATS]
    # One TXT entry, key included, may be 255 bytes. A printer listing a great
    # many formats is trimmed from the end of its own preference order rather
    # than allowed to break the whole record; what is dropped is said in the
    # journal, because a format missing from discovery is a format clients will
    # not offer.
    kept = []
    for fmt in formats:
        if len('pdl=' + ','.join(kept + [fmt])) > 255:
            log.info('%s: not advertising %s over DNS-SD; the TXT entry is '
                     'full', queue.name, ', '.join(formats[len(kept):]))
            break
        kept.append(fmt)
    if kept:
        props['pdl'] = ','.join(kept)

    # What makes a client offer driverless printing rather than reach for a
    # driver. A macOS host that finds no URF key treats an IPP queue as a
    # legacy printer and picks a generic PCL driver from its own list, which
    # then does not know the device has colour -- the capability is right there
    # in the printer's answer and was simply never passed on. Bounded like pdl,
    # for the same reason.
    urf = []
    for token in queue.urf:
        if len('URF=' + ','.join(urf + [token])) > 255:
            log.info('%s: not advertising URF %s over DNS-SD; the TXT entry '
                     'is full', queue.name, ', '.join(queue.urf[len(urf):]))
            break
        urf.append(token)
    if urf:
        props['URF'] = ','.join(urf)
        # Said only alongside URF, because it answers a question only a client
        # reading that key asks: what authentication this queue wants. It wants
        # none. This is the proxy describing itself, not the printer.
        props['air'] = 'none'
    ptype = PRINTER_TYPE_BASE
    if queue.colour is not None:
        props['Color'] = 'T' if queue.colour else 'F'
        ptype |= PRINTER_TYPE_COLOUR if queue.colour else 0
    if queue.duplex is not None:
        props['Duplex'] = 'T' if queue.duplex else 'F'
        ptype |= PRINTER_TYPE_DUPLEX if queue.duplex else 0
    props['printer-type'] = hex(ptype)
    return {k: v for k, v in props.items() if v != ''}


def subtype_pointer(subtype, published):
    """One extra PTR marking an advertised queue as belonging to a subtype.

    RFC 6763 7.1 makes a subtype exactly that: a pointer whose name is the
    subtype and whose target is an instance that already exists, with no SRV,
    TXT or address records of its own. macOS reads AIRPRINT_SUBTYPE_PREFIX to
    decide whether a queue is driverless, and without it builds a generic
    driver instead -- no colour, no duplex, and nothing the user can do about
    it.

    zeroconf has no API for publishing one, and registering the subtype as an
    ordinary service produces a whole second instance with "._sub." buried in
    its name, which clients then list as a junk second printer. But a PTR
    answer is named after the ServiceInfo's type and points at its name, so an
    info carrying the subtype as its type and the queue as its name emits
    precisely the right record. It belongs in the registry directly;
    register_service() would probe and announce it as a service in its own
    right.

    The registry indexes by instance name and by hostname, and this pointer
    shares both with the queue it describes. Left alone, the name collision
    decides which of the two gets published and which is silently dropped, and
    the hostname collision makes unregistering either one omit the address
    goodbyes for the other. Both keys get a prefix that cannot occur in a real
    name, so neither index sees the pointer as a peer of its own target.
    """
    from zeroconf import ServiceInfo
    ptr = ServiceInfo(
        subtype,
        published.name,
        port=published.port,
        properties=published.properties,
        server=published.server,
        # parsed_addresses, not addresses: the latter is IPv4-only for
        # backward compatibility, and a pointer built from it would answer
        # with a queue that has no IPv6 address while the queue itself has
        # one.
        parsed_addresses=published.parsed_addresses(),
    )
    ptr.key = f'{subtype}|{published.key}'
    if published.server_key:
        ptr.server_key = f'{subtype}|{published.server_key}'
    return ptr


def subtype_pointer_is_sound():
    """Whether this zeroconf still builds the record the trick needs.

    The shape above rests on an implementation detail that no API promises, so
    an upgrade could quietly turn every subtype into nothing at all, and the
    only symptom would be macOS going back to generic drivers months later.
    Checking makes that loud instead. It deliberately does not stop the proxy:
    printing works without the marker, and refusing to serve a queue over a
    lost colour profile would be the worse failure by far.
    """
    from zeroconf import ServiceInfo
    subtype = AIRPRINT_SUBTYPE_PREFIX + '_ipp._tcp.local.'
    probe = ServiceInfo('_ipp._tcp.local.', 'Probe._ipp._tcp.local.',
                        port=631, server='probe.local.',
                        parsed_addresses=['127.0.0.1'])
    try:
        record = subtype_pointer(subtype, probe).dns_pointer()
        if record.name == subtype and record.alias == probe.name:
            return True
        detail = repr(record)
    except Exception as e:
        detail = repr(e)
    import zeroconf
    log.warning('this zeroconf (%s) no longer builds subtype pointers the way '
                'we need (%s); queues will still work, but macOS will treat '
                'them as generic printers',
                getattr(zeroconf, '__version__', 'unknown'), detail)
    return False


def advertise(cfg):
    """Publish each queue over DNS-SD, on IPv4 and IPv6.

    Returns a callable that withdraws the registrations, or None if the
    zeroconf module is unavailable.
    """
    try:
        from zeroconf import DNSOutgoing, IPVersion, ServiceInfo, Zeroconf
        from zeroconf.const import _FLAGS_AA, _FLAGS_QR_RESPONSE
    except ImportError:
        log.warning('zeroconf not installed; queues will not be discoverable')
        return None

    zc = Zeroconf(ip_version=IPVersion.All)
    registered = []
    pointers = []
    subtypes_ok = subtype_pointer_is_sound()

    def broadcast(ptrs, ttl=None, gap=0.225):
        """Put the pointers on the wire unprompted; ttl=0 retracts them.

        Hand-built because unregister_service() reads the queue's own name,
        port and server off a pointer, and would send zero-TTL SRV and TXT
        records for a queue that is still being served.

        Sent three times, like register_service() and unregister_service()
        send theirs (RFC 6762 8.3 and 10.1), because one multicast can be
        lost. A subtype that went out once would be measurably less reliable
        than the queue it describes, and a lost packet would look exactly
        like the record never having worked at all.
        """
        if not ptrs:
            return
        for attempt in range(3):
            if attempt:
                time.sleep(gap)
            try:
                out = DNSOutgoing(_FLAGS_QR_RESPONSE | _FLAGS_AA,
                                  multicast=True)
                for ptr in ptrs:
                    out.add_answer_at_time(ptr.dns_pointer(override_ttl=ttl), 0)
                zc.send(out)
            except Exception as e:
                log.debug('subtype announce failed: %s', e)
                return

    def in_registry(method, ptr):
        """Mutate the registry from the event loop, the only place its own
        documentation allows it to be touched."""
        loop = getattr(zc, 'loop', None)
        if loop is None or loop.is_closed():
            return False
        loop.call_soon_threadsafe(method, ptr)
        return True

    for queue in cfg.queues.values():
        for service, scheme in (('_ipp._tcp.local.', 'ipp'),
                                ('_ipps._tcp.local.', 'ipps')):
            props = discovery_txt(cfg, queue, scheme)
            info = ServiceInfo(
                service,
                f'{queue.name}.{service}',
                addresses=None,
                port=cfg.port,
                properties=props,
                server=cfg.dnssd_hostname(),
                parsed_addresses=cfg.published_addresses(),
            )
            zc.register_service(info)
            registered.append(info)
            log.info('advertising %s as %s (%s)', queue.name, service,
                     ', '.join(f'{k}={v}' for k, v in sorted(props.items())
                               if k in ('pdl', 'Color', 'Duplex', 'URF'))
                     or 'no capabilities: the printer has not answered yet, '
                        'so none are claimed')
            if not subtypes_ok:
                continue
            subtype = AIRPRINT_SUBTYPE_PREFIX + service
            try:
                ptr = subtype_pointer(subtype, info)
            except Exception as e:
                # A queue is worth serving without its marker; it is not worth
                # failing to serve over one.
                log.warning('no %s pointer for %s: %s', subtype, queue.name, e)
                continue
            if in_registry(zc.registry.async_add, ptr):
                pointers.append(ptr)
                log.info('advertising %s as %s', queue.name, subtype)
    broadcast(pointers)

    def withdraw():
        # Pointers first, and by hand: each one names a queue, so letting
        # unregister_service() near it would retract that queue's own SRV and
        # TXT records while it is still being served.
        #
        # Taking them out of the registry is not tidiness, it is the thing
        # that makes that true: zc.close() below unregisters whatever is still
        # registered, pointers included, and would emit exactly those records.
        # The removals land before it because both are queued on the same
        # event loop, in order -- so these two loops must stay in this order.
        broadcast(pointers, ttl=0, gap=0.125)
        for ptr in pointers:
            in_registry(zc.registry.async_remove, ptr)
        for info in registered:
            try:
                zc.unregister_service(info)
            except Exception:
                pass
        zc.close()

    return withdraw


# ---------------------------------------------------------------------------
def parse_queue(spec):
    """NAME=ipp://HOST[:PORT][/PATH], or a bare URI for the default queue."""
    if '=' in spec and '://' in spec and spec.index('=') < spec.index('://'):
        name, uri = spec.split('=', 1)
    else:
        name, uri = DEFAULT_QUEUE, spec
    name = name.strip()
    if not name or not slugify(name):
        raise ValueError(f'invalid queue name {name!r}')
    return Queue(name, uri.strip())


def list_queues(url):
    """Print the queues a running instance serves.

    Discovery over mDNS is not always available or trusted, so the daemon also
    answers a plain HTTP request that says exactly what to configure by hand.
    """
    if '://' not in url:
        url = 'http://' + url
    if urllib.parse.urlsplit(url).path in ('', '/'):
        url = url.rstrip('/') + '/queues.json'
    try:
        with urllib.request.urlopen(url, timeout=15) as handle:
            data = json.load(handle)
    except Exception as exc:
        print(f'could not read {url}: {exc}', file=sys.stderr)
        return 1

    queues = data.get('queues', [])
    if not queues:
        print('no queues configured')
        return 0
    print(f"listening on port {data.get('port')}, "
          f"published addresses: {', '.join(data.get('addresses', []))}\n")
    width = max(len(q['name']) for q in queues)
    for q in queues:
        print(f"{q['name']:<{width}}  {q['ipp']}")
        print(f"{'':<{width}}  {q['ipps']}")
        print(f"{'':<{width}}  -> {q['printer']}")
        print(f"{'':<{width}}  uuid {q['uuid']}")
        print()
    return 0


DEFAULT_CONVERTER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'defont')


def build_parser():
    parser = argparse.ArgumentParser(
        prog='ippfix',
        description='IPP proxy that outlines text so no font program reaches '
                    'the printer')
    parser.add_argument('printers', nargs='*', metavar='[NAME=]URI',
                        help='printer to proxy, e.g. '
                             'upstairs=ipp://printer.example/ipp/print')
    parser.add_argument('-p', '--port', type=int, default=631,
                        help='port to listen on (default: 631)')
    parser.add_argument('-a', '--advertise', default=None,
                        help='address clients should use in URIs '
                             '(default: autodetect)')
    parser.add_argument('--advertise-hostname', default=None, metavar='NAME',
                        help='the host name to publish in the DNS-SD SRV '
                             'record, which is what clients build the URI they '
                             'remember out of. Defaults to this system\'s '
                             '.local name, because an SRV target is a domain '
                             'name and an address literal is not one. Pass a '
                             'name to use that instead')
    parser.add_argument('--also-advertise', action='append', metavar='ADDRESS',
                        help='additional address to publish in the DNS-SD '
                             'records, repeatable. Defaults to the stable '
                             'global IPv6 addresses of the same interface, so '
                             'dual-stack clients are offered IPv6 without '
                             'extra configuration')
    parser.add_argument('--no-ipv6', action='store_true',
                        help='publish only the IPv4 address, for networks '
                             'where IPv6 is present but not routable')
    parser.add_argument('--cert', default='/etc/ippfix/ippfix.crt',
                        help='TLS certificate')
    parser.add_argument('--key', default='/etc/ippfix/ippfix.key',
                        help='TLS private key')
    # Alongside this file, wherever it was installed. Hard-coding a path meant
    # the default was wrong for whichever of the two install layouts was not
    # chosen when it was written.
    parser.add_argument('--converter', default=DEFAULT_CONVERTER,
                        help='PDF conversion helper: either an executable that '
                             'filters stdin to stdout, or unix:PATH to reach '
                             'the separately sandboxed conversion service '
                             '(default: defont, alongside this program)')
    parser.add_argument('--timeout', type=int, default=300,
                        help='seconds allowed per conversion and per upstream '
                             'request (default: 300)')
    parser.add_argument('--alert-mail', metavar='ADDRESS',
                        help='email this address when a job does not print. '
                             'The printer reports success even when it marks '
                             'nothing, so without this such a loss is invisible '
                             'to everyone. Off unless set: a printer that does '
                             'not report impressions honestly would cry wolf on '
                             'every job.')
    parser.add_argument('--alert-max-per-hour', type=int, default=6,
                        metavar='N',
                        help='never send more than N alerts an hour (default '
                             '6). Suppressed ones are logged and counted in the '
                             'next message, so a flood is reported as a flood '
                             'rather than becoming one.')
    parser.add_argument('--alert-spool', metavar='DIR',
                        default='/var/lib/ippfix/alerts',
                        help='hand alerts to this directory instead of running '
                             'sendmail, so the daemon needs no mail privileges; '
                             'ippfix-alert.path delivers them. Empty string to '
                             'send directly.')
    parser.add_argument('--alert-timeout', type=int, default=600, metavar='SEC',
                        help='how long to follow a job before giving up on it '
                             '(default 600)')
    parser.add_argument('--no-page-counter', action='store_true',
                        help='do not read the printer\'s RFC 3805 page counter '
                             'over SNMP when judging a job. It is used by '
                             'default because it comes from the marking engine '
                             'rather than from the job accounting that just '
                             'reported success; see ippfix(8). Per printer, put '
                             '"?page-counter=off" on its URI instead.')
    parser.add_argument('--no-snmp-relay', action='store_true',
                        help='do not answer SNMP on the printer\'s behalf, even '
                             'if a socket is passed for it. The relay serves '
                             'read-only GET and GETNEXT inside the Printer MIB '
                             'and refuses everything else; see ippfix(8).')
    parser.add_argument('--snmp-allow', action='append', metavar='CIDR',
                        help='only answer SNMP from this network; repeatable. '
                             'By default any source is answered, subject to the '
                             'rate limit.')
    parser.add_argument('--alert-max-attachment', type=int, default=8,
                        metavar='MB',
                        help='attach at most MB megabytes of documents to a '
                             'report (default: 8). Attachments are the job as '
                             'the client sent it, which requires --archive, and '
                             'the job as this proxy handed it to the printer. 0 '
                             'attaches nothing.')
    parser.add_argument('--no-convert', action='store_true',
                        help='relay jobs untouched, for comparison')
    parser.add_argument('--no-raster-retry', action='store_true',
                        help='do not send a document again as raster when the '
                             'printer takes the job, reports it accepted and '
                             'then discards it for a format it cannot read. '
                             'The retry is silent and costs nothing when it is '
                             'not needed, so there is rarely a reason for this')
    parser.add_argument('--archive', metavar='DIR', default=None,
                        help='DIAGNOSTIC ONLY: keep a copy of every job as it '
                             'arrived, before conversion. This stores users\' '
                             'documents on disk; see the manual page before '
                             'enabling it, and turn it off afterwards')
    parser.add_argument('--archive-max', type=int, default=100, metavar='N',
                        help='keep at most N archived jobs (default: 50)')
    parser.add_argument('--max-connections', type=int, default=64, metavar='N',
                        help='refuse connections beyond N, so that idle ones '
                             'cannot exhaust the task limit (default: 64)')
    parser.add_argument('--idle-timeout', type=int, default=30, metavar='SEC',
                        help='drop a connection that stops speaking for this '
                             'long (default: 30)')
    parser.add_argument('--require-tls', action='store_true',
                        help='refuse plaintext IPP and accept only ipps')
    parser.add_argument('--convert-threshold', type=int, default=0,
                        metavar='N',
                        help='leave a job untouched when its estimated font '
                             'cost is at or below N. The default of 0 converts '
                             'every PDF, because the cost model predicts '
                             'synthetic documents well and real browser output '
                             'poorly, and converting is cheap. Set a threshold '
                             'only if you have measured your own workload')
    parser.add_argument('--max-pdf-bytes', type=int, default=0,
                        metavar='MB',
                        help='have the converter rasterise an outlined PDF '
                             'larger than this instead of sending it. The '
                             'default of 0 sends it and lets the printer '
                             'answer for itself, because the size a printer '
                             'declares it accepts was measured not to be the '
                             'size it enforces; a job the printer does refuse '
                             'is converted again as raster and resent. Set a '
                             'number only for a device measured to refuse '
                             'oversized jobs in some way this cannot detect')
    parser.add_argument('--all-formats', action='store_true',
                        help='offer clients every format the printer '
                             'supports, including PostScript. PostScript is '
                             'handled by the interpreter that fails and cannot '
                             'be converted safely, so it is withheld by '
                             'default; PCL is offered either way')
    parser.add_argument('--fail-closed', action='store_true',
                        help='reject a PDF that cannot be converted instead of '
                             'forwarding it unchanged. Safer, because the '
                             'sender otherwise chooses whether conversion '
                             'happens, but it loses jobs the printer might '
                             'have managed')
    parser.add_argument('--archive-max-age', type=float, default=30,
                        metavar='DAYS',
                        help='discard an archived job once it is this old '
                             '(default: 30). The bound that holds when nothing '
                             'happens: a copy of somebody\'s document should '
                             'stop existing because time passed, not because '
                             'enough other people printed. Long enough to look '
                             'into something that surfaces a few weeks later. '
                             '0 disables it')
    parser.add_argument('--archive-max-bytes', type=int, default=512,
                        metavar='MB',
                        help='total size cap for the archive (default: 512)')
    parser.add_argument('--no-advertise', action='store_true',
                        help='do not publish over DNS-SD')
    parser.add_argument('--list', nargs='?', const='http://localhost:631/',
                        metavar='URL',
                        help='print the queues a running instance serves, for '
                             'configuring clients by address instead of by '
                             'discovery. Defaults to the local instance')
    parser.add_argument('-v', '--verbose', action='store_true')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list:
        return list_queues(args.list)
    if not args.printers:
        parser.error('at least one printer is required')

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)-7s %(message)s', datefmt='%H:%M:%S')

    try:
        queues = [parse_queue(spec) for spec in args.printers]
    except ValueError as exc:
        parser.error(str(exc))

    names = [q.name for q in queues]
    if len(set(names)) != len(names):
        parser.error('duplicate queue names')

    cfg = Config(args, queues)
    if cfg.convert and not cfg.converter_socket \
            and not os.access(cfg.converter, os.X_OK):
        parser.error(f'converter not executable: {cfg.converter}')

    log.info('listening on [::]:%d (IPv4 and IPv6)', cfg.port)
    log.info('  published addresses: %s', ', '.join(cfg.published_addresses()))
    for queue in queues:
        log.info('  %s', queue)
        log.info('    published as %s', cfg.our_uri(queue))
    log.info('  conversion: %s',
             ('outline text via sandboxed service at '
              f'{cfg.converter_socket}' if cfg.converter_socket
              else f'outline text via {cfg.converter}') if cfg.convert
             else 'DISABLED')
    if cfg.archive:
        log.warning('  ARCHIVING every job to %s -- this stores users\' '
                    'documents; disable when done diagnosing', cfg.archive)
        log.warning('  archived jobs are discarded after %s, and sooner if '
                    'there are more than %d or they exceed %d MB',
                    (f'{cfg.archive_max_age / 86400:g} day(s)'
                     if cfg.archive_max_age else 'no time at all (disabled)'),
                    cfg.archive_max, cfg.archive_max_bytes // (1024 * 1024))
        prune_archive(cfg)
        sweep_archive(cfg)

    for queue in queues:
        queue.learn()

    withdraw = None if args.no_advertise else advertise(cfg)
    passed = inherited_sockets()
    # 'ipp' is the name the socket unit gives it; a hand-started daemon and an
    # older unit without FileDescriptorName= fall back to the first stream
    # socket. Datagram sockets are the SNMP listeners, matched to printers by
    # the address they bound rather than by what they were called.
    streams = [s for n, s in passed if s.type == socket.SOCK_STREAM]
    listen_fd = next((s for n, s in passed if n == 'ipp'),
                     streams[0] if streams else None)
    if listen_fd is not None:
        log.info('  socket activated: using the descriptor systemd passed, '
                 'so no capabilities are required')
    start_snmp_relays(cfg, [s for n, s in passed
                            if s.type == socket.SOCK_DGRAM])
    server = Server(('::', cfg.port), Handler, cfg, listen_fd)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if withdraw:
            withdraw()
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
