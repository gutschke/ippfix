#!/bin/bash -e
#
# Offline self-test. Everything here runs without a printer, without the
# network, and without installing anything, so it is safe to run anywhere.
#
#   ./scripts/selftest.sh
#
export LC_ALL=C
export PYTHONDONTWRITEBYTECODE=1
cd "$(dirname "$(readlink -f "$0")")/.."

pass=0
fail=0
skipped=0

ok()   { printf '  ok    %s\n' "$1"; pass=$((pass+1)); }
bad()  { printf '  FAIL  %s\n' "$1"; fail=$((fail+1)); }
# A skip is counted and named, never left to look like a pass. Whole sections
# here need Ghostscript, systemd or a font that a minimal machine has not got,
# and a run where they were absent is a different result from a run where they
# passed -- "the suite is green" must not be able to mean "half of it ran".
skip() { printf '  skip  %s\n' "$1"; skipped=$((skipped+1)); }
check() { if eval "$2" >/dev/null 2>&1; then ok "$1"; else bad "$1"; fi; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT INT TERM

echo 'syntax'
check 'ippfix.py compiles'        'python3 -m py_compile ippfix.py'
check 'ippcodec.py compiles'      'python3 -m py_compile ippcodec.py'
check 'fakeprinter.py compiles'   'python3 -m py_compile scripts/fakeprinter.py'
check 'scrub-check.py compiles'   'python3 -m py_compile scripts/scrub-check.py'
rm -rf __pycache__ scripts/__pycache__
for s in defont install.sh uninstall.sh ippfix scripts/selftest.sh \
         scripts/githooks/pre-commit; do
  check "$s parses" "bash -n '$s'"
done

echo 'executables carry the executable bit'
for f in defont ippfix install.sh uninstall.sh scripts/selftest.sh \
         scripts/fakeprinter.py scripts/scrub-check.py \
         scripts/githooks/pre-commit; do
  check "$f is executable" "[ -x '$f' ]"
done

# A scrub that is only remembered is a scrub that eventually is not. This one
# reads the whole tree and fails on anything shaped like an address, a MAC or a
# mailbox that has not been accounted for -- including the "before" half of a
# substitution, which is how a careful sanitisation once undid itself.
echo 'the tree carries no network detail it should not'
if ./scripts/scrub-check.py > "$work/scrub" 2>&1; then
  ok 'every address, MAC and mailbox in the tree is accounted for'
else
  sed 's/^/        /' "$work/scrub"
  bad 'the tree contains network detail that does not belong there'
fi
# The guard has to be able to fail, or it is decoration. Feed it the shapes it
# exists to catch and insist that it catches every one of them.
#
# Each probe is assembled at run time from pieces, so that no line of this file
# ever holds a whole address, MAC or mailbox. Written out in full they would be
# caught by the very check above -- which is the guard working, but it would
# also mean this suite could only test the guard by defeating it.
probe="$work/probe.txt"
net='198.51'      # a documentation prefix, but not one on the allowed list:
                  # unlisted is enough to fail, whether or not it is real
hex='1A2B3C'      # what HP puts after NPI, three octets of the MAC
oui='00:00:5e'    # the block RFC 7042 set aside for documentation
dom='a-real-domain.org'
probes=0
caught=0
for text in "an address at $net.100.4" \
            "printer-name NPI$hex" \
            "ether $oui:00:53:01" \
            "mail someone@$dom"; do
  printf '%s\n' "$text" > "$probe"
  probes=$((probes+1))
  ./scripts/scrub-check.py "$probe" >/dev/null 2>&1 || caught=$((caught+1))
done
check 'the guard rejects each shape it exists to catch' '[ "$caught" = "$probes" ]'
# ...and does not cry wolf over the documentation ranges the rule points at.
printf '192.0.2.10 198.51.100.9 2001:db8::1 ::1 127.0.0.1 a@b.example\n' > "$probe"
check 'the guard accepts the documentation ranges' './scripts/scrub-check.py "$probe"'

# A reply relayed to a client must never name the upstream printer. Everything
# this proxy does rests on the client talking to the proxy and nothing else,
# and a client told the printer's own address will try it and fail.
echo 'the printer address never reaches a client'
python3 - <<'PY2' && ok 'a reply that cannot be rewritten is refused, not passed on' || bad 'upstream address leak'
import io
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
import ippfix
import fakeprinter as fp

# The parser counts records on the wire, not attributes, and a collection is
# flat here: begCollection, a member name and a value per member,
# endCollection. An M283fdw asked for `all` plus media-col-database answers
# with what ipptool calls 127 attributes and what this sees as 69238 records,
# nearly all of them inside that one attribute. The bound used to be 10000, so
# every such reply was refused and then relayed unparsed -- which is
# unrewritten, and names the printer.
big = ipp.Message(code=0x0000, request_id=1)
group = big.ensure_group(ipp.PRINTER_ATTRS)
for i in range(20000):
    group.items.append((ipp.TAG_KEYWORD, b'media-col-database',
                        b'x' * 8))
raw = ipp.serialize(big)
assert sum(len(g.items) for g in ipp.parse(raw).groups) == 20000, 'refused a real reply'

with fp.FakePrinter() as printer:
    cfg, queue = fp.proxy_for(printer)
    # A reply that cannot be parsed and does name the printer must not be
    # handed on, however tempting it is to pass the bytes through.
    leaky = b'\x02\x00\x00\x00\x00\x00\x00\x01\x01GARBAGE ' \
            + queue.host.encode() + b' more garbage'
    def upstream(_queue, _payload, _timeout):
        return 200, leaky
    real, ippfix.upstream_ipp = ippfix.upstream_ipp, upstream
    try:
        msg = ipp.new_request(0x000B, 1, printer.uri)
        answer = fp.relay(cfg, msg)
    finally:
        ippfix.upstream_ipp = real
    assert queue.host.encode() not in answer.body, 'the printer\'s address leaked'
    assert answer.ipp is not None, 'the client got no IPP answer at all'
    assert answer.ipp.code >= 0x0100, f'expected an error, got 0x{answer.ipp.code:04x}'

with fp.FakePrinter() as printer:
    cfg, queue = fp.proxy_for(printer)
    # One that cannot be parsed but names nothing is still relayed, because
    # refusing it would cost a client an answer for no benefit.
    #
    # Read straight off the socket rather than through fp.relay(), whose Answer
    # parses the body it is handed -- on a deliberately unparseable body that
    # is the harness failing, not the daemon, and a test that cannot tell those
    # apart is not a test.
    harmless = b'\x02\x00\x00\x00\x00\x00\x00\x01\x01not parseable at all'
    def upstream(_queue, _payload, _timeout):
        return 200, harmless
    real, ippfix.upstream_ipp = ippfix.upstream_ipp, upstream
    handler = ippfix.Handler.__new__(ippfix.Handler)
    handler.client_address = ('192.0.2.99', 5000)
    sink = io.BytesIO()
    try:
        handler.handle_ipp(cfg, sink, next(iter(cfg.queues)),
                           ipp.serialize(ipp.new_request(0x000B, 1,
                                                         printer.uri)))
    finally:
        ippfix.upstream_ipp = real
    body = sink.getvalue().partition(b'\r\n\r\n')[2]
    assert body == harmless, 'a harmless unparseable reply was withheld'
PY2

echo 'IPP codec'
python3 - "$work" <<'PY' && ok 'round-trips messages byte for byte' || bad 'round-trip'
import sys
sys.path.insert(0, '.')
import ippcodec as ipp

# A message exercising the awkward parts: several groups, a multi-value
# attribute, an integer, and a collection left opaque to the codec.
m = ipp.new_request(0x000B, 42, 'ipp://printer.example/ipp/print')
g = m.operation()
g.replace('requested-attributes', ipp.TAG_KEYWORD, ['all', 'media-col-database'])
pg = ipp.Group(ipp.PRINTER_ATTRS, [
    (ipp.TAG_INTEGER, b'printer-state', ipp.i32(3)),
    (ipp.TAG_KEYWORD, b'printer-state-reasons', b'toner-low-warning'),
    (0x34, b'media-col', b''),
    (0x4a, b'', b'media-type'),
    (ipp.TAG_KEYWORD, b'', b'stationery'),
    (0x37, b'', b''),
])
m.groups.append(pg)
m.data = b'%PDF-1.4 payload'

raw = ipp.serialize(m)
again = ipp.serialize(ipp.parse(raw))
assert again == raw, 'serialize(parse(x)) != x'
back = ipp.parse(raw)
assert back.data == b'%PDF-1.4 payload'
assert back.group(ipp.PRINTER_ATTRS).get_int('printer-state') == 3
assert back.group(ipp.PRINTER_ATTRS).get_str('printer-state-reasons') == 'toner-low-warning'
assert back.operation().get('requested-attributes') == [b'all', b'media-col-database']

# Replacing an attribute must keep its position and drop its old extra values.
before = [n for _t, n, _v in back.operation().items]
back.operation().replace('requested-attributes', ipp.TAG_KEYWORD, ['one'])
after = [n for _t, n, _v in back.operation().items]
assert before.index(b'requested-attributes') == after.index(b'requested-attributes')
assert after.count(b'') == 0, 'stale additional values left behind'
PY

echo 'queue specification parsing'
python3 - <<'PY' && ok 'accepts and rejects the right specs' || bad 'queue parsing'
import sys
sys.path.insert(0, '.')
from ippfix import parse_queue

q = parse_queue('ipp://printer.example/ipp/print')
assert (q.name, q.host, q.port, q.tls) == ('print', 'printer.example', 631, False)
q = parse_queue('upstairs=ipps://printer.example:1234/queue')
assert (q.name, q.host, q.port, q.tls, q.path) == \
       ('upstairs', 'printer.example', 1234, True, '/queue')
assert q.local_path == '/ipp/upstairs'
# Display names may contain spaces; only the derived slug must be URL-safe.
q = parse_queue('Apartment Color Printer=ipp://printer.example/ipp/print')
assert q.name == 'Apartment Color Printer', q.name
assert q.slug == 'apartment-color-printer', q.slug
assert q.local_path == '/ipp/apartment-color-printer'
assert parse_queue('  Odd//Name!! =ipp://h/p').slug == 'odd-name'
for bad_spec in ('http://printer.example/x', '   =ipp://h/p', 'ipp:///nohost'):
    try:
        parse_queue(bad_spec)
    except ValueError:
        continue
    raise AssertionError(f'should have rejected {bad_spec!r}')
PY

python3 - <<'PY2' && ok 'every option Config reads exists on the CLI' || bad 'CLI/Config agreement'
import sys
sys.path.insert(0, '.')
import ippfix
# Building Config from hand-made Namespace hides options added to one side
# only, which is exactly how a startup crash slipped through once.
args = ippfix.build_parser().parse_args(['x=ipp://printer.example/ipp/print'])
cfg = ippfix.Config(args, [ippfix.parse_queue('x=ipp://printer.example/ipp/print')])
for attr in ('port', 'advertise', 'cert', 'key', 'convert', 'converter',
             'timeout', 'archive', 'archive_max', 'max_connections',
             'idle_timeout', 'require_tls', 'extra_addresses',
             'advertise_hostname', 'alert_max_attachment'):
    assert hasattr(cfg, attr), attr
PY2

echo 'addressing'
python3 - <<'PY2' && ok 'URLs stay short and paths stay forgiving' || bad 'URL handling'
import sys, argparse
sys.path.insert(0, '.')
import ippfix

def cfg(port=631, queues=('office=ipp://printer.example/ipp/print',),
        extra=()):
    argv = ['--port', str(port), '--advertise', '192.0.2.10', '--no-ipv6',
            *extra, *queues]
    a = ippfix.build_parser().parse_args(argv)
    qs = [ippfix.parse_queue(q) for q in queues]
    return ippfix.Config(a, qs), qs

c, qs = cfg()
# The default port is assumed by every client; naming it is only noise.
assert c.our_uri(qs[0], 'ipp') == 'ipp://192.0.2.10/ipp/office', c.our_uri(qs[0])
assert c.our_uri(qs[0], 'ipps') == 'ipps://192.0.2.10/ipp/office'
c2, qs2 = cfg(port=8631)
assert c2.our_uri(qs2[0]) == 'ipp://192.0.2.10:8631/ipp/office'

# IPv6 literals must be bracketed or the port cannot be told from the address.
a = ippfix.build_parser().parse_args(
    ['--advertise', '2001:db8::1', '--no-ipv6',
     'office=ipp://printer.example/ipp/print'])
c3 = ippfix.Config(a, qs)
assert c3.our_uri(qs[0]) == 'ipp://[2001:db8::1]/ipp/office', c3.our_uri(qs[0])
assert c3.base_http() == 'http://[2001:db8::1]:631'

# The SRV target is a domain name, and a client is expected to resolve it. An
# address literal is not a name: .local goes to multicast DNS and everything
# else to the unicast resolver, where "192.0.2.10." does not exist. It used to
# be the default and worked only because the address record rides along in the
# same packet and clients match the literal back by comparison.
assert c.dnssd_hostname().endswith('.local.'), c.dnssd_hostname()
assert c.dnssd_hostname() != '192.0.2.10.', 'an address literal is not a name'
# An IPv6 literal must never be handed over: clients paste it into
# ipp://HOST:PORT/ without the brackets a bare v6 address needs.
assert c3.dnssd_hostname().endswith('.local.'), c3.dnssd_hostname()
# "auto" was how the .local name used to be asked for, and still works.
c5, _ = cfg(extra=('--advertise-hostname', 'auto'))
assert c5.dnssd_hostname() == c.dnssd_hostname(), c5.dnssd_hostname()
c6, _ = cfg(extra=('--advertise-hostname', 'printer.example.com'))
assert c6.dnssd_hostname() == 'printer.example.com.', c6.dnssd_hostname()
# The old behaviour stays available to anyone who wants it back.
c7, _ = cfg(extra=('--advertise-hostname', '192.0.2.10'))
assert c7.dnssd_hostname() == '192.0.2.10.', c7.dnssd_hostname()
# What a client is told to print to is still built from --advertise, so the
# durability the old default reached for is not lost, only moved.
assert c.our_uri(qs[0]) == 'ipp://192.0.2.10/ipp/office', c.our_uri(qs[0])

# Addresses get typed from memory, so resolution is deliberately lax.
c4, qs4 = cfg(queues=('office=ipp://p/ipp/print', 'studio=ipp://q/ipp/print'))
h = ippfix.Handler.__new__(ippfix.Handler)
for path, want in (('/ipp/office', 'office'), ('/office', 'office'),
                   ('/IPP/Office', 'office'), ('/ipp/office/', 'office'),
                   ('/ipp/office/42', 'office'), ('/studio', 'studio'),
                   ('/ipp/studio?x=1', 'studio')):
    got = h.resolve(c4, path)
    assert got is not None and got.name == want, (path, got and got.name)
assert h.resolve(c4, '/nope') is None, 'ambiguous path must not guess'
PY2

echo 'discovery'
python3 - <<'PY2' && ok 'the TXT record claims only what the printer said' || bad 'DNS-SD TXT record'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippfix
from fakeprinter import FakePrinter, proxy_for

with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)

    # Before the printer has answered, nothing about the device is claimed at
    # all. This record is read before any IPP exchange can correct it, so a key
    # that would have to be guessed is left out: an absent key makes the client
    # ask, a plausible one makes it believe.
    cold = ippfix.discovery_txt(cfg, queue, 'ipp')
    for key in ('pdl', 'Color', 'Duplex', 'URF', 'air'):
        assert key not in cold, cold
    assert int(cold['printer-type'], 16) & 0x18 == 0, cold['printer-type']
    assert cold['rp'] == 'ipp/office' and cold['ty'] == 'office', cold
    assert 'TLS' not in cold, cold          # this one is the plaintext service

    queue.learn()
    hot = ippfix.discovery_txt(cfg, queue, 'ipps')
    assert hot['Color'] == 'T' and hot['Duplex'] == 'T', hot
    assert hot['TLS'] == '1.2', hot
    # The formats are the printer's own, filtered exactly as its own attribute
    # list is filtered on the way back to a client: discovery and IPP must not
    # disagree, and PostScript is refused by both.
    formats = hot['pdl'].split(',')
    assert 'application/pdf' in formats and 'image/urf' in formats, hot['pdl']
    assert 'application/postscript' not in formats, hot['pdl']
    # Colour and duplex, in the bitfield as well as in the words.
    assert int(hot['printer-type'], 16) & 0x18 == 0x18, hot['printer-type']

    # What tells a client it can drive this without a driver. A host that
    # finds no URF key treats the queue as a legacy printer and reaches for a
    # generic driver of its own -- which then does not know the device has
    # colour, though the printer said so and it is two keys further down this
    # very record. The tokens are the printer's own, not invented here.
    assert 'URF' in hot, hot
    tokens = hot['URF'].split(',')
    for expected in ('V1.4', 'SRGB24', 'RS600', 'W8', 'DM1'):
        assert expected in tokens, hot['URF']
    # Said only alongside URF, because it answers a question only a client
    # reading that key asks, and it describes this proxy rather than the device.
    assert hot['air'] == 'none', hot

    # A printer that never mentioned URF is not given one, and then there is no
    # authentication claim either.
    queue.urf = []
    silent = ippfix.discovery_txt(cfg, queue, 'ipp')
    assert 'URF' not in silent and 'air' not in silent, silent
    queue.urf = ['V1.4', 'SRGB24', 'RS600', 'W8', 'DM1']

    # Bounded like pdl: one entry holds 255 bytes including its key, and a
    # record that overflows takes the whole queue out of discovery.
    queue.urf = ['V1.4'] + ['MT1-2-3-5-12'] * 60
    long_urf = ippfix.discovery_txt(cfg, queue, 'ipp')
    assert len('URF=' + long_urf['URF']) <= 255, long_urf['URF']
    assert long_urf['URF'].startswith('V1.4,'), long_urf['URF']

    # A monochrome, simplex device has to be advertised as one. This is what
    # the hardcoded record got wrong: it said colour and duplex to everybody,
    # in the one place nothing later can correct.
    queue.colour = False
    queue.duplex = False
    mono = ippfix.discovery_txt(cfg, queue, 'ipp')
    assert mono['Color'] == 'F' and mono['Duplex'] == 'F', mono
    assert int(mono['printer-type'], 16) & 0x18 == 0, mono['printer-type']

    # One TXT entry holds 255 bytes including its key. A printer listing more
    # formats than that is trimmed rather than allowed to break the record and
    # take the whole queue out of discovery with it.
    queue.formats = ['application/pdf'] + ['application/vnd.hp-PCLXL'] * 40
    trimmed = ippfix.discovery_txt(cfg, queue, 'ipp')
    assert len('pdl=' + trimmed['pdl']) <= 255, trimmed['pdl']
    assert trimmed['pdl'].startswith('application/pdf,'), trimmed['pdl']
PY2

echo 'raster sheet'
python3 - <<'PY2' && ok 'a raster is fitted to the paper that is loaded, and the job asks for it' || bad 'raster sheet'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix

SPEC = 'office=ipp://printer.example/ipp/print?raster=only'
a = ippfix.build_parser().parse_args(
    ['--advertise', '192.0.2.10', '--no-ipv6', SPEC])
q = ippfix.parse_queue(SPEC)
cfg = ippfix.Config(a, [q])
q.learned = True
q.raster_format = 'image/urf'
q.raster_device = 'appleraster'
q.raster_colorspace = 19
q.raster_dpi = 600
letter = ippfix.media_size('na_letter_8.5x11in')
a4 = ippfix.media_size('iso_a4_210x297mm')
q.media_default = letter

# The paper that is loaded wins over the paper the job asked for. Honouring
# a request for A4 the printer does not have does not produce A4: it produces
# a raster the printer stops to ask about, which then prints at 1:1 and loses
# the bottom of every page.
assert ippfix.raster_sheet(q, 'iso_a4_210x297mm') == letter
assert ippfix.raster_sheet(q, None) == letter
# Load A4 and tell the printer, and that is what jobs are fitted to: this is
# self-correcting rather than a policy about paper.
q.media_default = a4
assert ippfix.raster_sheet(q, 'na_letter_8.5x11in') == a4
q.media_default = None
# Only where the printer has not said does the job's own choice decide.
assert ippfix.raster_sheet(q, 'iso_a4_210x297mm') == a4
# A name carrying no dimensions is not a sheet; nothing is guessed from a
# table that would have to be right.
assert ippfix.raster_sheet(q, 'jis_b4') is None
assert ippfix.raster_sheet(q, None) is None
q.media_default = letter

# Fitting alone is not enough: a raster fitted to Letter, in a job still
# asking for A4, makes the printer stop and ask for paper that is not there.
import ippcodec as ipp
q.media_default_name = 'na_letter_8.5x11in'


def job(media=None, col=False):
    m = ipp.new_request(0x0002, 1, 'ipp://x/ipp/print')
    g = ipp.Group(ipp.JOB_ATTRS)
    g.items = []
    if media:
        g.items.append((ipp.TAG_KEYWORD, b'media', media.encode()))
    if col:
        g.items.append((ipp.TAG_KEYWORD, b'media-col', b'x'))
    m.groups.append(g)
    return m


m = job('iso_a4_210x297mm')
assert ippfix.align_job_media(q, m)
assert m.group(ipp.JOB_ATTRS).get_str('media') == 'na_letter_8.5x11in'
# A job already asking for the loaded paper is left exactly as it arrived.
m = job('na_letter_8.5x11in')
assert ippfix.align_job_media(q, m) is None
# So is one that asked for nothing: the printer applies its own default.
m = job()
assert ippfix.align_job_media(q, m) is None
assert m.group(ipp.JOB_ATTRS).get_str('media') is None
# media-col can carry a size of its own, so it goes rather than being left to
# disagree with the media that was just written.
for m in (job(col=True), job('iso_a4_210x297mm', col=True)):
    assert ippfix.align_job_media(q, m)
    g = m.group(ipp.JOB_ATTRS)
    assert g.get_str('media') == 'na_letter_8.5x11in'
    assert g.index_of(b'media-col') < 0
# A printer that has not said what it holds has no name to write back, so
# nothing is changed.
q.media_default_name = None
assert ippfix.align_job_media(q, job('iso_a4_210x297mm')) is None
q.media_default_name = 'na_letter_8.5x11in'

# This printer honours media in the operation group too, so a client that
# misplaced it has still chosen paper and still has to be corrected there.
m = ipp.new_request(0x0002, 1, 'ipp://x/ipp/print')
m.groups[0].items.append((ipp.TAG_KEYWORD, b'media', b'iso_a4_210x297mm'))
assert ippfix.job_media(m) == 'iso_a4_210x297mm'
assert ippfix.align_job_media(q, m)
assert m.groups[0].get_str('media') == 'na_letter_8.5x11in'

