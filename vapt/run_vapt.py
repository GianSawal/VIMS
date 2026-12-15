"""VAPT of the DOLE VRS sandbox with OWASP ZAP, reported as a PDF.

    docker compose -f vapt/docker-compose.vapt.yaml up -d --build
    backend/.venv/Scripts/python vapt/run_vapt.py            # scans + report
    backend/.venv/Scripts/python vapt/run_vapt.py --report   # rebuild the PDF from vapt/out/*.json only

Scans (zaproxy/zap-stable on the sandbox network): baseline (spider + passive) and full (active) on the web app, then
an authenticated API scan of every OpenAPI operation as the seeded System Administrator.
"""
import http.cookiejar
import json
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / 'out'
HOST = 'http://localhost:8089'   # host port of the sandbox web container
TARGET = 'http://web'            # the same container, as ZAP sees it on the sandbox network
NETWORK = 'vrs-vapt_default'
ZAP = 'zaproxy/zap-stable'
# Removed from the API scan: they would end ZAP's session or wipe the seeded data mid-scan (tested by the unit suite).
SKIP_PATHS = ('/api/auth/logout/', '/api/auth/change-password/', '/api/admin/purge/')
SCANS = {'baseline': 'Baseline (spider + passive)', 'full': 'Full (spider + active)', 'api': 'Authenticated API (OpenAPI, active)'}


def wait_ready():
    for _ in range(90):
        try:
            urllib.request.urlopen(f'{HOST}/api/health/', timeout=5)
            return
        except OSError:
            time.sleep(5)
    sys.exit('Sandbox not reachable on :8089; start it with docker compose -f vapt/docker-compose.vapt.yaml up -d')


def login():
    """Session + CSRF cookies of qa_sysadmin, and the OpenAPI schema fetched with them."""
    text = subprocess.run(['docker', 'compose', '-f', str(HERE / 'docker-compose.vapt.yaml'), 'exec', '-T', 'backend',
                           'cat', '/tmp/qa-accounts.txt'], capture_output=True, text=True, check=True).stdout
    password = text.splitlines()[1].strip()
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.open(f'{HOST}/api/auth/csrf/')
    csrf = next(c.value for c in jar if c.name == 'csrftoken')
    opener.open(urllib.request.Request(f'{HOST}/api/auth/login/', method='POST',
                                       data=json.dumps({'username': 'qa_sysadmin', 'password': password}).encode(),
                                       headers={'Content-Type': 'application/json', 'X-CSRFToken': csrf}))
    cookies = {c.name: c.value for c in jar}
    schema = json.load(opener.open(f'{HOST}/api/schema/?format=json'))
    schema['paths'] = {p: v for p, v in schema['paths'].items() if p not in SKIP_PATHS}
    (OUT / 'openapi.json').write_text(json.dumps(schema))
    return cookies, len(schema['paths'])


def zap(script, name, *args):
    cmd = ['docker', 'run', '--rm', '--network', NETWORK, '-v', f'{OUT}:/zap/wrk:rw', '-t', ZAP, script,
           '-J', f'{name}.json', '-r', f'{name}.html', '-I', *args]   # -I: findings don't fail the run
    print('>>', name, flush=True)
    subprocess.run(cmd)


def scan():
    OUT.mkdir(exist_ok=True)
    wait_ready()
    cookies, n = login()
    print(f'Logged in as qa_sysadmin; {n} API paths in scope', flush=True)
    zap('zap-baseline.py', 'baseline', '-t', f'{TARGET}/', '-j', '-m', '3')
    zap('zap-full-scan.py', 'full', '-t', f'{TARGET}/', '-j', '-m', '3', '-z', '-config scanner.maxScanDurationInMins=30')
    auth = (f'Cookie', f'sessionid={cookies["sessionid"]}; csrftoken={cookies["csrftoken"]}'), ('X-CSRFToken', cookies['csrftoken'])
    cfg = ['-config scanner.maxScanDurationInMins=60']
    for i, (header, value) in enumerate(auth):
        cfg += [f'-config replacer.full_list({i}).{k}={v}' for k, v in
                (('description', header), ('enabled', 'true'), ('matchtype', 'REQ_HEADER'), ('matchstr', header),
                 ('regex', 'false'), ('replacement', value))]
    zap('zap-api-scan.py', 'api', '-t', '/zap/wrk/openapi.json', '-f', 'openapi', '-O', TARGET, '-z', ' '.join(cfg))


