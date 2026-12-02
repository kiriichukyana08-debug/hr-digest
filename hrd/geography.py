"""Publisher geography shared with the portable HTML; language is not country."""
import json
from pathlib import Path
from urllib.parse import urlsplit

REGISTRY = json.loads(Path(__file__).with_name('geography.json').read_text())

def source_region(url):
    try:
        u = urlsplit(url)
        host = (u.hostname or '').lower().rstrip('.')
        if u.scheme not in ('http', 'https') or u.username or u.password:
            return 'unknown'
    except (ValueError, TypeError):
        return 'unknown'
    if host in ('t.me', 'www.t.me', 'telegram.me'):
        parts = u.path.strip('/').split('/')
        channel = (parts[1] if parts[0] == 's' and len(parts) > 1 else parts[0]).lower()
        return 'ru' if channel == 'mintrudrf' else 'unknown'
    matches = lambda domain: host == domain or host.endswith('.' + domain)
    if any(matches(domain) for domain in REGISTRY['russian']):
        return 'ru'
    if any(matches(domain) for domain in REGISTRY['foreign']):
        return 'world'
    return 'world' if host.split('.')[-1] in REGISTRY['national'] else 'unknown'