# The field reaches the converter only where a raster is actually being made.
head = ippfix.converter_header(q, cfg, force_raster=True)
assert b'sheet=612x792' in head, head
# Still the loaded sheet, even though the job asked for another one.
head = ippfix.converter_header(q, cfg, force_raster=True,
                               media='iso_a4_210x297mm')
assert b'sheet=612x792' in head, head
# And the job's own choice where the printer has not said what it holds.
q.media_default = None
head = ippfix.converter_header(q, cfg, force_raster=True,
                               media='iso_a4_210x297mm')
assert b'sheet=595.276x841.89' in head, head
q.media_default = letter
assert b'sheet=' not in ippfix.converter_header(q, cfg)
assert b'sheet=' not in ippfix.converter_header(q, cfg,
                                                media='iso_a4_210x297mm')
# A printer that takes no raster is told nothing about sheets either.
q.raster_format = None
assert b'sheet=' not in ippfix.converter_header(q, cfg, force_raster=True)
PY2

echo 'upright pages'
python3 - <<'PY2' && ok 'landscape pages are turned upright for raster, portrait ones left alone' || bad 'upright pages'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix


def pdf(mediabox, rotate=None):
    """The smallest document with one page of a given shape."""
    rot = f'/Rotate {rotate}' if rotate is not None else ''
    objs = ['<</Type/Catalog/Pages 2 0 R>>',
            '<</Type/Pages/Kids[3 0 R]/Count 1>>',
            f'<</Type/Page/Parent 2 0 R/MediaBox[{mediabox}]{rot}'
            '/Contents 4 0 R>>',
            '<</Length 10>>stream\n0 0 m S\nendstream']
    out, offsets = b'%PDF-1.4\n', []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f'{n} 0 obj'.encode() + body.encode() + b'endobj\n'
    start = len(out)
    out += f'xref\n0 {len(objs)+1}\n0000000000 65535 f \n'.encode()
    for off in offsets:
        out += f'{off:010d} 00000 n \n'.encode()
    out += (f'trailer<</Size {len(objs)+1}/Root 1 0 R>>\n'
            f'startxref\n{start}\n%%EOF\n').encode()
    return out


def shape(data):
    """(width, height) as a renderer would lay the single page out."""
    index = ippfix._object_index(data)
    (_, _, inherited), = ippfix._pages(data, index)
    box = ippfix._box(ippfix._numbers(inherited[b'MediaBox']))
    turn = int((inherited.get(b'Rotate') or b'0').strip())
    w, h = box[2] - box[0], box[3] - box[1]
    return (h, w) if turn % 180 else (w, h)


# Landscape Letter is what the printer's raster parser refused: 6600 pixels
# wide at 600dpi, matching no sheet it has.
landscape = pdf('0 0 792 612')
assert shape(landscape) == (792, 612)
out, note = ippfix.upright_pages(landscape)
assert note and 'upright' in note, note
assert shape(out) == (612, 792), shape(out)

# Turning is the whole change: the page keeps its box and its content, and
# only says which way up it is drawn.
assert b'/MediaBox[0 0 792 612]' in out or b'/MediaBox [ 0 0 792 612 ]' in out
assert b'0 0 m S' in out

# Running twice must not turn an already-upright page a second time.
again, note2 = ippfix.upright_pages(out)
assert note2 is None, note2

# A portrait page is not touched at all, so the common job is unchanged.
portrait = pdf('0 0 612 792')
same, note3 = ippfix.upright_pages(portrait)
assert note3 is None and same is portrait

# /Rotate already present is added to, not overwritten: a portrait box turned
# 90 renders landscape and needs turning back.
turned = pdf('0 0 612 792', rotate=90)
assert shape(turned) == (792, 612)
out4, note4 = ippfix.upright_pages(turned)
assert note4 and shape(out4) == (612, 792), (note4, shape(out4))

# Anything that is not a PDF, or that cannot be followed, is handed back
# untouched rather than guessed at.
for junk in (b'', b'not a pdf at all', b'%PDF-1.4\nnothing else\n'):
    back, n = ippfix.upright_pages(junk)
    assert back is junk and n is None
PY2

echo 'always raster'
python3 - <<'PY2' && ok 'raster=only asks the converter for raster, and nothing else does' || bad 'raster queue option'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix

SPEC = 'office=ipp://printer.example/ipp/print'
a = ippfix.build_parser().parse_args(
    ['--advertise', '192.0.2.10', '--no-ipv6', SPEC])

plain = ippfix.parse_queue(SPEC)
only = ippfix.parse_queue(SPEC + '?raster=only')
auto = ippfix.parse_queue(SPEC + '?raster=auto')
assert plain.always_raster is False, 'the default must not change what is sent'
assert auto.always_raster is False
assert only.always_raster is True
try:
    ippfix.parse_queue(SPEC + '?raster=maybe')
except ValueError:
    pass
else:
    raise AssertionError('raster should refuse a value it does not know')

# The setting reaches the converter as the field the converter understands,
# and only then: a header that said raster=only by accident would rasterise
# every queue on the host. learned is set by hand so that building a header
# does not go asking a printer that is not there.
cfg = ippfix.Config(a, [only])
only.learned = True
only.raster_format = 'image/urf'
only.raster_device = 'appleraster'
only.raster_colorspace = 19
only.raster_dpi = 600
assert b'raster=only' in ippfix.converter_header(only, cfg, force_raster=True)
assert b'raster=only' not in ippfix.converter_header(only, cfg)

# A printer that takes no raster format cannot be sent one, whatever the queue
# says: the converter is never handed a contradiction.
plain.learned = True
plain.raster_format = None
head = ippfix.converter_header(plain, ippfix.Config(a, [plain]), force_raster=True)
assert b'raster=none' in head and b'raster=only' not in head, head
PY2

echo 'page forms'
python3 - <<'PY2' && ok 'a page drawn through one form is drawn directly instead' || bad 'page form unwrap'
import logging, re, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix

def build(page_content, uses=1):
    # A page that draws through a form XObject, as a browser's output does.
    drawing = b'0 0 1 rg 100 100 400 400 re f'
    objs = {
        1: b'<</Type/Catalog/Pages 2 0 R>>',
        2: b'<</Type/Pages/Kids[3 0 R]/Count 1>>',
        3: (b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]'
            b'/Resources<</XObject<</F1 5 0 R>>>>/Contents 4 0 R>>'),
        4: b'<</Length %d>>\nstream\n%s\nendstream' % (len(page_content), page_content),
        5: (b'<</Type/XObject/Subtype/Form/FormType 1/BBox[0 0 6120 7920]'
            b'/Matrix[1 0 0 1 0 0]/Resources<</ProcSet[/PDF]>>/Length %d>>'
            b'\nstream\n%s\nendstream' % (len(drawing), drawing)),
    }
    out = bytearray(b'%PDF-1.4\n'); off = {}
    for n in sorted(objs):
        off[n] = len(out); out += b'%d 0 obj\n' % n + objs[n] + b'\nendobj\n'
    x = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs)+1)
    for n in sorted(objs): out += b'%010d 00000 n \n' % off[n]
    out += (b'trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n'
            % (len(objs)+1, x))
    return bytes(out)

def page_stream(doc):
    index = ippfix._object_index(doc)
    for num, body, inh in ippfix._pages(doc, index):
        data, _ = ippfix._form_stream(doc, index, ippfix._raw_value(body, b'Contents'))
        return data
    return b''

# The shape this exists for: the page does nothing but invoke the form.
doc = build(b'q 0.1 0 0 0.1 0 0 cm /F1 Do Q')
out, note = ippfix.unwrap_page_forms(doc)
assert note and 'form XObject' in note, note
after = page_stream(out)
assert b'/F1 Do' not in after, after[:120]
# The same operators, in the same order, with the scale still applied.
assert b'0.1 0 0 0.1 0 0 cm' in after, after[:120]
assert b'100 100 400 400 re' in after, after[:200]
# Every original byte survives: an incremental update appends, never rewrites.
assert out.startswith(doc), 'the original bytes were not preserved'
# The page now resolves names against the form's own resources, which is the
# environment the inlined operators were written against.
index = ippfix._object_index(out)
for num, body, inh in ippfix._pages(out, index):
    assert b'/XObject' not in ippfix._raw_value(body, b'Resources'), body[:200]

# A page that draws anything of its own is left alone: inlining would have to
# decide what the form's resources mean for content written against the page's.
doc = build(b'q 0.1 0 0 0.1 0 0 cm /F1 Do Q 0 0 0 rg 10 10 20 20 re f')
out, note = ippfix.unwrap_page_forms(doc)
assert note is None, note

# A form drawn twice is shared; inlining it would duplicate it, not simplify it.
doc = build(b'q /F1 Do Q q 0.1 0 0 0.1 0 0 cm /F1 Do Q')
out, note = ippfix.unwrap_page_forms(doc)
assert note is None, note

# Nothing to do, and nothing done.
doc = build(b'0 0 0 rg 10 10 20 20 re f')
out, note = ippfix.unwrap_page_forms(doc)
assert note is None, note
PY2

python3 - <<'PY2' && ok 'page-forms says whether to unwrap, and defaults to doing it' || bad 'page-forms option'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix

a = ippfix.build_parser().parse_args(
    ['--advertise', '192.0.2.10', '--no-ipv6',
     'office=ipp://printer.example/ipp/print'])
q = ippfix.parse_queue('office=ipp://printer.example/ipp/print')
cfg = ippfix.Config(a, [q])
# On by default, unlike page-geometry: this moves operators without rewriting
# them, and the failure it avoids reports success.
assert q.page_forms == 'unwrap', q.page_forms

kept = ippfix.parse_queue('office=ipp://printer.example/ipp/print?page-forms=keep')
assert kept.page_forms == 'keep'
try:
    ippfix.parse_queue('office=ipp://printer.example/ipp/print?page-forms=maybe')
except ValueError:
    pass
else:
    raise AssertionError('page-forms should refuse a value it does not know')

# Not a PDF at all: relayed without being parsed.
out, note = ippfix.flatten_page_forms(cfg, q, b'not a pdf at all')
assert note is None and out == b'not a pdf at all'

# A queue told to keep them does not even look.
out, note = ippfix.flatten_page_forms(cfg, kept, b'%PDF-1.4 whatever')
assert note is None
PY2

echo 'airprint subtype'
python3 - <<'PY2' && ok 'the subtype is one bare pointer at the queue itself' || bad 'subtype pointer shape'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix
try:
    from zeroconf import ServiceInfo
    from zeroconf._services.registry import ServiceRegistry
except ImportError:
    sys.exit(0)                      # no zeroconf, nothing to advertise with

assert ippfix.subtype_pointer_is_sound(), 'this zeroconf cannot do the trick'

def queue_info(name, type_='_ipp._tcp.local.'):
    return ServiceInfo(type_, f'{name}.{type_}', port=6310,
                       properties={'rp': f'ipp/{name}'},
                       server='192.0.2.10.', parsed_addresses=['192.0.2.10'])

subtype = ippfix.AIRPRINT_SUBTYPE_PREFIX + '_ipp._tcp.local.'
base = queue_info('office')
ptr = ippfix.subtype_pointer(subtype, base)

# A subtype is a pointer and nothing else: named for the subtype, aimed at an
# instance that already exists. RFC 6763 7.1.
record = ptr.dns_pointer()
assert record.name == subtype, record.name
assert record.alias == base.name, record.alias
assert subtype == '_universal._sub._ipp._tcp.local.', subtype

# Neither registry index may see the pointer as a peer of its own target. The
# name collision would decide which of the two gets published and silently
# drop the other; the hostname collision would make unregistering either omit
# the address goodbyes for the other.
assert ptr.key != base.key, ptr.key
assert ptr.server_key != base.server_key, ptr.server_key

# ... which is what a real registry has to agree with. The queue is the only
# thing under its hostname, and the subtype resolves to the queue.
reg = ServiceRegistry()
reg.async_add(base)
reg.async_add(ptr)
assert reg.async_get_info_name(base.key) is base
assert reg.async_get_info_name(ptr.key) is ptr
under_host = reg.async_get_infos_server(base.server_key)
assert under_host == [base], [i.name for i in under_host]
answers = reg.async_get_infos_type(subtype)
assert [i.name for i in answers] == [base.name], [i.name for i in answers]
# And the base type still answers with the queue alone -- no junk instance
# whose own name contains '._sub.', which is what registering a subtype as an
# ordinary service would have produced.
plain = reg.async_get_infos_type('_ipp._tcp.local.')
assert [i.name for i in plain] == [base.name], [i.name for i in plain]

# Several queues share a hostname and a port, so the pointers must stay
# distinct from each other as well as from the queues.
reg2 = ServiceRegistry()
names = []
for q in ('office', 'lab'):
    for type_ in ('_ipp._tcp.local.', '_ipps._tcp.local.'):
        info = queue_info(q, type_)
        reg2.async_add(info)
        sub = ippfix.AIRPRINT_SUBTYPE_PREFIX + type_
        reg2.async_add(ippfix.subtype_pointer(sub, info))
        names.append(info.name)
got = sorted(i.name for i in reg2.async_get_infos_type(subtype))
assert got == sorted(n for n in names if n.endswith('_ipp._tcp.local.')), got
assert len(reg2.async_get_infos_server('192.0.2.10.')) == 4, 'queues only'
PY2

python3 - <<'PY2' && ok 'withdrawing the subtype leaves the queue itself alone' || bad 'subtype withdrawal'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix
try:
    from zeroconf import ServiceInfo
    from zeroconf._services.registry import ServiceRegistry
except ImportError:
    sys.exit(0)

subtype = ippfix.AIRPRINT_SUBTYPE_PREFIX + '_ipp._tcp.local.'
base = ServiceInfo('_ipp._tcp.local.', 'office._ipp._tcp.local.', port=6310,
                   properties={'rp': 'ipp/office'}, server='192.0.2.10.',
                   parsed_addresses=['192.0.2.10', '2001:db8::10'])
ptr = ippfix.subtype_pointer(subtype, base)

# The pointer answers with the queue's addresses, both families. Built from
# .addresses instead of .parsed_addresses() it would quietly serve IPv4 only.
assert ptr.parsed_addresses() == base.parsed_addresses(), ptr.parsed_addresses()

# Retracting a subtype must put exactly one kind of record on the wire. The
# forbidden path -- unregister_service, or leaving the pointer in the registry
# for close() to sweep up -- also emits zero-TTL SRV, TXT and address records
# named after a queue that is still being served.
retraction = ptr.dns_pointer(override_ttl=0)
assert retraction.ttl == 0 and retraction.name == subtype, retraction
assert retraction.alias == base.name, retraction

# ... so the pointer has to be gone from the registry before close() runs.
reg = ServiceRegistry()
reg.async_add(base)
reg.async_add(ptr)
reg.async_remove(ptr)
left = reg.async_get_service_infos()
assert left == [base], [i.name for i in left]
assert reg.async_get_infos_type(subtype) == [], 'pointer still answering'
assert reg.async_get_infos_type('_ipp._tcp.local.') == [base]
PY2

python3 - <<'PY2' && ok 'a zeroconf that breaks the trick disables only the subtype' || bad 'subtype fallback'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix
try:
    import zeroconf                                              # noqa: F401
except ImportError:
    sys.exit(0)

# The shape rests on an implementation detail no API promises. If an upgrade
# ever changes it, the proxy must say so and carry on printing rather than
# refuse to serve a queue over a lost colour profile.
real = ippfix.subtype_pointer
ippfix.subtype_pointer = lambda *a, **k: (_ for _ in ()).throw(TypeError('x'))
try:
    assert ippfix.subtype_pointer_is_sound() is False
finally:
    ippfix.subtype_pointer = real
assert ippfix.subtype_pointer_is_sound() is True
PY2

echo 'address selection'
python3 - <<'PY' && ok 'excludes unusable IPv6 addresses' || bad 'address selection'
import sys, socket
sys.path.insert(0, '.')
import ippfix

sample = (
    # address                          idx plen scope flags dev
    ('20010db8000000000000000000000001', '02', '40', '00', '00', 'eth0'),  # keep
    ('fe800000000000000000000000000001', '02', '40', '20', '00', 'eth0'),  # link-local
    ('20010db8000000000000000000000002', '02', '40', '00', '01', 'eth0'),  # temporary
    ('20010db8000000000000000000000003', '02', '40', '00', '20', 'eth0'),  # deprecated
    ('20010db8000000000000000000000004', '02', '40', '00', '40', 'eth0'),  # tentative
    ('20010db8000000000000000000000005', '02', '40', '00', '00', 'eth1'),  # other iface
    ('00000000000000000000000000000001', '01', '80', '10', '80', 'lo'),    # loopback
)
text = ''.join(' '.join(row) + '\n' for row in sample)

import io
real_open = ippfix.open if hasattr(ippfix, 'open') else open
def fake_open(path, *a, **k):
    if path == '/proc/net/if_inet6':
        return io.StringIO(text)
    return real_open(path, *a, **k)

ippfix.open = fake_open
try:
    every = ippfix.global_ipv6()
    scoped = ippfix.global_ipv6('eth0')
finally:
    del ippfix.open

assert every == ['2001:db8::1', '2001:db8::5'], every
assert scoped == ['2001:db8::1'], scoped
PY

echo 'defont'
if command -v gs >/dev/null 2>&1; then
  # Build a PDF that really does embed a font program.
  cat > "$work/in.ps" <<'PS'
/NimbusRoman-Regular findfont 24 scalefont setfont
72 720 moveto (Embedded font sample 0123456789) show
showpage
PS
  gs -q -dNOPAUSE -dBATCH -dSAFER -sDEVICE=pdfwrite -dEmbedAllFonts=true \
     -sOutputFile="$work/in.pdf" "$work/in.ps" >/dev/null 2>&1
  # Ghostscript 10.06 writes PDF 1.7 with compressed object streams by default,
  # so the font dictionary is really there but invisible to grep. Look inside.
  seefonts="python3 -c \"
import re, sys, zlib
d = open(sys.argv[1], 'rb').read()
if b'/FontFile' in d:
    sys.exit(0)
for m in re.finditer(rb'/Type\\s*/ObjStm.*?stream\\r?\\n', d, re.S):
    e = d.find(b'endstream', m.end())
    if e < 0:
        continue
    try:
        if b'/FontFile' in zlib.decompress(d[m.end():e].rstrip(b'\\r\\n')):
            sys.exit(0)
    except Exception:
        pass
sys.exit(1)\""
  check 'test input really embeds a font' "$seefonts '$work/in.pdf'"
  ./defont < "$work/in.pdf" > "$work/out.pdf" 2>/dev/null
  check 'removes every font program'  "! grep -qa '/FontFile' '$work/out.pdf'"
  check 'output is still a PDF'       "head -c 5 '$work/out.pdf' | grep -qa '%PDF-'"
  # A lossless image must not come back lossy. -dAutoFilterColorImages=false
  # does not mean "leave the encoding alone", it means "use ColorImageFilter",
  # whose default is /DCTEncode -- so switching auto-selection off is what
  # switches JPEG on, and every Flate image went to the printer re-encoded.
  python3 - "$work/image.pdf" <<'PY2'
import sys, zlib
w = h = 24
raw = bytearray()
for y in range(h):                       # a PNG-predictor-free raw RGB image
    raw.append(0)
    for x in range(w):
        raw += bytes((x * 10 % 256, y * 10 % 256, 128))
img = zlib.compress(bytes(bytearray(b for i, b in enumerate(raw)
                                    if i % (w * 3 + 1))), 9)
img = zlib.compress(bytes(raw), 9)
objs = {
    1: b'<< /Type /Catalog /Pages 2 0 R >>',
    2: b'<< /Type /Pages /Count 1 /Kids [ 3 0 R ] >>',
    3: (b'<< /Type /Page /Parent 2 0 R /MediaBox [ 0 0 200 200 ]'
        b' /Resources << /XObject << /Im0 5 0 R >> >> /Contents 4 0 R >>'),
}
stream = b'q 150 0 0 150 25 25 cm /Im0 Do Q\n'
objs[4] = b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'endstream'
objs[5] = (b'<< /Type /XObject /Subtype /Image /Width %d /Height %d'
           b' /ColorSpace /DeviceRGB /BitsPerComponent 8'
           b' /Filter /FlateDecode /DecodeParms << /Predictor 15 /Colors 3'
           b' /BitsPerComponent 8 /Columns %d >> /Length %d >>\nstream\n'
           % (w, h, w, len(img)) + img + b'\nendstream')