# ---------------------------------------------------------------- report
RISK = {'3': 'High', '2': 'Medium', '1': 'Low', '0': 'Informational'}
RISK_COLOR = {'3': '#b42318', '2': '#c4661f', '1': '#b8930b', '0': '#475467'}
# Analyst review of alerts, by ZAP plugin id: (verdict, reason). 'Open' or a missing entry counts as a finding.
NOTES = {
    '40018': ('False positive', 'Reproduced by hand: "ZAP", "ZAP AND 1=1 -- ", "ZAP AND 1=2 -- " and '
              '"qa_sysadmin\' OR \'1\'=\'1\' -- " all return the same 400 "Invalid username or password". The '
              'difference ZAP saw was the login rate limit (10/min per IP) answering 429 mid-scan. Login uses Django '
              'authenticate() (ORM, parameterized queries); the code has no raw SQL besides the health check\'s SELECT 1.'),
    '10106': ('Sandbox only', 'The sandbox has no TLS proxy. Production serves HTTPS only (SECURE_SSL_REDIRECT, HSTS '
              'via Coolify\'s proxy); re-check on the live domain.'),
    '10035': ('Sandbox only', 'HSTS is sent only over HTTPS (SECURE_HSTS_SECONDS); the sandbox is plain HTTP.'),
    '10010': ('Accepted', 'The cookie is csrftoken, which the React app must read to send X-CSRFToken (Django\'s '
              'documented pattern). The session cookie is HttpOnly.'),
    '2': ('Accepted', 'The address is a client IP recorded in an audit log entry, readable only by System '
          'Administrator (audit.view_auditlog).'),
}
DISMISSED = ('False positive', 'Sandbox only', 'Accepted')


def findings():
    """Alerts of every scan, merged by ZAP plugin id: {pluginid: alert + instances + scans}."""
    merged, ran = {}, []
    for name in SCANS:
        f = OUT / f'{name}.json'
        if not f.exists():
            continue
        data = json.loads(f.read_text(encoding='utf-8'))
        ran.append((name, data))
        for site in data.get('site', []):
            for a in site.get('alerts', []):
                m = merged.setdefault(a['pluginid'], {**a, 'instances': [], 'scans': set()})
                m['scans'].add(name)
                m['riskcode'] = max(m['riskcode'], a['riskcode'])
                seen = {(i['uri'], i['method'], i.get('param')) for i in m['instances']}
                m['instances'] += [i for i in a.get('instances', []) if (i['uri'], i['method'], i.get('param')) not in seen]
    return sorted(merged.values(), key=lambda a: (-int(a['riskcode']), a['name'])), ran


