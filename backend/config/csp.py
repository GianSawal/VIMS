"""Content-Security-Policy for responses Django serves (API JSON, error pages, media). The React app's policy is set
by nginx (frontend/security-headers.conf). Django 5.2 has no built-in CSP; Django 6's SECURE_CSP can replace this."""

# Nothing on these responses needs to load anything: JSON and plain error pages.
POLICY = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
# Left without a policy: Django admin and the Swagger UI (HTML with their own scripts, CDN + inline) and uploaded
# files (validated images/PDFs; a 'none' policy can stop the browser's built-in PDF viewer).
EXEMPT = ('/django-admin/', '/api/docs/', '/media/')


def csp_middleware(get_response):
    def middleware(request):
        response = get_response(request)
        if not request.path.startswith(EXEMPT):
            response.headers.setdefault('Content-Security-Policy', POLICY)
        return response
    return middleware