out = bytearray(b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n')
offsets = {}
for num in sorted(objs):
    offsets[num] = len(out)
    out += b'%d 0 obj\n' % num + objs[num] + b'\nendobj\n'
at = len(out)
out += b'xref\n0 %d\n0000000000 65535 f \n' % (max(objs) + 1)
for num in range(1, max(objs) + 1):
    out += b'%010d 00000 n \n' % offsets[num]
out += (b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'
        % (max(objs) + 1, at))
open(sys.argv[1], 'wb').write(bytes(out))
PY2
  ./defont < "$work/image.pdf" > "$work/image.out" 2>/dev/null
  check 'a losslessly compressed image is not re-encoded as JPEG'         "! grep -qa DCTDecode '$work/image.out'"
  check 'and the image is still there' "grep -qa FlateDecode '$work/image.out'"

  printf 'UNIRAST\0not a pdf at all' > "$work/raster.bin"
  ./defont < "$work/raster.bin" > "$work/raster.out" 2>/dev/null
  check 'passes non-PDF through unchanged' "cmp -s '$work/raster.bin' '$work/raster.out'"
  # A file gs would interpret as PostScript must never reach it.
  printf '%%!PS-Adobe-3.0\n%%PDF-1.4\n(RAN) print\n' > "$work/confuse.ps"
  ./defont < "$work/confuse.ps" > "$work/confuse.out" 2>/dev/null
  check 'refuses PostScript disguised as PDF' "cmp -s '$work/confuse.ps' '$work/confuse.out'"
  # A document whose outlined form exceeds what the printer accepts as a PDF
  # must come back as raster rather than as something that will be rejected.
  MAX_PDF_BYTES=1000 ./defont < "$work/in.pdf" > "$work/big.out" 2>/dev/null
  check 'falls back to raster when the PDF would be too large' "head -c 7 '$work/big.out' | grep -qa UNIRAST"

  # The per-printer header reaches a Ghostscript command line. Ghostscript has
  # devices that have been used to defeat -dSAFER, so only the ones this tool
  # emits may be named.
  { printf '%%%%ippfix device=uniprint dpi=600 maxpdf=1000\n'; cat "$work/in.pdf"; } \
    > "$work/inject.pdf"
  ./defont < "$work/inject.pdf" > "$work/inject.out" 2>"$work/inject.err"
  check 'refuses an unknown raster device' "grep -q 'refusing unknown raster device' '$work/inject.err'"
  check 'still produces output after refusing one' "[ -s '$work/inject.out' ]"

  # The exit status is part of the answer, so it is captured rather than
  # discarded: passing the input through IS the success case here, and a
  # `|| true` that hides a non-zero status would let a converter that failed
  # outright pass this as long as it happened to leave a file behind.
  printf '%%PDF-1.4 truncated and broken' > "$work/broken.pdf"
  brokenrc=0
  ./defont < "$work/broken.pdf" > "$work/broken.out" 2>/dev/null || brokenrc=$?
  check 'a broken PDF still produces a document, and exits 0' \
        "[ \"\$brokenrc\" = 0 ] && [ -s '$work/broken.out' ] && \
         head -c 5 '$work/broken.out' | grep -qa '%PDF-'"
else
  skip 'defont (ghostscript not installed)'
fi

echo 'hardening'
python3 - <<'PY2' && ok 'refuses hostile IPP and oversized input' || bad 'hardening'
import sys, struct
sys.path.insert(0, '.')
import ippcodec as ipp
import ippfix

# A run of delimiter bytes used to allocate one object per byte: 2MB of input
# became ~250MB of heap and OOM-killed the daemon.
try:
    ipp.parse(bytes([2, 0, 0, 0x0b, 0, 0, 0, 1]) + b'\x00' * 2_000_000)
    raise AssertionError('unbounded group allocation still accepted')
except ValueError:
    pass

# Tags that are not valid delimiters must be refused outright.
try:
    ipp.parse(bytes([2, 0, 0, 0x0b, 0, 0, 0, 1]) + b'\x09')
    raise AssertionError('invalid delimiter accepted')
except ValueError:
    pass

# Operations a print client never needs must not reach the printer. The
# printer may be reachable only through this proxy, so relaying these would
# hand every LAN host administrative control of it.
for op in (0x0013, 0x0003, 0x0007, 0x0012, 0x000D):
    assert op not in ippfix.ALLOWED_OPS, hex(op)
for op in (0x0002, 0x0004, 0x0005, 0x0006, 0x0009, 0x000B):
    assert op in ippfix.ALLOWED_OPS, hex(op)

# Attributes naming a resource the printer would fetch must be stripped.
q = ippfix.parse_queue('t=ipp://printer.example/ipp/print')
m = ipp.new_request(0x0002, 1, 'ipp://attacker/x')
g = m.operation()
g.replace('document-uri', ipp.TAG_URI, ['http://attacker.example/payload'])
g.replace('job-name', ipp.TAG_NAME, ['x'])
ippfix.rewrite_request(q, m)
assert g.index_of('document-uri') < 0, 'document-uri survived'
assert g.get_str('printer-uri') == 'ipp://printer.example/ipp/print'
assert g.index_of('job-name') >= 0, 'stripped too much'
PY2

python3 - <<'PY2' && ok 'never lets the sender pick the interpreter' || bad 'interpreter selection'
import sys
sys.path.insert(0, '.')
from ippfix import normalise_pdf

# Ghostscript reads %PDF- at a line start as PDF and anything else as
# PostScript, where the historical -dSAFER escapes live. A document must never
# be able to choose the PostScript path by looking like a PDF to us.
assert normalise_pdf(b'%PDF-1.4\n1 0 obj') is not None
assert normalise_pdf(b'junk\n%PDF-1.4\n1 0 obj') is not None
assert normalise_pdf(b'%!PS-Adobe-3.0\n%PDF-1.4\n') is None
assert normalise_pdf(b'%%Title: %PDF-1.4 report\n') is None
assert normalise_pdf(b'%!PS\n(x) print\n') is None
assert normalise_pdf(b'no marker here') is None
# Whatever comes back must start exactly at the header.
assert normalise_pdf(b'junk\n%PDF-1.4\nx').startswith(b'%PDF-')
PY2

python3 - <<'PY2' && ok 'font-cost estimate ranks known outcomes correctly' || bad 'cost estimate'
import struct
import sys
sys.path.insert(0, '.')
from ippfix import estimate_font_cost


def sfnt(padding):
    """A font program of a chosen size. Its declared glyph count is set high
    deliberately: measurement showed that number does not affect cost, and a
    test that rewarded it would re-introduce the model it disproved."""
    maxp = struct.pack('>IH', 0x00005000, 65535)
    off = 12 + 32
    head = (struct.pack('>IHHHH', 0x00010000, 2, 0, 0, 0)
            + b'maxp' + struct.pack('>III', 0, off, len(maxp))
            + b'glyf' + struct.pack('>III', 0, off + len(maxp), padding))
    return head + maxp + bytes(padding)


def pdf(font_bytes, drawn):
    prog = sfnt(font_bytes)
    text = b'BT ' + b' '.join(b'<%04X> Tj' % g for g in range(1, drawn + 1)) + b' ET'
    out = bytearray(b'%PDF-1.4\n')
    out += b'1 0 obj\n<< /Length1 %d /Length %d >>\nstream\n' % (len(prog), len(prog))
    out += prog + b'\nendstream\nendobj\n'
    out += b'2 0 obj\n<< /Type /FontDescriptor /FontFile2 1 0 R >>\nendobj\n'
    out += b'3 0 obj\n<< /Type /Font /Subtype /Type0 /DescendantFonts [4 0 R] >>\nendobj\n'
    out += b'4 0 obj\n<< /Type /Font /Subtype /CIDFontType2 /FontDescriptor 2 0 R >>\nendobj\n'
    out += b'5 0 obj\n<< /Length %d >>\nstream\n' % len(text) + text + b'\nendstream\nendobj\n'
    out += (b'6 0 obj\n<< /Type /Page /Resources << /Font << /F1 3 0 R >> >> '
            b'/Contents 5 0 R >>\nendobj\n')
    return bytes(out)


# A huge declared count with few glyphs drawn must stay cheap: a font declaring
# 65535 glyphs and drawing 27 printed on real hardware.
assert estimate_font_cost(pdf(4096, 20)) < 100

# Glyphs drawn dominate.
few, many = estimate_font_cost(pdf(4096, 20)), estimate_font_cost(pdf(4096, 700))
assert many - few > 600, (few, many)

# The font program itself costs something too: two large fonts failed at 300
# glyphs where one small font survived 523.
small, large = estimate_font_cost(pdf(4096, 100)), estimate_font_cost(pdf(2_000_000, 100))
assert large > small + 400, (small, large)

# Unreadable input must never be reported as cheap.
assert estimate_font_cost(b'%PDF-1.4\n/FontFile2 7 0 R\n') is None
PY2

python3 - <<'PY2' && ok 'recognises what conversion handed back' || bad 'format sniffing'
import sys
sys.path.insert(0, '.')
from ippfix import sniff_format
assert sniff_format(b'%PDF-1.4\\n') == 'application/pdf'
assert sniff_format(b'UNIRAST\\x00\\x00') == 'image/urf'
assert sniff_format(b'RaS2rest') == 'image/pwg-raster'
assert sniff_format(b'PCLmrest') == 'application/PCLm'
assert sniff_format(b'nonsense') is None
PY2

python3 - <<'PY2' && ok 'unreadable input is never scored as cheap' || bad 'estimator safety'
import sys, zlib
sys.path.insert(0, '.')
from ippfix import estimate_font_cost

page = b'%PDF-1.4\n1 0 obj\n<< /Type /Page /Contents 2 0 R >>\nendobj\n'

# A stream that expands enormously must not be inflated, and must not then be
# scored as "this page draws nothing".
bomb = zlib.compress(bytes(64 * 1024 * 1024), 9)
pdf = (page + b'2 0 obj\n<< /Filter /FlateDecode /Length '
       + str(len(bomb)).encode() + b' >>\nstream\n' + bomb
       + b'\nendstream\nendobj\n')
assert estimate_font_cost(pdf) is None, 'decompression bomb scored as readable'

# Contents we cannot resolve likewise means "convert", not "safe".
assert estimate_font_cost(page) is None

# But a page that genuinely has no fonts is cheap, and must still say so.
plain = (page + b'2 0 obj\n<< /Length 18 >>\nstream\n0 0 9 9 re f\n'
         b'endstream\nendobj\n')
cost = estimate_font_cost(plain)
assert cost is not None and cost < 100, cost

# The cost is per page, so it must not grow simply because a document is long.
many = page * 3 + b'2 0 obj\n<< /Length 18 >>\nstream\n0 0 9 9 re f\nendstream\nendobj\n'
assert estimate_font_cost(many) == cost, 'estimate grew with page count'
PY2

# 77 is this suite's word for "not run", chosen because it is what automake's
# test protocol uses and because it cannot be confused with a pass.
worst=0
python3 - <<'PY2' || worst=$?
import sys, zlib
sys.path.insert(0, '.')
from ippfix import estimate_font_cost

# The fault is per page, so a hundred-page report is not safe because most of
# its pages are dull: one chart, cover or equation page drawing an unusual set
# of glyphs breaks the whole job. The estimate must therefore report the WORST
# page, never an average and never the first one it happens to look at.
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
try:
    font = open(FONT, 'rb').read()
except OSError:
    sys.exit(77)                     # no font installed; nothing to measure

def esc(b):
    return b.replace(b'\\', b'\\\\').replace(b'(', b'\\(').replace(b')', b'\\)')

def build(total, odd_index=None):
    out = bytearray(b'%PDF-1.4\n')
    offs = {}
    def add(num, raw):
        offs[num] = len(out)
        out.extend(b'%d 0 obj\n' % num + raw + b'\nendobj\n')
    kids = ' '.join('%d 0 R' % (5 + i) for i in range(total))
    add(1, b'<< /Type /Catalog /Pages 2 0 R >>')
    add(2, ('<< /Type /Pages /Kids [%s] /Count %d >>' % (kids, total)).encode())
    add(3, ('<< /Type /Font /Subtype /TrueType /BaseFont /DejaVuSans '
            '/FirstChar 32 /LastChar 126 /Widths [%s] /FontDescriptor 4 0 R >>'
            % ' '.join(['600'] * 95)).encode())
    comp = zlib.compress(font, 9)
    add(4, ('<< /Type /FontDescriptor /FontName /DejaVuSans /Flags 32 '
            '/FontBBox [-1021 -463 1793 1232] /ItalicAngle 0 /Ascent 928 '
            '/Descent -236 /CapHeight 700 /StemV 80 /FontFile2 %d 0 R >>'
            % (5 + total)).encode())
    for p in range(total):
        add(5 + p, ('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
                    '/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>'
                    % (5 + total + 1 + p)).encode())
    add(5 + total,
        b'<< /Length %d /Length1 %d /Filter /FlateDecode >>\nstream\n'
        % (len(comp), len(font)) + comp + b'\nendstream')
    for p in range(total):
        txt = esc(bytes(range(33, 127))) if p == odd_index else b'the quick fox'
        body = b'BT /F1 9 Tf 36 756 Td (' + txt + b') Tj ET'
        add(5 + total + 1 + p,
            b'<< /Length %d >>\nstream\n' % len(body) + body + b'\nendstream')
    x = len(out)
    n = max(offs) + 1
    out += b'xref\n0 %d\n0000000000 65535 f \n' % n
    for i in range(1, n):
        out += b'%010d 00000 n \n' % offs.get(i, 0)
    out += (b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'
            % (n, x))
    return bytes(out)

alone = estimate_font_cost(build(1, 0))
plain = estimate_font_cost(build(100))
assert alone > plain, (alone, plain)
# Wherever the costly page sits, the answer is the same as that page alone.
for where in (0, 50, 99):
    got = estimate_font_cost(build(100, where))
    assert got == alone, ('diluted at position %d' % where, got, alone)
PY2
case "$worst" in
  0)  ok 'one costly page is not diluted by a long document' ;;
  77) skip 'per-page worst case (DejaVuSans not installed)' ;;
  *)  bad 'per-page worst case' ;;
esac

python3 - <<'PY2' && ok 'offers only formats it can stand behind' || bad 'format policy'
import sys
sys.path.insert(0, '.')
from ippfix import SAFE_FORMATS

# PostScript is handled by the interpreter that fails and cannot be converted
# the way PDF is, so it must never be offered.
assert 'application/postscript' not in SAFE_FORMATS
# PCL uses a different interpreter and is a legitimate choice; withholding it
# would remove a working path for no reason.
assert 'application/vnd.hp-PCL' in SAFE_FORMATS
assert 'application/vnd.hp-PCLXL' in SAFE_FORMATS
assert 'application/pdf' in SAFE_FORMATS
PY2

echo 'supply levels'
# Every case here runs against the CAPTURED reply, not a hand-built one, so the
# contradiction under test is the real firmware's and not one this suite made
# up to be convenient.
python3 - <<'PY2' && ok 'corrects a printer that contradicts its own supply gauge' || bad 'supply clamp'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
import ippfix
from fakeprinter import captured_attributes

def group(**edits):
    g = ipp.parse(captured_attributes()).group(ipp.PRINTER_ATTRS)
    for name, (tag, vals) in edits.items():
        g.replace(name.replace('_', '-'), tag, vals)
    return g

def levels(g):
    return [int.from_bytes(v, 'big', signed=True) for v in g.get('marker-levels')]

INTS = ipp.TAG_INTEGER
KW = ipp.TAG_KEYWORD

# The printer as captured: three colours at 0, a low mark of 1, and a reason
# that says only that toner is low. It is calling them empty and warning that
# they are low in the same breath.
g = group()
assert levels(g) == [0, 0, 0, 55], levels(g)
assert ippfix.clamp_supply_levels(g) is not None
assert levels(g) == [1, 1, 1, 55], levels(g)

# The supply it does NOT contradict itself about is left exactly alone. This is
# the whole point: the correction must not cost the one reading worth having.
assert levels(g)[3] == 55

# Once the printer says a supply is really empty it has stopped contradicting
# itself, and its numbers are the truth again.
for reason in ('toner-empty-warning', 'toner-empty-error',
               'marker-supply-empty-warning'):
    g = group(printer_state_reasons=(KW, [reason]))
    assert ippfix.clamp_supply_levels(g) is None, reason
    assert levels(g) == [0, 0, 0, 55], (reason, levels(g))

# A level at or above the mark is not a contradiction and is not touched.
g = group(marker_levels=(INTS, [ipp.i32(1), ipp.i32(9), ipp.i32(0), ipp.i32(55)]))
ippfix.clamp_supply_levels(g)
assert levels(g) == [1, 9, 1, 55], levels(g)

# RFC 8011 uses -1, -2 and -3 for "unknown". A printer admitting it does not
# know is not contradicting itself, and inventing a level for it would be the
# very thing this function exists to avoid.
g = group(marker_levels=(INTS, [ipp.i32(-1), ipp.i32(-2), ipp.i32(-3), ipp.i32(55)]))
assert ippfix.clamp_supply_levels(g) is None
assert levels(g) == [-1, -2, -3, 55], levels(g)

# Nothing to compare against means nothing to correct.
g = group()
g.remove('marker-low-levels')
assert ippfix.clamp_supply_levels(g) is None
assert levels(g) == [0, 0, 0, 55]

# Arrays that do not line up cannot be reasoned about pairwise.
g = group(marker_low_levels=(INTS, [ipp.i32(1), ipp.i32(1)]))
assert ippfix.clamp_supply_levels(g) is None
assert levels(g) == [0, 0, 0, 55]

# A mark outside 1..100 is not a threshold worth trusting.
g = group(marker_low_levels=(INTS, [ipp.i32(200)] * 4))
assert ippfix.clamp_supply_levels(g) is None

# Correcting it must leave a message a printer will still accept.
g = group()
ippfix.clamp_supply_levels(g)
msg = ipp.parse(captured_attributes())
for i, grp in enumerate(msg.groups):
    if grp.tag == ipp.PRINTER_ATTRS:
        msg.groups[i] = g
assert ipp.parse(ipp.serialize(msg)).group(ipp.PRINTER_ATTRS).get('marker-levels')

# Running it twice must not walk the numbers upward.
g = group()
ippfix.clamp_supply_levels(g)
assert ippfix.clamp_supply_levels(g) is None
assert levels(g) == [1, 1, 1, 55]
PY2

python3 - <<'PY2' && ok 'the correction can be turned off per printer' || bad 'supply-levels option'
import sys
sys.path.insert(0, '.')
import ippfix

assert ippfix.Queue('a', 'ipp://p/ipp/print').clamp_supplies is True
assert ippfix.Queue('a', 'ipp://p/ipp/print?supply-levels=clamped').clamp_supplies is True
assert ippfix.Queue('a', 'ipp://p/ipp/print?supply-levels=raw').clamp_supplies is False
assert ippfix.Queue('a', 'ipp://p/ipp/print?supply-levels=RAW').clamp_supplies is False
# A mistyped value must be refused, not quietly taken as one of the two.
for bad in ('yes', 'off', ''):
    try:
        ippfix.Queue('a', f'ipp://p/ipp/print?supply-levels={bad}')
    except ValueError:
        continue
    raise AssertionError(f'accepted supply-levels={bad!r}')
PY2

echo 'relay path' 
# The mock the rest of this section runs against. If it stops behaving like the
# printer it was captured from, every test built on it quietly stops meaning
# anything, so it is checked first and on its own.
python3 - <<'PY2' && ok 'the mock printer matches the one that was captured' || bad 'fake printer'
import sys, threading
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, captured_attributes

raw = captured_attributes()
# Captured off the wire, so the codec must round-trip it exactly. This is the
# only IPP message in the tree that no code here produced.
assert ipp.serialize(ipp.parse(raw)) == raw, 'the fixture does not round-trip'
group = ipp.parse(raw).group(ipp.PRINTER_ATTRS)
assert len(group.names()) == 130, len(group.names())
assert group.get_str('printer-make-and-model') == 'HP ColorLaserJet MFP M282-M285'
# The whole reason the proxy serialises jobs. If a firmware update ever makes
# this true, the queue lock stops being a workaround and becomes a bottleneck.
assert group.get('multiple-document-jobs-supported') == [b'\x00']
# House rule: no real network detail in the tree. Checked by shape -- anything
# that looks like a private address, or like the MAC-derived names HP builds --
# and never against the values that were substituted out, because an assertion
# naming those would put them straight back into the tree.
import re
assert not re.search(rb'\b(?:10|127|192\.168|169\.254|'
                     rb'172\.(?:1[6-9]|2[0-9]|3[01]))\.[0-9]', raw), 'address'
assert not re.search(rb'NPI(?!000000)[0-9A-Fa-f]{6}', raw), 'MAC-derived name'
assert not re.search(rb'\b(?!0{12})[0-9a-f]{12}\b', raw), 'a MAC'

def submit(printer, request_id=1):
    """One Print-Job, straight at the mock, with no proxy in between."""
    import http.client
    msg = ipp.new_request(0x0002, request_id, printer.uri)
    msg.operation().replace('document-format', ipp.TAG_MIMETYPE,
                            ['application/pdf'])
    msg.data = b'%PDF-1.4\n'
    body = ipp.serialize(msg)
    conn = http.client.HTTPConnection(printer.host, printer.port, timeout=5)
    conn.request('POST', printer.path, body=body,
                 headers={'Content-Type': 'application/ipp',
                          'Content-Length': str(len(body))})
    reply = ipp.parse(conn.getresponse().read())
    conn.close()
    return reply


before = threading.active_count()
with FakePrinter() as printer:
    assert printer.snmp_get('h', '1.3.6.1.2.1.43.10.2.1.3.1.1') == 7

    assert submit(printer, 1).code == 0x0000
    # A second job while one is active must be an error. A proxy bug that
    # interleaves jobs then shows up as a red test rather than as ruined paper.
    assert submit(printer, 2).code == 0x0509, 'a concurrent job was accepted'

    job = printer.jobs[0]
    assert (job.state, job.impressions) == (3, 0)
    printer.clock.advance(5)
    assert (job.state, job.impressions) == (5, 0), 'pending did not become processing'
    printer.clock.advance(5)
    assert (job.state, job.impressions) == (9, 1), 'processing did not complete'
    assert printer.page_counter == 1001, 'the page counter did not follow'
    assert submit(printer, 3).code == 0x0000, 'a finished job still blocks the queue'

    # Job history is bounded: a long run must not accumulate without end.
    for n in range(printer.MAX_JOBS * 2):
        printer.clock.advance(5)
        printer.clock.advance(5)
        submit(printer, 10 + n)
    assert len(printer.jobs) <= printer.MAX_JOBS, len(printer.jobs)

with FakePrinter(mode='hold_job') as printer:
    assert submit(printer, 1).code == 0x0000
    for _ in range(4):
        printer.clock.advance(5)
    held = printer.jobs[0]
    assert (held.state, held.reasons) == (3, ['media-empty']), held.reasons
    printer.release()                      # as refilling the tray would
    printer.clock.advance(5)
    printer.clock.advance(5)
    assert (held.state, held.impressions) == (9, 1)

with FakePrinter(mode='reject_job') as printer:
    assert submit(printer, 1).code == 0x0000
    printer.clock.advance(5)
    assert printer.jobs[0].state == 8, 'a rejected job must end aborted'

with FakePrinter(mode='silent_loss') as printer:
    assert submit(printer, 1).code == 0x0000
    printer.clock.advance(5)
    printer.clock.advance(5)
    # Completed, and nothing marked: the fault this whole project exists for.
    assert (printer.jobs[0].state, printer.jobs[0].impressions) == (9, 0)
    assert printer.page_counter == 1000, 'nothing marked must not move the counter'

# ...and nothing is left running afterwards.
assert threading.active_count() == before, 'the mock leaked a thread'
PY2
# Four things measured on the real device, each of which was a paragraph
# somebody had to remember. Modelled in the mock so that code which forgets one
# fails a test rather than a sheet of paper. Each block is its own check, so a
# regression names the finding it broke.
python3 - <<'PY2' && ok 'sides is ignored unless media is sent with it' || bad 'sides quirk'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, job_request, post

SIDES = ('sides', ipp.TAG_KEYWORD, ['two-sided-long-edge'])
MEDIA = ('media', ipp.TAG_KEYWORD, ['na_letter_8.5x11in'])


