from urllib.parse import urlsplit

from django.conf import settings

from accounts.subdomains import subdomain_error, subdomain_from_host


def build_public_exam_share_url(exam):
    """Build a share URL using the owning institute's registered portal."""
    root = getattr(settings, 'FRONTEND_URL', '').rstrip('/')
    if not root:
        return None

    institute = exam.institute
    slug = institute.subdomain if institute and institute.is_active else None
    if slug and not subdomain_error(slug):
        frontend = urlsplit(root)
        if frontend.hostname and subdomain_from_host(f'{slug}.{frontend.hostname}') == slug:
            root = frontend._replace(netloc=f'{slug}.{frontend.netloc}').geturl()

    return f'{root}/public-exam/{exam.public_access_token}'