def report():
    from html import unescape
    import re
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)
    from xml.sax.saxutils import escape

    alerts, ran = findings()
    if not ran:
        sys.exit('No scan results in vapt/out; run the scans first.')
    brand = colors.HexColor('#0b3d91')
    ss = getSampleStyleSheet()
    body = ParagraphStyle('b', parent=ss['BodyText'], fontSize=9.5, leading=13)
    small = ParagraphStyle('s', parent=body, fontSize=8, leading=10)
    h1 = ParagraphStyle('h1', parent=ss['Heading1'], textColor=brand, fontSize=17)
    h2 = ParagraphStyle('h2', parent=ss['Heading2'], textColor=brand, fontSize=12.5)
    cell = ParagraphStyle('c', parent=body, fontSize=8.5, leading=10.5)

    def text(html):   # ZAP descriptions are HTML-ish (<p>); keep plain text with paragraph breaks
        t = unescape(re.sub(r'<[^>]+>', '\n', html or '')).strip()
        return '<br/>'.join(escape(line.strip()) for line in t.splitlines() if line.strip())

    def table(rows, widths, header_bg=brand):
        t = Table([[Paragraph(str(c), cell) if not isinstance(c, Paragraph) else c for c in r] for r in rows],
                  colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), header_bg), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                               ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#d0d5dd')),
                               ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f5f7fa')])]))
        return t

    hdr = lambda *c: [Paragraph(f'<font color="white"><b>{x}</b></font>', cell) for x in c]
    counts = defaultdict(int)
    for a in alerts:
        counts[a['riskcode']] += 1
    open_counts = defaultdict(int)
    for a in alerts:
        if NOTES.get(a['pluginid'], ('Open',))[0] not in DISMISSED:
            open_counts[a['riskcode']] += 1
    version = ran[0][1].get('@version', '')
    generated = datetime.now().strftime('%d %B %Y, %H:%M')

    s = []
    logo = HERE.parent / 'frontend' / 'public' / 'dole-logo.png'
    if logo.exists():
        s += [Image(str(logo), width=28 * mm, height=28 * mm), Spacer(1, 6)]
    s += [Paragraph('DOLE Vehicle Records System (VRS)', h1),
          Paragraph('Vulnerability Assessment and Penetration Test (VAPT) Report', h2),
          Paragraph(f'Tool: OWASP ZAP {escape(version)} (zaproxy/zap-stable, Docker)<br/>Generated: {generated}<br/>'
                    'Environment: isolated Docker Desktop sandbox (production images, demo data)<br/>'
                    'Classification: CONFIDENTIAL, internal use', body), Spacer(1, 14),
          Paragraph('1. Executive summary', h2),
          Paragraph(f'OWASP ZAP ran {len(ran)} scans against a sandbox copy of DOLE VRS built from the current source. '
                    f'They raised <b>{len(alerts)}</b> distinct alert types. '
                    'Each type is listed once below, however many URLs it was found on. "Open after review" leaves '
                    'out alerts the analyst verified as false positives, sandbox-only or accepted by design '
                    '(reasons in each finding).', body), Spacer(1, 6),
          table([hdr('Risk', 'Alert types', 'Open after review')] +
                [[RISK[r], counts.get(r, 0), open_counts.get(r, 0)] for r in '3210'], [50 * mm, 35 * mm, 40 * mm]),
          Spacer(1, 10), Paragraph('2. Scope and method', h2),
          Paragraph('<b>Target:</b> the React web app served by nginx (<i>http://web/</i>) and the Django REST API '
                    '(<i>/api/</i>) behind it, on an isolated Docker network. The production Dockerfiles were used '
                    'with <b>DEBUG=False</b> and production security settings. The sandbox has its own throwaway '
                    'SQLite database seeded with demo data (<i>seed_demo</i>); no shared or production data was used.',
                    body), Spacer(1, 4),
          table([hdr('Scan', 'What it does', 'Alerts')] +
                [[SCANS[n], {'baseline': 'Spiders the web app (classic + AJAX spider) and checks responses passively.',
                             'full': 'Spider + AJAX spider, then an active attack scan (injection, XSS, path traversal, ...).',
                             'api': 'Imports every operation from the OpenAPI schema and actively scans it with a '
                                    'System Administrator session (cookie + CSRF header injected into each request).'}[n],
                  sum(len(site.get('alerts', [])) for site in d.get('site', []))] for n, d in ran],
                [45 * mm, 105 * mm, 20 * mm]), Spacer(1, 6),
          Paragraph('<b>Sandbox differences from production:</b> no TLS proxy, so the HTTPS redirect, HSTS and the '
                    '<i>Secure</i> cookie flag are off here (production turns them on with SECURE_SSL_REDIRECT, '
                    'SECURE_HSTS_SECONDS and SECURE_COOKIES). Findings about these are expected in the sandbox and '
                    'should be re-checked on the HTTPS deployment. The API scan excludes logout, change-password '
                    'and purge, so ZAP keeps its session and the seed data stays in place; the automated test suite '
                    'covers those endpoints.', body),
          Spacer(1, 4),
          Paragraph('<b>Limitations:</b> this is an automated dynamic scan. It does not cover business-logic abuse, '
                    'role-to-role authorization (covered by <i>config/test_security.py</i>) or infrastructure '
                    'hardening. False positives are possible; each finding should be confirmed before it is fixed.',
                    body),
          PageBreak(), Paragraph('3. Findings overview', h2)]
    s.append(table([hdr('#', 'Alert', 'Risk', 'Confidence', 'URLs', 'CWE', 'Scans')] +
                   [[i, escape(a['name']) + (f'<br/><font color="#027a48"><i>{NOTES[a["pluginid"]][0]}</i></font>'
                                             if a['pluginid'] in NOTES else ''),
                     Paragraph(f'<font color="{RISK_COLOR[a["riskcode"]]}"><b>{RISK[a["riskcode"]]}</b></font>', cell),
                     a['confidence'] if 'confidence' in a else a.get('riskdesc', '').split('(')[-1].rstrip(')'),
                     len(a['instances']), a.get('cweid', ''), ', '.join(sorted(a['scans']))]
                    for i, a in enumerate(alerts, 1)],
                   [9 * mm, 66 * mm, 22 * mm, 22 * mm, 13 * mm, 13 * mm, 25 * mm]))
    s += [PageBreak(), Paragraph('4. Detailed findings', h2)]
    for i, a in enumerate(alerts, 1):
        risk = RISK[a['riskcode']]
        head = [Paragraph(f'4.{i} <font color="{RISK_COLOR[a["riskcode"]]}">[{risk}]</font> {escape(a["name"])}',
                          ParagraphStyle('fh', parent=h2, fontSize=11)),
                Paragraph(f'<b>Plugin</b> {a["pluginid"]} &nbsp; <b>CWE</b> {a.get("cweid", "-")} &nbsp; '
                          f'<b>WASC</b> {a.get("wascid", "-")} &nbsp; <b>Risk</b> {escape(a.get("riskdesc", risk))} '
                          f'&nbsp; <b>Found by</b> {", ".join(sorted(a["scans"]))}', small)]
        part = [KeepTogether(head), Spacer(1, 3)]
        if a['pluginid'] in NOTES:
            verdict, why = NOTES[a['pluginid']]
            part += [table([hdr(f'Analyst review: {verdict}'), [escape(why)]], [174 * mm], header_bg=colors.HexColor('#027a48')),
                     Spacer(1, 4)]
        part += [
                Paragraph('<b>Description</b>', body), Paragraph(text(a.get('desc')), body),
                Paragraph('<b>Recommendation</b>', body), Paragraph(text(a.get('solution')) or '-', body)]
        if a.get('otherinfo'):
            part += [Paragraph('<b>Other information</b>', body), Paragraph(text(a['otherinfo']), small)]
        shown = a['instances'][:8]
        if shown:
            part += [Spacer(1, 3), Paragraph(f'<b>Affected URLs</b> ({len(a["instances"])}'
                                             f'{", first 8 shown" if len(a["instances"]) > 8 else ""})', body),
                     table([hdr('Method', 'URL', 'Parameter', 'Evidence')] +
                           [[i['method'], escape(i['uri']), escape(i.get('param', '')),
                             escape((i.get('evidence') or '')[:120])] for i in shown],
                           [16 * mm, 82 * mm, 30 * mm, 42 * mm], header_bg=colors.HexColor('#475467'))]
        if a.get('reference'):
            part += [Paragraph('<b>References</b>', body), Paragraph(text(a['reference']), small)]
        s += part + [Spacer(1, 12)]

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7.5)
        canvas.setFillColor(colors.HexColor('#667085'))
        canvas.drawString(18 * mm, 10 * mm, 'DOLE VRS - VAPT report (OWASP ZAP) - CONFIDENTIAL')
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f'Page {doc.page}')
        canvas.restoreState()

    pdf = OUT / f'VRS-VAPT-Report-{datetime.now():%Y%m%d-%H%M}.pdf'   # dated: an open PDF viewer locks the old file on Windows
    SimpleDocTemplate(str(pdf), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm,
                      bottomMargin=18 * mm, title='DOLE VRS VAPT Report', author='DOLE VRS').build(
        s, onFirstPage=footer, onLaterPages=footer)
    print('Report:', pdf)


if __name__ == '__main__':
    if '--report' not in sys.argv:
        scan()
    report()