def submit(printer, request_id, job_attrs):
    msg = job_request(0x0002, request_id, printer.uri, job_attrs=job_attrs,
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = b'%PDF-1.4\n'
    return post(printer, msg)


with FakePrinter() as printer:
    # sides on its own: the job is taken, the request is dropped, and the
    # printer says so. 0x0001 is
    # successful-ok-ignored-or-substituted-attributes.
    reply = submit(printer, 1, [SIDES])
    assert reply.code == 0x0001, hex(reply.code)
    unsupported = reply.group(ipp.UNSUPPORTED_ATTRS)
    assert unsupported is not None, 'sides was dropped without saying so'
    assert unsupported.get_str('sides') == 'two-sided-long-edge'
    job = printer.jobs[-1]
    assert (job.sides, job.sides_ignored) == (None, True)
    assert job.duplexed is not True, 'a dropped sides must not duplex'
    printer.clock.advance(5)
    printer.clock.advance(5)

    # The same request with media beside it in the same job group: taken, and
    # this time applied. This is the whole quirk -- the device resolves its
    # duplex-unsupported-media constraint by discarding sides rather than by
    # applying media-default, as RFC 8011 5.2 requires.
    reply = submit(printer, 2, [SIDES, MEDIA])
    assert reply.code == 0x0000, hex(reply.code)
    assert reply.group(ipp.UNSUPPORTED_ATTRS) is None, 'nothing to complain of'
    job = printer.jobs[-1]
    assert (job.sides, job.sides_ignored) == ('two-sided-long-edge', False)
    assert job.duplexed is True

    # A job asking for nothing is unaffected either way.
    printer.clock.advance(5)
    printer.clock.advance(5)
    reply = submit(printer, 3, [])
    assert reply.code == 0x0000 and reply.group(ipp.UNSUPPORTED_ATTRS) is None
PY2

python3 - <<'PY2' && ok 'the URF duplex byte decides, not the sides attribute' || bad 'urf duplex byte'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, job_request, post, urf_document, parse_urf

# Byte 14 of the stream: byte 2 of the first 32-byte page header, after the
# 8-byte magic and the 4-byte page count.
stream = urf_document(pages=2, duplex=1)
assert stream[14] == 1 and parse_urf(stream).duplex == 1
assert parse_urf(b'%PDF-1.4\n') is None, 'only a URF stream has a duplex byte'
assert parse_urf(b'UNIRAST\x00\x00\x00\x00\x01') is None, 'a truncated header'

with FakePrinter() as printer:
    msg = job_request(0x0002, 1, printer.uri,
                      document_format=(ipp.TAG_MIMETYPE, ['image/urf']),
                      job_attrs=[('sides', ipp.TAG_KEYWORD,
                                  ['two-sided-long-edge']),
                                 ('media', ipp.TAG_KEYWORD,
                                  ['na_letter_8.5x11in'])])
    msg.data = stream
    reply = post(printer, msg)
    # Measured on paper: 0x0000, nothing in unsupported-attributes, two
    # impressions, completed -- and two simplex sheets.
    assert reply.code == 0x0000, hex(reply.code)
    assert reply.group(ipp.UNSUPPORTED_ATTRS) is None
    job = printer.jobs[-1]
    assert job.sides == 'two-sided-long-edge', 'the attribute was accepted'
    assert job.urf_duplex == 1, job.urf_duplex
    assert job.duplexed is False, 'the stream must beat the attribute'
    for _ in range(3):
        printer.clock.advance(5)
    assert (job.state, job.impressions) == (9, 2), (job.state, job.impressions)
PY2

python3 - <<'PY2' && ok 'an unreadable raster stream aborts the job' || bad 'malformed raster'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, job_request, post, urf_document


def send(printer, request_id, data):
    msg = job_request(0x0002, request_id, printer.uri,
                      document_format=(ipp.TAG_MIMETYPE, ['image/urf']))
    msg.data = data
    return post(printer, msg)


with FakePrinter() as printer:
    # A colour space the device does not implement, which is what Ghostscript
    # produces when nobody passes -dcupsColorSpace. Measured: job-state 8,
    # aborted, 0 impressions -- and a physical error page, which is the part
    # this mock cannot model. The job is still accepted at the protocol level.
    assert send(printer, 1, urf_document(colorspace=7)).code == 0x0000
    job = printer.jobs[-1]
    assert (job.state, job.impressions) == (8, 0), (job.state, job.impressions)
    assert job.state not in (3, 5, 9), 'aborted, not silently dropped'
    printer.clock.advance(5)
    assert printer.jobs[-1].state == 8, 'an aborted job does not resume'

    # Truncated, and headerless: neither is something a marking engine can read.
    assert send(printer, 2, b'UNIRAST\x00\x00\x00\x00\x01').code == 0x0000
    assert printer.jobs[-1].state == 8
    assert send(printer, 3, b'not a raster stream at all').code == 0x0000
    assert printer.jobs[-1].state == 8

    # ...while a stream it can read is not aborted.
    assert send(printer, 4, urf_document(colorspace=19)).code == 0x0000
    assert printer.jobs[-1].state == 3, printer.jobs[-1].state
PY2

python3 - <<'PY2' && ok 'an oversized PDF is accepted unless the cap is enforced' || bad 'pdf cap'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import (FakePrinter, declared_pdf_cap, job_request, post)

# The cap comes from the captured attributes, not from a number written here.
assert declared_pdf_cap() == 75000 * 1024, declared_pdf_cap()

OVERSIZED = b'%PDF-1.4\n' + b'x' * 200


def send(printer, request_id, data):
    msg = job_request(0x0002, request_id, printer.uri,
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = data
    return post(printer, msg)


# A cap small enough to cross in a test. The real one is 76.8 MB, and the
# device printed a 92.5 MB PDF through it.
with FakePrinter(pdf_cap=64) as printer:
    assert send(printer, 1, OVERSIZED).code == 0x0000, 'the cap is advisory'
    assert len(printer.jobs) == 1
    printer.clock.advance(5)
    printer.clock.advance(5)

    # Enforced on demand, which is the only way to test what the proxy does
    # about a refusal. 0x0408 is client-error-request-entity-too-large.
    printer.mode = 'enforce_pdf_cap'
    assert send(printer, 2, OVERSIZED).code == 0x0408
    assert len(printer.jobs) == 1, 'a refused document must create no job'
    # Which is what makes sending something else instead safe.
    assert send(printer, 3, b'%PDF-1.4\n').code == 0x0000
    assert len(printer.jobs) == 2
PY2


# What the proxy actually puts on the wire for one Print-Job, byte for byte.
# Every attribute here is either forwarded untouched, rewritten, or stripped,
# and this is the only test that would notice a change to which is which. It is
# also the transcript any job-splitting work has to keep producing for the
# single-job case.
python3 - <<'PY2' && ok 'a Print-Job goes upstream byte for byte as pinned' || bad 'Print-Job transcript'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay

DOCUMENT = b'%PDF-1.4\n1 0 obj\n<< >>\nendobj\ntrailer\n<< >>\n%%EOF\n'

with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)
    msg = ipp.new_request(0x0002, 4242, 'ipp://192.0.2.10/ipp/office')
    op = msg.operation()
    op.replace('requesting-user-name', ipp.TAG_NAME, ['tester'])
    op.replace('job-name', ipp.TAG_NAME, ['transcript'])
    op.replace('document-format', ipp.TAG_MIMETYPE, ['application/pdf'])
    # Both of these must not survive: they would make the printer fetch a
    # resource of the sender's choosing.
    op.replace('job-uri', ipp.TAG_URI, ['ipp://192.0.2.10/ipp/office/9'])
    op.replace('document-uri', ipp.TAG_URI, ['http://attacker.example/x'])
    msg.data = DOCUMENT

    answer = relay(cfg, msg)
    assert answer.status == '200 OK', answer.status
    assert answer.headers['content-type'] == 'application/ipp'

    sent = printer.requests[-1][1]
    # The upstream port is whatever the kernel handed out, so it is the one
    # thing here that cannot be a constant. It used to be blanked by replacing
    # its digits with 00000, which silently required a five-digit port and so
    # depended on this host's ip_local_port_range -- a test that fails for a
    # reason unconnected to the code it covers. Build the expected attribute
    # from the mock's own host and port instead, length prefix and all, and the
    # digit count stops mattering. printer.host/.port are facts about the mock,
    # not values produced by the code under test, so this stays a real check.
    upstream = f'ipp://{printer.host}:{printer.port}/ipp/print'.encode()
    printer_uri = (b'E\x00\x0bprinter-uri'
                   + len(upstream).to_bytes(2, 'big') + upstream)

    expected = (
        b'\x02\x00'                          # version 2.0, as the client sent
        b'\x00\x02'                          # Print-Job
        b'\x00\x00\x10\x92'                  # request-id 4242, relayed unchanged
        b'\x01'                              # operation-attributes-tag
        b'G\x00\x12attributes-charset\x00\x05utf-8'
        b'H\x00\x1battributes-natural-language\x00\x05en-us'
        # Re-addressed to the printer, in the position printer-uri already had.
        + printer_uri +
        b'B\x00\x14requesting-user-name\x00\x06tester'
        b'B\x00\x08job-name\x00\ntranscript'
        b'I\x00\x0fdocument-format\x00\x0fapplication/pdf'
        # job-uri and document-uri are gone; nothing else was added or moved.
        b'\x03'                              # end-of-attributes-tag
        + DOCUMENT)                          # the document, byte for byte
    if sent != expected:
        for i, (a, b) in enumerate(zip(sent, expected)):
            if a != b:
                raise AssertionError(f'transcript differs at byte {i}: '
                                     f'{sent[i:i + 40]!r} != {expected[i:i + 40]!r}')
        raise AssertionError(f'transcript length {len(sent)} != {len(expected)}')

    # And what the client is told: the printer's job, wearing this proxy's URIs.
    job = answer.ipp.group(ipp.JOB_ATTRS)
    assert answer.ipp.code == 0x0000, hex(answer.ipp.code)
    assert answer.ipp.request_id == 4242
    assert job.get_int('job-id') == 101, 'the upstream job id is handed on as-is'
    assert job.get_str('job-uri') == 'ipp://192.0.2.10/ipp/office/101'
    assert job.get_str('job-printer-uri') == 'ipp://192.0.2.10/ipp/office'
PY2

# rewrite_response() edits about a dozen attributes of a reply that carries a
# hundred and thirty. Nothing asserted any of it, and a slip either way is
# invisible: writing one attribute too many breaks capability mirroring for
# every client, and writing one too few leaks the printer's own address to
# clients that may have no route to it. Diffed here against the captured reply.
python3 - <<'PY2' && ok 'rewrite_response changes exactly what it should' || bad 'rewrite_response diff'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
import ippfix
from fakeprinter import captured_attributes

raw = captured_attributes()
args = ippfix.build_parser().parse_args(
    ['--advertise', '192.0.2.10', '--no-ipv6',
     'office=ipp://192.0.2.10/ipp/print'])
queue = ippfix.parse_queue('office=ipp://192.0.2.10/ipp/print')
cfg = ippfix.Config(args, [queue])

before, after = ipp.parse(raw), ipp.parse(raw)
ippfix.rewrite_response(cfg, queue, after)
old, new = before.group(ipp.PRINTER_ATTRS), after.group(ipp.PRINTER_ATTRS)

# One attribute is removed outright, and every other one keeps its position:
# clients have been seen to depend on the order a printer states things in.
assert [n for n in old.names() if n != 'printer-supply-info-uri'] == new.names()
assert new.index_of('printer-supply-info-uri') < 0

# Exactly these, with exactly these values. Nothing else may differ.
expect = {
    'printer-uri-supported': [b'ipp://192.0.2.10/ipp/office',
                              b'ipps://192.0.2.10/ipp/office'],
    'printer-name': [b'office'],
    'printer-dns-sd-name': [b'office'],
    'printer-more-info': [b'http://192.0.2.10:631/'],
    # Re-served from this daemon, because clients may have no route to the
    # printer's own web server.
    'printer-icons': [b'http://192.0.2.10:631/ipp/office/icon-small.png',
                      b'http://192.0.2.10:631/ipp/office/icon-large.png'],
    'printer-strings-uri': [b'http://192.0.2.10:631/ipp/office/strings'],
    # Deliberately not the printer's own: a client that sees one printer-uuid
    # on two queues collapses them into one.
    'printer-uuid': [b'urn:uuid:5bfe0d22-2210-f2b6-05f0-dcfd091b13dc'],
    # application/postscript, and only that, is withheld. It is interpreted by
    # exactly the task that fails and cannot be converted the way PDF is.
    'document-format-supported': [b'image/urf', b'application/PCLm',
                                  b'application/octet-stream',
                                  b'application/pdf',
                                  b'application/vnd.hp-PCL',
                                  b'application/vnd.hp-PCLXL', b'image/jpeg'],
    # The one status attribute that is not passed through verbatim, and only
    # because the captured printer contradicts itself: it reports three colour
    # supplies at 0 -- below its own low mark of 1, which is it calling them
    # empty -- while warning merely that toner is low, staying idle and
    # accepting jobs. Clients that believe the number refuse to print at all.
    # Each of those three is reported at the printer's own low mark; black,
    # which the printer does not contradict itself about, keeps its real 55.
    'marker-levels': [b'\x00\x00\x00\x01', b'\x00\x00\x00\x01',
                      b'\x00\x00\x00\x01', b'\x00\x00\x007'],
}
changed = {n: new.get(n) for n in new.names() if old.get(n) != new.get(n)}
assert changed == expect, ('unexpected attribute changes: '
                           f'{sorted(set(changed) ^ set(expect))}')

# Three more are written and happen to land on what the printer already said.
# They are listed because "unchanged" here means "agreed with", not "left
# alone": a printer that answered differently would see them overwritten.
for name, values in (('uri-security-supported', [b'none', b'tls']),
                     ('uri-authentication-supported',
                      [b'requesting-user-name', b'requesting-user-name']),
                     ('document-format-default', [b'application/pdf'])):
    assert new.get(name) == values, (name, new.get(name))

# Everything else is passed through untouched, tag for tag and value for
# value, which is where feature parity and live status come from for free.
for name in old.names():
    if name in expect or name == 'printer-supply-info-uri':
        continue
    i, j = old.index_of(name), new.index_of(name)
    assert (old.items[i:i + old.run_length(i)]
            == new.items[j:j + new.run_length(j)]), name

# The operation group is not touched at all, and no group is added or dropped.
assert [g.tag for g in before.groups] == [g.tag for g in after.groups]
assert before.group(ipp.OPERATION_ATTRS).items \
       == after.group(ipp.OPERATION_ATTRS).items
assert (before.version, before.code, before.request_id) \
       == (after.version, after.code, after.request_id)

# NOTE, pinned as it is rather than fixed: printer-supply-info-uri is removed
# rather than re-served like the icons and strings beside it, so a client loses
# the supply page entirely instead of getting one it can reach. And the icon
# and strings URIs are http:// on the IPP port, which --require-tls does not
# serve -- so with that flag on, they point at nothing. Both look wrong; both
# are what this code does today.
PY2

# Job operations as they are relayed today. The upcoming split turns one client
# job into several upstream jobs, at which point every one of these has to keep
# meaning what it means here.
python3 - <<'PY2' && ok 'Cancel-Job, Get-Jobs and Get-Job-Attributes relay as they do today' || bad 'job operation relay'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

OURS = 'ipp://192.0.2.10/ipp/office'

with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)

    def send(op, request_id, **kw):
        return relay(cfg, job_request(op, request_id, OURS, **kw))

    first = send(0x0002, 1, document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    assert first.ipp.group(ipp.JOB_ATTRS).get_int('job-id') == 101

    # Get-Job-Attributes. The job id the client holds is the printer's own, and
    # the request is forwarded with it untouched; only printer-uri is
    # re-addressed.
    printer.clock.advance(5)
    got = send(0x0009, 2, job_id=101)
    job = got.ipp.group(ipp.JOB_ATTRS)
    assert got.ipp.code == 0x0000
    assert job.get_int('job-state') == 5, 'job-state must be relayed untouched'
    assert job.get_str('job-state-reasons') == 'job-printing'
    assert job.get_str('job-uri') == OURS + '/101'
    assert job.get_str('job-printer-uri') == OURS
    upstream = ipp.parse(printer.requests[-1][1])
    assert upstream.code == 0x0009 and upstream.request_id == 2
    assert upstream.operation().get_int('job-id') == 101
    assert upstream.operation().get_str('printer-uri') == queue.upstream_uri()

    # Get-Jobs. Every job group in the reply is rewritten, not just the first.
    printer.clock.advance(5)
    send(0x0002, 3, document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    listed = send(0x000A, 4)
    groups = [g for g in listed.ipp.groups if g.tag == ipp.JOB_ATTRS]
    assert len(groups) == 2, len(groups)
    assert [g.get_str('job-uri') for g in groups] == [OURS + '/101', OURS + '/102']
    assert all(g.get_str('job-printer-uri') == OURS for g in groups)

    # Cancel-Job, identified the way a print client identifies a job.
    assert send(0x0008, 5, job_id=102).ipp.code == 0x0000
    assert printer.job(102).state == 7, 'the cancel did not reach the printer'
    # Cancelling something already finished is relayed as the printer answers
    # it, not turned into a success. 0x0404 is client-error-not-possible,
    # which is what the real printer was measured to answer.
    assert send(0x0008, 6, job_id=101).ipp.code == 0x0404

    # RFC 8011 lets a client name a job by job-uri instead of by
    # (printer-uri, job-id). That form is translated into the numeric one
    # rather than relayed: relaying it would hand the printer a URI the sender
    # composed, and rewriting it would mean guessing the printer's own job-uri
    # spelling, which this device zero-pads and others do not.
    fresh = send(0x0002, 7, document_format=(ipp.TAG_MIMETYPE,
                                            ['application/pdf']))
    fresh_id = fresh.ipp.group(ipp.JOB_ATTRS).get_int('job-id')
    msg = ipp.new_request(0x0008, 8, OURS)
    msg.operation().replace('job-uri', ipp.TAG_URI, [f'{OURS}/{fresh_id}'])
    assert relay(cfg, msg).ipp.code == 0x0000
    sent = ipp.parse(printer.requests[-1][1]).operation()
    assert sent.index_of('job-uri') < 0, 'the sender-composed URI was relayed'
    assert sent.get_int('job-id') == fresh_id, sent.get_int('job-id')
    assert printer.job(fresh_id).state == 7, 'the cancel did not reach the printer'

    # An explicit job-id wins; job-uri is not allowed to contradict it, and a
    # job-uri with no number in it must not have one invented for it.
    import ippfix
    for uri, want in ((f'{OURS}/101', 102), ('ipp://x/ipp/print/none', 102)):
        m = job_request(0x0008, 9, OURS, job_id=102)
        m.operation().replace('job-uri', ipp.TAG_URI, [uri])
        ippfix.rewrite_request(queue, m)
        assert m.operation().get_int('job-id') == want, uri
    m = ipp.new_request(0x0008, 10, OURS)
    m.operation().replace('job-uri', ipp.TAG_URI, ['ipp://x/ipp/print/none'])
    ippfix.rewrite_request(queue, m)
    assert m.operation().index_of('job-id') < 0
PY2

# The other way a client submits a job: Create-Job, one or more
# Send-Documents, Close-Job. Job splitting will almost certainly be built on
# this sequence, so what it does today is worth having written down.
python3 - <<'PY2' && ok 'a Create-Job sequence relays as it does today' || bad 'create-job sequence'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

OURS = 'ipp://192.0.2.10/ipp/office'
DOCUMENT = b'%PDF-1.4\ntwo-step\n'

with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)

    created = relay(cfg, job_request(
        0x0005, 1, OURS,
        document_format=(ipp.TAG_MIMETYPE, ['application/pdf'])))
    job = created.ipp.group(ipp.JOB_ATTRS)
    assert created.ipp.code == 0x0000
    assert job.get_int('job-id') == 101
    assert job.get_str('job-uri') == OURS + '/101'
    # A job that is still taking documents does not start printing, so the
    # clock moving must not advance it.
    printer.clock.advance(5)
    assert printer.job(101).state == 3, printer.job(101).state

    send = job_request(0x0006, 2, OURS, job_id=101,
                       document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    send.operation().replace('last-document', ipp.TAG_BOOLEAN, [b'\x01'])
    send.data = DOCUMENT
    answered = relay(cfg, send)
    assert answered.ipp.code == 0x0000, hex(answered.ipp.code)
    upstream = ipp.parse(printer.requests[-1][1])
    assert upstream.data == DOCUMENT, 'the document was not relayed verbatim'
    assert upstream.operation().get_int('job-id') == 101
    assert upstream.operation().get('last-document') == [b'\x01']
    assert upstream.operation().get_str('printer-uri') == queue.upstream_uri()

    assert relay(cfg, job_request(0x003b, 3, OURS, job_id=101)).ipp.code == 0x0000
    printer.clock.advance(5)
    printer.clock.advance(5)
    assert (printer.job(101).state, printer.job(101).impressions) == (9, 1)

    # Send-Document carries the document, so it is the operation that takes the
    # queue lock -- Create-Job and Close-Job do not, having nothing to transfer.
    cfg.timeout = 0.05
    queue.lock.acquire()
    try:
        held = relay(cfg, send)
        # HTTP 200 carrying IPP 0x0507 server-error-busy: in IPP the status is
        # in the body, and the client asked in IPP.
        assert held.status == '200 OK', held.status
        assert held.ipp.code == 0x0507, hex(held.ipp.code)
        opened = relay(cfg, job_request(0x0005, 4, OURS))
        assert opened.status == '200 OK', opened.status
    finally:
        queue.lock.release()
PY2

# A printer that is not there must produce an IPP answer, not a dropped
# connection: a print system that is told nothing reports nothing to the user,
# which is the same silence this proxy exists to remove.
python3 - <<'PY2' && ok 'an unreachable printer answers IPP 0x0502' || bad 'unreachable path'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)          # this deliberately provokes warnings
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

with FakePrinter(mode='unreachable') as printer:
    cfg, queue = proxy_for(printer)

    answer = relay(cfg, job_request(0x000B, 77, 'ipp://192.0.2.10/ipp/office'))
    # HTTP succeeded; the failure is reported inside IPP, where the client
    # looks. 0x0502 is server-error-service-unavailable.
    assert answer.status == '200 OK', answer.status
    assert answer.headers['content-type'] == 'application/ipp'
    assert answer.ipp.code == 0x0502, hex(answer.ipp.code)
    assert answer.ipp.request_id == 77, 'the client cannot match up the reply'
    op = answer.ipp.operation()
    assert op.get_str('status-message') == 'the printer is not responding'
    assert op.get_str('attributes-charset') == 'utf-8'

    # The same on the job path, which reaches it from inside the queue lock.
    # The lock must come back: a printer that is down for a minute must not
    # wedge the queue for good. The document matters -- a Print-Job carrying
    # none takes the other branch and never touches the lock at all.
    job = job_request(0x0002, 78, 'ipp://192.0.2.10/ipp/office',
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    job.data = b'%PDF-1.4\ndown\n'
    answer = relay(cfg, job)
    assert answer.ipp.code == 0x0502, hex(answer.ipp.code)
    assert queue.lock.acquire(blocking=False), 'the queue lock was not released'
    queue.lock.release()
PY2

# The one failure that can cost paper twice: the printer takes the whole job
# and then says nothing. The job exists upstream, and anything that reacts to
# the lost answer by sending it again prints it twice.
python3 - <<'PY2' && ok 'a job whose answer was lost is not sent twice' || bad 'lost response'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

DOCUMENT = b'%PDF-1.4\nlost\n'

with FakePrinter(mode='accept_then_drop_response') as printer:
    cfg, queue = proxy_for(printer)
    msg = job_request(0x0002, 5, 'ipp://192.0.2.10/ipp/office',
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = DOCUMENT
    answer = relay(cfg, msg)

    # The printer read the whole body and created the job before going quiet.
    assert len(printer.jobs) == 1, printer.jobs
    assert printer.jobs[0].size == len(DOCUMENT)
    # Exactly one Print-Job reached it. No retry, at any level.
    assert [op for op, _raw in printer.requests] == [0x0002]
    # The client is told the printer is not responding, which is true and is
    # all this proxy knows. NOTE: a client that retries on that will print the
    # job twice, and nothing here can tell it not to -- there is no job-id to
    # report and no way to ask the printer what it just accepted. Pinned as the
    # behaviour that exists; anything that adds a retry has to solve this first.
    assert answer.ipp.code == 0x0502, hex(answer.ipp.code)
    assert queue.lock.acquire(blocking=False), 'the queue lock was not released'
    queue.lock.release()
PY2
# The reject-then-rasterise path. It needs a converter, and Ghostscript is slow
# and its output is not byte-stable, so this stands in for one: it answers the
# header line rather than the document, which is exactly what is being tested
# here -- who decides to rasterise, and how that decision is expressed.
cat > "$work/stubconv" <<'STUB'
#!/usr/bin/env python3
"""A converter that only reads its header line. See selftest.sh."""
import os
import struct
import sys

data = sys.stdin.buffer.read()
line, _, document = data.partition(b'\n')
fields = dict(f.split(b'=', 1) for f in line.split()[1:] if b'=' in f)
with open(os.path.abspath(sys.argv[0]) + '.log', 'a') as handle:
    handle.write(line.decode('utf-8', 'replace') + '\n')
if fields.get(b'raster') == b'only':
    # raster=only is how the proxy asks for raster. The duplex byte follows the
    # sides field, which is the whole reason that field exists.
    duplex = 1 if fields.get(b'sides', b'one-sided') == b'one-sided' else 2
    header = bytes([8, int(fields.get(b'colorspace', b'19')), duplex, 0])
    sys.stdout.buffer.write(b'UNIRAST\0' + struct.pack('>I', 1)
                            + header + bytes(28) + bytes(64))
else:
    sys.stdout.buffer.write(b'%PDF-1.4\n% outlined\n' + document)
STUB
chmod +x "$work/stubconv"

python3 - "$work" <<'PY2' && ok 'a document the printer refuses is resent as raster, once' || bad 'raster retry'
import logging, os, sys
work = sys.argv[1]
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)          # the retry is announced loudly
import ippcodec as ipp
import ippfix
from fakeprinter import FakePrinter, proxy_for, relay, job_request

CONVERTER = os.path.join(work, 'stubconv')
HEADERS = CONVERTER + '.log'
DOCUMENT = b'%PDF-1.4\n' + b'body line\n' * 20


def run(mode):
    """One Print-Job through the proxy. Returns what everybody saw."""
    open(HEADERS, 'w').close()
    with FakePrinter(mode=mode, pdf_cap=64) as printer:
        cfg, queue = proxy_for(printer, extra=['--converter', CONVERTER])
        cfg.convert = True             # proxy_for turns it off; this needs it
        msg = job_request(
            0x0002, 1, 'ipp://192.0.2.10/ipp/office',
            document_format=(ipp.TAG_MIMETYPE, ['application/pdf']),
            job_attrs=[('sides', ipp.TAG_KEYWORD, ['two-sided-long-edge']),
                       ('media', ipp.TAG_KEYWORD, ['na_letter_8.5x11in'])])
        msg.data = DOCUMENT
        answer = relay(cfg, msg)
        jobs = [ipp.parse(raw) for op, raw in printer.requests if op == 0x0002]
        with open(HEADERS) as handle:
            return answer, list(printer.jobs), jobs, handle.read().splitlines()


# What the real device does: it declares a cap and does not enforce it. The
# outlined PDF goes as a PDF, at full fidelity, and nothing is retried.
answer, jobs, sent, headers = run(None)
assert answer.ipp.code == 0x0000, hex(answer.ipp.code)
assert len(sent) == 1, f'the job was sent {len(sent)} times'
assert sent[0].operation().get_str('document-format') == 'application/pdf'
assert sent[0].data.startswith(b'%PDF-'), sent[0].data[:16]
assert len(jobs) == 1
# Nothing pre-empts the printer's answer any more: the only ceiling the
# converter is given is the largest document this proxy would take back at all,
# and nothing has asked for raster.
assert len(headers) == 1, headers
assert 'maxpdf=' not in headers[0], headers[0]
assert 'raster=only' not in headers[0], headers[0]
assert 'sides=two-sided-long-edge' in headers[0], headers[0]

# And the same job against a printer that does enforce it: refused with 0x0408
# before any job exists, converted again as raster, sent once more, accepted.
answer, jobs, sent, headers = run('enforce_pdf_cap')
assert answer.ipp.code == 0x0000, hex(answer.ipp.code)
assert len(sent) == 2, f'expected one retry, got {len(sent)} attempts'
assert sent[0].data.startswith(b'%PDF-')
assert sent[1].operation().get_str('document-format') == 'image/urf'
assert sent[1].data.startswith(b'UNIRAST'), sent[1].data[:16]
# One job on the printer, not two. The refused attempt created nothing, which
# is the only reason resending is allowed at all.
assert len(jobs) == 1, f'{len(jobs)} jobs exist upstream'
assert jobs[0].urf_duplex is not None, 'the raster was not readable'
# The retry asks for raster in the one field that means that and nothing else,
# and carries the client's sides with it so the stream's duplex byte can follow.
# The size limit is beside the point on that call and is left where it was: a
# converter that reached it would be outlining, which is what the retry exists
# to stop.
assert 'raster=only' not in headers[0] and 'raster=only' in headers[1], headers
assert 'maxpdf=' not in headers[1], headers[1]
assert 'sides=two-sided-long-edge' in headers[1], headers[1]
# The client is told about the job that exists, not about the refusal.
assert answer.ipp.group(ipp.JOB_ATTRS).get_int('job-id') == jobs[0].id


# And the list of answers that justify any of that, which is the thing that
# must not grow carelessly. Each of these means the printer created no job and
# the document was the reason; everything else reaches the client untouched.
def reply(code):
    return ipp.serialize(ipp.Message(code=code, request_id=1))


for code in (0x0408, 0x040A, 0x0411):
    assert ippfix.refused_document(200, reply(code)) == code, hex(code)
# Busy, out of paper, too many jobs, a plain success: none of them say the
# document was unacceptable, and several would be a second try at the same job.
for code in (0x0000, 0x0001, 0x0400, 0x0404, 0x0500, 0x0502, 0x0505, 0x0506,
             0x0507, 0x0509, 0x050B):
    assert ippfix.refused_document(200, reply(code)) is None, hex(code)
# Nor is anything this proxy could not read, or did not get over HTTP 200.
assert ippfix.refused_document(200, b'not an IPP message') is None
assert ippfix.refused_document(500, reply(0x0408)) is None
PY2

# The distinction the retry rests on, in the one case where it must not fire.
python3 - "$work" <<'PY2' && ok 'a lost answer is not resent, with the retry armed' || bad 'lost response with retry'
import logging, os, sys
work = sys.argv[1]
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

CONVERTER = os.path.join(work, 'stubconv')
HEADERS = CONVERTER + '.log'
open(HEADERS, 'w').close()

# Everything the retry needs is available here -- conversion is on, a raster
# format is learned, the printer would take a raster. The only thing missing is
# an answer, and that is the whole point: the printer has read the document and
# may be printing it. Resending would print it twice.
with FakePrinter(mode='accept_then_drop_response', pdf_cap=64) as printer:
    cfg, queue = proxy_for(printer, extra=['--converter', CONVERTER])
    cfg.convert = True
    msg = job_request(0x0002, 1, 'ipp://192.0.2.10/ipp/office',
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = b'%PDF-1.4\n' + b'lost\n' * 20
    answer = relay(cfg, msg)

    assert answer.ipp.code == 0x0502, hex(answer.ipp.code)
    assert [op for op, _raw in printer.requests].count(0x0002) == 1, \
        'the job was sent again after a lost answer'
    assert len(printer.jobs) == 1, printer.jobs
    with open(HEADERS) as handle:
        assert len(handle.read().splitlines()) == 1, 'it converted again'
    assert queue.lock.acquire(blocking=False), 'the queue lock was not released'
    queue.lock.release()
PY2

# The other half of the retry: every way it can decide it has nothing better to
# offer. Each one must leave the printer's own refusal on its way to the client
# and must not send a second document, which is the behaviour that existed
# before the retry did.
python3 - "$work" <<'PY2' && ok 'a retry with nothing better to offer sends nothing' || bad 'raster retry declines'
import logging, os, sys
work = sys.argv[1]
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
import ippfix
from fakeprinter import FakePrinter, proxy_for, relay, job_request

# Two stand-in converters, because "nothing better to offer" has to be told
# apart from "nothing was asked for". The first answers every call with a
# raster, so anything that reaches it and is not declined would be sent; the
# log it keeps is what proves a call happened at all.
RASTER = os.path.join(work, 'stubraster')
CALLS = RASTER + '.log'
with open(RASTER, 'w') as handle:
    handle.write('#!/usr/bin/env python3\n'
                 'import os, struct, sys\n'
                 'data = sys.stdin.buffer.read()\n'
                 'line, _, doc = data.partition(b"\\n")\n'
                 'open(os.path.abspath(sys.argv[0]) + ".log", "a").write(\n'
                 '    line.decode("utf-8", "replace") + "\\n")\n'
                 'sys.stdout.buffer.write(b"UNIRAST\\0" + struct.pack(">I", 1)\n'
                 '                        + bytes([8, 19, 1, 0]) + bytes(28)\n'
                 '                        + bytes(64))\n')
# The second hands back the document it was given, whatever the header asked
# for. That is not a contrived stub: it is exactly what defont does when one of
# its outlining fail-safes fires -- empty output, a surviving font program, a
# class of drawing lost by Ghostscript -- each of which passes the ORIGINAL
# through and reports success. It is also what a converter too old to know
# raster=only does with every job.
PDFONLY = os.path.join(work, 'stubpdf')
with open(PDFONLY, 'w') as handle:
    handle.write('#!/usr/bin/env python3\n'
                 'import sys\n'
                 'data = sys.stdin.buffer.read()\n'
                 'sys.stdout.buffer.write(data.partition(b"\\n")[2])\n')
os.chmod(RASTER, 0o755)
os.chmod(PDFONLY, 0o755)

DOCUMENT = b'%PDF-1.4\n' + b'body line\n' * 20

with FakePrinter(mode='enforce_pdf_cap', pdf_cap=64) as printer:
    cfg, queue = proxy_for(printer, extra=['--converter', RASTER])
    cfg.convert = True
    queue.learn()
    assert queue.raster_format, 'the mock offered no raster format to fall to'

    def offer(data=DOCUMENT, fmt='application/pdf'):
        open(CALLS, 'w').close()
        msg = job_request(0x0002, 1, 'ipp://192.0.2.10/ipp/office',
                          document_format=(ipp.TAG_MIMETYPE, [fmt]))
        msg.data = data
        return ippfix.rasterise_after_refusal(cfg, queue, msg, data, fmt,
                                              None, 0x0408)

    def called():
        return bool(open(CALLS).read())

    # The armed case, so that what follows is a refusal to act rather than a
    # converter that could not have produced anything anyway.
    payload, note = offer()
    assert payload is not None and 'image/urf' in note, note

    # Nothing else this proxy can make: no raster format was ever learned, so
    # the only thing to send would be a format the printer never claimed.
    learned = queue.raster_format
    queue.raster_format = None
    assert offer() == (None, None)
    queue.raster_format = learned
    # Conversion switched off entirely. Nothing is converted and nothing is
    # sent; the refusal is the client's answer.
    cfg.convert = False
    assert offer() == (None, None)
    assert not called()
    cfg.convert = True
    # Already raster, or never a PDF to begin with. The same bytes would come
    # back and earn the same refusal, so the converter is not even asked.
    assert offer(data=b'UNIRAST\0not a pdf at all') == (None, None)
    assert not called(), 'the converter was run on something that is not a PDF'
    # --fail-closed turns a failed conversion into an exception, which is still
    # nothing to offer rather than something the client is told twice.
    cfg.fail_closed = True
    cfg.converter = os.path.join(work, 'no-such-converter')
    assert offer() == (None, None)
    cfg.fail_closed = False

    # The converter answered with a PDF. Those are the bytes the printer has
    # just refused, so sending them again would earn the same refusal -- and
    # this is the case raster=only exists for, because maxpdf=0 is reached only
    # past the fail-safes that produce exactly this.
    cfg.converter = PDFONLY
    assert offer() == (None, None)
    # The same for a client that called its PDF something else: what came back
    # is refused for being a PDF, not merely for being the format that was
    # sent. The printer refused a PDF whatever the job called it.
    assert offer(fmt='application/octet-stream') == (None, None)

    # learn() is the only thing that should have gone upstream here: none of
    # these sent a document.
    assert [op for op, _raw in printer.requests] == [0x000B], printer.requests

# And the same thing end to end, with the converter that cannot improve on the
# document: the refusal reaches the client, and the printer sees one job.
with FakePrinter(mode='enforce_pdf_cap', pdf_cap=64) as printer:
    cfg, queue = proxy_for(printer, extra=['--converter', PDFONLY])
    cfg.convert = True
    msg = job_request(0x0002, 1, 'ipp://192.0.2.10/ipp/office',
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = DOCUMENT
    answer = relay(cfg, msg)

    assert answer.ipp.code == 0x0408, hex(answer.ipp.code)
    assert [op for op, _raw in printer.requests].count(0x0002) == 1, \
        'a document the converter could not improve was sent twice'
    assert printer.jobs == [], printer.jobs
    assert queue.lock.acquire(blocking=False), 'the queue lock was not released'
    queue.lock.release()
PY2

python3 - <<'PY2' && ok 'sides reaches the converter, and a retry asks for raster' || bad 'converter sides header'
import sys
sys.path.insert(0, '.')
import ippfix

args = ippfix.build_parser().parse_args(['t=ipp://p.example/ipp/print'])
queue = ippfix.parse_queue('t=ipp://p.example/ipp/print')
cfg = ippfix.Config(args, [queue])
queue.learned = True          # do not go to the network for this

plain = ippfix.converter_header(queue, cfg)
assert b'sides=' not in plain, 'a sides nobody asked for was invented'
# No pre-emptive ceiling by default: the printer answers for itself now.
# No ceiling is invented. One is sent only when an administrator set one:
# sending MAX_CONVERTED looked prudent and was inert, because rasterising a
# document whose outlined form passed it produces roughly 3.8x that again,
# which this proxy refuses in turn.
assert b'maxpdf=' not in plain, plain

for value in ippfix.SIDES_VALUES:
    header = ippfix.converter_header(queue, cfg, sides=value)
    assert f'sides={value}'.encode() in header, header

# Anything else is dropped rather than substituted. The value is written into a
# line of whitespace-separated fields the converter parses, so one carrying a
# space would let whoever sent the job add a field of their own.
for bogus in ('two-sided', '', 'ONE-SIDED', 'one-sided device=uniprint',
              'one-sided\nmaxpdf=0'):
    assert b'sides=' not in ippfix.converter_header(queue, cfg, sides=bogus), \
        repr(bogus)

# With no raster format learned there is nothing to ask for, and a request for
# raster must not turn into a header that says both "no raster format" and
# "raster only".
assert b'raster=none' in plain, plain
refused = ippfix.converter_header(queue, cfg, force_raster=True)
assert b'raster=only' not in refused, refused

# A retry asks for raster in a field that says only that. The client's sides
# goes with it, because the stream's duplex byte is what the printer will
# actually obey. maxpdf is left alone: overloading it as a mode flag meant the
# converter reached it only after outlining, and only after fail-safes that
# hand back the original PDF -- so "rasterise this" could answer with the very
# document the printer had just refused.
queue.raster_format = 'image/urf'
queue.raster_device = 'appleraster'
queue.raster_colorspace = 19
queue.raster_dpi = 600
forced = ippfix.converter_header(queue, cfg, sides='one-sided',
                                 force_raster=True)
assert b'raster=only' in forced and b'sides=one-sided' in forced, forced
assert b'maxpdf=' not in forced, forced
assert b'raster=only' not in ippfix.converter_header(queue, cfg)

# A site that has measured a printer which really does refuse oversized jobs
# can still put the ceiling back.
cfg.max_pdf_bytes = 1234
assert b'maxpdf=1234' in ippfix.converter_header(queue, cfg)
PY2

python3 - <<'PY2' && ok 'sides without media is logged, not quietly fixed' || bad 'sides without media'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
import ippfix
from fakeprinter import FakePrinter, proxy_for, relay, job_request

seen = []


class Grab(logging.Handler):
    def emit(self, record):
        seen.append(record.getMessage())


ippfix.log.addHandler(Grab())
ippfix.log.propagate = False          # keep the test's own output clean
ippfix.log.setLevel(logging.WARNING)

SIDES = ('sides', ipp.TAG_KEYWORD, ['two-sided-long-edge'])
MEDIA = ('media', ipp.TAG_KEYWORD, ['na_letter_8.5x11in'])


def warned():
    return [m for m in seen if 'print one-sided' in m]


with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)

    def send(request_id, job_attrs):
        seen.clear()
        msg = job_request(
            0x0002, request_id, 'ipp://192.0.2.10/ipp/office',
            document_format=(ipp.TAG_MIMETYPE, ['application/pdf']),
            job_attrs=job_attrs)
        msg.data = b'%PDF-1.4\nduplex\n'
        answer = relay(cfg, msg)
        printer.clock.advance(5)
        printer.clock.advance(5)
        return answer

    send(1, [SIDES])
    assert len(warned()) == 1, seen
    # ...and nothing was done about it. The printer sees exactly what the
    # client sent: a sides, and no media. There is no neutral media value to
    # add, and adding one would choose the user's paper for them.
    upstream = ipp.parse(printer.requests[-1][1]).group(ipp.JOB_ATTRS)
    assert upstream.get_str('sides') == 'two-sided-long-edge'
    assert upstream.index_of('media') < 0, 'a media value was invented'
    assert upstream.index_of('media-col') < 0, 'a media-col was invented'

    # Nothing to warn about when the client named paper itself...
    send(2, [SIDES, MEDIA])
    assert not warned(), seen
    # ...nor when it asked for one-sided, which this printer does honour...
    send(3, [('sides', ipp.TAG_KEYWORD, ['one-sided'])])
    assert not warned(), seen
    # ...nor when it asked for nothing at all.
    send(4, [])
    assert not warned(), seen

    # A client using Create-Job names its sides on the operation that carries
    # no document, so the warning has to come from the job attributes rather
    # than from the path a document takes.
    seen.clear()
    created = relay(cfg, job_request(0x0005, 5, 'ipp://192.0.2.10/ipp/office',
                                     job_attrs=[SIDES]))
    # 0x0001, because the printer dropped the sides -- which is precisely what
    # the journal line is there to explain, and it is relayed to the client
    # untouched.
    assert created.ipp.code == 0x0001, hex(created.ipp.code)
    assert len(warned()) == 1, seen
PY2


# One job at a time, per printer. A second job arriving while one is in flight
# has to be refused quickly rather than queued behind it, because the client is
# sitting on a socket waiting.
python3 - <<'PY2' && ok 'a busy queue is refused rather than left waiting' || bad 'queue contention'
import logging, sys, time
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
from fakeprinter import FakePrinter, proxy_for, relay, job_request

with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)
    # Long enough that the lower bound below is not measuring clock
    # granularity, short enough that the suite does not notice.
    cfg.timeout = 0.25          # how long a second job waits for the first

    msg = job_request(0x0002, 1, 'ipp://192.0.2.10/ipp/office',
                      document_format=(ipp.TAG_MIMETYPE, ['application/pdf']))
    msg.data = b'%PDF-1.4\nbusy\n'

    queue.lock.acquire()        # stand in for a job already being transferred
    started = time.monotonic()
    try:
        answer = relay(cfg, msg)
    finally:
        queue.lock.release()
    # Refused after cfg.timeout, not queued behind the job in flight. The real
    # clock is the right one here: the point is that a client is not left
    # holding a socket open for as long as a large job takes to transfer.
    #
    # Both bounds matter, and only the upper one used to be checked -- against a
    # flat 2 seconds, which a timeout of 0.25 could miss by a factor of eight
    # and which an instant failure would also satisfy. The lower bound is the
    # one that says the timeout was honoured rather than skipped.
    waited = time.monotonic() - started
    assert waited >= cfg.timeout, (
        f'answered in {waited:.3f}s without waiting the {cfg.timeout}s timeout')
    assert waited < cfg.timeout + 2, f'waited {waited:.1f}s for a busy queue'
    # An IPP question gets an IPP answer: HTTP 200 carrying 0x0507
    # server-error-busy, which a print system reads as "try again". The HTTP
    # 503 with a line of English that used to come back here read as the server
    # being broken, and disagreed with the unreachable path two tests above,
    # which always answered in IPP.
    assert answer.status == '200 OK', answer.status
    assert answer.ipp.code == 0x0507, hex(answer.ipp.code)
    assert printer.requests == [], 'the second job reached the printer anyway'

    # Only the job path takes the lock. A status query during a transfer still
    # gets through, which is what keeps a client's queue display alive.
    queue.lock.acquire()
    try:
        answer = relay(cfg, job_request(0x000B, 2, 'ipp://192.0.2.10/ipp/office'))
        assert answer.status == '200 OK', answer.status
        assert answer.ipp.code == 0x0000

        # NOTE, pinned as it is rather than fixed: the lock is taken only when
        # the operation carries a document. A Print-Job with an empty body goes
        # down the other branch -- no conversion, no archive, no lock -- and is
        # forwarded even while a job is in flight. No print client sends one,
        # but "one job at a time" is a property of the branch rather than of
        # the queue, which is worth knowing before that branch is rewritten.
        empty = job_request(0x0002, 3, 'ipp://192.0.2.10/ipp/office',
                            document_format=(ipp.TAG_MIMETYPE,
                                             ['application/pdf']))
        assert not empty.data
        answer = relay(cfg, empty)
        assert answer.status == '200 OK', answer.status
        assert [op for op, _raw in printer.requests] == [0x000b, 0x0002]
    finally:
        queue.lock.release()
PY2

# Following a job to its end, over a clock the test owns. watch_job() sleeps
# five seconds a poll and eight more for the last sheet to land; against a real
# clock this would be a twenty-second test, and against a virtual one it is
# instant and says the same thing.
python3 - <<'PY2' && ok 'watch_job reaches a verdict and keeps a working counter' || bad 'watch_job'
import logging, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
import ippfix
import snmpmini
from fakeprinter import (FakePrinter, controlled_clock, proxy_for, relay,
                         job_request)


real_get = snmpmini.get


class Recorder:
    """Stands in for Alerter so nothing tries to send mail."""

    def __init__(self):
        self.mail = []

    def send(self, subject, body, attachments=()):
        self.mail.append((subject, body, attachments))


def follow(mode):
    with FakePrinter(mode=mode) as printer:
        cfg, queue = proxy_for(printer)
        cfg.alerter = Recorder()
        # The page-counter cross-check reads SNMP, which this mock answers for
        # its own counter; without it the counter would switch itself off and
        # the healthy case below would prove nothing.
        snmpmini.get = printer.snmp_get
        try:
            relay(cfg, job_request(
                0x0002, 1, 'ipp://192.0.2.10/ipp/office',
                document_format=(ipp.TAG_MIMETYPE, ['application/pdf'])))
            with controlled_clock(ippfix, printer.clock):
                ippfix.watch_job(cfg, queue, 101, 'a job', 'application/pdf',
                                 b'%PDF-1.4\nwatched\n', 'relayed')
        finally:
            snmpmini.get = real_get
        return cfg, queue, printer


# A healthy job: it printed, the counter moved with it, and nobody is told
# anything. The counter must still be enabled afterwards -- a job that works is
# how it earns the right to contradict the printer later.
cfg, queue, printer = follow(None)
assert printer.jobs[0].state == 9 and printer.jobs[0].impressions == 1
assert cfg.alerter.mail == [], cfg.alerter.mail
assert queue.pages.enabled, 'a healthy job switched off the page counter'
assert queue.pages.trusted and queue.pages.proven, 'the counter never got proven'

# The failure this proxy exists for: completed, and nothing marked. It has to
# come out as a verdict rather than as silence.
cfg, queue, printer = follow('silent_loss')
assert printer.jobs[0].state == 9 and printer.jobs[0].impressions == 0
assert len(cfg.alerter.mail) == 1, cfg.alerter.mail
subject, body, _parts = cfg.alerter.mail[0]
assert subject == 'ippfix: job lost silently on office', subject
assert 'marked no impressions at all' in body
assert 'final state:  completed' in body
assert 'job-completed-successfully' in body     # what the printer said, in order
assert 'sha256 (first 32 of 64):' in body       # the document, structurally
assert 'printer-make-and-model' in body         # the printer, asked just then
assert queue.pages.enabled, 'one job that marked nothing is not a broken counter'
PY2

echo 'systemd units'
if command -v systemd-analyze >/dev/null 2>&1; then
  # Two of the things systemd-analyze says on a machine where ippfix is not
  # installed are about the machine rather than about the unit: units it
  # references are absent, and the ExecStart paths do not exist yet. Those are
  # filtered out and EVERYTHING else fails the check -- an unknown directive, a
  # value it cannot parse, a setting in a section it does not read.
  #
  # The empty-output test is the point. This check used to pipe into `grep -qv`
  # and end in `|| true`, so it passed unconditionally; even without the
  # `|| true`, `grep -qv` succeeds as soon as any ONE line fails to match, so a
  # unit with ten fatal errors reported ok.
  verify() {   # $1 = unit file; echoes what is actually wrong with it
    systemd-analyze verify "$1" 2>&1 \
      | grep -vE 'Unit .* not found|Command .* is not executable'
  }
  for u in ippfix.service ippfix.socket ippfix-convert.socket 'ippfix-convert@.service'; do
    check "$u is valid" "[ -z \"\$(verify './$u')\" ]"
  done
  # The converter is where hostile documents are parsed; it must stay the more
  # confined of the two, and must never be given network access.
  check 'converter has no network'      "grep -q '^PrivateNetwork=true' 'ippfix-convert@.service'"
  check 'converter has no capabilities' "grep -q '^CapabilityBoundingSet=\$' 'ippfix-convert@.service'"
  check 'proxy has no capabilities'     "grep -q '^CapabilityBoundingSet=\$' ippfix.service"
  check 'proxy never runs the converter itself' \
        "! grep -qE '^ExecStart=.*defont' ippfix.service"
  # Settings placed in the wrong section are ignored with a log line nobody
  # reads, so the unit quietly does not do what its own comment says. This has
  # happened twice: Condition* in [Service], then StartLimit* in [Service],
  # which left the proxy with the default 5-starts-in-10s limit while claiming
  # to retry forever.
  python3 - <<'PY2' && ok 'unit settings are in the section systemd reads' \
    || bad 'unit section placement'
import glob, sys
UNIT_ONLY = ('Condition', 'Assert', 'StartLimit', 'Description=',
             'Documentation=', 'Requires=', 'Wants=', 'After=', 'Before=')
bad = []
for path in glob.glob('*.service') + glob.glob('*.socket') \
        + glob.glob('debian/pkg/*.service') + glob.glob('debian/pkg/*.socket') \
        + glob.glob('debian/pkg/*.path') + glob.glob('debian/pkg/selfbuild/*'):
    section = None
    for n, line in enumerate(open(path), 1):
        line = line.strip()
        if line.startswith('['):
            section = line
        elif section and section != '[Unit]' \
                and any(line.startswith(k) for k in UNIT_ONLY):
            bad.append(f'{path}:{n}: {line} in {section}')
assert not bad, '\n'.join(bad)
PY2
  # sendmail(1) queues and forks; the delivery agent outlives ExecStart. With
  # the default KillMode systemd kills it mid-SMTP and the mail is lost with
  # nothing logged -- the exact failure these reports exist to make visible.
  check 'the unit that mails reports lets delivery outlive it' \
        "grep -q '^KillMode=process\$' debian/pkg/ippfix-alert.service"
else
  skip 'systemd units (systemd-analyze not available)'
fi

echo 'reporting'
python3 - <<'PY2' && ok 'a report carries the documents needed to reproduce it' || bad 'report attachments'
import os, sys, tempfile
sys.path.insert(0, '.')
import ippfix

d = tempfile.mkdtemp()
cfg = object.__new__(ippfix.Config)
cfg.archive = d
arrived = b'%PDF-1.4\n' + b'A' * 4000
sent = b'%PDF-1.4\n' + b'B' * 6000
path = os.path.join(d, '20260824-120000-q-doc.pdf')
open(path, 'wb').write(arrived)

# Both documents matter and they are not the same one: a fault that survives
# conversion is a different bug from one conversion introduced.
parts, lines = ippfix.gather_evidence(cfg, path, sent, 'outlined', 1 << 20)
assert len(parts) == 2, parts
assert parts[0][2] == arrived and parts[1][2] == sent
assert all(t == 'application/pdf' for _n, t, _b in parts), parts

# Unchanged jobs must not be attached twice under two names.
parts, _ = ippfix.gather_evidence(cfg, path, arrived, '', 1 << 20)
assert len(parts) == 1, parts

# Too large to send: compressed to fit rather than dropped...
parts, lines = ippfix.gather_evidence(cfg, path, sent, '', 3000)
assert len(parts) == 2 and all(n.endswith('.gz') for n, _t, _b in parts), parts
# ...and named rather than silently missing when even that will not fit.
parts, lines = ippfix.gather_evidence(cfg, path, sent, '', 0)
assert parts == [], parts
assert any('NOT attached' in x for x in lines), lines

# Without an archive there is no document as the client sent it, and the
# report has to say so rather than implying the attachment is the original.
cfg2 = object.__new__(ippfix.Config)
cfg2.archive = None
parts, lines = ippfix.gather_evidence(cfg2, None, sent, '', 1 << 20)
assert len(parts) == 1 and 'given-to-printer' in parts[0][0], parts
assert any('--archive is off' in x for x in lines), lines
PY2

python3 - <<'PY2' && ok 'alerts are well-formed mail with attachments' || bad 'alert MIME'
import email, email.policy, sys, subprocess
sys.path.insert(0, '.')
import ippfix

captured = []
class Done:
    returncode = 0
    stderr = b''
subprocess.run = lambda cmd, input=None, **kw: (captured.append((cmd, input)), Done())[1]

a = ippfix.Alerter('someone@example.com', 6)
a.send('subject', 'body\n', [('doc.pdf', 'application/pdf', b'%PDF-1.4\nx')])
cmd, raw = captured[0]
# Envelope sender must match the header, or strict receivers refuse it, and
# both are the recipient: that address is known to route, where ippfix@ plus
# whatever this host calls itself frequently does not.
assert cmd[:3] == ['/usr/sbin/sendmail', '-f', 'someone@example.com'], cmd
msg = email.message_from_bytes(raw, policy=email.policy.default)
assert msg.is_multipart(), 'attachments must not collapse the message'
kids = list(msg.iter_parts())
assert kids[0].get_content().startswith('body'), kids[0].get_content()
assert kids[1].get_filename() == 'doc.pdf'
assert kids[1].get_content() == b'%PDF-1.4\nx'
assert msg['From'] == 'ippfix <someone@example.com>', msg['From']
assert msg['To'] == 'someone@example.com', msg['To']
PY2

echo 'page counter'
python3 - <<'PY2' && ok 'the page counter is checked before it is believed' || bad 'page counter trust'
import logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)      # this deliberately provokes error logs
import ippfix

def counter(unit=7):
    q = ippfix.parse_queue('t=ipp://printer.example/ipp/print')
    pc = ippfix.PageCounter(q)
    pc.probed, pc.unit = True, unit
    return pc

# The printer says what its counter counts. Anything but impressions or sheets
# is a correct answer to that OID and a useless one here.
assert counter(7).trusted and counter(8).trusted
assert not counter(5).trusted, 'characters is not a page count'
assert not counter(None).trusted

# Nothing is believed enough to raise an alert until it has been seen to work.
pc = counter()
_lines, contradicted = pc.assess(100, 100, 3)
assert not contradicted, 'an uncorroborated counter must not accuse a printer'
_lines, contradicted = pc.assess(100, 103, 3)      # now it has been seen to move
assert not contradicted and pc.proven
_lines, contradicted = pc.assess(103, 103, 3)
assert contradicted, 'a proven counter that does not move is the finding'

# ...and three of those means the instrument is broken, not the printer. The
# last one must not also be reported: we have just decided not to believe it.
pc = counter(); pc.assess(0, 1, 1)
verdicts = [pc.assess(1, 1, 1)[1] for _ in range(3)]
assert verdicts == [True, True, False], verdicts
assert not pc.enabled and 'PROBABLY WRONG' in pc.reason

# Backwards once is a cartridge change; twice is not.
pc = counter()
assert pc.delta(500, 400) is None
pc.assess(500, 400, 1); assert pc.enabled
pc.assess(400, 300, 1); assert not pc.enabled
# ...but a Counter32 wrap is not backwards at all.
assert counter().delta((1 << 32) - 5, 3) == 8

# A jump too large to be paper says the OID is not a page count. A merely large
# one does not: this proxy is not the only way to reach a printer.
pc = counter(); pc.assess(0, ippfix.MAX_PLAUSIBLE_JUMP - 1, 1)
assert pc.enabled
pc = counter(); pc.assess(0, ippfix.MAX_PLAUSIBLE_JUMP + 1, 1)
assert not pc.enabled

# Silence is also a verdict.
pc = counter()
for _ in range(ippfix.MISS_LIMIT):
    pc.assess(None, None, 1)
assert not pc.enabled
PY2

python3 - <<'PY2' && ok 'per-printer settings ride on the printer URI' || bad 'printer URI options'
import sys
sys.path.insert(0, '.')
import ippfix

q = ippfix.parse_queue('t=ipp://p.example/ipp/print')
assert q.want_page_counter and q.community == 'public'
assert q.snmp_relay is None, 'unset is not the same as off'
q = ippfix.parse_queue('t=ipp://p.example/ipp/print?page-counter=off&community=x')
assert not q.want_page_counter and q.community == 'x'
assert q.path == '/ipp/print', 'options must not leak into the upstream path'
# A mistyped option that is silently ignored is how a printer ends up not doing
# what its configuration says.
for bad_uri in ('t=ipp://p/ipp/print?pagecounter=off',
                't=ipp://p/ipp/print?page-counter=maybe'):
    try:
        ippfix.parse_queue(bad_uri)
    except ValueError:
        continue
    raise AssertionError(bad_uri)
PY2

python3 - <<'PY2' && ok 'one SNMP listener speaks for exactly one printer' || bad 'relay queue selection'
import sys
sys.path.insert(0, '.')
import ippfix

# Restored after being deleted by mistake. These cover choose_relay_queue, which
# is live code called from start_snmp_relays -- they were removed by a commit
# that was only meant to take out the abandoned job-splitting planner, and the
# loss was invisible because the suite still passed. Their failure mode is a
# monitoring system reading the wrong printer's page counter.
def qs(*specs):
    return [ippfix.parse_queue(s) for s in specs]

# SNMP carries nothing that names a printer, so one listener speaks for one
# printer -- and with several the daemon must refuse rather than pick.
one = qs('a=ipp://p1/ipp/print')
assert ippfix.choose_relay_queue(one)[0] is one[0]
two = qs('a=ipp://p1/ipp/print', 'b=ipp://p2/ipp/print')
picked, why = ippfix.choose_relay_queue(two)
assert picked is None and 'snmp-relay' in why, why
marked = qs('a=ipp://p1/ipp/print?snmp-relay=on', 'b=ipp://p2/ipp/print')
assert ippfix.choose_relay_queue(marked)[0].name == 'a'
both = qs('a=ipp://p1/ipp/print?snmp-relay=on', 'b=ipp://p2/ipp/print?snmp-relay=on')
assert ippfix.choose_relay_queue(both)[0] is None

# One address per printer is the way to serve several at once: the address does
# the naming the protocol will not.
pair = qs('a=ipp://p1/ipp/print?snmp-relay=10.0.0.1',
          'b=ipp://p2/ipp/print?snmp-relay=10.0.0.2')
assert ippfix.choose_relay_queue(pair, '10.0.0.1')[0].name == 'a'
assert ippfix.choose_relay_queue(pair, '10.0.0.2')[0].name == 'b'
assert ippfix.choose_relay_queue(pair, '10.0.0.3')[0] is None
# A printer with its own listener must not also be answered by the wildcard.
assert ippfix.choose_relay_queue(pair, None)[0] is None
mixed = qs('a=ipp://p1/ipp/print?snmp-relay=10.0.0.1', 'c=ipp://p3/ipp/print')
assert ippfix.choose_relay_queue(mixed, None)[0].name == 'c'
# Two printers claiming one address is a configuration error, not a coin toss.
clash = qs('a=ipp://p1/ipp/print?snmp-relay=10.0.0.1',
           'b=ipp://p2/ipp/print?snmp-relay=10.0.0.1')
assert ippfix.choose_relay_queue(clash, '10.0.0.1')[0] is None
try:
    ippfix.parse_queue('a=ipp://p/ipp/print?snmp-relay=nonsense')
except ValueError:
    pass
else:
    raise AssertionError('an unparseable listen address must not be accepted')
PY2

python3 - <<'PY2' && ok 'a document too large is refused out loud, not in silence' || bad 'oversized body'
import io, sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippfix
from fakeprinter import FakePrinter, proxy_for

# A body over MAX_BODY used to raise BadRequest, which serve() swallowed, so the
# connection closed with no HTTP status and no IPP status at all. The client saw
# a network fault where the truth was a limit here -- the exact silence this
# program exists to remove, in the program itself.
with FakePrinter() as printer:
    cfg, queue = proxy_for(printer)
    handler = ippfix.Handler.__new__(ippfix.Handler)
    handler.client_address = ('192.0.2.50', 5555)
    body = b'x' * (ippfix.MAX_BODY + 1)
    request = (b'POST /ipp/office HTTP/1.1\r\nHost: h\r\n'
               b'Content-Type: application/ipp\r\n'
               b'Content-Length: %d\r\n\r\n' % len(body)) + body

    # A socket just real enough for serve(): it peeks one byte to tell TLS from
    # plaintext, then makes file objects out of it.
    class Recording(io.BytesIO):
        # serve() closes its handles on the way out, so keep what was written.
        written = b''
        def close(self):
            Recording.written = self.getvalue()
            super().close()

    class Sock:
        def __init__(self, data):
            self.rfile = io.BytesIO(data)
            self.wfile = Recording()
        def settimeout(self, _t): pass
        def recv(self, n, flags=0): return self.rfile.getvalue()[:n]
        def makefile(self, mode, _bufsize=0):
            return self.rfile if 'r' in mode else self.wfile
        def close(self): pass
        def shutdown(self, _how): pass

    handler.request = Sock(request)
    handler.server = None
    handler.serve(cfg)
    answer = Recording.written

assert answer, 'the client was told nothing at all'
assert answer.startswith(b'HTTP/1.1 413'), answer[:60]
assert printer.requests == [], 'an oversized body reached the printer'
PY2

echo 'snmp relay'
python3 - <<'PY2' && ok 'the relay answers only what it promised to' || bad 'snmp relay policy'
import ipaddress, logging, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix, snmpmini as snmp

q = ippfix.parse_queue('t=ipp://198.51.100.9/ipp/print')
relay = ippfix.SnmpRelay(q)

def req(oid, pdu=snmp.GET, version=snmp.V2C):
    return snmp.encode_request(oid, 'public', pdu, version=version)[1]

# Refused before the printer is ever contacted, so acceptable() is the test:
# handle() would try to forward and time out.
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.43.10.2.1.4.1.1'))) is None
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.1.1.0'))) is None
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.43.10', snmp.GETNEXT))) is None
# GETBULK is the amplifier; SET can reset the printer; the rest is not ours.
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.43.10', snmp.GETBULK)))
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.43.5.1.1.3.1', snmp.SET)))
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.2.2.1.6.1')))
assert relay.acceptable(snmp.parse(req('1.3.6.1.4.1.11.2.3.9.1')))
assert relay.acceptable(snmp.parse(req('1.3.6.1.2.1.1.1.0', version=3)))

# Malformed input is a non-event, not an incident.
for junk in (b'', b'\x30', b'\x30\x05\x02\x01', b'\x30\x82\xff\xff junk',
             b'\x30\x03\x02\x01\x00', bytes(9000)):
    assert relay.handle(junk, ('192.0.2.1', 1)) is None

# Rate limited per source, and over the limit nothing is sent: answering is
# the amplification.
r2 = ippfix.SnmpRelay(q)
allowed = sum(1 for _ in range(50) if r2.allowed_rate('192.0.2.1'))
assert allowed == r2.PER_SOURCE_BURST, allowed
# The per-source table must not grow without bound on spoofed sources.
r3 = ippfix.SnmpRelay(q)
for i in range(r3.MAX_SOURCES + 200):
    r3.allowed_rate('192.0.2.%d' % (i % 250))
assert len(r3.sources) <= r3.MAX_SOURCES + 1, len(r3.sources)

r4 = ippfix.SnmpRelay(q, [ipaddress.ip_network('10.0.0.0/8')])
assert r4.permitted_source('10.1.2.3') and not r4.permitted_source('192.0.2.1')
assert not r4.permitted_source('not-an-address')
# A dual-stack socket reports an IPv4 peer as ::ffff:10.1.2.3, which matches no
# IPv4 network an administrator would type -- so --snmp-allow would have
# blocked everyone while looking correct.
assert ippfix.client_ip(('::ffff:10.1.2.3', 161)) == '10.1.2.3'
assert ippfix.client_ip(('2001:db8::1', 161)) == '2001:db8::1'
assert r4.permitted_source(ippfix.client_ip(('::ffff:10.1.2.3', 161)))
PY2

python3 - <<'PY2' && ok 'SNMP parsing survives what arrives from a network' || bad 'snmp codec'
import sys
sys.path.insert(0, '.')
import snmpmini as snmp

rid, packet = snmp.encode_request('1.3.6.1.2.1.43.10.2.1.4.1.1', 'secret')
msg = snmp.parse(packet)
assert msg.community == 'secret' and msg.pdu_type == snmp.GET
assert msg.oids == ['1.3.6.1.2.1.43.10.2.1.4.1.1'] and msg.request_id == rid

# Round-tripping an OID with a multi-byte arc, which is where hand-rolled BER
# usually breaks. Every arc worth checking belongs in this loop, where what
# came back is compared with the text it was built from. An assertion of the
# form `assert decode_oid(...) or True` is true whatever decode_oid returns,
# and one that slices a fixed byte offset out of the middle of a packet pins an
# offset rather than a behaviour.
for text in ('1.3.6.1.2.1.43.10.2.1.4.1.1', '1.3.6.1.4.1.11.2.3.9.1',
             '1.3.6.1.4.1.2147483647.1', '1.3.6.1.4.1.99999.1', '0.0'):
    body = snmp.encode_oid(text)
    assert snmp.decode_oid(body[2:]) == text, text

# Printer firmware pads strings with NUL and puts newlines in them: an HP M553
# answers prtMarkerSuppliesDescription NUL-terminated, and an M430 answers its
# console text with an embedded line break. Neither belongs in a report.
assert snmp._value(snmp.T_OCTETS, b'Black Cartridge\x00') == 'Black Cartridge'
assert '\x00' not in snmp._value(snmp.T_OCTETS, b'a\x00b')

# Every length is checked against the buffer before it is used.
for junk in (b'', b'\x30', b'\x30\x84\xff\xff\xff\xff', b'\x30\x80\x00\x00',
             b'\x30\x02\x02\x7f', b'\x02\x01\x00'):
    try:
        snmp.parse(junk)
    except snmp.SnmpError:
        continue
    raise AssertionError(repr(junk))
try:
    snmp.parse(bytes(snmp.MAX_DATAGRAM + 1))
except snmp.SnmpError:
    pass
else:
    raise AssertionError('oversized datagram accepted')
PY2

# The page-range suite is its own file: it needs Ghostscript and takes about
# twenty seconds, and keeping it separate means it can be run on its own while
# working on the converter. There is still one entry point.
if [ -x ./scripts/selftest-pagerange.sh ]; then
  echo
  childlog="$(mktemp -t ippfix-childsuite-XXXXXX)"
  set +e
  ./scripts/selftest-pagerange.sh 2>&1 | tee "$childlog"
  child=${PIPESTATUS[0]}
  set -e
  echo
  # 77 is that suite saying it could not run at all -- see the comment at the
  # top of it. It is counted as a skip rather than folded into the pass count,
  # because a run without Ghostscript proved none of the things it exists to
  # prove.
  #
  # Otherwise its counts are added to ours. They used to collapse into a single
  # fail++, so the headline said "76 passed" while a hundred and fifty-six
  # checks had quietly contributed nothing to it -- and a dozen failures over
  # there arrived here as one. A total that does not count everything it ran is
  # worse than no total, because it is the number people read.
  childcounts="$(sed -n 's/^\([0-9][0-9]*\) passed, \([0-9][0-9]*\) failed.*/\1 \2/p' \
                 "$childlog" | tail -1)"
  rm -f "$childlog"
  case "$child" in
    77) skip 'page ranges (Ghostscript is missing, so none of it ran)' ;;
    *)  if [ -n "$childcounts" ]; then
          pass=$((pass + ${childcounts% *}))
          fail=$((fail + ${childcounts#* }))
        else
          bad 'page ranges (the suite ended without printing a summary)'
        fi ;;
  esac
else
  bad 'scripts/selftest-pagerange.sh is missing or not executable'
fi

# The printer can take a job, answer success, and then discard it because it
# could not read the document -- marking nothing and telling nobody who could
# act on it. That is not the refusal the synchronous fallback handles, because
# by then a job exists and the client has been told it was accepted.
echo 'a document the printer accepts and then cannot read'
if command -v gs >/dev/null 2>&1; then
python3 - <<'PY2' && ok 'is sent again as raster, but never over pages that already printed' || bad 'raster retry'
import sys
import time
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippcodec as ipp
import ippfix
import fakeprinter as fp

PDF = open('scripts/fixtures/get-printer-attributes.b64', 'rb').read()[:0]
# A real PDF, built here so the test does not depend on anybody's document.
doc = (b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n'
       b'2 0 obj\n<< /Type /Pages /Count 1 /Kids [ 3 0 R ] >>\nendobj\n'
       b'3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [ 0 0 200 200 ]'
       b' /Contents 4 0 R >>\nendobj\n'
       b'4 0 obj\n<< /Length 44 >>\nstream\n'
       b'1 0 0 rg 20 20 160 160 re f 0 g 30 30 m 170 170 l S\n'
       b'endstream\nendobj\n')
offs, out = {}, bytearray(doc[:0])
# Assemble with a real cross-reference table.
body = bytearray(b'%PDF-1.4\n')
objs = {
    1: b'<< /Type /Catalog /Pages 2 0 R >>',
    2: b'<< /Type /Pages /Count 1 /Kids [ 3 0 R ] >>',
    3: b'<< /Type /Page /Parent 2 0 R /MediaBox [ 0 0 200 200 ]'
       b' /Contents 4 0 R >>',
}
content = b'1 0 0 rg 20 20 160 160 re f\n'
objs[4] = b'<< /Length %d >>\nstream\n' % len(content) + content + b'endstream'
for num in sorted(objs):
    offs[num] = len(body)
    body += b'%d 0 obj\n' % num + objs[num] + b'\nendobj\n'
at = len(body)
body += b'xref\n0 5\n0000000000 65535 f \n'
for num in range(1, 5):
    body += b'%010d 00000 n \n' % offs[num]
body += b'trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % at
doc = bytes(body)


def offered(**over):
    """What the printer ends up holding, after one refused PDF."""
    with fp.FakePrinter(mode='refuse_format') as printer:
        cfg, queue = fp.proxy_for(printer)
        cfg.convert = True
        cfg.converter = './defont'
        for key, value in over.items():
            setattr(cfg, key, value)
        queue.learn(timeout=5)
        note = ippfix.resend_as_raster(cfg, queue, 'application/pdf', doc, None)
        sent = []
        for op, raw in printer.requests:
            if op not in (fp.OP_PRINT_JOB, fp.OP_SEND_DOCUMENT):
                continue
            group = ipp.parse(raw).operation()
            sent.append(group.get_str('document-format') if group else '?')
        return note, sent


note, sent = offered()
assert note and 'image/urf' in note, (note, sent)
assert sent == ['image/urf'], sent

# Switched off, nothing is sent at all.
note, sent = offered(raster_retry=False)
assert note is None and sent == [], (note, sent)
note, sent = offered(convert=False)
assert note is None and sent == [], (note, sent)

# A document that is already raster has nothing better to offer, so offering
# it again would earn the same answer.
with fp.FakePrinter(mode='refuse_format') as printer:
    cfg, queue = fp.proxy_for(printer)
    cfg.convert = True
    cfg.converter = './defont'
    queue.learn(timeout=5)
    assert ippfix.resend_as_raster(cfg, queue, 'image/urf',
                                   fp.urf_document(pages=1), None) is None

# These faults are often per page. A printer can render fourteen pages, meet
# something it cannot read on the fifteenth and abandon the job with fourteen
# sheets already in the tray -- and sending the whole document again would
# reprint them. The one job seen doing this failed on its first page, which is
# exactly the case that hides the danger, so the rule is tested rather than
# reasoned about.
say = ippfix.already_marked
assert say(0, 100, 100) is None, 'nothing marked, counter still: send it again'
assert say(None, None, None) is None, 'no evidence of marking: send it again'
assert say(0, None, None) is None, 'no counter at all: send it again'
# One reading missing proves nothing either way, and must not stop a recovery.
assert say(0, 100, None) is None, 'counter read once: proves nothing'
assert say(0, None, 100) is None, 'counter read once: proves nothing'
# Either witness on its own is enough to stop.
assert 'impression' in (say(3, 100, 100) or ''), 'the printer claimed pages'
assert 'counter' in (say(0, 100, 102) or ''), 'the counter moved'
assert 'counter' in (say(None, 100, 102) or ''), 'the counter moved'
# The counter is trusted over the printer's own account, as everywhere else
# here: it says pages were marked even when the printer claims none.
assert say(0, 10, 11) is not None

# The reasons acted on are the ones RFC 8011 defines for this, and not a
# cancellation or a jam, which must never provoke a second copy.
assert 'document-format-error' in ippfix.FORMAT_REFUSED
assert 'document-unprintable-error' in ippfix.FORMAT_REFUSED
for innocent in ('job-canceled-by-user', 'media-jam', 'media-empty',
                 'job-completed-successfully'):
    assert innocent not in ippfix.FORMAT_REFUSED, innocent
PY2

python3 - <<'PY2' && ok 'and the job is followed even when nobody asked for a report' || bad 'watcher gating'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippfix
import fakeprinter as fp

with fp.FakePrinter() as printer:
    cfg, queue = fp.proxy_for(printer)
    queue.learn(timeout=5)
    assert cfg.alerter is None, 'this test needs alerting off to mean anything'
    cfg.convert = True
    # Recovery is possible, so the job is worth following even with nobody
    # listening: the point of following it is to put it right, not to report.
    cfg.raster_retry = True
    assert queue.raster_format
    assert (cfg.raster_retry and cfg.convert and bool(queue.raster_format))
    # And when there is nothing this proxy could do about it, it does not poll
    # the printer for every job to no purpose.
    cfg.raster_retry = False
    assert not (cfg.raster_retry and cfg.convert and bool(queue.raster_format))
PY2
else
  skip 'a document the printer accepts and then cannot read (needs Ghostscript)'
  skip 'and the job is followed even when nobody asked for a report'
fi

# A print path that imports a page and then fits it to the paper can apply
# both placements at once, leaving the page declaring one size while its
# content was arranged for another. The documents here are assembled rather
# than captured: the shapes are what is under test, and nobody's document
# belongs in this tree.
echo 'page placement'
export PLACED="$work"
cat > "$work/placed.py" <<'PY2'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippfix
import ippcodec as ipp
import fakeprinter as fp


def make(media, bbox, matrix, clip, scale, tx, ty, rotate=None, crop=None,
         annots=None, page_cm=b'1 0 0 1 0 0 cm', prefix=b'', pages=1,
         form_head=None):
    """A whole PDF with a real cross-reference table, which the repair appends to."""
    def num(v):
        # PDF has no exponent notation (7.3.3), and Python's repr reaches for
        # it below 1e-4 -- which the real jobs sail past, one of them opening
        # its clip at -.000030517578.
        if float(v).is_integer():
            return b'%d' % v
        return f'{v:.9f}'.rstrip('0').rstrip('.').encode() or b'0'

    def nums(vals):
        return b'[ ' + b' '.join(num(v) for v in vals) + b' ]'
    objs, kids, n = {}, [], 3
    for _ in range(pages):
        page_n, content_n, form_n = n, n + 1, n + 2
        n += 3
        kids.append(page_n)
        extra = b''
        if rotate is not None:
            extra += b' /Rotate %d' % rotate
        if crop is not None:
            extra += b' /CropBox ' + nums(crop)
        if annots is not None:
            extra += b' /Annots ' + annots
        objs[page_n] = (b'<< /Type /Page /Parent 2 0 R /MediaBox ' + nums(media)
                        + extra
                        + b' /Resources << /XObject << /X1 %d 0 R >> >>' % form_n
                        + b' /Contents %d 0 R >>' % content_n)
        stream = prefix + b'q\nq\n' + page_cm + b'\n/X1 Do\nQ\nQ\n'
        objs[content_n] = (b'<< /Length %d >>\nstream\n' % len(stream) + stream
                           + b'endstream')
        fit = form_head if form_head is not None else (
            b'q %s %s %s %s re W* n\n%s 0 0 %s %s %s cm\n'
            % tuple(num(v) for v in
                    (clip[0], clip[1], clip[2], clip[3], scale, scale,
                     tx, ty)))
        art = fit + b'0 0 1 rg 40 40 120 120 re f\n'
        objs[form_n] = (b'<< /Type /XObject /Subtype /Form /BBox ' + nums(bbox)
                        + b' /Matrix ' + nums(matrix)
                        + b' /Length %d >>\nstream\n' % len(art) + art
                        + b'endstream')
    objs[1] = b'<< /Type /Catalog /Pages 2 0 R >>'
    objs[2] = (b'<< /Type /Pages /Count %d /Kids [ ' % pages
               + b' '.join(b'%d 0 R' % k for k in kids) + b' ] >>')
    out = bytearray(b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n')
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += b'%d 0 obj\n' % num + objs[num] + b'\nendobj\n'
    at = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (max(objs) + 1)
    for num in range(1, max(objs) + 1):
        out += b'%010d 00000 n \n' % offsets[num]
    out += (b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'
            % (max(objs) + 1, at))
    return bytes(out)


# The numbers two real jobs carried, so the case that matters is pinned as it
# was measured and not as it is remembered.
REAL = dict(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
            matrix=[1, 0, 0, 1, -72, -103.5],
            clip=[12, 60.10498, 588, 671.79004], scale=1.02083337,
            tx=-61.5, ty=-45.000023)


def ticket(media=b'na_letter_8.5x11in'):
    if media is None:
        return fp.job_request(fp.OP_PRINT_JOB, 1, 'ipp://p/ipp/print')
    return fp.job_request(fp.OP_PRINT_JOB, 1, 'ipp://p/ipp/print',
                          media=(ipp.TAG_KEYWORD, [media]))


# The sizes the printer this was measured against publishes, which is what a
# queue that has asked will be holding. A shorter list than every paper in the
# world, and so a list with fewer ways to be ambiguous.
MEDIA = [ippfix.media_size(n) for n in (
    'na_letter_8.5x11in', 'na_legal_8.5x14in', 'na_executive_7.25x10.5in',
    'iso_a4_210x297mm', 'iso_a5_148x210mm', 'na_number-10_4.125x9.5in')]


def expect(what, doc, want, contains='', msg=None, sheets=MEDIA):
    out, note, notes = ippfix.repair_placement(doc, msg or ticket(), sheets)
    got = 'repaired' if note else ('declined' if notes else 'untouched')
    why = note or '; '.join(notes)
    assert got == want, f'{what}: expected {want}, got {got} ({why})'
    assert contains in why, f'{what}: expected {contains!r} in {why!r}'
    return out
PY2

python3 - <<'PY2' && ok 'a page placed off the sheet is put back where its producer meant' || bad 'page placement repair'
import os, re, sys
sys.path.insert(0, os.environ['PLACED'])
from placed import make, REAL, expect, ticket
doc = make(**REAL)
out = expect('a page placed off the sheet', doc, 'repaired')
# The document we were handed is still in the one we send, byte for byte: the
# repair is an append, so nothing it did not understand can have been lost.
assert out.startswith(doc), 'the repair rewrote bytes it was given'
tail = out[len(doc):]
assert b'/MediaBox [ 0 0 612 792 ]' in tail, tail[:400]
# /BBox becomes the producer's own clip, not the whole sheet: the two print
# alike, and this way nothing the form can paint escapes the region its
# producer already chose.
assert b'/BBox [ 12 60.10498 600 731.89502 ]' in tail, tail[:400]
assert b'/Matrix [ 1 0 0 1 0 0 ]' in tail, tail[:400]
# Twice is once: the contradiction is gone, so there is nothing left to see.
expect('a repaired page', out, 'untouched')
expect('a whole document of them', make(pages=6, **REAL), 'repaired')
# A scale the sender chose rather than one a fit chose. The result is set into
# the top left -- flush left, its top at the top of the sheet -- which fixes
# the height and says nothing about the width, so the width has to be
# recognised among the sizes the printer takes. These are the numbers three
# such jobs carried off the wire, at three different sheet heights.
CORNER = dict(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
              matrix=[1, 0, 0, 1, -72, -103.5], scale=0.89999998,
              tx=-64.799995)
# No media on the ticket, because a Send-Document carries none -- which is
# how every one of these arrived.
letter = expect('a scale the sender chose, on Letter',
                make(clip=[0, 199.72803, 518.40002, 592.27197], ty=107.064026,
                     **CORNER), 'repaired', msg=ticket(None))
assert b'/MediaBox [ 0 0 612 792 ]' in letter, 'not put back on Letter'
a4 = expect('the same, on A4',
            make(clip=[0, 248.72803, 518.40002, 592.27197], ty=156.064026,
                 **CORNER), 'repaired', msg=ticket(None))
assert re.search(rb'/MediaBox \[ 0 0 595\.27\d* 841\.88\d* \]', a4), \
    'not put back on A4'
legal = expect('the same, on Legal',
               make(clip=[0, 415.72803, 518.40002, 592.27197], ty=323.06403,
                    **CORNER), 'repaired', msg=ticket(None))
assert b'/MediaBox [ 0 0 612 1008 ]' in legal, 'not put back on Legal'
# Without having asked the printer what it takes, a height of 792pt is Letter
# standing up or Ledger lying down, and guessing between them is not something
# to do with somebody's paper.
expect('the same, with no media list to recognise the sheet from',
       make(clip=[0, 199.72803, 518.40002, 592.27197], ty=107.064026,
            **CORNER),
       'declined', 'not centred on', sheets=(), msg=ticket(None))
# Scaled up instead of down, the content is wider than the paper and no
# placement can show all of it. Putting it where its sender meant would move
# which part is lost, so the job goes as it arrived.
expect('a sender-chosen scale that overflows the sheet',
       make(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
            matrix=[1, 0, 0, 1, -72, -103.5],
            clip=[0, 2.3040161, 691.20001, 789.69598], scale=1.2000001,
            tx=-86.400002, ty=-121.247986),
       'declined', 'would lose part of what prints today', msg=ticket(None))
# The numbers a four-page A4 job carried off the wire. The sheet is derived by
# doubling a margin, so it arrives carrying the producer's rounding -- 595x841
# rather than 595.276x841.89 -- and what goes into the file has to be the size
# paper comes in, not the arithmetic that recognised it.
a4 = expect('a job fitted to A4',
            make(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
                 matrix=[1, 0, 0, 1, -72, -103.5],
                 clip=[-0.000030517578, 80.606262, 595, 679.78748],
                 scale=1.03298616, tx=-74.375031, ty=-25.749992, pages=4),
            'repaired', msg=ticket(None))
assert re.search(rb'/MediaBox \[ 0 0 595\.27\d* 841\.88\d* \]', a4), \
    'the sheet was not snapped to the size paper comes in'
# A sender that asked for no margins fits to the paper edge rather than to the
# printable area, so the clip starts at zero and the scale is the whole width
# over the page width. Still centred, still the same fault, still repairable --
# the repaired page just runs ink to both edges, which is what was asked for.
expect('a job fitted to the paper edge rather than the printable area',
       make(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
            matrix=[1, 0, 0, 1, -72, -103.5],
            clip=[0, 46.395, 612, 699.21], scale=1.0625,
            tx=-76.5, ty=-63.548438), 'repaired')
PY2

python3 - <<'PY2' && ok 'a document that only resembles one is left alone' || bad 'page placement false positives'
import os, sys
sys.path.insert(0, os.environ['PLACED'])
from placed import make, REAL, expect, ticket
# The discriminator. A page cropped and flattened by an import tool has the
# same wrapper and a clip that is centred on Letter by construction -- and
# repairing it would print exactly what the crop was there to remove. What
# separates it is that its /BBox is in the space it says it is in.
expect('a cropped page flattened by an import tool',
       make(media=[0, 0, 540, 720], bbox=[36, 36, 576, 756],
            matrix=[1, 0, 0, 1, -36, -36], clip=[0, 0, 612, 792],
            scale=1.0, tx=0, ty=0),
       'declined', 'in its own space')
# Two shapes a survey of real print pipelines turned up, both correct as
# authored and both reaching here from programs that never imposed anything:
# Ghostscript writing a form from `execform` or a /BP../EP pdfmark, where a
# non-zero /BBox origin is ordinary and right; and a stamping library wrapping
# a page something else had already fitted, so the wrapper and the fit come
# from different programs and neither is wrong. Both are turned away by the
# equation rather than by an incidental guard, which is the point of having it.
expect('a form written from a PostScript form or a pdfmark',
       make(media=[0, 0, 612, 792], bbox=[20, 30, 520, 730],
            matrix=[1, 0, 0, 1, -20, -30], clip=[70, 130, 400, 500],
            scale=1.0, tx=0, ty=0), 'declined', 'in its own space')
expect('a stamp laid over an already-fitted page',
       make(media=[0, 0, 576, 657], bbox=[36, 36, 612, 693],
            matrix=[1, 0, 0, 1, -36, -36],
            clip=[12, 60.10498, 588, 671.79004], scale=1.02083337,
            tx=-61.5, ty=-45.000023), 'declined', 'in its own space')
# Each guard on the real numbers, so that only the named thing differs.
expect('a page already the size of its sheet',
       make(**dict(REAL, media=[0, 0, 612, 792], bbox=[0, 0, 612, 792],
                   matrix=[1, 0, 0, 1, 0, 0])), 'untouched')
expect('a rotated page', make(rotate=90, **REAL), 'declined', 'rotated')
expect('a page carrying annotations', make(annots=b'[ 99 0 R ]', **REAL),
       'declined', 'annotations')
expect('a page with a CropBox of its own',
       make(crop=[10, 10, 500, 600], **REAL), 'declined', 'CropBox of its own')
expect('a sheet that is not the media asked for', make(**REAL), 'declined',
       'not centred on', msg=ticket(b'iso_a4_210x297mm'))
# Padded to the same length, or the cross-reference offsets move and the file
# is refused as damaged rather than judged on its geometry.
was = b'/Matrix [ 1 0 0 1 -72 -103.5 ]'
now = b'/Matrix [ 1 0 0 1 0 0 ]'.ljust(len(was))
mixed = make(pages=2, **REAL).replace(was, now, 1)
expect('a document whose pages disagree', mixed, 'declined',
       'a mixed document is left alone')
# Not this shape at all, and silent about it: a page that was never somebody
# else's page re-placed is an ordinary page, and a report per ordinary page
# would bury the reports that mean something.
# Two pages of a book turned on their side and set two to a sheet, as a client
# does for landscape. The rotation goes into the form's /Matrix, which absorbs
# the source box's origin instead of applying it a second time -- so this shape
# is correct as sent, and the demand that /Matrix be a pure translation is what
# keeps hands off it.
expect('a landscape sheet, where the matrix carries the rotation',
       make(media=[0, 0, 612, 792], bbox=[0, 0, 792, 612],
            matrix=[0, -1, 1, 0, 0, 792],
            clip=[15.5, 12, 761, 588], scale=0.96078432, tx=0, ty=0),
       'untouched')
# An A4 document sent to a Com-10 envelope with no scaling: the content runs
# off all four edges and most of it is lost. That is what was asked for -- the
# sender picked the envelope and picked no scaling -- and the /Matrix is the
# identity, so there is no second placement to undo. It earns a test of its own
# because "the content lands off the page" is the tempting thing to trigger on,
# and this is a correct document where exactly that is true.
expect('an A4 document sent to an envelope, unscaled',
       make(media=[0, 0, 297, 684], bbox=[0, 0, 297, 684],
            matrix=[1, 0, 0, 1, 0, 0], clip=[0, -158, 595, 842],
            scale=1.0, tx=0, ty=-158), 'untouched')
# The other renderer in the same client transforms before it clips, and flips
# the y axis on the way. Reading its opening operators as a fit would be
# reading them in the wrong order.
expect('a renderer that transforms before it clips',
       make(media=[0, 0, 297.12, 684], bbox=[0, 0, 684, 297.12],
            matrix=[1, 0, 0, 1, -12, -12], clip=[0, 0, 1, 1], scale=1, tx=0,
            ty=0,
            form_head=b'q\n.23999999 0 0 -.23999999 0 297.12 cm\n'
                      b'q\n118.75 118.75 2614.0625 1001.5625 re\nW* n\n'),
       'untouched')
expect('a page that also moves the form itself',
       make(page_cm=b'1 0 0 1 40 0 cm', **REAL), 'untouched')
expect('a page with anything else in its content stream',
       make(prefix=b'0.1 w\n', **REAL), 'untouched')
# Two more sets of numbers off the wire, carrying the identical wrapper and so
# the identical fault, but scaled by a sender who chose 150% and 90% rather
# than by a fit. The clip is always the scaled page box; it describes a sheet
# only when the scale was the one that made it fit, and these were placed at
# the origin rather than centred. Left alone -- a job not repaired, which is
# what happens today anyway.
expect('the same fault at a sender-chosen 150%',
       make(media=[0, 0, 576, 657], bbox=[72, 103.5, 648, 760.5],
            matrix=[1, 0, 0, 1, -72, -103.5],
            clip=[0, -195.11993, 864, 987.11993], scale=1.5,
            tx=-108, ty=-349.55994),
       'declined', 'would lose part of what prints today',
       msg=ticket(None))
PY2

python3 - <<'PY2' && ok 'detect looks and reports and changes nothing' || bad 'page-geometry detect'
import io
import logging
import os
import sys
sys.path.insert(0, os.environ['PLACED'])
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
import ippfix
from placed import make, REAL, ticket

captured = io.StringIO()
handler = logging.StreamHandler(captured)
ippfix.log.addHandler(handler)
ippfix.log.setLevel(logging.INFO)
try:
    args = ippfix.build_parser().parse_args(
        ['--no-ipv6', 'q=ipp://p/ipp/print?page-geometry=detect'])
    queue = ippfix.parse_queue('q=ipp://p/ipp/print?page-geometry=detect')
    cfg = ippfix.Config(args, [queue])
    doc = make(**REAL)
    msg = ticket()
    msg.data = doc
    out, note = ippfix.place_pages(cfg, queue, msg, doc, 'application/pdf')
    assert out is doc, 'detect changed the document'
    assert note is None, f'detect reported a change: {note}'
    said = captured.getvalue()
    assert 'would be repaired' in said, said
    # And with the default the document is not even looked at.
    plain = ippfix.parse_queue('q=ipp://p/ipp/print')
    out, note = ippfix.place_pages(cfg, plain, msg, doc, 'application/pdf')
    assert out is doc and note is None
finally:
    ippfix.log.removeHandler(handler)
PY2

python3 - <<'PY2' && ok 'the sheet comes from the ticket, and the repair can be turned off' || bad 'page-geometry option'
import os, sys
sys.path.insert(0, os.environ['PLACED'])
sys.path.insert(0, '.')
import ippfix
from placed import make, REAL, expect, ticket
assert ippfix.ticket_sheet(ticket()) == (612.0, 792.0)
a4 = ippfix.ticket_sheet(ticket(b'iso_a4_210x297mm'))
assert abs(a4[0] - 595.28) < 0.1 and abs(a4[1] - 841.89) < 0.1, a4
# A client that names no media is not a client to invent one for, but a sheet
# that is a standard size is still recognised for what it is.
assert ippfix.ticket_sheet(ticket(None)) is None
expect('a job whose ticket names no media', make(**REAL), 'repaired',
       msg=ticket(None))
# Off unless asked for. A proxy that has not been asked does not parse the
# document at all, so it carries none of this.
assert ippfix.Queue('a', 'ipp://p/ipp/print').page_geometry == 'raw'
for value in ('repair', 'detect', 'raw'):
    assert ippfix.Queue(
        'a', f'ipp://p/ipp/print?page-geometry={value.upper()}'
    ).page_geometry == value
for typo in ('yes', 'off', 'on', ''):
    try:
        ippfix.Queue('a', f'ipp://p/ipp/print?page-geometry={typo}')
    except ValueError:
        continue
    raise AssertionError(f'accepted page-geometry={typo!r}')
# A file whose last cross-reference section is a stream, not a table. Its
# objects may live inside object streams, where a byte-addressed rewrite cannot
# reach them, so it is refused -- and refused by looking at what startxref
# points at, rather than by scanning the whole file for "/Type /ObjStm", which
# turns up inside compressed streams by chance. A print path that reaches this
# is ordinary, not exotic: one Linux viewer's output arrived in exactly this
# shape.
stream_xref = make(**REAL).replace(b'\nxref\n', b'\nXref\n', 1)
try:
    ippfix.repair_placement(stream_xref, ticket())
except ippfix.NotPlaced as exc:
    assert 'cross-reference stream' in str(exc), exc
else:
    raise AssertionError('a cross-reference stream was not refused')
# Anything it cannot read is refused rather than guessed at.
for junk in (b'%PDF-1.7\nnothing here\n', b'not a pdf at all'):
    try:
        ippfix.repair_placement(junk, ticket())
    except ippfix.NotPlaced:
        continue
    raise AssertionError('unreadable input was not refused')
PY2

# What keeps an archive of other people's documents safe is that it empties
# itself whether or not anybody remembers it. Three bounds, tested apart.
echo 'archive bounds'
python3 - <<'PY2' && ok 'age, count and size each bound the archive on their own' || bad 'archive pruning'
import os
import sys
import time
sys.path.insert(0, '.')
import ippfix


def build(where, ages_days, size=1024):
    os.makedirs(where, exist_ok=True)
    for name in os.listdir(where):
        os.remove(os.path.join(where, name))
    for i, age in enumerate(ages_days):
        doc = os.path.join(where, f'{i:03d}-job.pdf')
        with open(doc, 'wb') as fh:
            fh.write(b'%PDF-1.7\n' + b'x' * size)
        with open(doc + '.txt', 'w') as fh:
            fh.write('sidecar\n')
        when = time.time() - age * 86400
        os.utime(doc, (when, when))
    return where


def held(where):
    return sorted(n for n in os.listdir(where) if not n.endswith('.txt'))


class Cfg:
    def __init__(self, where, age=30, count=100, mb=512):
        self.archive = where
        self.archive_max_age = age * 86400
        self.archive_max = count
        self.archive_max_bytes = mb * 1024 * 1024


work = os.path.join(os.environ.get('TMPDIR', '/tmp'), f'arch{os.getpid()}')

# Age alone: anything past the cut goes, whatever else is true.
build(work, [0.5, 3, 40, 90])
ippfix.prune_archive(Cfg(work))
assert held(work) == ['000-job.pdf', '001-job.pdf'], held(work)
# And the sidecar leaves with its document rather than being orphaned.
assert not [n for n in os.listdir(work) if n.startswith(('002', '003'))]

# Count alone: all fresh, more than the limit, oldest first.
build(work, [0.5, 0.4, 0.3, 0.2, 0.1])
ippfix.prune_archive(Cfg(work, count=2))
assert held(work) == ['003-job.pdf', '004-job.pdf'], held(work)

# Size alone: the backstop, when neither of the others would have fired.
build(work, [0.5, 0.4, 0.3], size=400 * 1024)
ippfix.prune_archive(Cfg(work, mb=1))
assert len(held(work)) < 3, held(work)

# Turning the age bound off leaves the other two in charge.
build(work, [0.5, 200, 900])
ippfix.prune_archive(Cfg(work, age=0))
assert len(held(work)) == 3, held(work)

# A directory that is not there is not an error worth ending a job over.
ippfix.prune_archive(Cfg(os.path.join(work, 'gone')))

for name in os.listdir(work):
    os.remove(os.path.join(work, name))
os.rmdir(work)
PY2

python3 - <<'PY2' && ok 'the defaults say what they are' || bad 'archive defaults'
import sys
sys.path.insert(0, '.')
import ippfix
args = ippfix.build_parser().parse_args(['--no-ipv6', 'q=ipp://p/ipp/print'])
assert args.archive_max == 100, args.archive_max
assert args.archive_max_age == 30, args.archive_max_age
assert args.archive_max_bytes == 512, args.archive_max_bytes
cfg = ippfix.Config(args, [ippfix.parse_queue('q=ipp://p/ipp/print')])
assert cfg.archive_max_age == 30 * 86400
PY2

echo 'sides across Create-Job'
python3 - <<'PY2' && ok 'a Create-Job sides reaches the Send-Document that follows it' || bad 'sides across Create-Job'
import logging, struct, sys
sys.path.insert(0, '.')
logging.disable(logging.CRITICAL)
import ippfix
import ippcodec as ipp

SPEC = 'office=ipp://printer.example/ipp/print'
queue = ippfix.parse_queue(SPEC + '?raster=only')

def request(code, job_attrs=(), op_attrs=()):
    m = ipp.Message(code=code)
    op = ipp.Group(ipp.OPERATION_ATTRS)
    for tag, name, val in op_attrs:
        op.items.append((tag, name, val))
    m.groups = [op]
    if job_attrs:
        g = ipp.Group(ipp.JOB_ATTRS)
        for tag, name, val in job_attrs:
            g.items.append((tag, name, val))
        m.groups.append(g)
    return m

def answer(job_id):
    r = ipp.Message(code=0)
    r.groups = [ipp.Group(ipp.OPERATION_ATTRS),
                ipp.Group(ipp.JOB_ATTRS,
                          [(ipp.TAG_INTEGER, b'job-id', ipp.i32(job_id))])]
    return ipp.serialize(r)

# A Create-Job naming sides is remembered against the job-id the PRINTER
# assigned, not against anything this end made up.
create = request(ippfix.OP_CREATE_JOB,
                 job_attrs=[(ipp.TAG_KEYWORD, b'sides',
                             b'two-sided-long-edge'),
                            (ipp.TAG_KEYWORD, b'media',
                             b'na_letter_8.5x11in')])
ippfix.remember_job_sides(queue, create, answer(555))
assert queue.recall_sides(555) == 'two-sided-long-edge'
assert queue.recall_sides(554) is None, 'only the job that asked for it'

# The Send-Document that follows carries no job attributes at all, which is
# what ChromeOS sends. It must still find the answer.
send = request(ippfix.OP_SEND_DOCUMENT,
               op_attrs=[(ipp.TAG_INTEGER, b'job-id', ipp.i32(555))])
assert ippfix.job_sides(send) is None, 'the request itself says nothing'
assert ippfix.recall_job_sides(queue, send) == 'two-sided-long-edge'

# job-uri instead of job-id, which is equally conformant. Leading zeros are
# how this printer writes it.
byuri = request(ippfix.OP_SEND_DOCUMENT,
                op_attrs=[(ipp.TAG_URI, b'job-uri',
                           b'ipp://printer.example/ipp/print/0555')])
assert ippfix.recall_job_sides(queue, byuri) == 'two-sided-long-edge'

# A request that names its own sides is not overridden by what was kept.
own = request(ippfix.OP_SEND_DOCUMENT,
              job_attrs=[(ipp.TAG_KEYWORD, b'sides', b'one-sided')],
              op_attrs=[(ipp.TAG_INTEGER, b'job-id', ipp.i32(555))])
assert ippfix.job_sides(own) == 'one-sided'

# A Create-Job that named no sides records nothing: an absent value must stay
# absent rather than turn into a remembered default.
bare = request(ippfix.OP_CREATE_JOB,
               job_attrs=[(ipp.TAG_KEYWORD, b'media', b'na_letter_8.5x11in')])
ippfix.remember_job_sides(queue, bare, answer(600))
assert queue.recall_sides(600) is None

# An unparseable answer loses nothing but the duplex field, and does not raise
# into the job path.
ippfix.remember_job_sides(queue, create, b'not ipp at all')
assert queue.recall_sides(601) is None

# The table is bounded, oldest out first, and a Send-Document for a job pushed
# out behaves exactly as it did before any of this existed.
kept = ippfix.Queue.SIDES_REMEMBERED
first, last = 700, 700 + kept + 1          # two more jobs than there is room
for jid in range(first, last + 1):
    ippfix.remember_job_sides(queue, create, answer(jid))
assert len(queue.sides_by_job) == kept, len(queue.sides_by_job)
assert queue.recall_sides(555) is None, 'the pre-existing entry went first'
assert queue.recall_sides(first) is None, 'oldest must be the one evicted'
assert queue.recall_sides(first + 1) is None
assert queue.recall_sides(first + 2) == 'two-sided-long-edge'
assert queue.recall_sides(last) == 'two-sided-long-edge', 'newest stays'

# Recall does not consume: a second document for the same job still gets it.
assert queue.recall_sides(last) == 'two-sided-long-edge'

# And the whole point: the converter is told.
a = ippfix.build_parser().parse_args(
    ['--advertise', '192.0.2.10', '--no-ipv6', SPEC])
cfg = ippfix.Config(a, [queue])
queue.learned = True
queue.raster_format = 'image/urf'
queue.raster_device = 'appleraster'
queue.raster_colorspace = 19
queue.raster_dpi = 600
live = request(ippfix.OP_SEND_DOCUMENT,
               op_attrs=[(ipp.TAG_INTEGER, b'job-id', ipp.i32(last))])
head = ippfix.converter_header(
    queue, cfg, sides=ippfix.recall_job_sides(queue, live), force_raster=True)
assert b'sides=two-sided-long-edge' in head, head
# A job nothing was remembered for still sends no sides at all, rather than a
# guess: that is what makes an unknown value harmless.
gone = request(ippfix.OP_SEND_DOCUMENT,
               op_attrs=[(ipp.TAG_INTEGER, b'job-id', ipp.i32(first))])
head = ippfix.converter_header(
    queue, cfg, sides=ippfix.recall_job_sides(queue, gone), force_raster=True)
assert b'sides=' not in head, head
PY2

echo 'a page Ghostscript loses'
if command -v gs >/dev/null 2>&1; then
  # As a service every descriptor defont has is a socket, and an AppArmor
  # profile closes sockets as gs starts; its scratch files then take their
  # place and anything a library prints lands in the page. An ordinary
  # `defont < in > out` cannot show that, so this one uses sockets. The first
  # stand-in for gs only looks at what it was handed, which makes the check
  # good on a machine that has no such profile.
  cat > "$work/fdgs" <<'STUB'
#!/usr/bin/env python3
import os, stat, sys
if any(stat.S_ISSOCK(os.fstat(n).st_mode) for n in (0, 1, 2)):
    open(os.path.abspath(sys.argv[0]) + '.bad', 'a').write(repr(sys.argv))
open(os.path.abspath(sys.argv[0]) + '.ran', 'a').write('x')
os.execvp('gs', ['gs'] + sys.argv[1:])
STUB
  # The second starves gs of memory, which is the dependable way to make it
  # lose a page and still exit 0.
  cat > "$work/starvedgs" <<'STUB'
#!/bin/bash
args=()
for a in "$@"; do
  case "$a" in -K*) a="-K$STARVE" ;; esac
  args+=("$a")
done
exec gs "${args[@]}"
STUB
  chmod +x "$work/fdgs" "$work/starvedgs"
  python3 - "$work" <<'PY2' && ok 'gs is never handed a socket, and says so when it loses a page' || bad 'a page Ghostscript loses'
import os, socket, subprocess, sys, threading
work = sys.argv[1]
pdf = open(os.path.join(work, 'in.pdf'), 'rb').read()
RASTER = (b'%%ippfix device=appleraster colorspace=19 dpi=300 raster=only '
          b'sheet=612x792\n')
quiet = dict(os.environ, HOME='/nonexistent')
quiet.pop('XDG_CACHE_HOME', None)


def by_socket(data, env):
    """defont as the service runs it. Returns (status, stdout, stderr)."""
    near, far = socket.socketpair()
    enear, efar = socket.socketpair()
    proc = subprocess.Popen(['./defont'], stdin=far, stdout=far, stderr=efar,
                            env=env)
    far.close()
    efar.close()
    got = {near: b'', enear: b''}

    def drain(sock):
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return
            got[sock] += chunk
    threads = [threading.Thread(target=drain, args=(s,)) for s in got]
    for t in threads:
        t.start()
    near.sendall(data)
    near.shutdown(socket.SHUT_WR)
    for t in threads:
        t.join()
    return proc.wait(), got[near], got[enear]


stub = os.path.join(work, 'fdgs')
for header in (RASTER, b'', b'%%ippfix report=1\n'):
    rc, out, err = by_socket(header + pdf, dict(quiet, GS=stub))
    assert rc == 0 and out, (header, rc, err[-300:])
assert os.path.exists(stub + '.ran'), 'the stand-in never ran'
assert not os.path.exists(stub + '.bad'), open(stub + '.bad').read()

# With the real gs, sockets and pipes give the same raster, and what gs says
# arrives instead of vanishing into a scratch file.
rc, out, err = by_socket(RASTER + pdf, quiet)
piped = subprocess.run(['./defont'], input=RASTER + pdf, capture_output=True,
                       env=quiet)
assert rc == piped.returncode == 0
assert out == piped.stdout, (len(out), len(piped.stdout))
assert b'Processing page' in err, err[-300:]

# Lose a page for real. How much memory that takes is gs's business, so walk
# through a range: every result has to be the whole raster or no raster, and
# somewhere in it gs must have exited 0 and been caught by what it said. If
# this last part fails on a new Ghostscript, its wording has changed and
# run_gs() has to learn the new one.
caught = 0
for vm in range(8000, 20000, 500):
    got = subprocess.run(['./defont'], input=RASTER + pdf, capture_output=True,
                         env=dict(quiet, STARVE=str(vm),
                                  GS=os.path.join(work, 'starvedgs')))
    if got.returncode == 0:
        assert got.stdout == piped.stdout, f'-K{vm}: a raster with a hole'
    else:
        assert got.returncode == 5 and not got.stdout, (vm, got.returncode)
        caught += b'left out at least one page' in got.stderr
assert caught, 'no page was ever reported lost'

# A page whose object is missing leaves no page header behind, only a message.
def two_pages(second):
    objs = [b'<</Type/Catalog/Pages 2 0 R>>',
            b'<</Type/Pages/Count 2/Kids[3 0 R %d 0 R]>>' % second]
    objs += [b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>'] * 2
    out, at = b'%PDF-1.4\n', []
    for n, body in enumerate(objs, 1):
        at.append(len(out))
        out += b'%d 0 obj%s endobj\n' % (n, body)
    where = len(out)
    out += b'xref\n0 5\n0000000000 65535 f \n'
    out += b''.join(b'%010d 00000 n \n' % n for n in at)
    return out + (b'trailer<</Size 5/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF'
                  % where)


for second, status in ((4, 0), (9, 5)):
    got = subprocess.run(['./defont'], input=RASTER + two_pages(second),
                         capture_output=True, env=quiet)
    assert got.returncode == status, (second, got.returncode, got.stderr)

# The length is announced only when asked for, and is the length.
got = subprocess.run(['./defont'], env=quiet, capture_output=True,
                     input=RASTER.replace(b'\n', b' length=1\n') + pdf)
line, _, body = got.stdout.partition(b'\n')
assert body == piped.stdout
assert line == b'%%ippfix-out length=' + str(len(body)).encode(), line

# Outlining obeys the same rule: a gs that fails produces nothing at all.
got = subprocess.run(['./defont'], input=pdf, capture_output=True,
                     env=dict(quiet, GS='/bin/false'))
assert got.returncode == 5 and not got.stdout, got
PY2
else
  skip 'a page Ghostscript loses (ghostscript not installed)'
fi

cat > "$work/nothing" <<'STUB'
#!/bin/bash
cat > /dev/null
exit 5
STUB
# Killed while writing: what arrives is good as far as it goes.
cat > "$work/cutoff" <<'STUB'
#!/bin/bash
cat > /dev/null
printf '%%%%ippfix-out length=5000\nUNIRAST\0and then nothing'
STUB
chmod +x "$work/nothing" "$work/cutoff"
python3 - "$work" <<'PY2' && ok 'raster=only refuses what it cannot rasterise, and closes the job' || bad 'raster=only refusal'
import logging, os, sys
work = sys.argv[1]
sys.path.insert(0, '.')
sys.path.insert(0, 'scripts')
logging.disable(logging.CRITICAL)
import ippcodec as ipp
import ippfix
from fakeprinter import FakePrinter, proxy_for, relay, job_request

DOCUMENT = b'%PDF-1.4\n' + b'body line\n' * 20
URI = 'ipp://192.0.2.10/ipp/office'
PDF = (ipp.TAG_MIMETYPE, ['application/pdf'])


class Mailbox:
    def __init__(self):
        self.sent = []

    def send(self, subject, body, attachments=()):
        self.sent.append((subject, body, attachments))


def run(converter, always, split):
    with FakePrinter() as printer:
        cfg, queue = proxy_for(printer, extra=['--converter',
                                               os.path.join(work, converter)])
        cfg.convert = True
        cfg.alerter = Mailbox()
        queue.always_raster = always
        ident = None
        if split:
            made = relay(cfg, job_request(ippfix.OP_CREATE_JOB, 1, URI))
            ident = made.ipp.group(ipp.JOB_ATTRS).get_int('job-id')
            msg = job_request(ippfix.OP_SEND_DOCUMENT, 2, URI, job_id=ident,
                              document_format=PDF)
        else:
            msg = job_request(ippfix.OP_PRINT_JOB, 2, URI,
                              document_format=PDF)
        msg.data = DOCUMENT
        answer = relay(cfg, msg)
        sent = [ipp.parse(raw) for op, raw in printer.requests]
        assert queue.lock.acquire(blocking=False), 'the queue is still locked'
        return answer, sent, ident, cfg.alerter.sent


# Three ways to have no raster: nothing came back, a PDF did, or part of one.
for converter in ('nothing', 'stubpdf', 'cutoff'):
    for split in (False, True):
        answer, sent, ident, mail = run(converter, True, split)
        assert answer.status == '200 OK', answer.status
        assert answer.ipp.code == 0x0411, hex(answer.ipp.code)
        assert not any(m.data for m in sent), 'a document reached the printer'
        cancels = [m.operation().get_int('job-id') for m in sent
                   if m.code == 0x0008]
        assert cancels == ([ident] if split else []), cancels
        assert len(mail) == 1 and not mail[0][2], mail

# Any other queue still relays the original, as it always did.
for converter in ('nothing', 'cutoff'):
    answer, sent, _ident, _mail = run(converter, False, False)
    assert answer.ipp.code == 0x0000, hex(answer.ipp.code)
    assert sent[-1].data == DOCUMENT

# The announcement never reaches the document, whichever type carries it.
for kind in (bytes, bytearray):
    assert ippfix.split_length(kind(b'%%ippfix-out length=3\nabc')) \
        == (3, b'abc')
    assert ippfix.split_length(kind(b'UNIRAST')) == (None, b'UNIRAST')
PY2

echo 'documentation'
check 'man page renders without warnings' \
      "[ -z \"\$(man --warnings -l ./ippfix.8 2>&1 >/dev/null)\" ]"
# Compare the options the manual declares with the options the program accepts.
# Only the .B/.BR header lines inside .SH OPTIONS count: scanning the whole page
# meant the manual could not mention any other program's long option -- naming
# 'defont --selfcheck' in prose was reported as a missing option.
check 'man page and --help list the same options' \
      "diff <(python3 ippfix.py --help 2>/dev/null | grep -oE -- '--[a-z0-9-]+' | grep -v '^--help$' | sort -u) \
            <(sed -e 's/\\\\f[BIRP]//g' -e 's/\\\\-/-/g' ippfix.8 \
              | awk '/^\\.SH OPTIONS/{f=1;next} /^\\.SH /{f=0} f' \
              | grep -E '^\\.BR? ' | grep -oE -- '--[a-z0-9-]+' | sort -u)"
check 'README references DEPLOYMENT.md' "grep -q 'DEPLOYMENT.md' README.md"
check 'no absolute home paths leaked' \
      "! grep -rqE '/home/[a-z]+/' --exclude-dir=.git --exclude-dir=__pycache__ ."

echo
# The skip count is printed even when it is zero. A number that only appears
# when something went unrun is a number nobody learns to look for.
echo "$pass passed, $fail failed, $skipped skipped"
[ "$fail" -eq 0 ]
