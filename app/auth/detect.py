"""Detect email provider for a domain via MX record lookup."""

import dns.resolver


MICROSOFT_MX_PATTERNS = [
    "outlook.com",
    "microsoft.com",
    "office365.us",
    "protection.outlook.com",
]

GOOGLE_MX_PATTERNS = [
    "google.com",
    "googlemail.com",
    "aspmx.l.google.com",
]

# Known domains that skip MX lookup
# Many universities use third-party email gateways (Mimecast, Proofpoint, etc.)
# that hide the actual provider from MX records — list them explicitly here.
KNOWN_PROVIDERS = {
    "gmail.com": "google",
    "googlemail.com": "google",
    "outlook.com": "microsoft",
    "hotmail.com": "microsoft",
    "live.com": "microsoft",
    "yahoo.com": None,  # not supported yet
    "wgu.edu": "google",  # Google Workspace behind Mimecast gateway
    "nyu.edu": "microsoft",  # NYU SSO is Microsoft Entra (login.microsoftonline.com tenant 665be5ef-...)
    "ut.edu": "microsoft",  # University of Tampa — Microsoft 365 (Outlook), SSO via Okta
    "spartans.ut.edu": "microsoft",  # UT student email subdomain
}


def detect_provider(domain: str) -> str | None:
    """Detect email provider. Returns 'microsoft', 'google', or None."""
    domain = domain.lower().strip()

    # Check known domains first (Gmail, Outlook, etc.)
    if domain in KNOWN_PROVIDERS:
        return KNOWN_PROVIDERS[domain]

    # MX record lookup for university/custom domains
    try:
        answers = dns.resolver.resolve(domain, "MX")
        for rdata in answers:
            exchange = str(rdata.exchange).lower()
            if any(pattern in exchange for pattern in MICROSOFT_MX_PATTERNS):
                return "microsoft"
            if any(pattern in exchange for pattern in GOOGLE_MX_PATTERNS):
                return "google"
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN, dns.resolver.NoNameservers):
        pass
    return None
